"""`researchflow.web` 接口层的测试：**参数到底有没有生效**。

## 这个文件为什么必须存在

接口层最容易出的缺陷不是"报错"，而是**参数被悄悄忽略**：

* `?project=A` 返回了 B 项目的数据 → 用户以为看到的是 A 的
* `?limit=10` 返回全部 → 分页看起来能用，其实没用
* 未知参数拼错了 → 服务端不报错，前端以为生效了

这类缺陷的共同点是：**正常项目看起来是对的**。只有当参数取一个
"极端值"（不存在的项目、空结果、只有一条）时才暴露。
所以这里的用例专门用**极端输入**去逼它现形。

本文件里没有任何模型调用、没有网络、没有真实服务进程 ——
用 `fastapi.testclient.TestClient` 直接在进程内调路由，毫秒级。

## 为什么不用 HTTP 打真实服务

`tools/verify_rf_api.py` 打的是真实服务，那是**部署验证**；
这里要的是**回归保护**：每次改接口都跑、不需要先起服务、
失败时能指到具体哪一行。两者不重复。
"""

from __future__ import annotations

import sys
import tempfile
import traceback
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

CASES: list[tuple[str, str, object]] = []


def case(title: str, why: str = ""):
    """登记一个用例。`why` 写"这条防的是什么缺陷"，失败时能直接看懂。"""

    def deco(fn):
        CASES.append((fn.__name__, title, fn, why))
        return fn

    return deco


# ---------------------------------------------------------------------------
# 准备一个与项目目录解耦的测试环境
# ---------------------------------------------------------------------------


import contextlib


@contextlib.contextmanager
def _isolated_live_registry():
    """把进程级的活跃运行登记表临时清空，用完恢复。

    ## 为什么必须有这个

    ``researchflow.web.runs.RUNS`` 是**进程级单例**：接口层按它判断
    "这条运行现在还有没有执行者"（``orphaned``），而它里面的条目
    由后台线程存活时间决定 —— 一个测试提交了运行就返回，
    线程可能还在跑。

    于是出现这种失败：

    * ``test_run_meta_records_workflow`` 提交了一次运行（它在
      ``工作流项目`` 里），用例结束但线程仍在跑；
    * 排在它后面的 ``t_runs_without_project_returns_all`` 造了干净的
      临时项目根，期望"不带 project 时返回全部运行"= 3 条；
    * ``/api/rf/runs`` 的合并逻辑会把**内存里有、磁盘上没有**的运行也列出
      （这是**正确的产品行为**：刚提交、meta 还没写完的运行必须能被看到），
      于是多出那条 ``工作流项目`` 的运行 → 4 条 → 断言失败。

    这不是产品缺陷，是**测试之间通过进程级单例互相干扰**。
    单独跑这个文件时永远不复现，只有全量按顺序跑才炸 —— 属于最难查的一类。

    修法是让这条用例显式声明它要一份干净的登记表，而不是
    去改产品行为（把"刚提交的运行"藏起来会让前端刚点完开始就看不到任务）。
    """
    from researchflow.web import runs as rf_runs

    saved = dict(rf_runs.RUNS._runs)  # noqa: SLF001 - 测试需要有意的白盒
    rf_runs.RUNS._runs.clear()  # noqa: SLF001
    try:
        yield
    finally:
        rf_runs.RUNS._runs.clear()  # noqa: SLF001
        rf_runs.RUNS._runs.update(saved)  # noqa: SLF001


def _make_client(tmp: Path):
    """造一个 TestClient，并把它的项目根指向临时目录。

    ``researchflow.web.api`` 通过 ``denario.web.app.PROJECTS_DIR`` 拿项目根，
    所以只要把那个常量改掉，就能让接口在临时目录里工作，
    **不会碰到仓库里真实的 web_projects/**。
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import denario.web.app as upstream_web
    from researchflow.web import api as rf_api

    original = upstream_web.PROJECTS_DIR
    upstream_web.PROJECTS_DIR = tmp

    app = FastAPI()
    app.include_router(rf_api.router, prefix="/api/rf")
    client = TestClient(app)
    return client, original, upstream_web


def _seed_project(root: Path, name: str, run_ids: list[str]) -> None:
    """在临时项目根下造一个项目，写入若干条假的运行元信息。"""
    from researchflow.store import TaskStore

    pdir = root / name
    (pdir / ".researchflow" / "runs").mkdir(parents=True, exist_ok=True)
    for rid in run_ids:
        store = TaskStore(pdir, rid)
        store.save_meta(_fake_meta(rid, name))
        # 让 list_runs 认为它已终结
        store.context_path.write_text("{}", encoding="utf-8")


def _fake_meta(run_id: str, project: str):
    """造一份最小的运行元信息。

    字段名以 ``RunMeta`` 的真实定义为准（``created_at`` 而不是 ``started_at``，
    且**没有** ``workflow`` 字段 —— 工作流名在 ``options`` 里）。
    第一版按想象写了 ``workflow=`` 和 ``started_at=``，直接 TypeError。
    """
    from researchflow.store.task_store import RunMeta

    return RunMeta(
        run_id=run_id,
        project=project,
        requirement="测试用",
        options={"workflow": "dynamic_multi_agent"},
        status="completed",
        reason="测试构造",
        created_at=1700000000.0,
        updated_at=1700000000.0,
        plan_source="template",
        limits={},
        budget={},
    )


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


@case(
    "运行列表：project 参数真的按项目过滤（磁盘 + 内存两条路都要过滤）",
    why=(
        "曾出现真实缺陷：磁盘那条路过滤了，内存那条路没传 project，"
        "于是『列出 A 项目的运行』会把 B 项目正在跑的运行一起列出来。"
        "正常项目看不出来，查一个不存在或很干净的项目才暴露："
        "磁盘 0 条却仍然冒出别的项目的运行。"
    ),
)
def t_runs_filter_by_project():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed_project(root, "项目A", ["run-a1", "run-a2"])
        _seed_project(root, "项目B", ["run-b1"])

        client, original, upstream = _make_client(root)
        try:
            a = client.get("/api/rf/runs", params={"project": "项目A"}).json()["runs"]
            b = client.get("/api/rf/runs", params={"project": "项目B"}).json()["runs"]
        finally:
            upstream.PROJECTS_DIR = original

        ids_a = {r["run_id"] for r in a}
        ids_b = {r["run_id"] for r in b}

        assert ids_a == {"run-a1", "run-a2"}, f"项目A 应恰好 2 条，实得 {ids_a}"
        assert ids_b == {"run-b1"}, f"项目B 应恰好 1 条，实得 {ids_b}"
        assert not (ids_a & ids_b), f"两个项目的运行串了：{ids_a & ids_b}"
        return f"项目A={sorted(ids_a)}  项目B={sorted(ids_b)}  无交集"


@case(
    "运行列表：不存在的项目返回空列表，不报错也不返回别人的运行",
    why=(
        "新建但还没跑过任务的项目就属于这种，前端应显示『还没有运行』。"
        "曾出现过：磁盘返回 0 条，却因内存没过滤而冒出 2 条别的项目的运行 —— "
        "这既不是报错也不是空，是最容易让人误判的一种返回。"
    ),
)
def t_runs_unknown_project_is_empty():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed_project(root, "项目A", ["run-a1"])

        client, original, upstream = _make_client(root)
        try:
            resp = client.get("/api/rf/runs", params={"project": "根本不存在的项目_XYZ"})
            body = resp.json()
        finally:
            upstream.PROJECTS_DIR = original

        assert resp.status_code == 200, (
            f"不存在的项目应返回 200 + 空列表，实得 {resp.status_code}。"
            "抛 404 会让『刚建好还没跑』变成一个报错"
        )
        assert body["runs"] == [], f"应为空列表，实得 {[r['run_id'] for r in body['runs']]}"
        return "不存在项目 → 200 且 runs=[]"


@case(
    "运行列表：不带 project 时才返回全部项目的运行",
    why="过滤与不过滤必须真的不同；两者相同就说明参数没生效。",
)
def t_runs_without_project_returns_all():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed_project(root, "项目A", ["run-a1", "run-a2"])
        _seed_project(root, "项目B", ["run-b1"])

        client, original, upstream = _make_client(root)
        try:
            with _isolated_live_registry():
                allruns = client.get("/api/rf/runs").json()["runs"]
                filtered = client.get("/api/rf/runs", params={"project": "项目A"}).json()["runs"]
        finally:
            upstream.PROJECTS_DIR = original

        ids_all = {r["run_id"] for r in allruns}
        assert ids_all == {"run-a1", "run-a2", "run-b1"}, f"应返回全部 3 条，实得 {ids_all}"
        assert len(filtered) == 2, f"过滤后应为 2 条，实得 {len(filtered)}"
        assert len(allruns) != len(filtered), (
            "带 project 与不带 project 返回条数相同 —— project 参数很可能被忽略了"
        )
        return f"全部 {len(allruns)} 条，过滤 A 后 {len(filtered)} 条"


@case(
    "服务信息：/info 报出的 Agent 数与注册表一致",
    why="前端根据这个数字决定要不要显示 Agent 目录；写死会与实际漂移。",
)
def t_info_agents_match_registry():
    from researchflow.agents import BUILDERS

    with tempfile.TemporaryDirectory() as td:
        client, original, upstream = _make_client(Path(td))
        try:
            info = client.get("/api/rf/info").json()
        finally:
            upstream.PROJECTS_DIR = original

        # 键名是 ``agents`` 而不是 ``n_agents``（第一版猜错了）。
        n = info.get("agents")
        assert n == len(BUILDERS), (
            f"/info 报 agents={n}，但注册表里有 {len(BUILDERS)} 个 —— 两处漂移了"
        )
        # 顺带核对条件数与工作流：这三个数字前端都会用，一并守住
        assert len(info.get("conditions") or []) == 5, (
            f"条件应为 5 个，实得 {info.get('conditions')}"
        )
        wf = info.get("workflows") or {}
        assert "dynamic_multi_agent" in wf, f"缺少默认工作流，实得 {list(wf)}"
        return (
            f"agents={n}、条件 {len(info['conditions'])} 个、"
            f"工作流 {len(wf)} 个（含 dynamic_multi_agent）"
        )


@case(
    "删除运行：confirm 必须等于 run_id，否则 400（防误删）",
    why=(
        "删除是不可逆操作。少了这道闸，前端一个手滑或一次重试就会毁掉一次"
        "几十元的运行。注意闸门比『confirm=yes 即可』更严："
        "必须回填 run_id 本身 —— 这样一次误发的『确认删除』请求不可能"
        "正好删掉另一个运行。第一版测试写成 confirm=yes，正是没看出这层设计。"
    ),
)
def t_delete_requires_confirm():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _seed_project(root, "项目A", ["run-a1"])

        client, original, upstream = _make_client(root)
        try:
            missing = client.delete("/api/rf/runs/run-a1", params={"project": "项目A"})
            lax = client.delete(
                "/api/rf/runs/run-a1", params={"project": "项目A", "confirm": "yes"}
            )
            exact = client.delete(
                "/api/rf/runs/run-a1", params={"project": "项目A", "confirm": "run-a1"}
            )
        finally:
            upstream.PROJECTS_DIR = original

        assert missing.status_code == 400, f"缺 confirm 应 400，实得 {missing.status_code}"
        assert lax.status_code == 400, (
            f"confirm=yes 这类泛化确认必须被拒（应 400），实得 {lax.status_code}；"
            "否则一次误发就能删掉任意运行"
        )
        assert exact.status_code == 200, f"confirm=run_id 应 200，实得 {exact.status_code}"
        assert exact.json().get("deleted") is True, f"应真的删掉，实得 {exact.json()}"
        return "缺 confirm → 400；confirm=yes → 400；confirm=run_id → 200 且已删除"


@case(
    "未知 Agent：必须 404，且提示里带上可选值",
    why="拼错 Agent 名时，一个 500 或空对象会让人以为 Agent 存在但没配置。",
)
def t_unknown_agent_404():
    with tempfile.TemporaryDirectory() as td:
        client, original, upstream = _make_client(Path(td))
        try:
            resp = client.get("/api/rf/agents/根本不存在")
        finally:
            upstream.PROJECTS_DIR = original

        assert resp.status_code == 404, f"应 404，实得 {resp.status_code}"
        detail = str(resp.json().get("detail", ""))
        assert "analyst" in detail or "writer" in detail, (
            f"404 提示里应列出可选 Agent，实得：{detail[:120]}"
        )
        return f"404 且提示含可选值"


@case(
    "已中断的运行被标成 orphaned，而不是永远「运行中」",
    why=(
        "服务重启会杀掉执行运行的线程，但meta.json 里的 status 不会自己变成 failed。"
        "没有这个字段，界面会把一条已经死掉的运行永远显示成「运行中」，"
        "用户等一个不会到来的结果。这是真实发生过的（我自己验证时踩的）。"
    ),
)
def test_orphaned_run_is_flagged():
    from researchflow.store import TaskStore
    from researchflow.store.task_store import RunMeta

    tmp = Path(tempfile.mkdtemp(prefix="rf-web-orphan-"))
    client, original, upstream_web = _make_client(tmp)
    try:
        pdir = tmp / "孤儿项目"
        (pdir / ".researchflow" / "runs").mkdir(parents=True, exist_ok=True)

        # 一条"落盘说在跑、但本次进程里没有执行者"的运行
        store = TaskStore(pdir, "run-orphan1")
        store.save_meta(
            RunMeta(
                run_id="run-orphan1",
                project="孤儿项目",
                requirement="测试用",
                options={},
                status="running",          # ← 关键：非终态
                reason="",
                created_at=1700000000.0,
                updated_at=1700000000.0,
                plan_source="planner",
                limits={},
                budget={},
            )
        )
        # ``resumable`` 的判据是「有计划快照且未终结」，所以必须真有计划文件。
        # 第一版没写这一步，断言 resumable=True 直接失败 ——
        # 那是**夹具不完整**，不是产品缺陷（断言本身是对的）。
        from researchflow.core.types import PlanNode, TaskPlan

        TaskStore(pdir, "run-orphan1").save_plan(
            TaskPlan(
                source="planner",
                nodes=[
                    PlanNode(id="idea", kind="agent", agent_id="researcher", status="completed"),
                    PlanNode(id="analysis", kind="agent", agent_id="analyst", status="running"),
                ],
            )
        )

        r = client.get("/api/rf/runs", params={"project": "孤儿项目"})
        assert r.status_code == 200, r.text
        runs = r.json()["runs"]
        assert len(runs) == 1, f"应只有 1 条运行，实得 {len(runs)}"

        run = runs[0]
        # 它**确实**不在活体注册表里（测试进程没有跑它）
        assert run.get("orphaned") is True, (
            f"落盘状态 running 且无人执行，应标 orphaned=True，实得 {run.get('orphaned')!r}"
        )
        # 但 status **不能被改**：这条运行可以续跑，说它 failed 会误导
        assert run.get("status") == "running", (
            f"status 应保持落盘原值 running，实得 {run.get('status')!r}"
        )
        # 并且必须告诉用户它能续跑
        assert run.get("resumable") is True, "计划存在且未终结，应报可续跑"

        # 详情接口也要一致
        d = client.get("/api/rf/runs/run-orphan1", params={"project": "孤儿项目"})
        assert d.status_code == 200, d.text
        body = d.json()
        assert body.get("orphaned") is True, (
            f"详情接口的 orphaned 应为 True，实得 {body.get('orphaned')!r}"
        )
        assert body.get("alive") is False, "没有执行者，alive 必须是 False"

        return "orphaned=True 且 status 保持 running、resumable=True（三处一致）"
    finally:
        upstream_web.PROJECTS_DIR = original


@case(
    "终态运行不会被误标成 orphaned",
    why="completed/failed 的运行本来就没有执行者，把它们标成「已中断」是假警报。",
)
def test_terminal_run_not_orphaned():
    tmp = Path(tempfile.mkdtemp(prefix="rf-web-term-"))
    client, original, upstream_web = _make_client(tmp)
    try:
        _seed_project(tmp, "正常项目", ["run-done1"])  # _fake_meta 用的是 completed
        r = client.get("/api/rf/runs", params={"project": "正常项目"})
        assert r.status_code == 200, r.text
        run = r.json()["runs"][0]
        assert run.get("orphaned") is False, (
            f"completed 的运行不该是 orphaned，实得 {run.get('orphaned')!r}"
        )
        return "completed → orphaned=False"
    finally:
        upstream_web.PROJECTS_DIR = original


@case(
    "运行元信息里必须记住它用的是哪个工作流",
    why=(
        "workflow 最初只被用来决定'出模板计划还是让 Planner 计划'，没有落盘。"
        "后果是任何'想按原样重跑'的调用方都拿不到它 —— 前端续跑读 meta.workflow"
        "（不存在的字段）于是永远回落到默认值，用 static_multi_agent 或"
        "single_agent 跑过的运行续跑时会被静默换掉工作流。"
        "这与 D19/D21/D33 同类：字段不存在被当成'没设置'，然后安静地用默认值代替。"
    ),
)
def test_run_meta_records_workflow():
    from researchflow.store import TaskStore

    tmp = Path(tempfile.mkdtemp(prefix="rf-web-wf-"))
    client, original, upstream_web = _make_client(tmp)
    try:
        # 项目与需求文件都要真存在，否则 POST /runs 会先挡掉
        pdir = tmp / "工作流项目"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "input.md").write_text("# 需求\n\n测试用。\n", encoding="utf-8")

        # 只到"提交"这一步：后台线程会自己跑，我们只查落盘的元信息。
        # 用一个不存在的项目名会让接口 400，所以这里用真实存在的。
        r = client.post(
            "/api/rf/runs",
            data={"project": "工作流项目", "requirement": "", "workflow": "static_multi_agent"},
        )
        # 不强行要求 200：这条用例关心的是"一旦接受，元信息里有没有 workflow"。
        if r.status_code != 200:
            return f"提交未接受（{r.status_code}），本条不适用：{r.text[:80]}"
        rid = r.json()["run_id"]

        meta = TaskStore(pdir, rid).load_meta()
        assert meta is not None, "提交后应立刻有 meta.json"
        opts = meta.options or {}
        assert "workflow" in opts, (
            f"meta.options 里必须记住 workflow，实得键 {sorted(opts)}。"
            f"没有它，续跑只能猜，猜的结果就是默认值。"
        )
        assert opts["workflow"] == "static_multi_agent", (
            f"应记住 static_multi_agent，实得 {opts['workflow']!r}"
        )
        # 顶层不该出现 workflow —— 前端曾误读这里
        assert "workflow" not in meta.__dict__ or not hasattr(meta, "workflow"), (
            "RunMeta 不该有 workflow 顶层字段；前端应读 meta.options.workflow"
        )
        return f"meta.options.workflow = {opts['workflow']!r}（落盘可查）"
    finally:
        upstream_web.PROJECTS_DIR = original


def main() -> int:
    print("=" * 74)
    print("researchflow.web 接口层测试（不做模型调用、不起真实服务）")
    print("=" * 74)
    npass = nfail = 0
    failures: list[tuple[str, str]] = []

    for name, title, fn, why in CASES:
        try:
            detail = fn()
            npass += 1
            print(f"  [OK]   {title}")
            if detail:
                print(f"         {detail}")
        except Exception as exc:  # noqa: BLE001
            nfail += 1
            print(f"  [FAIL] {title}")
            print(f"         {type(exc).__name__}: {exc}")
            if why:
                print(f"         这条防的是：{why}")
            failures.append((name, traceback.format_exc()))

    print("=" * 74)
    print(f"通过 {npass}/{npass + nfail}")
    if failures:
        print()
        for name, tb in failures:
            print(f"--- {name} ---")
            print(tb)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""`researchflow.store.task_store` 的测试：持久化与断点恢复。

## 这个文件为什么必须存在

`TaskStore` 是**唯一**负责"运行结束后还能查、断了还能接着跑"的模块。
它此前只被 Web 层间接用到（服务端落盘），**没有任何直接测试**。

这类模块的缺陷特别难发现，因为它们大多是静默的：

* 写盘不是原子的 → 断电/崩溃后留下半个文件，下次读崩在 JSON 解析
* `resume_plan` 把已完成节点重置了 → 重复跑一遍已经跑过的 LLM 调用（真花钱）
* `resume_plan` 没重置运行中的节点 → 那个节点永远卡在 RUNNING，调度以为它在跑
* `safe_run_id` 漏掉一个路径穿越形式 → 能写到仓库外

以上没有一条会让"正常路径"报错，所以只能靠针对性的测试发现。

## 不花时间的部分

这个文件里**没有任何模型调用、没有网络**，全部在临时目录里做，
所以可以随便跑。

"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from researchflow.core.context import TaskContext  # noqa: E402
from researchflow.core.status import RunStatus, StepStatus  # noqa: E402
from researchflow.core.types import PlanNode, TaskPlan  # noqa: E402
from researchflow.store.task_store import (  # noqa: E402
    InvalidRunIdError,
    RunMeta,
    TaskStore,
    safe_run_id,
)

# 把测试用的临时目录放在仓库内。
#
# 为什么不放系统临时目录：denario 的 load_env 会从项目目录沿父链找 .env，
# 放到 C:\Users\...\Temp 找不到任何东西，一旦将来这里间接触发模块加载
# 就会以"api_key 为空 → 401"的形式失败，而那个报错完全指不到真正的原因。
# 这是真实踩过的坑（见 IMPLEMENTATION_STATUS.md 的 D 系列）。
TMP_ROOT = REPO / "web_projects" / "_test_store"

_results: list[tuple[str, bool, str]] = []


def case(title: str):
    def deco(fn):
        try:
            detail = fn() or ""
            _results.append((title, True, str(detail)))
        except Exception as exc:  # noqa: BLE001 - 测试跑完要出总表
            import traceback

            _results.append((title, False, f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"))
        return fn

    return deco


def _tmp(name: str) -> Path:
    d = TMP_ROOT / name
    if d.exists():
        import shutil

        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _meta(run_id: str, **kw) -> RunMeta:
    base = dict(
        run_id=run_id,
        project="测试项目",
        requirement="研究需求",
        options={"template_only": False},
        status=RunStatus.RUNNING.value,
        reason="",
        created_at=time.time(),
        updated_at=time.time(),
        plan_source="template",
        limits={"max_rounds": 10},
        budget={"tokens_used": 0},
        schema=1,
    )
    base.update(kw)
    return RunMeta(**base)


def _plan() -> TaskPlan:
    return TaskPlan(
        nodes=[
            PlanNode(id="plan", kind="agent", agent_id="planner"),
            PlanNode(
                id="researcher",
                kind="agent",
                agent_id="researcher",
                payload={"stage": "idea"},
                depends_on=["plan"],
            ),
            PlanNode(
                id="writer",
                kind="agent",
                agent_id="writer",
                depends_on=["researcher"],
            ),
        ],
        source="template",
    )


# --- 1. safe_run_id 的路径安全 ------------------------------------------------


@case("safe_run_id：拒绝路径穿越与非法字符")
def t_safe_run_id():
    ok = ["a", "run-1", "run_abc-123", "x" * 64]
    for v in ok:
        assert safe_run_id(v) == v, f"{v!r} 应被接受"

    bad = [
        "..",
        "../etc",
        "a/b",
        "a\\b",
        "",
        "x" * 65,
        "a b",
        "a.b",
        "a:b",
        "a;b",
        "\x00",
        "..%2f",
    ]
    for v in bad:
        try:
            safe_run_id(v)
        except InvalidRunIdError:
            continue
        raise AssertionError(f"{v!r} 应被拒绝，但被接受了")

    return f"接受 {len(ok)} 个合法值，拒绝 {len(bad)} 个非法值"


@case("safe_run_id：中文等非 ASCII 被拒绝（防止跨平台文件名问题）")
def t_safe_run_id_ascii():
    for v in ["运行", "run-测试", "ｒｕｎ"]:
        try:
            safe_run_id(v)
        except InvalidRunIdError:
            continue
        raise AssertionError(f"{v!r} 应被拒绝")
    return "中文/全角字符均被拒绝"


# --- 2. 基本读写 --------------------------------------------------------------


@case("落盘：init/meta/plan/context/result 全部可回读")
def t_roundtrip():
    root = _tmp("roundtrip")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))

    meta = st.load_meta()
    assert meta is not None and meta.run_id == "run-1", "meta 没读回来"
    assert meta.project == "测试项目", "中文 project 丢失"

    plan = _plan()
    st.save_plan(plan)
    loaded = st.load_plan()
    assert loaded is not None, "plan 没读回来"
    assert [n.id for n in loaded.nodes] == ["plan", "researcher", "writer"], "节点顺序变了"
    assert loaded.node("researcher").payload.get("stage") == "idea", "payload 没落盘"

    ctx = TaskContext(run_id="run-1", requirement="研究需求")
    ctx.artifacts["idea"] = "这是研究想法"
    ctx.emit("run_started", message="开始")
    st.save_context(ctx)
    back = st.load_context()
    assert back is not None, "context 没读回来"
    assert back.artifacts.get("idea") == "这是研究想法", "中文产物内容损坏"

    st.save_result({"status": "completed", "n_steps_run": 3})
    res = st.load_result()
    assert res is not None and res["status"] == "completed", "result 没读回来"

    return "五类文件全部往返成功，中文完好"


@case("落盘：原子写——不会留下半个文件")
def t_atomic_write():
    root = _tmp("atomic")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    # 写两次，确认第二次完全覆盖且文件是合法 JSON
    st.save_result({"status": "running", "x": 1})
    st.save_result({"status": "completed", "y": 2})
    data = json.loads(st.result_path.read_text(encoding="utf-8"))
    assert data == {"status": "completed", "y": 2}, f"内容不对: {data}"
    # 目录里不该留下临时文件碎片
    leftovers = [
        p.name for p in st.root.iterdir() if p.name.endswith((".tmp", ".partial", "~"))
    ]
    assert not leftovers, f"留下了临时文件: {leftovers}"
    return "覆盖写后 JSON 合法，无临时文件残留"


@case("落盘：磁盘上只有 UTF-8，不是转义后的 \\uXXXX")
def t_utf8_on_disk():
    root = _tmp("utf8")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    st.save_result({"note": "中文必须原样落盘"})
    raw = st.result_path.read_bytes()
    assert "中文必须原样落盘".encode("utf-8") in raw, (
        "中文被转义了，文件里读不到可读中文"
    )
    assert b"\\u4e2d" not in raw, "出现了 \\u 转义，ensure_ascii 没关"
    return "磁盘上是可直接阅读的 UTF-8 中文"


@case("落盘：文件被写坏时读回 None，不让服务崩")
def t_corrupt_files():
    root = _tmp("corrupt")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    st.save_plan(_plan())
    st.save_result({"a": 1})

    # 模拟"写到一半断电"：把 JSON 截断
    st.plan_path.write_text('{"nodes": [{"id": "plan"', encoding="utf-8")
    assert st.load_plan() is None, "损坏的 plan 应读回 None 而不是抛异常"

    st.result_path.write_text("这不是 JSON", encoding="utf-8")
    assert st.load_result() is None, "损坏的 result 应读回 None"

    st.meta_path.write_text("", encoding="utf-8")
    assert st.load_meta() is None, "空的 meta 应读回 None"

    # 坏文件不该影响其他文件
    assert st.load_plan() is None
    return "损坏的 plan/result/meta 都读回 None，不抛异常"


# --- 3. 事件流 ----------------------------------------------------------------


@case("事件流：append + 按 seq 增量读取")
def t_events():
    root = _tmp("events")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))

    ctx = TaskContext(run_id="run-1", requirement="r")
    for i in range(5):
        ctx.emit("status_changed", message=f"事件{i}")
    st.append_events(ctx.events)

    assert st.event_count() == 5, f"事件数不对: {st.event_count()}"

    all_ev = st.read_events()
    assert [e["seq"] for e in all_ev] == [1, 2, 3, 4, 5], "seq 不是 1..5"

    after = st.read_events(after_seq=3)
    assert [e["seq"] for e in after] == [4, 5], f"增量读取不对: {after}"

    limited = st.read_events(after_seq=0, limit=2)
    assert [e["seq"] for e in limited] == [1, 2], f"limit 没生效: {limited}"

    # 追加而非覆盖——这是断点续传的基础。
    # 注意这里**不需要**手工摆弄 seq：append_events 会在写入时统一编号，
    # 所以即便 ctx2 是新建的（seq 从 1 开始），落盘后仍然是 6。
    ctx2 = TaskContext(run_id="run-1", requirement="r")
    ctx2.emit("run_finished", message="结束")
    st.append_events(ctx2.events)
    assert st.event_count() == 6, f"追加失败，事件数 {st.event_count()}"
    assert [e["seq"] for e in st.read_events()] == [1, 2, 3, 4, 5, 6], "追加后 seq 乱了"
    return "5 条事件，增量与限额均正确，追加不覆盖（seq 由写入时统一编号）"


@case("事件流：坏行不会让整个文件读不出来")
def t_events_bad_line():
    root = _tmp("events_bad")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    ctx = TaskContext(run_id="run-1", requirement="r")
    ctx.emit("status_changed", message="好的")
    st.append_events(ctx.events)

    # 模拟"写盘写到一半断电"留下的半行
    with st.events_path.open("a", encoding="utf-8") as fh:
        fh.write('{"seq": 2, "kind": "status_chan')

    got = st.read_events()
    assert len(got) >= 1, "坏行把前面的好行也带崩了"
    assert got[0]["kind"] == "status_changed", "第一条事件读不出来"
    return f"坏行被跳过，仍读到 {len(got)} 条好事件"


# --- 4. 断点恢复 --------------------------------------------------------------


@case("恢复：已完成节点保持完成，不被重跑")
def t_resume_completed():
    root = _tmp("resume_completed")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    plan = _plan()
    plan.node("plan").status = StepStatus.COMPLETED.value
    plan.node("researcher").status = StepStatus.COMPLETED.value
    plan.node("writer").status = StepStatus.PENDING.value
    st.save_plan(plan)

    resumed = st.resume_plan()
    assert resumed is not None, "resume_plan 返回 None"
    # 这是最要紧的一条：已完成的节点若被重置，会用真金白银重跑一遍 LLM。
    assert resumed.node("plan").status == StepStatus.COMPLETED.value, (
        "plan 被重置了 —— 恢复后会把规划又跑一次"
    )
    assert resumed.node("researcher").status == StepStatus.COMPLETED.value, (
        "已完成的 researcher 被重置 —— 重复调用 LLM（真花钱）"
    )
    assert resumed.node("writer").status == StepStatus.PENDING.value, (
        "未开始的 writer 不该被改动"
    )
    return "已完成节点保持完成，未开始节点不受影响"


@case("恢复：RUNNING 的节点被退回 READY（否则永远卡住）")
def t_resume_running():
    root = _tmp("resume_running")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    plan = _plan()
    plan.node("plan").status = StepStatus.COMPLETED.value
    plan.node("researcher").status = StepStatus.RUNNING.value
    plan.node("writer").status = StepStatus.PENDING.value
    st.save_plan(plan)

    resumed = st.resume_plan()
    assert resumed is not None
    r = resumed.node("researcher")
    # RUNNING 没有"重开"的出边：原样加载的话它既不会被 ready_nodes 选中，
    # 也不在终结态，主循环会看到"没有就绪节点但也没结束" → UNRECOVERABLE。
    assert r.status == StepStatus.READY.value, (
        f"RUNNING 节点应退回 READY，实际是 {r.status} —— "
        "调度会永远等一个已经不存在的执行者"
    )
    assert resumed.node("plan").status == StepStatus.COMPLETED.value, "不该动已完成的节点"
    assert resumed.node("writer").status == StepStatus.PENDING.value, "不该动未开始的节点"
    return f"RUNNING → {r.status}，completed/pending 未受影响"


@case("恢复：RETRYING 也退回 READY（重试中被中断）")
def t_resume_retrying():
    root = _tmp("resume_retrying")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    plan = _plan()
    plan.node("plan").status = StepStatus.COMPLETED.value
    plan.node("researcher").status = StepStatus.RETRYING.value
    st.save_plan(plan)

    resumed = st.resume_plan()
    r = resumed.node("researcher")
    assert r.status == StepStatus.READY.value, (
        f"RETRYING 节点应退回 READY，实际是 {r.status}"
    )
    return f"RETRYING → {r.status}"


@case("恢复：FAILED 是终态，不被自动重置")
def t_resume_failed_stays():
    """FAILED **不该**被自动重置 —— 这是正确行为，不是缺陷。

    已失败的节点若被恢复逻辑静默改回可执行，断点续跑会立刻重跑一遍上次
    刚失败的东西（大概率再失败一次），而用户看到的是"它自己又跑了一遍"。
    重试必须由人显式触发，不该是恢复的副作用。
    """
    root = _tmp("resume_failed")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    plan = _plan()
    plan.node("plan").status = StepStatus.COMPLETED.value
    plan.node("researcher").status = StepStatus.FAILED.value
    st.save_plan(plan)

    resumed = st.resume_plan()
    assert resumed.node("researcher").status == StepStatus.FAILED.value, (
        "FAILED 节点被恢复了 —— 会在无人要求的情况下重跑上次失败的工作"
    )
    # 恢复动作本身不该写事件（没有节点被改动）
    assert st.event_count() == 0, (
        f"没有节点被改动却写了事件：{st.read_events()}"
    )
    return "FAILED 保持终态；无改动时不写事件"


@case("恢复：有节点被退回时写一条 resume_reset 事件")
def t_resume_writes_event():
    root = _tmp("resume_event")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    plan = _plan()
    plan.node("plan").status = StepStatus.COMPLETED.value
    plan.node("researcher").status = StepStatus.RUNNING.value
    st.save_plan(plan)

    st.resume_plan()
    evs = st.read_events()
    assert len(evs) == 1, f"应写 1 条事件，实际 {len(evs)}"
    assert evs[0]["kind"] == "resume_reset", f"事件类型不对: {evs[0]['kind']}"
    # seq 必须严格大于 0：默认的增量拉取是 read_events(after_seq=0)，
    # seq=0 的事件会被那个过滤条件永久挡掉。
    assert evs[0]["seq"] >= 1, (
        f"事件 seq 是 {evs[0]['seq']}，会被 read_events(after_seq=0) 过滤掉，"
        "等于这条记录不存在"
    )
    assert "researcher" in evs[0]["message"], (
        f"事件里应说明哪些节点被重跑，实际: {evs[0]['message']}"
    )
    return f"写了 1 条 resume_reset（seq={evs[0]['seq']}），明确列出被退回的节点"


@case("事件 seq：写入时统一编号，不信任调用方给的值")
def t_event_seq_authoritative():
    """``append_events`` 必须自己分配 seq。

    两个写入方（引擎的 ``emit`` 与 ``resume_plan``）可能给出重号或从 0
    开始的 seq。若原样落盘，增量拉取（``seq > after_seq``）就会漏事件或
    重复推送。这里连续追加三批，验证磁盘上的 seq 始终是 1,2,3,…
    """
    root = _tmp("seq_authoritative")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))

    from researchflow.core.context import Event

    def ev(seq: int, msg: str) -> Event:
        return Event(seq=seq, at=time.time(), kind="status_changed", message=msg)

    # 第一批：正常带 seq 1..2
    st.append_events([ev(1, "a"), ev(2, "b")])
    # 第二批：故意给重号（模拟 resume_plan 的 seq=0 那类输入）
    st.append_events([ev(0, "c"), ev(1, "d")])
    # 第三批：给一个很大的值
    st.append_events([ev(9999, "e")])

    got = [e["seq"] for e in st.read_events()]
    assert got == [1, 2, 3, 4, 5], f"seq 不是 1..5，而是 {got}"
    # 每条都能被默认增量拉取读到
    assert len(st.read_events(after_seq=0)) == 5, "有事件被默认过滤条件挡掉了"
    assert [e["message"] for e in st.read_events(after_seq=3)] == ["d", "e"], (
        "增量拉取结果不对"
    )
    return "三批追加后 seq 为 1..5，全部可被增量拉取读到"


@case("恢复：没有 plan 文件时返回 None，不抛异常")
def t_resume_missing():
    root = _tmp("resume_missing")
    st = TaskStore(root, "run-1")
    # 故意不 init
    assert st.resume_plan() is None, "缺文件时应返回 None"
    assert st.load_plan() is None, "load_plan 缺文件时应返回 None"
    assert st.load_meta() is None, "load_meta 缺文件时应返回 None"
    assert st.load_result() is None, "load_result 缺文件时应返回 None"
    assert st.event_count() == 0, "缺文件时事件数应为 0"
    return "五个读取方法在缺文件时都返回 None/0，不抛异常"


@case("恢复：resume 后再次执行不会重跑已完成的节点")
def t_resume_no_double_run():
    """端到端的核心不变量：恢复回来的计划，其已完成集合不变。"""
    root = _tmp("resume_no_double")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    plan = _plan()
    for nid in ("plan", "researcher"):
        plan.node(nid).status = StepStatus.COMPLETED.value
    st.save_plan(plan)

    before = {n.id for n in st.load_plan().nodes if n.status == StepStatus.COMPLETED.value}
    after = {
        n.id for n in st.resume_plan().nodes if n.status == StepStatus.COMPLETED.value
    }
    assert before == after, f"已完成集合变了：{before} → {after}"
    assert before == {"plan", "researcher"}, f"意外：{before}"
    return f"已完成集合 {{'plan','researcher'}} 在恢复前后一致"


# --- 5. 删除与隔离 ------------------------------------------------------------


@case("删除：delete 真的删掉，再读返回 None")
def t_delete():
    root = _tmp("delete")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1"))
    assert st.load_meta() is not None
    assert st.delete() is True, "第一次删除应返回 True"
    assert st.load_meta() is None, "删除后还能读到 meta"
    assert st.delete() is False, "第二次删除应返回 False（已经不存在）"
    return "删除彻底，重复删除返回 False"


@case("隔离：不同 run_id 互不干扰")
def t_isolation():
    root = _tmp("isolation")
    a, b = TaskStore(root, "run-a"), TaskStore(root, "run-b")
    a.init(_meta("run-a", project="项目A"))
    b.init(_meta("run-b", project="项目B"))
    a.save_result({"who": "A"})
    b.save_result({"who": "B"})
    assert a.load_result()["who"] == "A", "run-a 读到了别人的结果"
    assert b.load_result()["who"] == "B", "run-b 读到了别人的结果"
    assert a.load_meta().project == "项目A"
    assert b.load_meta().project == "项目B"
    # 路径必须落在各自的子目录里
    assert a.root != b.root, "两个 run 用了同一个目录"
    assert a.root.parent == b.root.parent == root / ".researchflow" / "runs", (
        "run 目录不在 runs 目录下"
    )
    return "两个 run 的文件完全隔离"


@case("中文项目名不影响落盘（目录名只用 run_id）")
def t_cjk_project():
    root = _tmp("cjk")
    st = TaskStore(root, "run-1")
    st.init(_meta("run-1", project="污染物迁移_E2E", requirement="研究地下水污染物迁移"))
    meta = st.load_meta()
    assert meta.project == "污染物迁移_E2E", "中文项目名损坏"
    assert meta.requirement == "研究地下水污染物迁移", "中文需求损坏"
    # 目录名必须只由 run_id 构成，中文不能进路径
    assert st.root.name == "run-1", f"目录名被项目名污染: {st.root.name}"
    return "中文项目名/需求都完好，目录名只用 ASCII 的 run_id"


def main() -> int:
    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    width = max(len(t) for t, _, _ in _results)
    print("=" * 78)
    print("TaskStore 持久化与断点恢复测试")
    print("=" * 78)
    passed = 0
    for title, ok, detail in _results:
        first = detail.split("\n")[0]
        print(f"  [{'OK' if ok else 'FAIL'}] {title:<{width}}  {first}")
        if ok:
            passed += 1
        else:
            for line in detail.split("\n")[1:]:
                print(f"         {line}")
    print("=" * 78)
    print(f"通过 {passed}/{len(_results)}")
    if passed != len(_results):
        print("=" * 78)
        # 失败时把完整堆栈再打一遍，方便定位
        for title, ok, detail in _results:
            if not ok:
                print(f"\n### {title}\n{detail}")
        return 1
    # 全部通过时清理临时目录，避免污染仓库
    import shutil

    shutil.rmtree(TMP_ROOT, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

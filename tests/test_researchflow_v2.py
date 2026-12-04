"""V2.0 产品化层（`researchflow.product`）的回归测试。

## 这个文件防的是哪几类缺陷

V2.0 新增的四块能力各自有**具体的失效模式**，而不是泛泛的"功能不对"：

======================================  ==========================================
模块                                     最可能出的错
======================================  ==========================================
``uploads``                             上传"看起来成功了"但文件在项目外；
                                        或文件名清理不彻底导致越界写入
``exports``                             下载接口能被一条 ``../../../`` 读到别处；
                                        成果包里夹带了 ``.env``
``plan_store``                          审批绑定到 plan_id 而不是**版本号**，
                                        于是改过计划仍带着旧批准进入执行
``phases``                              前端拿到一份"看起来对"的阶段表，
                                        但节点被丢进错误的阶段 / 凭空消失
``provenance``                          把"没找到证据"说成"证据是错的"，
                                        或者把不存在的文件列成证据
======================================  ==========================================

每一条都用**极端输入**去逼它现形（与 ``tests/test_researchflow_web.py``
同样的思路：正常输入下这些缺陷都看不出来）。

## 运行方式

本文件写成**普通 ``test_*`` 函数**，所以 ``tools/run_tests.py`` 会自动发现它：

```powershell
python tools\\run_tests.py researchflow_v2
python tests\\test_researchflow_v2.py     # 也可以直接跑（有自带的 main）
```

全部纯离线：不调模型、不发网络请求、不启动服务。
"""

from __future__ import annotations

import contextlib
import json
import sys
import tempfile
import traceback
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")


@contextlib.contextmanager
def raises(exc_type):
    """``pytest.raises`` 的等价物。

    **不 import pytest**：本机装不上 pytest（见 ``tools/run_tests.py`` 的文件头），
    所有测试都必须能在"只有标准库"的环境里跑。``tools/run_tests.py``
    确实提供了 ``pytest.raises`` 桩，但直接依赖它会让本文件无法单独运行。
    """
    try:
        yield
    except exc_type:
        return
    except BaseException as exc:  # noqa: BLE001
        raise AssertionError(
            f"期望 {exc_type.__name__}，实际抛出 {type(exc).__name__}: {exc}"
        ) from exc
    raise AssertionError(f"DID NOT RAISE {exc_type.__name__}")


# ---------------------------------------------------------------------------
# 上传
# ---------------------------------------------------------------------------


def test_v2_upload_sanitize_filename():
    """文件名清理后必须是**纯文件名**。

    防的是：浏览器发来的 ``C:\\x\\..\\..\\evil.csv`` 被拼成项目外的路径
    直接写入。文件名里的路径成分必须被**去掉**（用户传的是内容不是路径），
    而项目名里的路径成分必须被**拒绝**（那是标识符）—— 两者策略不同是有意的。
    """
    from researchflow.product.uploads import sanitize_filename

    cases = [
        (r"C:\Users\me\Desktop\data.csv", "data.csv"),
        ("../../.env", "env"),
        ("a/b/c.csv", "c.csv"),
        (r"..\..\windows\system32\x.txt", "x.txt"),
        ("正常数据_2024.csv", "正常数据_2024.csv"),
        (".hidden.csv", "hidden.csv"),
        ("no_ext", "no_ext"),
        ("很好 的名字 (1).csv", "很好 的名字 (1).csv"),
    ]
    for raw, expected in cases:
        got = sanitize_filename(raw)
        assert got == expected, f"{raw!r} → {got!r}，期望 {expected!r}"
        for bad in ("/", "\\", ".."):
            assert bad not in got, f"{raw!r} → {got!r} 仍含 {bad!r}"

    # 超长文件名：截断但**保留后缀**，否则类型校验会失效
    long_name = "x" * 300 + ".csv"
    out = sanitize_filename(long_name)
    assert out.endswith(".csv"), f"截断时丢了后缀: {out[-20:]!r}"
    assert len(out) <= 120, f"截断后仍然过长: {len(out)}"


def test_v2_upload_type_and_content_checks():
    """后缀白名单 + 内容嗅探：只看后缀不够。"""
    from researchflow.product.uploads import (
        UploadRejected,
        check_suffix,
        looks_like_data,
    )

    with raises(UploadRejected):
        check_suffix("payload.exe")
    with raises(UploadRejected):
        check_suffix("noextension")
    assert check_suffix("BTC.CSV") == ".csv", "后缀应被规范化成小写"

    ok, why = looks_like_data(b"MZ\x90\x00" + b"\x00" * 100, suffix=".csv")
    assert not ok, "MZ 开头的 .csv 应当被拒绝"
    assert "可执行体" in why

    ok, _ = looks_like_data(b"\x7fELF\x02\x01\x01" + b"\x00" * 50, suffix=".dat")
    assert not ok, "ELF 开头的 .dat 应当被拒绝"

    ok, _ = looks_like_data(b"#!/bin/sh\nrm -rf /\n", suffix=".txt")
    assert not ok, "脚本不该被当成数据文件"

    ok, why = looks_like_data(b"", suffix=".csv")
    assert not ok and "空" in why

    ok, why = looks_like_data(b"time,conc\n0,0\n1,0.5\n", suffix=".csv")
    assert ok, f"正常 csv 被拒了：{why}"

    # 真实世界的"半结构化"数据必须放行：缺列、BOM、GBK 都不该被拦
    ok, why = looks_like_data("\ufeff时间,浓度\n0,0\n".encode("utf-8"), suffix=".csv")
    assert ok, f"带 BOM 的 csv 被拒了：{why}"
    ok, why = looks_like_data("时间,浓度\n0,0\n".encode("gbk"), suffix=".csv")
    assert ok, f"GBK 编码的 csv 被拒了：{why}"


def test_v2_upload_real_write_and_atomicity():
    """上传真的落盘到 ``<项目>/data/``，且失败时不留下半成品。"""
    from researchflow.product.uploads import UploadRejected, store_uploads

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        proj = root / "项目A"
        proj.mkdir()

        stored = store_uploads(
            proj,
            [("btc.csv", b"t,c\n0,0\n1,1\n"), (r"..\..\evil.csv", b"a,b\n1,2\n")],
        )
        assert len(stored) == 2
        for s in stored:
            p = Path(s.abs_path)
            assert p.is_file(), f"{s.filename} 没有真的落盘"
            p.resolve().relative_to(proj.resolve())  # 越界会抛 ValueError

        assert (proj / "data" / "btc.csv").is_file()
        assert (proj / "data" / "evil.csv").is_file()
        assert not (root / "evil.csv").exists(), "文件被写到了项目外！"
        assert not (root.parent / "evil.csv").exists(), "文件被写到了项目外（上一级）！"

        # 一批里有一个非法 → 整批都不落盘
        with raises(UploadRejected):
            store_uploads(
                proj,
                [("good.csv", b"a,b\n1,2\n"), ("bad.exe", b"MZ\x00\x00")],
            )
        assert not (proj / "data" / "good.csv").exists(), (
            "一批里有非法文件时其余文件也不该落盘（避免半成品状态）"
        )

        with raises(UploadRejected):
            store_uploads(proj, [("big.csv", b"x" * 500)], max_total_bytes=100)
        with raises(UploadRejected):
            store_uploads(proj, [("big.csv", b"x" * 500)], max_file_bytes=100)
        with raises(UploadRejected):
            store_uploads(proj, [("a.csv", b"1\n"), ("a.csv", b"2\n")])
        with raises(UploadRejected):
            store_uploads(proj, [])
        with raises(UploadRejected):
            store_uploads(proj, [(f"f{i}.csv", b"1\n") for i in range(5)], max_files=3)


def test_v2_upload_preview_reports_failure_honestly():
    """预览真实读取结构；解析失败要如实报告，不能返回空表。"""
    from researchflow.product.uploads import preview_upload

    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        csv = d / "btc.csv"
        csv.write_text(
            "time_days,concentration_mg_L,well_id\n0,0,MW-01\n1,0.5,MW-01\n",
            encoding="utf-8",
        )
        pv = preview_upload(csv)
        assert pv["ok"], pv
        assert pv["columns"] == ["time_days", "concentration_mg_L", "well_id"]
        assert pv["n_rows_sampled"] == 2

        # 列数不一致要给出告警（真实实验数据里很常见），但不能判失败
        ragged = d / "ragged.csv"
        ragged.write_text("a,b\n1,2\n3\n", encoding="utf-8")
        pv_r = preview_upload(ragged)
        assert pv_r["ok"]
        assert any("列数" in n for n in pv_r["notes"]), pv_r["notes"]

        bad = d / "broken.json"
        bad.write_text("{not json", encoding="utf-8")
        pv2 = preview_upload(bad)
        assert not pv2["ok"], "坏 JSON 不该被报成 ok"
        assert "JSON" in pv2["error"]

        tsv = d / "a.tsv"
        tsv.write_text("x\ty\n1\t2\n", encoding="utf-8")
        assert preview_upload(tsv)["delimiter"] == "\t"

        xlsx = d / "b.xlsx"
        xlsx.write_bytes(b"PK\x03\x04" + b"\x00" * 20)
        pv4 = preview_upload(xlsx)
        assert pv4["ok"] and any("Excel" in n for n in pv4["notes"]), (
            "xlsx 应当如实说明服务端不解析其结构，而不是假装读到了内容"
        )


# ---------------------------------------------------------------------------
# 路径安全与导出
# ---------------------------------------------------------------------------


def test_v2_artifact_path_security():
    """绝对路径 / ``..`` / 符号链接 / 越界 一律拒绝。"""
    from researchflow.product.exports import ArtifactPathError, resolve_artifact

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        proj = root / "项目A"
        (proj / "data").mkdir(parents=True)
        (proj / "data" / "ok.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        (root / "outside.txt").write_text("SECRET", encoding="utf-8")

        assert resolve_artifact(proj, "data/ok.csv").is_file()
        assert resolve_artifact(proj, "./data/ok.csv").is_file()

        bad_inputs = [
            "../outside.txt",
            "data/../../outside.txt",
            str(root / "outside.txt"),
            "/etc/passwd",
            r"C:\Windows\win.ini",
            r"\\server\share\x.csv",
            "",
            "data/ok.csv\x00.txt",
            "..",
            "./..",
            "data/ok.csv/../../../outside.txt",
        ]
        for bad in bad_inputs:
            with raises(ArtifactPathError):
                resolve_artifact(proj, bad)

        # 目录不算文件
        with raises(ArtifactPathError):
            resolve_artifact(proj, "data")

        # 符号链接（能建才测；Windows 无权限时跳过）
        link = proj / "data" / "link.csv"
        try:
            link.symlink_to(root / "outside.txt")
        except (OSError, NotImplementedError):
            return
        with raises(ArtifactPathError):
            resolve_artifact(proj, "data/link.csv")


def test_v2_export_real_zip_and_no_secrets():
    """导出真的生成 zip、含 MANIFEST、绝不夹带凭据，并报告跳过项。"""
    from researchflow.product.exports import build_export

    with tempfile.TemporaryDirectory() as td:
        proj = Path(td) / "项目A"
        (proj / "paper").mkdir(parents=True)
        (proj / "data").mkdir(parents=True)
        (proj / ".researchflow" / "runs" / "run-x").mkdir(parents=True)
        (proj / "paper" / "paper_v1.tex").write_text(
            "\\documentclass{article}", encoding="utf-8"
        )
        (proj / "data" / "btc.csv").write_text("t,c\n0,0\n", encoding="utf-8")
        (proj / ".researchflow" / "runs" / "run-x" / "plan.json").write_text(
            "{}", encoding="utf-8"
        )
        # 凭据：必须被排除
        (proj / ".env").write_text("ASD_API_KEY=sk-should-never-leak", encoding="utf-8")
        (proj / "secret.key").write_text("PRIVATE", encoding="utf-8")
        (proj / ".literature_cache").mkdir()
        (proj / ".literature_cache" / "cache.json").write_text("{}", encoding="utf-8")

        res = build_export(proj, run_id="run-x")
        assert Path(res.zip_path).is_file(), "zip 没有真的生成"
        with zipfile.ZipFile(res.zip_path) as zf:
            names = zf.namelist()
            assert "MANIFEST.json" in names, "成果包缺少 MANIFEST"
            manifest = json.loads(zf.read("MANIFEST.json").decode("utf-8"))
            joined = "\n".join(names)
            assert ".env" not in joined, f"成果包里夹带了 .env：{names}"
            assert "secret.key" not in joined, f"成果包里夹带了密钥：{names}"
            assert "PRIVATE" not in zf.read("MANIFEST.json").decode("utf-8")
            assert not any(".literature_cache" in n for n in names), "缓存不该进成果包"
            assert "paper/paper_v1.tex" in names
            assert "data/btc.csv" in names
            assert manifest["n_files"] == len([n for n in names if n != "MANIFEST.json"])
            assert "不是「没有产出」" in manifest["note"] or "skipped" in manifest

        payload = res.to_dict()
        assert payload["skipped"], "跳过项清单为空 —— 排除规则生效了却没有记录"

        # 导出包必须能被下载接口解析出来（相对路径形态正确）
        from researchflow.product.exports import safe_download

        path, size = safe_download(proj, payload["zip_rel_path"])
        assert path.is_file() and size > 0


def test_v2_export_respects_size_limit_and_reports_skips():
    """超过体积上限时如实报告被跳过的文件，而不是静默截断。"""
    from researchflow.product.exports import plan_export

    with tempfile.TemporaryDirectory() as td:
        proj = Path(td) / "项目A"
        (proj / "paper").mkdir(parents=True)
        (proj / "data").mkdir(parents=True)
        (proj / "paper" / "big.bin").write_bytes(b"x" * 5000)
        (proj / "data" / "small.csv").write_text("a,b\n1,2\n", encoding="utf-8")

        plan = plan_export(proj, max_total_bytes=1000)
        assert plan.truncated, "超过上限却没有标记 truncated"
        assert plan.skipped, "超限时没有报告被跳过的文件"
        assert any("上限" in s["reason"] for s in plan.skipped), plan.skipped
        # 优先级：data 排在 paper 之后不是重点，重点是**没有任何文件被静默丢弃**
        all_paths = {rel for rel, _p, _s in plan.files} | {s["rel_path"] for s in plan.skipped}
        assert "data/small.csv" in all_paths
        assert "paper/big.bin" in all_paths


# ---------------------------------------------------------------------------
# 方案版本与审批
# ---------------------------------------------------------------------------


def test_v2_plan_approval_is_version_bound():
    """审批绑定**版本号**，改过计划后旧批准自动失效。"""
    from researchflow.core.types import PlanNode, TaskPlan
    from researchflow.product.plan_store import (
        Decision,
        IllegalPlanTransitionError,
        PlanRecord,
        PlanStatus,
        PlanStore,
        check_plan_transition,
        new_plan_id,
    )

    with tempfile.TemporaryDirectory() as td:
        proj = Path(td) / "项目A"
        proj.mkdir()
        plan_id = new_plan_id()
        store = PlanStore(proj, plan_id)

        plan = TaskPlan(
            nodes=[
                PlanNode(id="plan", kind="agent", agent_id="planner", title="规划"),
                PlanNode(
                    id="w", kind="agent", agent_id="writer", title="写", depends_on=["plan"]
                ),
            ],
            feedback=[],
            source="template",
            rationale="测试",
        )
        rec = PlanRecord(
            plan_id=plan_id,
            project="项目A",
            status=PlanStatus.PENDING_APPROVAL,
            workflow="dynamic_multi_agent",
        )
        store.save_plan(plan, version=1)
        store.save_meta(rec)

        assert not rec.is_approved_current(), "还没批准就报已批准"
        rec.decisions.append(Decision(action="approve", at=1.0, version=1))
        assert rec.is_approved_current(), "批准了当前版本却不认"
        assert rec.approval_grants() == {}, "没填 grants 时不该凭空给出权限"

        rec.decisions[-1].grants = {"allow_code_execution": True}
        assert rec.approval_grants()["allow_code_execution"] is True

        rec.current_version = 2
        assert not rec.is_approved_current(), (
            "计划改过一版之后旧批准仍然被认作有效 —— 这会让未经确认的计划进入执行"
        )
        assert rec.approval_grants() == {}, "失效的批准不该继续给出权限"

        rec.decisions.append(Decision(action="approve", at=2.0, version=2))
        assert rec.is_approved_current()
        rec.decisions.append(Decision(action="reject", at=3.0, version=2))
        assert not rec.is_approved_current(), "驳回之后批准仍然有效"

        with raises(IllegalPlanTransitionError):
            check_plan_transition(PlanStatus.EXECUTED, PlanStatus.APPROVED)
        with raises(IllegalPlanTransitionError):
            check_plan_transition(PlanStatus.CANCELLED, PlanStatus.APPROVED)
        assert check_plan_transition(PlanStatus.PENDING_APPROVAL, PlanStatus.APPROVED)
        assert check_plan_transition(PlanStatus.PENDING_APPROVAL, PlanStatus.DRAFT)


def test_v2_plan_store_keeps_history_and_rejects_bad_ids():
    """历史版本只增不改（审计要靠它），plan_id 非法直接拒。"""
    from researchflow.core.types import PlanNode, TaskPlan
    from researchflow.product.plan_store import (
        InvalidPlanIdError,
        PlanRecord,
        PlanStatus,
        PlanStore,
        safe_plan_id,
    )

    with tempfile.TemporaryDirectory() as td:
        proj = Path(td) / "项目A"
        proj.mkdir()
        store = PlanStore(proj, "plan-test1234")

        def make(title: str) -> TaskPlan:
            return TaskPlan(
                nodes=[PlanNode(id="plan", kind="agent", agent_id="planner", title=title)],
                feedback=[],
                source="template" if title == "v1" else "user",
                rationale=title,
            )

        store.save_plan(make("v1"), version=1)
        store.save_plan(make("v2"), version=2)

        assert store.list_versions() == [1, 2], store.list_versions()
        assert store.load_plan().rationale == "v2", "当前版应当是 v2"
        assert store.load_version(1).rationale == "v1", "历史版本被覆盖了 —— 审计依据丢失"
        assert store.load_version(2).rationale == "v2"

        rec = PlanRecord(plan_id="plan-test1234", project="项目A", status=PlanStatus.DRAFT)
        store.save_meta(rec)
        loaded = store.load_meta()
        assert loaded is not None and loaded.plan_id == "plan-test1234"

        for bad in ("../x", "a/b", "plan id", "", "x" * 65):
            with raises(InvalidPlanIdError):
                safe_plan_id(bad)


def test_v2_plan_validation_five_checks():
    """五项校验逐条生效，且区分 error 与 warning。"""
    from researchflow.core.types import PlanNode, TaskPlan
    from researchflow.product.plan_store import (
        blocking_issues,
        validate_plan_for_approval,
    )

    def base_nodes():
        return [
            PlanNode(id="plan", kind="agent", agent_id="planner", title="规划"),
            PlanNode(
                id="eng", kind="agent", agent_id="engineer", title="跑代码", depends_on=["plan"]
            ),
        ]

    # (4) Agent 权限：未授权代码执行 → warning（用户可在确认时授权）
    issues = validate_plan_for_approval(
        TaskPlan(nodes=base_nodes(), feedback=[], source="template"),
        allow_code_execution=False,
    )
    codes = {i.code for i in issues}
    assert "code_execution_not_authorized" in codes, f"未抓到未授权代码执行：{codes}"
    assert not blocking_issues(issues), "未授权应当是 warning 而不是 error"
    msg = " ".join(i.message for i in issues if i.code == "code_execution_not_authorized")
    assert "沙箱" in msg, "警告里必须点明本机执行没有沙箱隔离"

    issues2 = validate_plan_for_approval(
        TaskPlan(nodes=base_nodes(), feedback=[], source="template"),
        allow_code_execution=True,
    )
    assert "code_execution_not_authorized" not in {i.code for i in issues2}

    # 指向不存在的 Agent → error
    from researchflow.web.runs import RUNS

    bad_agent = TaskPlan(
        nodes=[PlanNode(id="x", kind="agent", agent_id="not_an_agent", title="x")],
        feedback=[],
        source="template",
    )
    issues3 = validate_plan_for_approval(bad_agent, registry=RUNS.ensure_agents())
    assert any(i.code == "agent_unavailable" for i in issues3), issues3

    # DAG 有环 → error
    cyclic = [
        PlanNode(id="a", kind="agent", agent_id="writer", title="a", depends_on=["b"]),
        PlanNode(id="b", kind="agent", agent_id="writer", title="b", depends_on=["a"]),
    ]
    issues4 = validate_plan_for_approval(
        TaskPlan(nodes=cyclic, feedback=[], source="template")
    )
    assert any(i.code == "schema_or_dag" for i in issues4), f"有环的计划没有被拦下：{issues4}"

    # 预算为 0 → error（0 是"第一步就耗尽"，不是"不设上限"）
    issues5 = validate_plan_for_approval(
        TaskPlan(nodes=base_nodes(), feedback=[], source="template"),
        budget={"max_tokens": 0},
    )
    assert any(i.code == "budget_not_positive" for i in issues5), issues5
    assert blocking_issues(issues5), "预算为 0 必须是阻塞性问题"

    # 并行度过大 → warning
    issues6 = validate_plan_for_approval(
        TaskPlan(nodes=base_nodes(), feedback=[], source="template"),
        options={"max_parallel": 32},
    )
    assert "max_parallel_large" in {i.code for i in issues6}, issues6
    assert not blocking_issues(issues6)


# ---------------------------------------------------------------------------
# 阶段投影
# ---------------------------------------------------------------------------


def test_v2_phase_projection_fidelity():
    """阶段投影：节点一个不丢、空阶段不出现、顺序取自真实依赖。"""
    from researchflow.orchestrator.workflows import (
        default_research_workflow,
        single_agent_baseline_workflow,
    )
    from researchflow.product.phases import (
        OTHER_PHASE_ID,
        phase_for_agent,
        project_phases,
    )

    for plan in (default_research_workflow(), single_agent_baseline_workflow()):
        proj = project_phases(plan)
        shown: list[str] = []
        for ph in proj["phases"]:
            assert ph["nodes"], f"阶段 {ph['phase_id']} 是空的却出现了"
            for n in ph["nodes"]:
                assert n["node_id"]
                shown.append(n["node_id"])
        control = [n["node_id"] for n in proj["control_nodes"]]
        agent_ids = [n.id for n in plan.nodes if n.kind == "agent"]
        assert sorted(shown) == sorted(agent_ids), (
            f"投影丢失或多出节点：计划 {sorted(agent_ids)} vs 投影 {sorted(shown)}"
        )
        for n in plan.nodes:
            if n.kind in ("condition", "human_approval"):
                assert n.id not in shown
                assert n.id in control

    single = project_phases(single_agent_baseline_workflow())
    assert single["sequential"] is True, "单智能体基线应被识别为顺序链"
    orders = [ph["order"] for ph in single["phases"]]
    assert orders == sorted(orders), f"阶段顺序与拓扑层号不一致: {orders}"

    dyn = project_phases(default_research_workflow())
    assert dyn["sequential"] is False, "默认工作流有分支，不该被当成顺序链"
    assert len(dyn["phases"]) == 7, f"默认工作流应当投影出 7 个阶段：{[p['phase_id'] for p in dyn['phases']]}"

    # 匹配不上的 agent 节点必须落进 other，而不是消失
    from researchflow.core.types import PlanNode, TaskPlan

    odd = TaskPlan(
        nodes=[PlanNode(id="z", kind="agent", agent_id="writer", title="写")],
        feedback=[],
        source="template",
    )
    p2 = project_phases(odd)
    assert [ph["phase_id"] for ph in p2["phases"]] == ["report"], p2

    assert phase_for_agent("engineer") == "execution"
    assert phase_for_agent("analyst") == "analysis"
    assert phase_for_agent("unknown_agent_xyz") == OTHER_PHASE_ID


def test_v2_engine_annotates_phase_into_plan_payload():
    """引擎把阶段归属写进 ``payload['phase']``，且不覆盖计划作者已写的值。"""
    from researchflow.core.types import PlanNode, TaskPlan
    from researchflow.orchestrator.engine import Orchestrator, RunLimits
    from researchflow.orchestrator.workflows import default_research_workflow

    class _Ctx:
        run_id = "run-t"
        plan = None
        artifacts = {}
        options = {}
        errors = []
        events = []
        llm_calls = []
        uploads = {}
        requirement = ""

        def emit(self, *a, **k):
            return None

    orch = Orchestrator.__new__(Orchestrator)
    orch.ctx = _Ctx()
    orch.limits = RunLimits()
    plan = default_research_workflow()
    orch._annotate_phases(plan)  # noqa: SLF001

    by_id = {n.id: n for n in plan.nodes}
    assert by_id["engineer"].payload.get("phase") == "execution"
    assert by_id["analyst"].payload.get("phase") == "analysis"
    assert by_id["check_data"].payload.get("phase") is None, "条件节点不该被标阶段"

    # 计划作者已写的值不被覆盖
    custom = TaskPlan(
        nodes=[
            PlanNode(
                id="x",
                kind="agent",
                agent_id="writer",
                title="x",
                payload={"phase": "custom_phase"},
            )
        ],
        feedback=[],
        source="planner",
    )
    orch._annotate_phases(custom)  # noqa: SLF001
    assert custom.nodes[0].payload["phase"] == "custom_phase"


# ---------------------------------------------------------------------------
# 证据溯源
# ---------------------------------------------------------------------------


def test_v2_evidence_no_fabrication():
    """真实存在的数值被关联；凭空写的数值与引用显示「尚未关联证据」。"""
    from researchflow.product.provenance import (
        CLAIM_GROUNDED,
        CLAIM_UNVERIFIED,
        build_index,
    )

    with tempfile.TemporaryDirectory() as td:
        proj = Path(td) / "项目A"
        (proj / "input_files").mkdir(parents=True)
        (proj / "analysis_output" / "code").mkdir(parents=True)

        (proj / "analysis_output" / "results.csv").write_text(
            "well,alpha_m,D_m2_per_day,rmse\nMW-01,2.03,0.304,0.81\n",
            encoding="utf-8",
        )
        (proj / "analysis_output" / "code" / "fit.py").write_text(
            "alpha = 2.03\n", encoding="utf-8"
        )
        (proj / "refs.bib").write_text("@article{k1,\n title={A}\n}\n", encoding="utf-8")

        report = (
            "# 结果\n\n"
            "拟合得到弥散度 alpha = 2.03 m，弥散系数 D = 0.304 m2/d [1]。\n"
            "模型在 99.7% 的置信水平下……\n"
            "参考文献 [7] 给出了类似结果。\n"
        )
        idx = build_index(project_dir=proj, run_id="", report_text=report)
        by_val: dict[str, list] = {}
        for c in idx.claims:
            by_val.setdefault(c.value, []).append(c)

        assert "2.03" in by_val, f"没抽到 2.03：{[c.value for c in idx.claims]}"
        c203 = by_val["2.03"][0]
        assert c203.status == CLAIM_GROUNDED, f"2.03 在产物里存在却未被关联：{c203.note}"
        assert c203.evidence, "grounded 的结论必须带证据链接"
        ev = c203.evidence[0]
        for field in (
            "claim_id",
            "artifact_id",
            "run_id",
            "node_id",
            "source_type",
            "source_locator",
        ):
            assert hasattr(ev, field), f"证据缺少任务书要求的字段 {field}"
        assert ev.artifact_id in {r.artifact_id for r in idx.artifacts}
        d = ev.to_dict()
        assert d["source_locator"], "定位信息不能为空 —— 用户要能去看"
        assert ":" in d["source_locator"], f"定位应当带行号: {d['source_locator']}"

        assert "99.7" in by_val, f"没抽到 99.7：{list(by_val)}"
        c997 = by_val["99.7"][0]
        assert c997.status == CLAIM_UNVERIFIED, f"99.7 不该被关联上：{c997.evidence}"
        assert not c997.evidence
        assert ("不判定" in c997.note) or ("未找到" in c997.note), c997.note

        cite7 = [c for c in idx.claims if c.kind == "citation" and c.value == "[7]"]
        assert cite7, f"没抽到引用 [7]：{[(c.kind, c.value) for c in idx.claims]}"
        assert cite7[0].status == CLAIM_UNVERIFIED

        counts = idx.counts()
        assert counts["grounded"] >= 1 and counts["unverified"] >= 1, counts
        assert ("不表示计算正确" in idx.note) or ("不证明计算正确" in idx.note), (
            "索引的说明必须点明 grounded ≠ 计算正确"
        )


def test_v2_evidence_extraction_hygiene():
    """代码块 / 行内代码 / URL 里的数字不进结论，且偏移不漂移。"""
    from researchflow.product.provenance import extract_claims

    text = (
        "正文里的结果：质量浓度达到 12.5 mg/L。\n\n"
        "```python\nx = 0.123  # 99.9 %\n```\n\n"
        "行内代码 `alpha = 7.77 m` 不该被当结论。\n\n"
        "见 https://example.org/v1.2.3/report?x=42 处的说明。\n"
    )
    claims = extract_claims(text)
    values = {c.value for c in claims}
    assert "12.5" in values, f"正文里的 12.5 没被抽到：{values}"
    assert "99.9" not in values, "代码块里的数字被当成了结论"
    assert "7.77" not in values, "行内代码里的数字被当成了结论"
    assert "42" not in values, f"URL 里的数字被当成了结论：{values}"

    for c in claims:
        if c.value == "12.5":
            assert text[c.offset : c.offset + len("12.5")] == "12.5", (
                f"偏移漂移了：offset={c.offset} 处是 {text[c.offset:c.offset+4]!r}"
            )
            assert c.line == 1, f"行号错了: {c.line}"

    # 没有单位的裸整数不抽（它们是叙述性数字，不是结论）
    bare = extract_claims("我们有 3 口井，共 200 个采样点。")
    assert not bare, f"裸整数被当成结论了：{[(c.value, c.unit) for c in bare]}"


def test_v2_evidence_excludes_the_report_itself():
    """报告自身不被当成自己的证据。"""
    from researchflow.product.provenance import CLAIM_UNVERIFIED, build_index

    with tempfile.TemporaryDirectory() as td:
        proj = Path(td) / "项目A"
        (proj / "input_files").mkdir(parents=True)
        report_text = "# 结果\n\n凭空写的数：4242.7 mg/L\n"
        (proj / "input_files" / "results.md").write_text(report_text, encoding="utf-8")

        idx = build_index(
            project_dir=proj,
            run_id="",
            report_text=report_text,
            report_name="results.md",
        )
        c = [x for x in idx.claims if x.value == "4242.7"]
        assert c, f"没抽到 4242.7：{[(x.value, x.status) for x in idx.claims]}"
        assert c[0].status == CLAIM_UNVERIFIED, (
            "报告里凭空写的数字被报告自己「证明」了 —— 报告被算进了证据池"
        )
        assert idx.report_artifact_id == "input_files/results.md", (
            f"没认出报告文件：{idx.report_artifact_id}"
        )


def test_v2_provenance_never_escapes_project():
    """产物扫描不含项目外的文件，也不含隐藏文件。"""
    from researchflow.product.provenance import scan_artifacts

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        proj = root / "项目A"
        (proj / "data").mkdir(parents=True)
        (proj / "data" / "ok.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        (proj / ".env").write_text("SECRET=1", encoding="utf-8")
        (root / "outside.txt").write_text("SECRET", encoding="utf-8")

        refs = scan_artifacts([proj], base=proj)
        ids = {r.rel_path for r in refs}
        assert "data/ok.csv" in ids, ids
        assert not any(r.name == ".env" for r in refs), "隐藏文件进了产物索引"

        # base 之外的根：整个被排除，而不是给出一条越界路径
        refs2 = scan_artifacts([root], base=proj)
        assert not any("outside.txt" in r.rel_path for r in refs2), (
            "项目外的文件被收录进了产物索引 —— 下载接口会因此多出一个越界目标"
        )


# ---------------------------------------------------------------------------
# 项目名校验
# ---------------------------------------------------------------------------


def test_v2_project_name_validation():
    """项目名白名单：拒绝穿越与系统保留名，允许中文。"""
    from researchflow.product.projects import (
        InvalidProjectNameError,
        validate_project_name,
    )

    assert validate_project_name("污染物迁移_E2E") == "污染物迁移_E2E"
    assert validate_project_name("RF演示_污染物迁移") == "RF演示_污染物迁移"

    for bad in (
        "../etc",
        "..",
        "a/b",
        r"a\b",
        ".hidden",
        "CON",
        "nul",
        "x" * 100,
        "",
        "a:b",
        "a*b",
    ):
        with raises(InvalidProjectNameError):
            validate_project_name(bad)


def test_v2_underscore_project_name_is_rejected():
    """下划线开头的项目名要在**创建时**就被拒绝。

    为什么这条重要：``is_internal_project`` 会让这类项目不在列表里显示
    （测试脚本要用的命名空间）。如果不在创建时拒绝，用户建完之后
    在界面上找不到自己的项目，而**系统不会给任何提示** ——
    他会以为数据丢了。所以必须在这里挡住，并说明原因。
    """
    from researchflow.product.projects import (
        InvalidProjectNameError,
        is_internal_project,
        validate_project_name,
    )

    assert is_internal_project("_test_store") is True
    assert is_internal_project("_dbg_rf") is True
    assert is_internal_project("污染物迁移_E2E") is False
    assert is_internal_project("RF演示_污染物迁移") is False
    # 下划线在**中间**是允许的，只有开头才保留
    assert is_internal_project("a_b") is False

    for bad in ("_test_store", "_x", "_"):
        with raises(InvalidProjectNameError):
            validate_project_name(bad)

    # 报错要说清"为什么"和"怎么办"，不能只说"不合法"
    try:
        validate_project_name("_mine")
    except InvalidProjectNameError as exc:
        msg = str(exc)
        assert "下划线" in msg, msg
        assert "不会出现" in msg or "列表" in msg, msg
    else:  # pragma: no cover - 上一行没抛就已经失败了
        raise AssertionError("下划线开头的名字应当被拒绝")


def test_v2_project_list_hides_internal_and_reports_count():
    """内部项目不在列表里显示，但**数量与原因都要报出来**。

    静默隐藏是更糟的选择：用户看到目录里有 8 个、界面只显示 2 个，
    没有任何线索可供判断，只能怀疑系统漏了数据。

    ## 为什么这条用真目录测，而不是断言源码里有没有某个字符串

    第一版就是 ``assert "startswith(\\"_\\")" in inspect.getsource(...)``。
    这种断言测的是**代码长什么样**，不是**行为是什么**：
    判据后来改成 ``is_internal_dir(child)``（下划线前缀或标记文件），
    行为完全正确，这条测试却会失败 —— 于是只能去改测试里的字符串，
    而改字符串不会带来任何信心。

    改成真的建目录、真的调接口，测的就是行为了。
    """
    import tempfile
    from pathlib import Path

    from researchflow.product import projects as proj_mod

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        visible = root / "真实项目"
        visible.mkdir()
        (visible / "data").mkdir()
        (visible / "data" / "a.csv").write_text("x,y\n1,2\n", encoding="utf-8")

        underscore = root / "_夹具"
        underscore.mkdir()

        marked = root / "接口校验残留"
        marked.mkdir()
        proj_mod.mark_internal(marked, "verify_rf_api.py 造的")

        for d in (visible, underscore, marked):
            assert proj_mod.is_internal_dir(d)[0] is (d is not visible), d.name

        # 原因是"按正向前缀挑"出来的，不能是标记文件的固定说明
        hidden, why = proj_mod.is_internal_dir(marked)
        assert hidden is True
        assert why == "verify_rf_api.py 造的", why
        assert "数据未被删除" not in why, "取到了标记文件的固定说明，不是项目自己的理由"

        # 取消标记要能恢复
        assert proj_mod.unmark_internal(marked) is True
        assert proj_mod.is_internal_dir(marked)[0] is False
        assert proj_mod.unmark_internal(marked) is False, "取消两次应当返回 False"

        # 没有理由的标记也要能识别，且不能把模板文字当成理由
        marked.mkdir(exist_ok=True)
        proj_mod.mark_internal(marked)
        hidden, why = proj_mod.is_internal_dir(marked)
        assert hidden is True
        assert "没有写理由" in why, why


def test_v2_runs_list_skips_internal_projects():
    """``/runs`` 的跨项目列表必须跳过内部项目。

    **只隐藏项目列表、不隐藏任务中心是一个很容易漏的半成品**：
    项目页干净了，但任务中心里仍堆着内部项目的运行 ——
    而运行列表才是占屏幕的那一块。这正是实际发生过的情况：
    修完之后"研究项目"里看不到 ``RF演示_污染物迁移`` 了，
    可任务中心里还有它的 10 条运行。

    同时必须保证**显式传 project 时不跳过** ——
    隐藏的目的是"别碍眼"，不是"不可访问"，
    否则标记成内部之后连自己都查不了了。
    """
    import inspect

    from researchflow.web import api

    src = inspect.getsource(api.list_runs)
    assert "is_internal_dir" in src, "list_runs 没有用内部项目判据过滤"
    assert "hidden_projects" in src, "list_runs 没有报出被跳过的项目"

    # 显式查询的分支不能被过滤掉：它走的是 `if project:` 那条路，
    # 里面不应出现内部项目判断
    head, _, tail = src.partition("else:")
    assert "is_internal_dir" not in head, "显式按 project 查询时不该过滤内部项目"


def test_v2_internal_marker_does_not_touch_data():
    """标记内部项目**只能新增一个标记文件**，不得动任何既有数据。

    ``RF演示_污染物迁移`` 里有 10 条真实失败记录，它们是
    ``docs/BAD_CASE_REPORT.md`` 里"失败不会被篡改成完成"的引用来源。
    把真实失败擦掉和虚构成功是同一种失真，所以这条要钉住：
    标记前后目录里除了多出标记文件，其余文件的路径与内容都不变。
    """
    import tempfile
    from pathlib import Path

    from researchflow.product import projects as proj_mod

    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / "有数据的项目"
        (d / "data").mkdir(parents=True)
        (d / "data" / "raw.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        run = d / ".researchflow" / "runs" / "run-1"
        run.mkdir(parents=True)
        (run / "meta.json").write_text('{"status": "failed"}', encoding="utf-8")
        (run / "result.json").write_text("{}", encoding="utf-8")

        before = {
            p.relative_to(d).as_posix(): p.read_bytes()
            for p in d.rglob("*")
            if p.is_file()
        }

        proj_mod.mark_internal(d, "测试")

        after = {
            p.relative_to(d).as_posix(): p.read_bytes()
            for p in d.rglob("*")
            if p.is_file()
        }

        added = set(after) - set(before)
        removed = set(before) - set(after)
        changed = {k for k in set(before) & set(after) if before[k] != after[k]}

        assert added == {proj_mod.INTERNAL_MARKER}, f"多出来的文件不止标记文件: {added}"
        assert removed == set(), f"标记时删掉了文件: {removed}"
        assert changed == set(), f"标记时改动了文件: {changed}"


# ---------------------------------------------------------------------------
# 三对照组定义（任务书第 11 节）
# ---------------------------------------------------------------------------


def test_v2_conditions_are_mutually_distinct():
    """三对照组必须真的不同，且 single_agent 是**单一 Agent**。"""
    from researchflow.evaluation.runner import (
        CONDITION_DYNAMIC,
        CONDITION_SINGLE,
        CONDITION_STATIC,
        all_condition_features,
        build_plan,
    )

    feats = {f["condition"]: f for f in all_condition_features()}
    assert set(feats) == {CONDITION_SINGLE, CONDITION_STATIC, CONDITION_DYNAMIC}

    single = build_plan(CONDITION_SINGLE)
    static = build_plan(CONDITION_STATIC)
    dyn = build_plan(CONDITION_DYNAMIC)

    # A 组：只有一个 Agent
    agents_single = {n.agent_id for n in single.nodes if n.kind == "agent"}
    assert agents_single == {"planner"}, (
        f"single_agent 用了多个 Agent {sorted(agents_single)} —— "
        "这正是任务书禁止的「多个专业 Agent 顺序执行冒充单 Agent」"
    )
    assert len(single.feedback) == 0, "单智能体基线不该有返工回环"

    # B 组：多 Agent、无条件节点、无返工
    agents_static = {n.agent_id for n in static.nodes if n.kind == "agent"}
    assert len(agents_static) >= 5, f"static 组的 Agent 太少：{sorted(agents_static)}"
    assert feats[CONDITION_STATIC]["n_condition_nodes"] == 0
    assert feats[CONDITION_STATIC]["n_feedback_rules"] == 0

    # C 组：有条件节点 + 有界返工
    assert feats[CONDITION_DYNAMIC]["n_condition_nodes"] == 2
    assert feats[CONDITION_DYNAMIC]["n_feedback_rules"] >= 1
    assert feats[CONDITION_DYNAMIC]["max_feedback_iterations"] == 2, (
        "返工上限必须是 2（真实上限，不是无界）"
    )
    assert len(dyn.feedback) >= 1

    # 三组的节点数必须两两不同，否则"对照组"是同构的
    counts = {
        feats[CONDITION_SINGLE]["n_nodes"],
        feats[CONDITION_STATIC]["n_nodes"],
        feats[CONDITION_DYNAMIC]["n_nodes"],
    }
    assert len(counts) == 3, f"三组节点数出现重复，可能同构：{counts}"


def test_v2_static_condition_deps_are_inherited_not_dropped():
    """静态组移除条件节点时必须**继承依赖**，不能让 engineer 升格为根节点。

    这是 V2.0 修掉的一个真实缺陷：``engineer`` 原先依赖 ``needs_code``，
    把条件节点从依赖里删掉后它的 ``depends_on`` 变成空列表，
    于是进入第 0 层、与 ``plan`` 并行开跑 ——
    此时 ``methods.md`` 还不存在，上游直接抛 ``FileNotFoundError``。
    对照实验因此测到的是"坏计划 vs 好计划"，与"有无条件路由"无关。
    """
    from researchflow.core import dag
    from researchflow.evaluation.runner import (
        CONDITION_STATIC,
        build_plan,
    )

    static = build_plan(CONDITION_STATIC)
    layers = dag.topological_layers(static)
    assert layers[0] == ["plan"], f"静态组第 0 层应当只有 plan，实际 {layers[0]}"

    by_id = {n.id: n for n in static.nodes}
    assert by_id["engineer"].depends_on == ["methods"], (
        f"engineer 的依赖没有从条件节点继承下来：{by_id['engineer'].depends_on}"
    )
    # 顺序约束必须仍然成立
    from researchflow.orchestrator.workflows import check_ordering

    violations = check_ordering(static)
    assert not violations, f"静态组违反阶段顺序约束：{violations}"


def test_v2_single_agent_has_no_orchestration_features():
    """单智能体基线不得含条件节点 / 返工 / 多 Agent 分工。"""
    from researchflow.core import dag
    from researchflow.orchestrator.workflows import single_agent_baseline_workflow

    plan = single_agent_baseline_workflow()
    assert all(n.kind == "agent" for n in plan.nodes), "基线里出现了非 agent 节点"
    assert len({n.agent_id for n in plan.nodes}) == 1, "基线里有多个 agent_id"
    assert plan.feedback == [], "基线不该有返工规则"
    layers = dag.topological_layers(plan)
    for layer in layers:
        assert len(layer) == 1, f"基线应当是严格顺序链，第 {layers.index(layer)} 层有 {layer}"
    # 每个节点都必须标出它是单智能体的一部分（便于证据与统计区分）
    assert all(n.payload.get("single_agent") is True for n in plan.nodes)


def test_v2_workflow_template_endpoint_is_single_source_of_truth():
    """模板清单与阶段定义由后端提供，前端不该再硬编码一套。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from researchflow.web import v2_api

    app = FastAPI()
    app.include_router(v2_api.router, prefix="/api/rf")
    client = TestClient(app)

    r = client.get("/api/rf/phases")
    assert r.status_code == 200, r.text
    body = r.json()
    ids = [p["phase_id"] for p in body["phases"]]
    assert ids == [
        "planning",
        "literature",
        "design",
        "execution",
        "analysis",
        "review",
        "report",
    ], ids

    r2 = client.get("/api/rf/upload/limits")
    assert r2.status_code == 200
    limits = r2.json()
    assert ".csv" in limits["allowed_suffixes"]
    assert ".exe" not in limits["allowed_suffixes"]
    assert limits["max_file_bytes"] > 0

    r3 = client.get("/api/rf/plans/meta")
    assert r3.status_code == 200, r3.text
    meta = r3.json()
    assert set(meta["workflows"]) == {
        "dynamic_multi_agent",
        "static_multi_agent",
        "single_agent",
    }
    assert meta["execution"]["is_sandbox"] is False, (
        "执行环境必须如实报告「不是沙箱」"
    )
    assert meta["execution"]["allow_code_execution"] is False, (
        "代码执行必须默认关闭"
    )


def test_v2_workflows_endpoint_exposes_distinct_real_structures():
    """``GET /workflows`` 必须暴露**真实且互不相同**的三份模板。

    ## 防的是哪一类缺陷

    V2.0 之前 ``web/runs.py::_template_for`` 把 ``static_multi_agent`` 与
    ``single_agent`` **映射到同一份模板**，于是用户在界面上选了"静态多智能体"，
    实际跑的是单 Agent。这不是显示问题，是**界面提供了并不存在的选择**。

    所以这条测试同时钉住两件事：

    1. 三份模板的结构特征**两两不同**（否则名字不同而实质相同）；
    2. 特征是从真实计划算出来的，与 ``condition_features()`` 一致
       （否则接口可以自己编一套数字）。
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from researchflow.evaluation.runner import build_plan, condition_features
    from researchflow.web import api as v1_api
    from researchflow.web import v2_api

    app = FastAPI()
    app.include_router(v1_api.router, prefix="/api/rf")
    app.include_router(v2_api.router, prefix="/api/rf")
    client = TestClient(app)

    r = client.get("/api/rf/workflows")
    assert r.status_code == 200, r.text
    body = r.json()
    items = body["workflows"]
    assert len(items) == 3, f"应有三个模板，实得 {len(items)}"

    # 1) 结构特征两两不同
    sig = {
        it["name"]: (
            it["n_nodes"],
            it["n_agents"],
            it["n_condition_nodes"],
            it["n_feedback_rules"],
        )
        for it in items
    }
    assert len(set(sig.values())) == 3, (
        f"三份模板的结构特征必须两两不同，实得 {sig}。"
        "两个名字对应同一份计划 = 界面在提供不存在的选择"
    )

    # 2) 特征与真实计划一致（后端是事实来源，不是自己编的）
    for it in items:
        real = condition_features(it["name"])
        assert it["n_nodes"] == real["n_nodes"], it["name"]
        assert it["n_condition_nodes"] == real["n_condition_nodes"], it["name"]
        assert it["n_feedback_rules"] == real["n_feedback_rules"], it["name"]

    # 3) 每个模板的节点清单必须与真实计划逐项对应
    for it in items:
        plan = build_plan(it["name"])
        assert [n["id"] for n in it["nodes"]] == [n.id for n in plan.nodes], (
            f"{it['name']} 的节点清单与真实计划不一致 —— "
            "界面会画出错误的流程图"
        )
        assert [n["id"] for n in it["nodes"] if n["kind"] == "condition"] == [
            n.id for n in plan.nodes if n.kind == "condition"
        ]
        for node, real_node in zip(it["nodes"], plan.nodes):
            assert node["depends_on"] == list(real_node.depends_on), (
                f"{it['name']}::{node['id']} 的依赖与真实计划不符"
            )

    # 4) 顺序硬约束必须一起给出（用户要能看懂"为什么是这个顺序"）
    assert body["ordering_constraints"], "必须返回上游模块的顺序硬约束"
    for c in body["ordering_constraints"]:
        assert c["why"], f"顺序约束 {c['before']}→{c['after']} 没写原因"

    # 5) ``/info`` 不能再把两组报成同一个东西
    info = client.get("/api/rf/info").json()["workflows"]
    i_sig = {
        k: (v["n_nodes"], v["n_agents"], v["n_condition_nodes"], v["n_feedback_rules"])
        for k, v in info.items()
    }
    assert len(set(i_sig.values())) == 3, (
        f"/info 的三组特征必须两两不同，实得 {i_sig}。"
        "这里曾经把 static_multi_agent 与 single_agent 都指向单智能体基线"
    )


def test_v2_rubric_separates_quality_from_efficiency_and_never_fakes_scores():
    """评测中心用的评分标准必须：6 维、4 红线、无法测的维度不给分。

    这条把 rubric 的关键约束钉进套件，避免以后有人为了"页面好看"
    给没数据来源的维度填一个近似分。
    """
    from researchflow.evaluation import rubric as RB
    from researchflow.evaluation.support import RunSample

    assert RB.total_weight() == 100
    assert len(RB.DIMENSIONS) == 6
    assert len(RB.RED_LINES) == 4

    # 没有数据来源的维度必须是 None（不是 0）
    sample = RunSample(
        measurement="stub",
        condition="dynamic_multi_agent",
        task_id="T01",
        run_id="run-1",
        run_status="completed",
        completed=True,
        n_expected_declared=2,
        n_expected_produced=2,
        citations_total=8,
        citations_verified=8,
        determinism_checks={"a": True},
    )
    res = RB.evaluate_quality([sample], "dynamic_multi_agent")
    by_key = {d.key: d for d in res.dimensions}
    for key in ("data_analysis_correctness", "method_soundness", "report_quality"):
        assert by_key[key].score is None, (
            f"{key} 没有数据来源，必须是 None；填一个近似分就是把"
            "「没测」伪装成「测了」"
        )
        assert by_key[key].status == RB.STATUS_NOT_MEASURED

    # 部分覆盖时必须如实报出覆盖范围
    d = res.to_dict()
    assert d["measured_weight"] < d["total_weight"]
    assert d["score_complete"] is False

    # 桩评测必须自带"不测模型能力"的说明
    assert any("不衡量模型能力" in n for n in d["notes"]), d["notes"]


# ---------------------------------------------------------------------------
# 自带 runner（也能被 tools/run_tests.py 逐函数发现）
# ---------------------------------------------------------------------------


def main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    npass = nfail = 0
    failures: list[tuple[str, str]] = []
    print("=" * 74)
    for name, fn in tests:
        try:
            fn()
            npass += 1
            print(f"  [OK]   {name}")
        except Exception as exc:  # noqa: BLE001
            nfail += 1
            print(f"  [FAIL] {name}\n         {type(exc).__name__}: {exc}")
            failures.append((name, traceback.format_exc()))
    print("=" * 74)
    print(f"通过 {npass}/{npass + nfail}")
    for name, tb in failures:
        print(f"\n--- {name} ---\n{tb}")
    return 1 if nfail else 0


if __name__ == "__main__":
    raise SystemExit(main())

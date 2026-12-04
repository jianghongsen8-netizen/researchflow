"""用**真实 LLM 与真实数据**逐个验证七个 Agent。

## 与另外两个验证脚本的分工

| 脚本 | 验证什么 | 花不花钱 |
|---|---|---|
| ``tools/verify_agents.py`` | Agent 的**结构契约**：12 个属性、工具权限、提示词注入机制 | 不花钱 |
| ``tools/verify_rf_api.py`` | Web API 的**接口契约**：路由、状态码、增量事件、落盘 | 不花钱 |
| **本脚本** | **真实执行**：真的调 LLM、真的跑 module、真的产出文件 | 花钱、花时间 |

前两个能证明"接线是对的"，但证明不了"真的能跑出东西"。本脚本补上后者 ——
它是唯一能发现"模块名写错""上游要求某个文件先存在"这类问题的手段，
因为那两类问题只在真跑时才暴露。

## 为什么按阶段而不是按 Agent 组织

Researcher 有两个阶段（``idea`` / ``methods``），它们**必须分开跑**：
``run_literature`` 与 ``run_methods`` 都要求 ``idea.md`` 已存在，
所以真实可行顺序固定是 idea → literature → methods。
把 idea 与 methods 合成一步就没法验证 literature 插在中间是否可行。

## 用法::

    python tools\\verify_agents_live.py --list
    python tools\\verify_agents_live.py --stage planner
    python tools\\verify_agents_live.py --stage idea
    python tools\\verify_agents_live.py --stage literature
    python tools\\verify_agents_live.py --stage methods
    python tools\\verify_agents_live.py --chain idea,literature,methods
    python tools\\verify_agents_live.py --all

``--all`` 按依赖顺序串起来跑。每个阶段的产物留在项目目录里，
所以可以分多次跑、跑坏了只重跑失败的那一段。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

#: 默认项目目录。**必须在仓库内**：denario 的 ``load_env`` 从项目目录
#: 向上找 ``.env``，临时目录（如 ``C:\Users\...\Temp``）的父链上没有仓库
#: 的 ``.env``，会导致 api_key 为空、报 401。这是真实踩过的坑，
#: 所以这里写死一个仓库内路径而不是 mkdtemp()。
DEFAULT_PROJECT = REPO / "web_projects" / "_live_check"

#: 按依赖顺序排列的阶段。依赖关系不可调换（见模块 docstring）。
STAGE_ORDER = ["planner", "idea", "literature", "methods"]

#: 每个阶段的前置文件要求。缺失就直接跳过并说明，不伪造。
STAGE_REQUIRES = {
    "planner": [],
    "idea": [],
    "literature": ["idea.md"],
    "methods": ["idea.md"],
}


def _prep(project: Path, requirement: str) -> None:
    """准备项目目录与 input.md。"""
    project.mkdir(parents=True, exist_ok=True)
    (project / "input_files").mkdir(exist_ok=True)
    inp = project / "input.md"
    if not inp.is_file() or requirement:
        inp.write_text(requirement, encoding="utf-8")


def _runtime(project: Path, run_id: str):
    """构造带 TracingBackend 的 runtime。"""
    from researchflow.core.context import TaskContext
    from researchflow.core.runtime import AgentRuntime
    from researchflow.core.safety import ExecutionPolicy
    from researchflow.web.runs import _make_denario

    ctx = TaskContext(run_id=run_id, requirement="实跑验证")
    rt = AgentRuntime(denario=None, project_dir=project, policy=ExecutionPolicy())
    rt.denario = _make_denario(project, ctx)
    return rt, ctx


def _registry():
    from researchflow.agents import build_all
    from researchflow.core.registry import get_registry

    build_all()
    return get_registry()


def _run_stage(name: str, project: Path, requirement: str, *, verbose: bool) -> dict:
    """跑一个阶段，返回结构化结果。"""
    from researchflow.core.types import AgentInput

    reg = _registry()
    t0 = time.time()

    if name == "planner":
        from researchflow.core.types import PlanNode, TaskPlan
        from researchflow.orchestrator.workflows import ordering_constraints_text

        rt, ctx = _runtime(project, "live-planner")
        spec = reg.get("planner")
        inp = AgentInput(
            run_id="live-planner",
            step_id="__planning__",
            agent_id="planner",
            payload={
                "requirement": requirement,
                "available_agents": reg.catalog(enabled_only=True),
                "options": {"has_uploads": False, "allow_code_execution": False},
                "uploads": [],
                "ordering_constraints": ordering_constraints_text(),
            },
        )
        out = spec.execution_handler(inp, rt)
        result = {
            "ok": out.ok,
            "summary": out.summary,
            "error": out.error or "",
            "seconds": round(time.time() - t0, 1),
        }
        if out.ok and out.artifacts.get("plan_nodes"):
            try:
                nodes = [PlanNode.from_dict(n) for n in out.artifacts["plan_nodes"]]
                plan = TaskPlan(nodes=nodes, source="planner")
                plan.validate()
                # 顺带核一件事：Planner 有没有遵守阶段顺序约束。
                # 这是实跑验证独有的价值 —— 接口层测不出这个。
                from researchflow.orchestrator.workflows import check_ordering

                violations = check_ordering(plan)
                result["n_nodes"] = len(nodes)
                result["node_ids"] = [n.id for n in nodes]
                result["ordering_violations"] = violations
                (project / ".researchflow").mkdir(exist_ok=True)
                (project / ".researchflow" / "live_plan.json").write_text(
                    json.dumps(plan.to_dict(), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception as exc:  # noqa: BLE001 - 如实记录，不掩盖
                result["plan_parse_error"] = f"{type(exc).__name__}: {exc}"
        return result

    if name == "idea":
        rt, _ctx = _runtime(project, "live-idea")
        spec = reg.get("researcher")
        inp = AgentInput(
            run_id="live-idea",
            step_id="researcher",
            agent_id="researcher",
            payload={
                "stage": "idea",
                "requirement": requirement,
                "options": {},
                "mode": "fast",
            },
        )
        out = spec.execution_handler(inp, rt)
        arts = out.artifacts or {}
        return {
            "ok": out.ok,
            "summary": out.summary,
            "error": out.error or "",
            "seconds": round(time.time() - t0, 1),
            "artifact_keys": sorted(arts),
            "idea_chars": len(arts.get("idea") or ""),
            "criticism_chars": len(arts.get("idea_criticism") or ""),
            "n_iterations": arts.get("n_idea_iterations"),
        }

    if name == "literature":
        rt, _ctx = _runtime(project, "live-lit")
        spec = reg.get("literature")
        inp = AgentInput(
            run_id="live-lit",
            step_id="literature",
            agent_id="literature",
            payload={
                "requirement": requirement,
                "options": {},
                "literature_backend": "auto",
            },
        )
        out = spec.execution_handler(inp, rt)
        arts = out.artifacts or {}
        papers = arts.get("papers") or []
        verify = arts.get("citation_verification") or {}
        # 把 payload 落盘，供 methods 阶段复用（模拟编排器的上游产物传递）
        if arts:
            (project / ".researchflow").mkdir(exist_ok=True)
            (project / ".researchflow" / "_lit_payload.json").write_text(
                json.dumps(
                    {"papers": papers, "report": arts.get("report") or ""},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        return {
            "ok": out.ok,
            "summary": out.summary,
            "error": out.error or "",
            "seconds": round(time.time() - t0, 1),
            "artifact_keys": sorted(arts),
            "n_papers": len(papers),
            "backend": arts.get("backend") or "",
            "decision": arts.get("decision") or "",
            "report_chars": len(arts.get("report") or ""),
            "citation_verification": verify,
            "first_titles": [str(p.get("title"))[:70] for p in papers[:3]],
        }

    if name == "methods":
        rt, _ctx = _runtime(project, "live-methods")
        spec = reg.get("researcher")
        # 带上上游文献，验证"依据文献调整方案"这条能力真的接上了
        papers: list = []
        report = ""
        lp = project / ".researchflow" / "_lit_payload.json"
        if lp.is_file():
            payload = json.loads(lp.read_text(encoding="utf-8"))
            papers = payload.get("papers") or []
            report = payload.get("report") or ""
        if not report:
            lit = project / "input_files" / "literature.md"
            if lit.is_file():
                report = lit.read_text(encoding="utf-8")
        inp = AgentInput(
            run_id="live-methods",
            step_id="methods",
            agent_id="researcher",
            payload={
                "stage": "methods",
                "requirement": requirement,
                "options": {},
                "mode": "fast",
                "papers": papers,
                "literature_report": report,
            },
        )
        out = spec.execution_handler(inp, rt)
        arts = out.artifacts or {}
        return {
            "ok": out.ok,
            "summary": out.summary,
            "error": out.error or "",
            "seconds": round(time.time() - t0, 1),
            "artifact_keys": sorted(arts),
            "methods_chars": len(arts.get("methods") or ""),
            "had_literature": bool(papers or report),
        }

    raise ValueError(f"未知阶段: {name!r}（可用: {'/'.join(STAGE_ORDER)}）")


def _print(stage: str, res: dict) -> None:
    tag = "[OK]  " if res["ok"] else "[FAIL]"
    print(f"  {tag} {stage:12s} {res['seconds']:6.1f}s  {res['summary'][:88]}")
    if res.get("error"):
        for line in res["error"].splitlines()[:12]:
            print(f"         {line[:150]}")
    for key in (
        "n_nodes",
        "idea_chars",
        "criticism_chars",
        "n_iterations",
        "n_papers",
        "backend",
        "decision",
        "report_chars",
        "methods_chars",
        "had_literature",
        "plan_parse_error",
    ):
        if res.get(key) not in (None, "", 0, False):
            print(f"         {key} = {res[key]}")
    if res.get("node_ids"):
        print(f"         node_ids = {res['node_ids']}")
    if res.get("first_titles"):
        for t in res["first_titles"]:
            print(f"         · {t}")
    v = res.get("citation_verification")
    if v:
        print(
            f"         引用核对: 检查={v.get('checked')} 引用数={v.get('n_citations')} "
            f"不可核对={v.get('n_unverifiable')}"
        )
    viol = res.get("ordering_violations")
    if viol:
        print(f"         ⚠ 阶段顺序违规 {len(viol)} 处：")
        for x in viol:
            print(f"           - {x}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stage", action="append", default=[], help="跑指定阶段（可重复）")
    ap.add_argument("--chain", default="", help="逗号分隔的阶段序列，如 idea,literature,methods")
    ap.add_argument("--all", action="store_true", help="按依赖顺序跑全部阶段")
    ap.add_argument("--list", action="store_true", help="只列出阶段")
    ap.add_argument("--project", default=str(DEFAULT_PROJECT), help="项目目录")
    ap.add_argument(
        "--requirement-file",
        default="",
        help="研究需求文件（默认用项目里的 input.md，再没有就用内置的最小需求）",
    )
    args = ap.parse_args()

    if args.list:
        print("可跑的阶段（按真实依赖顺序）：")
        for s in STAGE_ORDER:
            req = STAGE_REQUIRES[s]
            print(f"  {s:12s} 前置文件: {req or '无'}")
        return 0

    stages: list[str] = []
    if args.all:
        stages = list(STAGE_ORDER)
    elif args.chain:
        stages = [s.strip() for s in args.chain.split(",") if s.strip()]
    elif args.stage:
        stages = args.stage
    else:
        ap.print_help()
        return 2

    bad = [s for s in stages if s not in STAGE_ORDER]
    if bad:
        print(f"未知阶段: {bad}（可用: {STAGE_ORDER}）")
        return 2

    project = Path(args.project)
    project.mkdir(parents=True, exist_ok=True)
    (project / "input_files").mkdir(exist_ok=True)

    # 需求来源优先级：显式文件 > 项目 input.md > 内置最小需求
    requirement = ""
    if args.requirement_file:
        requirement = Path(args.requirement_file).read_text(encoding="utf-8")
    elif (project / "input.md").is_file():
        requirement = (project / "input.md").read_text(encoding="utf-8")
    if not requirement.strip():
        requirement = (
            "研究地下水含水层中示踪剂/污染物的迁移规律。"
            "数据为合成数据：3 口监测井的浓度穿透曲线（逐日 200 天）"
            "与水位观测。目标：估计流速与弥散度并评估不确定性。"
        )
        print("（未找到研究需求文件，使用内置最小需求）")
    _prep(project, requirement)

    print("=" * 74)
    print("ResearchFlow Agent 实跑验证（真实 LLM）")
    print("=" * 74)
    print(f"  项目目录: {project}")
    print(f"  需求长度: {len(requirement)} 字符")
    print(f"  阶段序列: {' → '.join(stages)}")
    print()

    results: dict[str, dict] = {}
    for stage in stages:
        missing = [
            f
            for f in STAGE_REQUIRES.get(stage, [])
            if not (project / "input_files" / f).is_file()
        ]
        if missing:
            print(f"  [SKIP] {stage:12s} 缺少前置文件 {missing} —— 跳过而不是伪造")
            results[stage] = {"ok": False, "skipped": True, "seconds": 0.0,
                              "summary": f"缺少前置文件 {missing}", "error": ""}
            continue
        print(f"  --- 开始 {stage} ---")
        try:
            res = _run_stage(stage, project, requirement, verbose=True)
        except Exception as exc:  # noqa: BLE001 - 实跑验证要如实报错
            import traceback

            res = {
                "ok": False,
                "seconds": 0.0,
                "summary": f"{type(exc).__name__}: {exc}",
                "error": traceback.format_exc(),
            }
        results[stage] = res
        _print(stage, res)
        print()

    print("=" * 74)
    ran = [s for s in stages if not results[s].get("skipped")]
    ok = [s for s in ran if results[s]["ok"]]
    print(f"阶段结果：成功 {len(ok)}/{len(ran)}" + (f"（跳过 {len(stages) - len(ran)}）" if len(stages) != len(ran) else ""))
    for s in stages:
        r = results[s]
        mark = "SKIP" if r.get("skipped") else ("OK  " if r["ok"] else "FAIL")
        print(f"  [{mark}] {s:12s} {r['summary'][:100]}")
    print("=" * 74)
    print(f"产物目录: {project}")
    return 0 if len(ok) == len(ran) and ran else 1


if __name__ == "__main__":
    raise SystemExit(main())

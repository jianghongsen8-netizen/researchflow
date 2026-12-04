"""验证「真实 Reviewer 的审核结论能驱动引擎返工」这条链路（**会真调模型**）。

## 这个脚本补的是哪个洞

`tests/test_researchflow_orchestrator.py` 里的返工用例用的是**桩 Agent**。
桩能证明"引擎读产物里的结论就会返工"，但证明不了另一件同样重要的事：

    **真实 Reviewer 写出来的那个产物，结构上真的能被引擎读懂吗？**

这正是 D24 的教训。真实 Reviewer 把结论写进 `AgentOutput.artifacts["verdict"]`，
而引擎当初只读 `ctx.reviews`（只有测试桩会用后门写那个键），
于是**测试全绿、真实链路断开**。桩测试永远发现不了这个 ——
因为桩和引擎共享同一个错误假设。

## 怎么在不跑一小时的前提下证明

不需要跑完整 7 节点流程。只需要两个节点：

    analysis（**桩**，秒级）──► review（**真实模型**，唯一花钱的一步）

然后把这两个真实产物喂给 orchestrator 的真实计划与真实 `_apply_review`。
如果链路通了，必然观察到：

1. `review_verdict` 事件（引擎读到了真实 Reviewer 的结论）
2. `feedback_loop` 事件（返工被触发）
3. `ctx.reviews` 里出现了引擎**自己**登记的结论（不是桩后门写的）
4. analysis 被执行**两次**（原跑 + 返工）

## 为什么 reviewer 必然判 revise

确定性检查第 7 项是「结果正文包含定量结果」，判据是
`data_quality.n_numbers_in_results > 0`。analysis 桩故意把它设成 0，
于是**程序化检查必然失败** → Reviewer 按提示词规则不能判 pass → 必然 revise。

触发条件是**结构化的、不依赖模型当天的心情**，
但仍然真实走完了"模型读材料 → 产出 verdict 产物"这一步。

用法：
    python tools/verify_review_channel.py --dry-run   # 不调模型，只验接线
    python tools/verify_review_channel.py             # 真实调用（会花钱）
"""

from __future__ import annotations

import argparse
import dataclasses
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

DEFAULT_PROJECT = "web_projects/污染物迁移_E2E"


def build_harness(project: Path, *, dry_run: bool):
    """装配两个节点的验证台：analysis 桩 + review（真实或替身）。

    返回 ``(orch, worker_runs, reg2)``。
    """
    from researchflow.agents import build_all
    from researchflow.core.context import TaskContext
    from researchflow.core.protocol import AgentSpec
    from researchflow.core.registry import AgentRegistry, get_registry
    from researchflow.core.runtime import AgentRuntime
    from researchflow.core.safety import ExecutionPolicy
    from researchflow.core.types import (
        AgentInput,
        AgentOutput,
        FeedbackRule,
        PlanNode,
        ReviewVerdict,
        TaskPlan,
    )
    from researchflow.orchestrator.engine import Budget, Orchestrator, RunLimits
    from researchflow.web.runs import _make_denario

    build_all()
    real_reg = get_registry()
    reviewer_spec: AgentSpec = real_reg.get("reviewer")

    # ---- analysis 桩：故意让确定性检查第 7 项失败 ----
    worker_runs: list[int] = []

    def worker_handler(inp: AgentInput, runtime) -> AgentOutput:
        worker_runs.append(len(worker_runs) + 1)
        n = len(worker_runs)
        return AgentOutput(
            ok=True,
            summary=f"analysis 第 {n} 次执行",
            artifacts={
                "results": f"第 {n} 次的分析正文：本次分析未报告任何数值。",
                "data_quality": {"n_numbers_in_results": 0},
                "plots": [],
                "grounded": True,
            },
        )

    worker = AgentSpec(
        agent_id="worker",
        name="Worker",
        description="验证用的桩：产出正文但故意不报数字",
        capabilities=["产出正文"],
        system_prompt="",
        model_config=reviewer_spec.model_config,
        input_schema={},
        output_schema={},
        execution_handler=worker_handler,
    )

    # ---- review：真实 Agent，或 dry-run 替身 ----
    if dry_run:
        def fake_reviewer(inp: AgentInput, runtime) -> AgentOutput:
            # 结构与真实 Reviewer 一致：写 artifacts["verdict"]，
            # **绝不碰** runtime.notes / ctx.reviews
            v = ReviewVerdict(
                verdict="revise",
                issues=[],
                suggested_actions=["补报定量结果"],
                target_agent="worker",
                deterministic={"checks": [], "n_failed": 1, "source": "deterministic"},
            )
            return AgentOutput(
                ok=True,
                summary="审核结论: revise（dry-run）",
                artifacts={"verdict": v.to_dict(), "review": "dry-run 审核正文"},
            )

        reviewer = dataclasses.replace(reviewer_spec, execution_handler=fake_reviewer)
    else:
        reviewer = reviewer_spec

    # ---- 计划：两个节点 + 一条返工规则 ----
    plan = TaskPlan(
        source="verify",
        nodes=[
            PlanNode(id="analysis", kind="agent", agent_id="worker",
                     title="产出分析正文", description="产出分析正文", depends_on=[]),
            PlanNode(id="review", kind="agent", agent_id="reviewer",
                     title="审核分析结果", description="审核分析结果",
                     depends_on=["analysis"]),
        ],
        feedback=[
            FeedbackRule(from_node="review", to_node="analysis",
                         on_verdicts=["revise", "fail"], max_iterations=1),
        ],
    )
    plan.validate()

    # ---- 装配 ----
    #
    # Orchestrator 的签名是 (registry, context, runtime, limits, budget)。
    # 计划要**三件事一起做**才算装进去（少一件就会报
    # "没有计划可执行；请先调用 generate_plan()"）：
    #   orch.plan = plan          ← 引擎执行时读的是这个属性
    #   ctx.plan  = plan.to_dict()← 落盘与产物里的计划快照
    #   orch._mark_planning_done(plan)  ← 把 plan 节点标成完成，
    #                                    否则主循环会再跑一次 Planner（D9 缺陷）
    reg2 = AgentRegistry()
    reg2.register(worker)
    reg2.register(reviewer)

    ctx = TaskContext(run_id="verify-review-channel", requirement="验证返工链路")
    rt = AgentRuntime(denario=None, project_dir=project, policy=ExecutionPolicy())
    rt.denario = _make_denario(project, ctx)

    orch = Orchestrator(
        registry=reg2,
        context=ctx,
        runtime=rt,
        limits=RunLimits(max_rounds=20, max_parallel=1),
        budget=Budget(),
    )
    orch.plan = plan
    ctx.plan = plan.to_dict()
    orch._mark_planning_done(plan)
    return orch, worker_runs


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", default=DEFAULT_PROJECT)
    ap.add_argument("--dry-run", action="store_true",
                    help="不调模型：用假 verdict 产物走完整条引擎路径，只验接线")
    args = ap.parse_args()

    project = (REPO / args.project).resolve()
    if not project.is_dir():
        print(f"✗ 项目不存在: {project}")
        return 1

    from researchflow.agents import build_all  # noqa: F401
    from researchflow.core.registry import get_registry

    build_all()
    rv = get_registry().get("reviewer")

    print("=" * 78)
    print("验证：真实 Reviewer 的审核结论能否驱动引擎返工")
    print("=" * 78)
    print(f"  项目      : {project}")
    print(f"  模式      : {'dry-run（不调模型）' if args.dry_run else '真实调用 Reviewer 模型（会花钱）'}")
    print(f"  Reviewer  : role={rv.model_config.role}  model={rv.model_config.model_override or '(默认)'}")
    print()

    orch, worker_runs = build_harness(project, dry_run=args.dry_run)

    t0 = time.time()
    try:
        res = orch.run()
        run_error = ""
    except Exception as exc:  # noqa: BLE001 - 如实报出，不掩盖
        import traceback

        res = None
        run_error = traceback.format_exc()
        print(f"✗ 运行抛异常：{type(exc).__name__}: {exc}")
    elapsed = time.time() - t0
    ctx = orch.ctx

    events = ctx.events
    loop_events = [e for e in events if e.kind == "feedback_loop"]
    actual_loops = [e for e in loop_events if not e.data.get("exhausted")]
    starts = [e.step_id for e in events if e.kind == "step_started"]

    print("=" * 78)
    print("事件流")
    print("=" * 78)
    for i, e in enumerate(events, 1):
        print(f"  [{i:>2}] {e.kind:<16} step={str(e.step_id):<10} {e.message[:66]}")

    print()
    print("=" * 78)
    print("核对结果")
    print("=" * 78)

    checks: list[tuple[str, bool, str]] = []

    verdict_events = [e for e in events if e.kind == "review_verdict"]
    checks.append((
        "引擎读到了 Reviewer 产物里的 verdict（D24 的修复点）",
        bool(verdict_events),
        f"review_verdict 事件 {len(verdict_events)} 条"
        + (f"：{verdict_events[0].message[:58]}" if verdict_events else " —— 引擎没读到结论！"),
    ))

    rev_arts = ctx.steps["review"].artifacts if "review" in ctx.steps else {}
    v = rev_arts.get("verdict")
    has_field = isinstance(v, dict) and "verdict" in v
    checks.append((
        "Reviewer 的 verdict 产物结构可被引擎解析",
        has_field,
        f"verdict 字段 = {v.get('verdict') if has_field else v!r}",
    ))

    checks.append((
        "ctx.reviews 由引擎自己登记（未使用测试后门 runtime.notes）",
        "review" in ctx.reviews,
        f"ctx.reviews 键 = {list(ctx.reviews)}",
    ))

    checks.append((
        "返工被触发（feedback_loop 事件）",
        len(actual_loops) >= 1,
        f"实际回环 {len(actual_loops)} 次"
        f"（另有 {len(loop_events) - len(actual_loops)} 条「已达上限」通知）",
    ))

    checks.append((
        "被审节点重新执行（analysis 跑 2 次）",
        starts.count("analysis") == 2,
        f"analysis 执行 {starts.count('analysis')} 次，review 执行 {starts.count('review')} 次",
    ))

    used = getattr(orch, "_feedback_used", {})
    checks.append((
        "返工次数不超过 max_iterations=1",
        used.get("review", 0) <= 1,
        f"_feedback_used = {used}",
    ))

    checks.append((
        "运行正常结束（未抛异常）",
        not run_error and res is not None and res.status in ("completed", "failed"),
        f"status={res.status if res else 'N/A'}  reason={res.reason if res else run_error[:60]}",
    ))

    n_bad = 0
    for title, ok, detail in checks:
        print(f"  {'[OK]  ' if ok else '[FAIL]'} {title}")
        print(f"         {detail}")
        if not ok:
            n_bad += 1

    print()
    print("=" * 78)
    print(f"状态 {res.status if res else '异常'}；用时 {elapsed:.1f}s；"
          f"analysis 实际执行 {len(worker_runs)} 次")
    if not args.dry_run:
        calls = len(getattr(ctx, "llm_calls", []) or [])
        print(f"模型调用 {calls} 次（这是本次验证的全部成本）")
    print("=" * 78)

    if n_bad:
        print(f"✗ {n_bad} 项未通过 —— 返工链路仍有问题")
        return 1
    print("✓ 返工链路完整：真实 Reviewer 的产物 → 引擎读取 → 触发返工 → 重跑被审节点")
    if args.dry_run:
        print("  注意：本次是 dry-run，verdict 由替身产出。要证明**真实模型**的产物")
        print("  结构也能被读懂，去掉 --dry-run 再跑一次。")
    else:
        print("  这次走的是**真实模型**产出的 verdict 产物结构。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

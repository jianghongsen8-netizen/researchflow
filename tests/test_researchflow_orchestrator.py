"""编排引擎与核心层的测试。

## 这批测试为什么用桩 Agent

编排引擎的正确性与"LLM 说了什么"无关——它保证的是：依赖顺序、并行、
条件跳过、返工上限、终止条件、预算闸门、状态机合法性。这些全部可以用
确定性的桩 Agent 验证，而且**必须**这样做：真 LLM 每次输出不同，
用它测编排逻辑等于测不出编排逻辑。

真实模型的端到端测试在 ``tools/verify_live_e2e.py``，单独跑、单独花钱。

## 桩 Agent 的形状

``make_stub`` 造一个 AgentSpec，handler 行为由参数决定：

* ``ok=True/False`` — 成功或失败
* ``fail_times=n`` — 前 n 次失败，之后成功（测重试）
* ``verdict="revise"`` — 通过 ``ctx.record_review`` 写一个审核结论（测返工）
* ``artifacts={...}`` — 往上下文里塞产物（测下游能不能拿到）

handler 签名与真实 Agent 一致：``(AgentInput, AgentRuntime) -> AgentOutput``。
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from researchflow.core.context import TaskContext  # noqa: E402
from researchflow.core.protocol import AgentSpec, ModelConfig  # noqa: E402
from researchflow.core.registry import AgentRegistry  # noqa: E402
from researchflow.core.runtime import AgentRuntime  # noqa: E402
from researchflow.core.safety import ExecutionPolicy  # noqa: E402
from researchflow.core.status import (  # noqa: E402
    IllegalTransitionError,
    RunStatus,
    StepStatus,
    check_run_transition,
    check_step_transition,
)
from researchflow.core.types import (  # noqa: E402
    AgentInput,
    AgentOutput,
    FeedbackRule,
    PlanNode,
    ReviewIssue,
    ReviewVerdict,
    SchemaError,
    TaskPlan,
)
from researchflow.orchestrator.engine import (  # noqa: E402
    EVENT_ERROR,  # noqa: E402
    Budget,
    Orchestrator,
    RunLimits,
)

# --------------------------------------------------------------------------
# 桩
# --------------------------------------------------------------------------


def make_stub(
    agent_id: str,
    *,
    ok: bool = True,
    fail_times: int = 0,
    artifacts: dict | None = None,
    verdict: str | None = None,
    seconds: float = 0.0,
    input_keys: list[str] | None = None,
) -> AgentSpec:
    """造一个行为确定的桩 Agent。"""
    state = {"calls": 0}

    def handler(inp: AgentInput, runtime: AgentRuntime) -> AgentOutput:
        import time as _t

        state["calls"] += 1
        if seconds:
            _t.sleep(seconds)
        if state["calls"] <= fail_times:
            return AgentOutput.failure(f"{agent_id} 第 {state['calls']} 次故意失败")

        if verdict and runtime.notes.get("__ctx__") is not None:
            ctx = runtime.notes["__ctx__"]
            ctx.record_review(
                inp.step_id,
                ReviewVerdict(
                    verdict=verdict,
                    issues=[ReviewIssue(severity="major", description="桩问题")],
                    suggested_actions=["桩建议"],
                ),
            )
        return AgentOutput(
            ok=ok,
            summary=f"{agent_id} 完成（第 {state['calls']} 次调用）",
            artifacts=dict(artifacts or {}),
            usage={"agent_id": agent_id, "call": state["calls"]},
        )

    return AgentSpec(
        agent_id=agent_id,
        name=agent_id.title(),
        description=f"测试桩 {agent_id}",
        capabilities=["桩测试"],
        system_prompt=f"你是测试桩 {agent_id}。",
        model_config=ModelConfig(role="default"),
        input_schema={k: "" for k in (input_keys or [])},
        output_schema={"summary": ""},
        allowed_tools=[],
        timeout=10.0,
        max_retries=0,
        execution_handler=handler,
    )


def build(
    nodes_spec: list[tuple],
    *,
    registry: AgentRegistry,
    feedback: list[FeedbackRule] | None = None,
    limits: RunLimits | None = None,
    budget: Budget | None = None,
    requirement: str = "测试需求",
):
    """装配一个可跑的编排器。

    ``nodes_spec`` 每项是 ``(node_id, agent_id, depends_on)``；
    条件节点再加第四个元素 ``"condition"``，人工确认节点加 ``"human_approval"``。
    条件节点的 ``agent_id`` 传 ``None``。
    """
    nodes: list[PlanNode] = []
    for spec in nodes_spec:
        node_id, agent_id, deps = spec[0], spec[1], spec[2]
        kind = spec[3] if len(spec) > 3 else "agent"
        nodes.append(
            PlanNode(
                id=node_id,
                kind=kind,
                agent_id=agent_id or "",
                title=node_id,
                depends_on=list(deps),
            )
        )
    plan = TaskPlan(nodes=nodes, feedback=feedback or [], source="test")
    ctx = TaskContext(run_id="test-run", requirement=requirement)
    import tempfile

    tmp = tempfile.mkdtemp(prefix="rf-test-")
    rt = AgentRuntime(
        denario=None, project_dir=Path(tmp), policy=ExecutionPolicy()
    )
    # 让桩能拿到上下文（真实 Agent 通过 AgentInput 拿，桩需要直接访问）
    rt.notes["__ctx__"] = ctx
    orch = Orchestrator(
        registry=registry,
        context=ctx,
        runtime=rt,
        limits=limits or RunLimits(),
        budget=budget or Budget(),
    )
    # 用 generate_plan(template=...) 走正规入口，处理掉"规划已完成"的登记。
    # 测试计划里通常没有 planner 节点，所以 _mark_planning_done 是空操作；
    # 若某个测试恰好用了 planner，下面的 allow 参数会兜住。
    orch.generate_plan(template=plan)
    return orch, ctx


def build_template_orch(plan: TaskPlan, registry: AgentRegistry):
    """用一份**现成的**计划（如默认模板）装配编排器。

    与 ``build()`` 的区别：``build()`` 从 ``(id, agent, deps)`` 三元组现场搭图，
    会丢掉节点级 ``payload``（Researcher 的 ``stage`` 就在那里）。
    要用模板本身测，就必须原样传入 ``TaskPlan``。

    另外这里**不做 ``generate_plan`` 的模板短路**，而是手工把 ``plan`` 节点
    标成已完成 —— 因为 ``generate_plan`` 会调用真正的 Planner 去解析
    ``available_agents`` 等 payload，而桩注册表里没有 planner 时它会走
    回退分支，反而引入与用例无关的噪声。这里要测的是**执行**，不是规划。
    """
    ctx = TaskContext(run_id="test-template", requirement="测试需求")
    import tempfile

    tmp = tempfile.mkdtemp(prefix="rf-tmpl-")
    rt = AgentRuntime(denario=None, project_dir=Path(tmp), policy=ExecutionPolicy())
    rt.notes["__ctx__"] = ctx
    orch = Orchestrator(
        registry=registry,
        context=ctx,
        runtime=rt,
        limits=RunLimits(max_parallel=1),
        budget=Budget(),
    )
    orch.plan = plan
    ctx.plan = plan.to_dict()
    # 规划已经"发生"过了（计划就在手上），把 plan 节点标成完成，
    # 否则主循环会把它当就绪节点再跑一次 Planner —— 那是 D9 缺陷。
    orch._mark_planning_done(plan)
    return orch, ctx


# --------------------------------------------------------------------------
# 测试
# --------------------------------------------------------------------------

RESULTS: list[tuple[str, bool, str]] = []


def case(name: str):
    def deco(fn):
        try:
            detail = fn() or ""
            RESULTS.append((name, True, str(detail)))
        except Exception as exc:
            RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
            print(f"\n!!! {name} 失败")
            traceback.print_exc()
        return fn

    return deco


# --- 状态机 ----------------------------------------------------------------


@case("状态机：非法转换被拒绝")
def t_status_illegal():
    # PENDING 不能直接到 RUNNING（必须先 READY）
    try:
        check_run_transition(RunStatus.PENDING, RunStatus.RUNNING)
    except IllegalTransitionError:
        pass  # 正是期望的结果：非法转换被拒
    else:
        raise AssertionError("PENDING → RUNNING 应被拒绝")
    # 终态没有出边
    for terminal in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED):
        try:
            check_run_transition(terminal, RunStatus.RUNNING)
        except IllegalTransitionError:
            pass  # 正是期望的结果：终态不可离开
        else:
            raise AssertionError(f"{terminal} 是终态，不应能转到 RUNNING")
    # WAITING_APPROVAL 不能跳到 COMPLETED（必须经过 RUNNING）
    try:
        check_step_transition(StepStatus.WAITING_APPROVAL, StepStatus.COMPLETED)
    except IllegalTransitionError:
        pass  # 正是期望的结果：审批后必须回到 RUNNING 再完成
    else:
        raise AssertionError("WAITING_APPROVAL → COMPLETED 应被拒绝")
    # 合法路径可用
    check_run_transition(RunStatus.PENDING, RunStatus.READY)
    check_run_transition(RunStatus.READY, RunStatus.RUNNING)
    check_step_transition(StepStatus.PENDING, StepStatus.READY)
    check_step_transition(StepStatus.READY, StepStatus.RUNNING)
    check_step_transition(StepStatus.RUNNING, StepStatus.COMPLETED)
    return "非法转换被拒、合法路径通过"


# --- DAG 校验 --------------------------------------------------------------


@case("计划校验：循环依赖被拒绝")
def t_cycle():
    plan = TaskPlan(
        nodes=[
            PlanNode(id="a", kind="agent", agent_id="x", depends_on=["b"]),
            PlanNode(id="b", kind="agent", agent_id="x", depends_on=["a"]),
        ]
    )
    try:
        plan.validate()
    except SchemaError as exc:
        assert "feedback" in str(exc), (
            f"循环依赖的错误信息应提示用 feedback 表达回环，实际: {exc}"
        )
        return "循环被拒且错误信息指向 feedback 机制"
    raise AssertionError("循环依赖没有被拒绝")


@case("计划校验：幽灵依赖被拒绝")
def t_ghost_dep():
    plan = TaskPlan(
        nodes=[PlanNode(id="a", kind="agent", agent_id="x", depends_on=["nope"])]
    )
    try:
        plan.validate()
    except SchemaError:
        return "指向不存在节点的依赖被拒绝"
    raise AssertionError("幽灵依赖没有被拒绝")


@case("计划校验：未注册的 agent_id 被拒绝")
def t_unknown_agent():
    reg = AgentRegistry()
    reg.register(make_stub("known"))
    plan = TaskPlan(  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用
        nodes=[PlanNode(id="a", kind="agent", agent_id="does_not_exist")]
    )
    try:
        reg.validate_agent_ids(["does_not_exist"])
    except Exception:
        return "未注册的 agent_id 被拒绝"
    raise AssertionError("未注册的 agent_id 没有被拒绝")


@case("DAG：SKIPPED 满足依赖，FAILED 不满足")
def t_dag_semantics():
    from researchflow.core import dag

    plan = TaskPlan(
        nodes=[
            PlanNode(id="a", kind="agent", agent_id="x"),
            # b 依赖一个 SKIPPED 节点
            PlanNode(id="b", kind="agent", agent_id="x", depends_on=["a"]),
            # c 依赖一个 FAILED 节点
            PlanNode(id="c", kind="agent", agent_id="x", depends_on=["d"]),
            PlanNode(id="d", kind="agent", agent_id="x"),
        ]
    )
    a, b, c, d = plan.nodes
    a.status = StepStatus.SKIPPED.value
    d.status = StepStatus.FAILED.value

    assert dag.dependencies_satisfied(b, plan) is True, (
        "SKIPPED 应视为满足依赖——跳过不等于阻断下游"
    )
    assert dag.dependencies_satisfied(c, plan) is False, (
        "FAILED 不应满足依赖——否则下游会拿着不存在的结果继续跑"
    )

    # 混合情况：一个满足、一个失败 → 不满足
    plan.nodes.append(
        PlanNode(id="e", kind="agent", agent_id="x", depends_on=["a", "d"])
    )
    assert dag.dependencies_satisfied(plan.nodes[4], plan) is False, (
        "只要有一个上游失败，依赖就不满足"
    )
    return "SKIPPED 放行下游；FAILED 阻断下游；混合时以失败为准"


@case("DAG：并行层推导正确")
def t_layers():
    from researchflow.core import dag

    plan = TaskPlan(
        nodes=[
            PlanNode(id="a", kind="agent", agent_id="x"),
            PlanNode(id="b", kind="agent", agent_id="x", depends_on=["a"]),
            PlanNode(id="c", kind="agent", agent_id="x", depends_on=["a"]),
            PlanNode(id="d", kind="agent", agent_id="x", depends_on=["b", "c"]),
        ]
    )
    layers = dag.topological_layers(plan)
    assert layers[0] == ["a"], layers
    assert sorted(layers[1]) == ["b", "c"], f"b 与 c 应并行，实际 {layers}"
    assert layers[2] == ["d"], layers
    return f"层: {layers}"


# --- 顺序与并行 ------------------------------------------------------------


@case("Sequential：依赖顺序被执行")
def t_sequential():
    reg = AgentRegistry()
    for aid in ("a", "b", "c"):
        reg.register(make_stub(aid))
    orch, ctx = build(
        [("n1", "a", []), ("n2", "b", ["n1"]), ("n3", "c", ["n2"])],
        registry=reg,
    )
    res = orch.run()
    assert res.status == "completed", f"状态应为 completed，实际 {res.status}（{res.reason}）"
    assert res.n_steps_run == 3, res.n_steps_run
    # 事件流里 step_started 的顺序必须是 n1, n2, n3。
    # 注意 step_id 是 Event 的顶层字段，不在 data 里。
    started = [e.step_id for e in ctx.events if e.kind == "step_started"]
    assert started == ["n1", "n2", "n3"], f"执行顺序错误: {started}"
    return f"顺序 {started}"


@case("Parallel：无依赖节点真并行")
def t_parallel():
    reg = AgentRegistry()
    for aid in ("root", "p1", "p2", "p3"):
        # 每个并行节点睡 0.3s；串行要 0.9s，并行应显著更快
        reg.register(make_stub(aid, seconds=0.3))
    orch, ctx = build(
        [
            ("root_node", "root", []),
            ("a", "p1", ["root_node"]),
            ("b", "p2", ["root_node"]),
            ("c", "p3", ["root_node"]),
        ],
        registry=reg,
        limits=RunLimits(max_parallel=4),
    )
    import time as _t

    t0 = _t.time()
    res = orch.run()
    elapsed = _t.time() - t0
    assert res.status == "completed", res.reason
    assert res.n_steps_run == 4, res.n_steps_run
    # 4 个节点各 0.3s。串行 ≥1.2s；并行应 < 0.9s。
    # 用宽松阈值避免机器负载导致假失败，但足以区分串并行。
    assert elapsed < 0.9, (
        f"耗时 {elapsed:.2f}s，看起来是串行执行的（4×0.3=1.2s）；"
        f"max_parallel=4 时应在 0.4s 左右"
    )
    parallel_events = [e for e in ctx.events if e.data.get("parallel")]
    assert parallel_events, "没有发出并行执行事件"
    return f"4 节点耗时 {elapsed:.2f}s（串行需 ≥1.2s），发生 {len(parallel_events)} 次并行派发"


@case("Parallel：max_parallel=1 时退化为串行")
def t_parallel_off():
    reg = AgentRegistry()
    for aid in ("root", "p1", "p2"):
        reg.register(make_stub(aid, seconds=0.25))
    orch, ctx = build(
        [
            ("root_node", "root", []),
            ("a", "p1", ["root_node"]),
            ("b", "p2", ["root_node"]),
        ],
        registry=reg,
        limits=RunLimits(max_parallel=1),
    )
    import time as _t

    t0 = _t.time()
    res = orch.run()
    elapsed = _t.time() - t0
    assert res.status == "completed", res.reason
    assert elapsed >= 0.7, f"max_parallel=1 时耗时 {elapsed:.2f}s，太短，可能没串行"
    assert not [e for e in ctx.events if e.data.get("parallel")], "串行模式不应发并行事件"
    return f"耗时 {elapsed:.2f}s（3×0.25=0.75s）"


# --- 条件与跳过 ------------------------------------------------------------


@case("Conditional：条件为假时下游被跳过")
def t_conditional_false():
    reg = AgentRegistry()
    reg.register(make_stub("cond"))
    reg.register(make_stub("worker"))
    orch, ctx = build(
        [
            ("check", None, [], "condition"),
            ("work", "worker", ["check"]),
        ],
        registry=reg,
        requirement="无数据",
    )
    # 显式把 condition 字段设为 has_data，而上下文中没有 artifacts → False
    orch.plan.node("check").condition = "has_data"
    res = orch.run()
    assert res.n_steps_skipped == 1, f"应跳过 1 个节点，实际 {res.n_steps_skipped}"
    assert orch.plan.node("work").status == "skipped", orch.plan.node("work").status
    skipped = [e for e in ctx.events if e.kind == "step_skipped"]
    assert skipped, "没有发跳过事件"
    assert skipped[0].data.get("reason"), "跳过事件必须带原因"
    return f"work 被跳过，原因: {skipped[0].data['reason']}"


@case("Conditional：条件为真时下游执行")
def t_conditional_true():
    reg = AgentRegistry()
    reg.register(make_stub("cond"))
    reg.register(make_stub("worker", artifacts={"results": "有结果"}))
    orch, ctx = build(
        [("check", None, [], "condition"), ("work", "worker", ["check"])],
        registry=reg,
    )
    orch.plan.node("check").condition = "always"
    res = orch.run()
    assert res.n_steps_run == 1, f"应执行 1 个节点，实际 {res.n_steps_run}"
    assert orch.plan.node("work").status == "completed"
    return "条件为真时正常执行"


@case("Conditional：未知条件名判为失败而非静默跳过")
def t_unknown_condition():
    reg = AgentRegistry()
    reg.register(make_stub("worker"))
    orch, ctx = build(
        [("check", None, [], "condition"), ("work", "worker", ["check"])],
        registry=reg,
    )
    orch.plan.node("check").condition = "typo_condition"
    res = orch.run()  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用
    assert orch.plan.node("check").status == "failed", (
        f"未知条件应判失败，实际 {orch.plan.node('check').status}"
        "——静默跳过会让'条件写错'表现成'节点莫名不跑'"
    )
    assert any("typo_condition" in e.get("error", "") for e in ctx.errors), ctx.errors
    return "未知条件名 → 节点失败 + 记录错误（不静默跳过）"


# --- 重试 ------------------------------------------------------------------


@case("Retry：前两次失败后成功")
def t_retry_then_success():
    reg = AgentRegistry()
    reg.register(make_stub("flaky", fail_times=2))
    orch, ctx = build([("n1", "flaky", [])], registry=reg,
                      limits=RunLimits(max_attempts_per_step=3))
    # 桩的 max_retries=0，但引擎的 _invoke 按 spec.max_retries 决定尝试次数。
    # 这里把 limits 的重试上限用 spec 表达更真实，所以改 spec。
    orch.registry.get("flaky").max_retries = 2
    res = orch.run()
    assert res.status == "completed", f"应在重试后成功，实际 {res.status}: {res.reason}"
    retries = [e for e in ctx.events if e.kind == "step_retry"]
    assert len(retries) == 2, f"应有 2 次重试事件，实际 {len(retries)}"
    return f"重试 {len(retries)} 次后成功"


@case("Retry：重试耗尽后节点失败，下游被阻断")
def t_retry_exhausted():
    reg = AgentRegistry()
    reg.register(make_stub("always_fails", ok=False, fail_times=99))
    reg.register(make_stub("downstream"))
    orch, ctx = build(
        [("n1", "always_fails", []), ("n2", "downstream", ["n1"])],
        registry=reg,
    )
    orch.registry.get("always_fails").max_retries = 1
    res = orch.run()
    assert res.status == "failed", f"应失败，实际 {res.status}"
    assert orch.plan.node("n1").status == "failed"
    assert orch.plan.node("n2").status == "pending", (
        f"下游不应执行，实际 {orch.plan.node('n2').status}"
    )
    assert res.n_steps_failed == 1, res.n_steps_failed
    return "失败节点阻断下游，且未被误标为完成"


# --- 返工回环 --------------------------------------------------------------


@case("Feedback Loop：审核 revise 触发返工且受上限约束")
def t_feedback_loop():
    reg = AgentRegistry()
    reg.register(make_stub("producer", artifacts={"results": "第一版"}))
    reg.register(make_stub("checker", verdict="revise"))
    orch, ctx = build(
        [("prod", "producer", []), ("rev", "checker", ["prod"])],
        registry=reg,
        feedback=[
            FeedbackRule(
                from_node="rev", to_node="prod", max_iterations=2,
                on_verdicts=["revise"],
            )
        ],
        limits=RunLimits(max_rounds=50),
    )
    res = orch.run()
    loops = [e for e in ctx.events if e.kind == "feedback_loop"]
    triggered = [e for e in loops if not e.data.get("exhausted")]
    exhausted = [e for e in loops if e.data.get("exhausted")]

    assert len(triggered) == 2, f"应返工 2 次（上限），实际 {len(triggered)}: {loops}"
    assert len(exhausted) == 1, f"应发 1 次上限耗尽事件，实际 {len(exhausted)}"
    assert res.feedback_iterations.get("rev") == 2, res.feedback_iterations
    prod_calls = reg.get("producer")  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用
    return f"返工 {len(triggered)} 次后达上限并停止（未无限循环）"


@case("Feedback Loop：审核 pass 不触发返工")
def t_feedback_pass():
    reg = AgentRegistry()
    reg.register(make_stub("producer", artifacts={"results": "好结果"}))
    reg.register(make_stub("checker", verdict="pass"))
    orch, ctx = build(
        [("prod", "producer", []), ("rev", "checker", ["prod"])],
        registry=reg,
        feedback=[
            FeedbackRule(from_node="rev", to_node="prod", max_iterations=2,
                         on_verdicts=["revise", "fail"])
        ],
    )
    res = orch.run()
    loops = [e for e in ctx.events if e.kind == "feedback_loop" and not e.data.get("exhausted")]
    assert not loops, f"pass 不应触发返工，实际 {loops}"
    assert res.status == "completed", res.reason
    return "pass 未触发返工"


@case("Feedback Loop：返工不会造成依赖环")
def t_feedback_no_cycle():
    # 这是设计上的关键保证：返工用 FeedbackRule 表达，
    # **不进入 depends_on**，所以拓扑排序永远不会因返工而出现环。
    reg = AgentRegistry()
    reg.register(make_stub("a"))
    reg.register(make_stub("b", verdict="revise"))
    orch, ctx = build(
        [("na", "a", []), ("nb", "b", ["na"])],
        registry=reg,
        feedback=[
            FeedbackRule(from_node="nb", to_node="na", max_iterations=3,
                         on_verdicts=["revise"])
        ],
        limits=RunLimits(max_rounds=40),
    )
    assert orch.plan.find_cycle() == [], "计划里不该有环"
    res = orch.run()
    assert orch.plan.find_cycle() == [], "返工后计划里仍不该有环"
    assert res.feedback_iterations.get("nb") == 3, res.feedback_iterations
    return "3 次返工后计划仍无环（feedback 与 depends_on 严格分离）"


# --- 终止条件 --------------------------------------------------------------


@case("终止：max_rounds 上限触发")
def t_max_rounds():
    reg = AgentRegistry()
    reg.register(make_stub("p", artifacts={"x": 1}))
    reg.register(make_stub("r", verdict="revise"))
    orch, ctx = build(
        [("np", "p", []), ("nr", "r", ["np"])],
        registry=reg,
        # max_iterations 很大，靠 max_rounds 兜住
        feedback=[FeedbackRule(from_node="nr", to_node="np", max_iterations=999,
                               on_verdicts=["revise"])],
        limits=RunLimits(max_rounds=5),
    )
    res = orch.run()
    assert res.rounds <= 6, f"轮数 {res.rounds} 超过 max_rounds=5 太多"
    assert res.status == "failed", f"应因触顶失败，实际 {res.status}"
    assert "max_rounds" in res.reason, res.reason
    return f"{res.rounds} 轮后因 max_rounds 终止（未死循环）"


@case("终止：取消请求生效")
def t_cancel():
    reg = AgentRegistry()
    reg.register(make_stub("slow", seconds=0.6))
    reg.register(make_stub("after"))
    orch, ctx = build(
        [("n1", "slow", []), ("n2", "after", ["n1"])],
        registry=reg,
    )

    import threading as _th

    _th.Timer(0.1, lambda: orch.cancel("测试取消")).start()
    res = orch.run()
    assert res.status == "cancelled", f"应被取消，实际 {res.status}: {res.reason}"
    assert orch.plan.node("n2").status == "pending", "取消后不应再执行后续节点"
    term = [e for e in ctx.events if e.kind == "terminated"]
    assert term, "没有发取消事件"
    return "取消后停止推进，未执行后续节点"


@case("终止：Token 预算耗尽即停")
def t_budget_tokens():
    reg = AgentRegistry()

    def costly(inp, runtime):
        ctx = runtime.notes["__ctx__"]
        ctx.record_llm_call(
            role="default", model="m", input_tokens=600, output_tokens=600
        )
        return AgentOutput(ok=True, summary="烧了 1200 token")

    spec = make_stub("burner")
    spec.execution_handler = costly
    reg.register(spec)
    reg.register(make_stub("next"))

    orch, ctx = build(
        [("n1", "burner", []), ("n2", "next", ["n1"])],
        registry=reg,
        budget=Budget(max_tokens=1000),
    )
    res = orch.run()
    assert res.budget["tokens_used"] >= 1000, res.budget
    assert res.status == "failed", f"超预算应终止，实际 {res.status}"
    assert "budget" in res.reason, res.reason
    exceeded = [e for e in ctx.events if e.kind == "budget_exceeded"]
    assert exceeded, "没有发预算耗尽事件"
    return f"用掉 {res.budget['tokens_used']} token 后终止（上限 1000）"


@case("终止：代码执行失败累计到 nfails 即中止")
def t_code_failures():
    """三个**互不依赖**的 engineer 节点全部失败，应累计到上限即中止。

    刻意让它们无依赖关系：若串成 e1→e2→e3，e1 失败就会阻断 e2/e3，
    只会产生 1 次失败，测不到"累计"这个行为——第一版测试正是这么写的，
    于是它报"代码失败计数 1，应 ≥2"。这个坑值得留在注释里。
    """
    reg = AgentRegistry()
    reg.register(make_stub("engineer", ok=False, fail_times=99))
    orch, ctx = build(
        [
            ("e1", "engineer", []),
            ("e2", "engineer", []),
            ("e3", "engineer", []),
        ],
        registry=reg,
        limits=RunLimits(max_code_failures=2, max_rounds=50, max_parallel=1),
    )
    res = orch.run()
    assert res.code_failures >= 2, f"代码失败计数 {res.code_failures}，应 ≥2"
    assert res.status == "failed", res.status
    assert "max_code_failures" in res.reason, res.reason
    return f"累计 {res.code_failures} 次代码失败后中止"


@case("终止：非代码 Agent 的失败不计入 nfails")
def t_nfails_scope():
    """论文 II B 2 的 nfails 只指代码执行失败。这里验证这个口径。"""
    reg = AgentRegistry()
    reg.register(make_stub("literature", ok=False, fail_times=99))
    reg.register(make_stub("writer", ok=False, fail_times=99))
    orch, ctx = build(
        [("l", "literature", []), ("w", "writer", ["l"])],
        registry=reg,
        limits=RunLimits(max_code_failures=1, max_rounds=50),
    )
    res = orch.run()
    assert res.code_failures == 0, (
        f"literature/writer 的失败被算进了代码失败计数（{res.code_failures}）"
        "——nfails 只指代码执行失败"
    )
    return "literature/writer 失败不计入 code_failures"


# --- 人工确认 --------------------------------------------------------------


@case("HITL：无人值守模式下审批节点自动通过")
def t_hitl_auto():
    reg = AgentRegistry()
    reg.register(make_stub("worker"))
    orch, ctx = build(
        [("approve", None, [], "human_approval"), ("work", "worker", ["approve"])],
        registry=reg,
    )
    res = orch.run(approve_all=True)
    assert res.status == "completed", res.reason
    assert orch.plan.node("approve").status == "completed"
    return "审批节点自动通过，下游正常执行"


@case("HITL：审批超时视为未通过（不是通过）")
def t_hitl_timeout():
    reg = AgentRegistry()
    reg.register(make_stub("worker"))
    orch, ctx = build(
        [("approve", None, [], "human_approval"), ("work", "worker", ["approve"])],
        registry=reg,
        limits=RunLimits(approval_timeout=0.3),
    )
    import time as _t

    t0 = _t.time()
    res = orch.run(approve_all=False)  # 不自动批准  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用
    elapsed = _t.time() - t0
    assert elapsed < 5, f"等待了 {elapsed:.1f}s，超时没生效"
    assert orch.plan.node("approve").status == "skipped", (
        f"超时应跳过，实际 {orch.plan.node('approve').status}"
    )
    resolved = [e for e in ctx.events if e.kind == "approval_resolved"]
    assert resolved and resolved[0].data.get("timeout") is True, resolved
    return f"{elapsed:.2f}s 后超时，节点跳过且标记 timeout=True"


# --- 上下文隔离 ------------------------------------------------------------


@case("上下文：Agent 只拿到自己声明的输入键")
def t_input_isolation():
    reg = AgentRegistry()
    captured: dict = {}

    def spy(inp: AgentInput, runtime):
        captured.update(inp.payload)
        return AgentOutput(ok=True, summary="ok")

    spec = make_stub("spy", input_keys=["results"])
    spec.execution_handler = spy
    reg.register(spec)
    reg.register(make_stub("producer", artifacts={"results": "R", "secret": "S"}))

    orch, ctx = build(
        [("p", "producer", []), ("s", "spy", ["p"])],
        registry=reg,
    )
    res = orch.run()
    assert res.status == "completed", res.reason
    assert captured.get("results") == "R", f"spy 应拿到 results，实际 {captured}"
    assert "secret" not in captured, (
        f"spy 拿到了未声明的键 {captured.keys()}——输入应按 input_schema 裁剪"
    )
    return f"spy 只收到 {sorted(captured)}"


@case("上下文：未解析的输入键被显式标记而非静默丢弃")
def t_unresolved_keys():
    ctx = TaskContext(run_id="x", requirement="R")
    ctx.artifacts["present"] = 1
    out = ctx.payload_for(["requirement", "artifact:present", "artifact:missing"])
    assert out.get("requirement") == "R"
    assert out.get("present") == 1
    un = out.get("__unresolved__")
    assert un, f"缺失的键应出现在 __unresolved__，实际 {out}"
    assert any("missing" in str(u) for u in un), un
    return f"缺失键被显式记录: {un}"


# --- 预算与成本 ------------------------------------------------------------


@case("预算：未计价调用不产生虚假成本")
def t_unpriced_cost():
    b = Budget(max_cost_usd=10.0, max_tokens=None)
    b.add_call(model="mystery-model", input_tokens=10000, output_tokens=5000)
    assert b.cost_used == 0.0, b.cost_used
    assert b.unpriced_calls == 1
    assert b.to_dict()["cost_complete"] is False
    assert b.exceeded() is None, "成本未知时不应误判为超预算"
    return "成本未知 → 0 且标记 cost_complete=False，不触发误判"


@case("预算：已配置价格时成本准确")
def t_priced_cost():
    b = Budget()
    b.set_price("m", 2.0, 8.0)
    b.add_call(model="m", input_tokens=1_000_000, output_tokens=500_000)
    assert abs(b.cost_used - 6.0) < 1e-9, b.cost_used  # 2*1 + 8*0.5
    assert b.to_dict()["cost_complete"] is True
    assert b.tokens_used == 1_500_000
    return f"成本 {b.cost_used} USD（2/1M 输入、8/1M 输出）"


# --- 事件流 ----------------------------------------------------------------


@case("事件流：seq 单调递增，支持断点续传")
def t_event_seq():
    reg = AgentRegistry()
    reg.register(make_stub("a"))
    orch, ctx = build([("n1", "a", [])], registry=reg)
    orch.run()
    seqs = [e.seq for e in ctx.events]
    assert seqs == sorted(seqs), "seq 必须单调递增"
    assert len(set(seqs)) == len(seqs), "seq 不能重复"
    mid = seqs[len(seqs) // 2]
    after = ctx.events_after(mid)
    assert all(e.seq > mid for e in after), "events_after 应只返回更新的"
    assert len(after) == len(seqs) - seqs.index(mid) - 1
    return f"{len(seqs)} 个事件，seq 单调；events_after({mid}) 返回 {len(after)} 条"


@case("事件流：事件载荷被深拷贝（嵌套对象也不能污染历史）")
def t_event_immutable():
    ctx = TaskContext(run_id="x")
    # 顶层可变
    payload = {"a": 1}
    e1 = ctx.emit("custom", message="m", **payload)
    payload["a"] = 999
    assert e1.data.get("a") == 1, "顶层字段被后续修改污染"

    # **嵌套**可变 —— 这是真正的风险点：**payload 只隔离顶层，
    # 嵌套的 dict/list 仍是共享引用，改它会静默改掉已发的历史事件。
    nested = {"plan": {"nodes": ["a"]}, "items": [1, 2]}
    e2 = ctx.emit("custom2", message="m", blob=nested)
    nested["plan"]["nodes"].append("b")
    nested["items"].append(3)
    assert e2.data["blob"]["plan"]["nodes"] == ["a"], (
        f"嵌套 dict 被污染: {e2.data['blob']['plan']['nodes']}"
        "——SSE 断线重连后的历史回放会与首次推送不一致"
    )
    assert e2.data["blob"]["items"] == [1, 2], (
        f"嵌套 list 被污染: {e2.data['blob']['items']}"
    )

    # 不可拷贝的对象应原样保留，而不是让 emit 抛异常
    from pathlib import Path as _P

    e3 = ctx.emit("custom3", message="m", path=_P("/tmp/x"))
    assert e3.data.get("path") is not None, "Path 对象应原样保留"
    return "顶层与嵌套可变对象均已隔离；Path 等对象原样保留"


# --- 状态机集成 ------------------------------------------------------------


@case("集成：失败节点存在时整体状态为 failed 而非 completed")
def t_final_status():
    reg = AgentRegistry()
    reg.register(make_stub("bad", ok=False, fail_times=99))
    reg.register(make_stub("good", artifacts={"r": 1}))
    orch, ctx = build(
        [("b", "bad", []), ("g", "good", [])],
        registry=reg,
    )
    res = orch.run()
    assert res.status == "failed", (
        f"有节点失败时整体不能报 completed，实际 {res.status}"
    )
    assert res.n_steps_run == 1 and res.n_steps_failed == 1, (
        res.n_steps_run, res.n_steps_failed
    )
    return "1 成功 1 失败 → 整体 failed，计数正确"


@case("默认模板：10 个节点离线全跑通，两阶段用 payload.stage 区分")
def t_default_template_offline():
    """跑**真实的默认工作流模板**（不是测试里手搭的图），全部用桩 Agent。

    ## 为什么需要这个用例

    前面 32 项测的都是"我手搭的图 + 桩 Agent"，验证的是引擎机制。
    但没有一项跑过 ``default_research_workflow()`` 这个**真正会被执行**的
    10 节点模板 —— 那个模板错了，引擎再对也没用。

    这个覆盖缺口是有代价的：真实端到端跑失败了好几次，
    每次都靠花几十分钟调模型才发现模板/计划有问题。
    桩跑一遍只要零点几秒，能在提交前就拦住同类问题。

    ## 顺带验证最容易错的一件事

    Researcher 在模板里出现**两次**（``researcher`` stage=idea 与
    ``methods`` stage=methods），它们必须拿到**不同的** ``stage``。
    这正是 D4a 缺陷的现场：``parse_planner_output`` 不产出 payload，
    导致两个节点都走 idea 分支、方案那一步又生成了一遍研究想法，
    而且阶段顺序约束因为匹配不到节点而完全失效。

    所以要断言：两个节点的 ``payload["stage"]`` 都被 handler **真的收到了**，
    且取值不同。
    """
    from researchflow.orchestrator.workflows import (
        check_ordering,
        default_research_workflow,
    )

    plan = default_research_workflow()

    # --- 模板本身先自查 ---
    plan.validate()
    violations = check_ordering(plan)
    assert not violations, f"默认模板自己就违反阶段顺序约束: {violations}"

    # --- 用桩 Agent 跑一遍 ---
    reg = AgentRegistry()
    seen_stages: list[tuple[str, str]] = []  # (step_id, stage)

    def staged_handler(agent_id: str):
        def handler(inp: AgentInput, runtime: AgentRuntime) -> AgentOutput:
            seen_stages.append((inp.step_id, str(inp.payload.get("stage") or "")))
            return AgentOutput(
                ok=True,
                summary=f"{agent_id} 完成",
                artifacts={f"art_{agent_id}": 1},
                usage={"agent_id": agent_id},
            )

        return handler

    for agent_id in ("planner", "researcher", "literature", "engineer",
                     "analyst", "reviewer", "writer"):
        spec = make_stub(agent_id)
        # 换成会记录 stage 的 handler（make_stub 的桩不记）
        spec.execution_handler = staged_handler(agent_id)
        reg.register(spec)

    # 桩 Agent 都成功；条件节点按 artifacts 判定（全都有产物 → 条件为真）
    orch, ctx = build_template_orch(plan, reg)
    res = orch.run()

    assert res.status == "completed", (
        f"默认模板离线跑应为 completed，实际 {res.status}：{res.reason}\n"
        f"事件：{[ (e.seq, e.kind, e.message) for e in ctx.events[-6:] ]}"
    )

    # --- 两个 researcher 节点的 stage 必须不同且都非空 ---
    rs = [s for s in seen_stages if s[0] in ("researcher", "methods")]
    assert len(rs) == 2, f"researcher 应执行两次（idea + methods），实际 {rs}"
    stages = [s for _, s in rs]
    assert all(stages), (
        f"payload.stage 没传到 handler：{rs} —— "
        "这正是 D4a：两个节点都会走 idea 分支"
    )
    assert len(set(stages)) == 2, (
        f"两个 researcher 阶段的 stage 相同（{rs}）—— "
        "方案那一步会退化成再生成一遍研究想法"
    )

    # --- 依赖顺序：idea 必须先于 literature，literature 先于 methods ---
    order = [e.step_id for e in ctx.events if e.kind == "step_started"]
    assert order.index("researcher") < order.index("literature") < order.index("methods"), (
        f"执行顺序违反上游要求: {order}"
    )
    return (
        f"{len(plan.nodes)} 节点全部执行，顺序 {order}，"
        f"researcher 两阶段 stage={stages}"
    )


@case("默认模板：返工规则真的挂在 reviewer → analyst 上")
def t_default_template_feedback():
    """审稿给 revise 时，返工必须回到 analyst，且受 max_iterations 约束。

    这条单独测，因为模板里的 ``FeedbackRule`` 写错了不会报错 ——
    只会表现为"审稿说不通过，然后就结束了"，任务照样报 completed。
    那种失败是**静默**的，只能靠断言挡住。
    """
    from researchflow.orchestrator.workflows import default_research_workflow

    plan = default_research_workflow()
    assert plan.feedback, "默认模板应有返工规则"
    rule = plan.feedback[0]
    assert rule.from_node == "reviewer", (
        f"返工应由 reviewer 触发，实际 from_node={rule.from_node!r}"
    )
    assert rule.to_node, "返工必须有目标节点"

    # 返工目标必须是 reviewer 的上游（否则返工到的地方根本影响不到审稿结论）
    reviewer = plan.node("reviewer")
    assert reviewer is not None, "模板里没有 reviewer 节点"
    assert rule.to_node in reviewer.depends_on, (
        f"返工目标 {rule.to_node!r} 不在 reviewer 的上游 {reviewer.depends_on} 里 —— "
        "返工跑到无关节点上，改完了审稿结论也不会变"
    )

    assert rule.max_iterations >= 1, "max_iterations 至少为 1，否则返工等于禁用"
    assert rule.on_verdicts, "没有触发条件的话返工永远不触发"
    assert "revise" in rule.on_verdicts, (
        f"审稿给 revise（要求修改）时必须触发返工，实际 on_verdicts={rule.on_verdicts}"
    )
    return (
        f"{rule.from_node}→{rule.to_node}，最多 {rule.max_iterations} 次，"
        f"触发结论 {rule.on_verdicts}"
    )


@case("返工：真实 Agent 的返工路径（结论只走产物，不走 ctx.record_review）")
def t_feedback_via_artifacts():
    """审核结论只经 ``AgentOutput.artifacts`` 传递时，返工也必须触发。

    ## 为什么必须有这一条

    前面 3 个 Feedback Loop 用例用的是 ``make_stub(verdict=...)``，
    而那个桩**偷偷**调了 ``ctx.record_review()``：

    ```python
    if verdict and runtime.notes.get("__ctx__") is not None:
        ctx = runtime.notes["__ctx__"]
        ctx.record_review(inp.step_id, ReviewVerdict(...))
    ```

    ``runtime.notes["__ctx__"]`` 是**测试专用后门** —— 真实 Agent 根本不知道
    这个键，也无法访问 ``TaskContext``（``AgentRuntime`` 刻意不含它，
    见 `core/runtime.py`）。真实 Reviewer 只能通过产物交出结论。

    于是出现了一个**两边都不报错**的断裂：测试全绿，真实链路里
    ``ctx.reviews`` 永远是空的，``_apply_review`` 每次都提前 ``continue``，
    **返工从未触发**。

    实测证据：run ``run-1b4c26f08919`` 的审核结论是 ``revise``，
    模板返工规则 ``on_verdicts=['revise','fail']`` 明确包含它，
    但事件流里没有任何 feedback 事件。

    ## 这条用例的做法

    桩 Agent **只**把结论放进 ``artifacts["verdict"]``，绝不碰
    ``runtime.notes``。如果引擎不自己从产物里读，这条就红。
    """
    from researchflow.core.types import ReviewIssue, ReviewVerdict

    reg = AgentRegistry()

    # 被审核的节点
    reg.register(make_stub("worker", artifacts={"doc": "v1"}))

    # 审核节点：**故意不用后门**，只通过产物交出结论
    def review_handler(inp: AgentInput, runtime: AgentRuntime) -> AgentOutput:
        return AgentOutput(
            ok=True,
            summary="审核结论: revise",
            artifacts={
                "verdict": ReviewVerdict(
                    verdict="revise",
                    issues=[ReviewIssue(severity="major", description="结论缺证据")],
                    suggested_actions=["补上定量对照"],
                ).to_dict()
            },
        )

    spec = make_stub("checker")
    spec.execution_handler = review_handler
    reg.register(spec)

    orch, ctx = build(
        [("w", "worker", []), ("c", "checker", ["w"])],
        registry=reg,
        feedback=[
            FeedbackRule(
                from_node="c",
                to_node="w",
                max_iterations=1,
                on_verdicts=["revise", "fail"],
            )
        ],
    )
    res = orch.run()

    # 断言的要点：不是"运行成功"，而是**返工真的发生过**
    loop_events = [e for e in ctx.events if e.kind == "feedback_loop"]
    assert loop_events, (
        "审核给了 revise，返工却没有触发 —— "
        "检查引擎是否从 AgentOutput.artifacts 里读审核结论"
        "（ctx.reviews 只有测试桩会写）"
    )
    # 状态是 **failed** 而不是 completed：这里 max_iterations=1，返工真的
    # 改过一轮，而审核结论仍然是 revise —— 即"改过了但问题还在"。
    # 任务书第 4 节要求这种情况标记质量验收未通过、不得放行。
    # 早期版本在这里断言 completed，等于把"放行一个审核没过的报告"
    # 写成了预期行为。
    assert res.status == "failed", f"{res.status}: {res.reason}"
    assert "质量验收未通过" in res.reason, res.reason
    assert res.quality_gate["passed"] is False, res.quality_gate

    # 注意区分两种 feedback_loop 事件，它们都是**有价值**的通知：
    #   * ``exhausted`` 未置位 → 真的触发了返工
    #   * ``exhausted=True``   → 已达上限，明确告知"不再回环"
    # 一开始我把两者都算作"回环次数"，于是 max_iterations=1 看起来回环了 2 次 ——
    # 那是**断言写错**，不是引擎错。返工的实际次数看 reset 事件。
    actual_loops = [e for e in loop_events if not e.data.get("exhausted")]
    exhausted = [e for e in loop_events if e.data.get("exhausted")]

    assert len(actual_loops) == 1, (
        f"max_iterations=1 应只返工 1 次，实际 {len(actual_loops)} 次"
    )
    assert exhausted, (
        "达到上限后必须**明确告知**用户不再回环；"
        "静默停止会让人以为还在重试"
    )

    # 返工必须重跑被审核的节点：worker 执行 2 次（原跑 + 1 次返工）
    starts = [e.step_id for e in ctx.events if e.kind == "step_started"]
    assert starts.count("w") == 2, (
        f"worker 应被执行 2 次（原跑 + 1 次返工），实际 {starts.count('w')} 次：{starts}"
    )
    assert starts.count("c") == 2, (
        f"审核节点也要重跑（否则下一轮不会重新审核），实际 {starts.count('c')} 次"
    )
    return (
        "仅凭产物传递结论也触发了返工；worker 执行 2 次，"
        "实际回环 1 次 + 上限通知 1 次"
    )


@case("集成：全跳过时整体为 completed（不是 failed）")
def t_all_skipped():
    reg = AgentRegistry()
    reg.register(make_stub("w"))
    orch, ctx = build(
        [("c", None, [], "condition"), ("w1", "w", ["c"])],
        registry=reg,
    )
    orch.plan.node("c").condition = "has_data"  # 无 artifacts → False
    res = orch.run()
    assert res.status == "completed", (
        f"全部跳过应算完成（这也是一个正常结果），实际 {res.status}: {res.reason}"
    )
    assert res.n_steps_skipped == 1
    return "条件为假导致全跳过时状态为 completed 并记录跳过数"


# --- 返工定位：按问题类型而非固定节点 --------------------------------------


def _btc_like_registry(*, target_agent: str = "", issue_agent: str = ""):
    """造一个"engineer → analyst → reviewer → writer"形状的注册表。

    这不是为了模拟 BTC 案例本身，而是因为**返工定位只在真实的
    engineer/analyst/writer 这些标准 Agent 名上才有意义** ——
    ``REWORK_PRIORITY`` 认的就是这些名字。
    """
    reg = AgentRegistry()
    reg.register(make_stub("engineer", artifacts={"metrics": {"velocity": 0.5}}))
    reg.register(make_stub("analyst", artifacts={"analysis": "残差无系统偏差"}))
    reviewer = make_stub("reviewer", verdict="revise")
    reg.register(reviewer)
    reg.register(make_stub("writer", artifacts={"report": "报告正文"}))
    return reg, target_agent, issue_agent


@case("返工定位：verdict 指明 engineer 时回到 engineer 而非固定目标")
def t_rework_target_by_verdict():
    """审核说"算错了"就必须回到 Engineer。

    改造前 FeedbackRule 只有一个固定 ``to_node``，于是"数值算错"和
    "报告抄错"都回退到同一个节点：Analyst 没有计算能力，只能再解释
    一遍错的结果，下一轮 Reviewer 大概率仍不通过，返工次数被白白耗尽，
    最后**放行一个错的报告**。返回的是 ``(节点, 依据)``，依据会进事件流。
    """
    from researchflow.orchestrator.engine import resolve_rework_target

    reg = AgentRegistry()
    reg.register(make_stub("engineer"))
    reg.register(make_stub("analyst"))
    reg.register(make_stub("writer"))
    plan = TaskPlan(
        nodes=[
            PlanNode(id="e", kind="agent", agent_id="engineer", title="算"),
            PlanNode(id="a", kind="agent", agent_id="analyst", title="析",
                     depends_on=["e"]),
            PlanNode(id="w", kind="agent", agent_id="writer", title="写",
                     depends_on=["a"]),
            PlanNode(id="r", kind="agent", agent_id="reviewer", title="审",
                     depends_on=["w"]),
        ],
        source="test",
    )
    rule = FeedbackRule(from_node="r", to_node="a", max_iterations=2,
                        on_verdicts=["revise"])
    node, why = resolve_rework_target(
        plan,
        rule,
        ReviewVerdict(verdict="revise", target_agent="engineer"),
        registry=reg,
    )
    assert node is not None and node.id == "e", f"应回到 engineer 节点 e，实际 {node}"
    assert "engineer" in why, why
    return f"回到 {node.id!r}（{why}）"


@case("返工定位：writer 的数值抄错时回到 writer 而不是 engineer")
def t_rework_target_writer():
    """报告抄错必须回到 Writer —— 否则真正的错误从未被修改。"""
    from researchflow.orchestrator.engine import resolve_rework_target

    reg = AgentRegistry()
    for name in ("engineer", "analyst", "writer"):
        reg.register(make_stub(name))
    plan = TaskPlan(
        nodes=[
            PlanNode(id="e", kind="agent", agent_id="engineer", title="算"),
            PlanNode(id="a", kind="agent", agent_id="analyst", title="析",
                     depends_on=["e"]),
            PlanNode(id="w", kind="agent", agent_id="writer", title="写",
                     depends_on=["a"]),
            PlanNode(id="r", kind="agent", agent_id="reviewer", title="审",
                     depends_on=["w"]),
        ],
        source="test",
    )
    rule = FeedbackRule(from_node="r", to_node="e", max_iterations=2,
                        on_verdicts=["revise"])
    node, why = resolve_rework_target(
        plan,
        rule,
        ReviewVerdict(verdict="revise", target_agent="writer"),
        registry=reg,
    )
    assert node is not None and node.id == "w", f"应回到 writer 节点 w，实际 {node}"
    return f"回到 {node.id!r}；固定目标本是 'e'，被 verdict 覆盖"


@case("返工定位：多个责任 Agent 时取最上游的那个")
def t_rework_target_upstream_first():
    """同时指向 engineer 与 writer 时取 engineer。

    上游错了，下游的返工是白做的：先修计算，再修报告。
    """
    from researchflow.orchestrator.engine import resolve_rework_target

    reg = AgentRegistry()
    for name in ("engineer", "analyst", "writer"):
        reg.register(make_stub(name))
    plan = TaskPlan(
        nodes=[
            PlanNode(id="e", kind="agent", agent_id="engineer", title="算"),
            PlanNode(id="a", kind="agent", agent_id="analyst", title="析",
                     depends_on=["e"]),
            PlanNode(id="w", kind="agent", agent_id="writer", title="写",
                     depends_on=["a"]),
            PlanNode(id="r", kind="agent", agent_id="reviewer", title="审",
                     depends_on=["w"]),
        ],
        source="test",
    )
    rule = FeedbackRule(from_node="r", to_node="a", max_iterations=2,
                        on_verdicts=["revise"])
    node, why = resolve_rework_target(
        plan,
        rule,
        ReviewVerdict(
            verdict="revise",
            target_agent="writer",
            issues=[
                ReviewIssue(severity="major", description="参数算错",
                            target_agent="engineer"),
                ReviewIssue(severity="major", description="报告抄错",
                            target_agent="writer"),
            ],
        ),
        registry=reg,
    )
    assert node is not None and node.id == "e", f"应回到最上游的 e，实际 {node}"
    return f"回到 {node.id!r}（两者都指明时按上游优先）"


@case("返工定位：规则目标是非标准 Agent 时沿用规则本身（保护既有行为）")
def t_rework_target_unknown_agent_falls_back():
    """自定义 agent 名（评测桩）不在优先级表里，必须沿用规则的目标。

    这一步不能省：初版改动漏了它，导致 4 个既有反馈回环用例直接挂掉 ——
    表现是"审核给了 revise，返工却完全没发生"，而且不报任何错。
    """
    from researchflow.orchestrator.engine import resolve_rework_target

    reg = AgentRegistry()
    reg.register(make_stub("producer"))
    reg.register(make_stub("checker"))
    plan = TaskPlan(
        nodes=[
            PlanNode(id="p", kind="agent", agent_id="producer", title="产"),
            PlanNode(id="c", kind="agent", agent_id="checker", title="检",
                     depends_on=["p"]),
        ],
        source="test",
    )
    rule = FeedbackRule(from_node="c", to_node="p", max_iterations=2,
                        on_verdicts=["revise"])
    node, why = resolve_rework_target(
        plan, rule, ReviewVerdict(verdict="revise"), registry=reg
    )
    assert node is not None and node.id == "p", f"应沿用规则的 'p'，实际 {node}"
    assert "非标准" in why or "沿用" in why, why
    return f"非标准 Agent 时沿用规则目标 {node.id!r}"


# --- 质量闸门：返工耗尽后不得放行 ------------------------------------------


@case("质量闸门：返工耗尽且审核仍不通过 → 状态为 failed")
def t_quality_gate_blocks_release():
    """任务书第 4 节：返工达上限后标"质量验收未通过"，**不得放行错误报告**。

    改造前的行为是"发一条 exhausted 事件，然后照常 completed"：
    用户看到绿色已完成，只有去翻事件流才知道审核没过。
    这是最危险的一类缺陷 —— 报告被当成已验收成果交付出去。
    """
    reg = AgentRegistry()
    reg.register(make_stub("producer", artifacts={"results": "结果"}))
    reg.register(make_stub("checker", verdict="revise"))
    orch, ctx = build(
        [("prod", "producer", []), ("rev", "checker", ["prod"])],
        registry=reg,
        # max_iterations=2 才会走到"上限用尽且问题依旧"：
        # 第 1 次返工真的修了一轮；第 2 次回环后发现审核仍不通过，
        # 此时再返工就是重复劳动，于是记为质量未通过。
        feedback=[FeedbackRule(from_node="rev", to_node="prod",
                               max_iterations=2, on_verdicts=["revise"])],
        limits=RunLimits(max_rounds=20),
    )
    res = orch.run()
    assert res.status == "failed", (
        f"返工耗尽且审核未通过时必须 failed，实际 {res.status}: {res.reason}"
    )
    assert "质量验收未通过" in res.reason, res.reason
    assert res.quality_gate["passed"] is False, res.quality_gate
    assert res.quality_gate["exhausted"], res.quality_gate
    errs = [e for e in ctx.events if e.kind == EVENT_ERROR
            and e.data.get("quality_gate") is False]
    assert errs, "没有发出质量验收未通过的错误事件"
    return f"状态 failed，理由「{res.reason}」，并发出质量闸门事件"


@case("质量闸门：全部通过时 passed 为 True 且状态 completed")
def t_quality_gate_passes():
    """通过的运行必须明确报告"闸门通过"，而不是只靠"没有失败"来推断。"""
    reg = AgentRegistry()
    reg.register(make_stub("producer", artifacts={"results": "结果"}))
    reg.register(make_stub("checker", verdict="pass"))
    orch, ctx = build(
        [("prod", "producer", []), ("rev", "checker", ["prod"])],
        registry=reg,
        feedback=[FeedbackRule(from_node="rev", to_node="prod",
                               max_iterations=2, on_verdicts=["revise"])],
    )
    res = orch.run()
    assert res.status == "completed", res.reason
    assert res.quality_gate["passed"] is True, res.quality_gate
    assert res.quality_gate["resolved"] is True, res.quality_gate
    assert res.quality_gate["rounds"] == 0, res.quality_gate
    return "闸门 passed=True、rounds=0"


@case("质量闸门：max_rounds 终止不被误报成质量问题")
def t_quality_gate_ignores_max_rounds_termination():
    """因 max_rounds 终止 ≠ 质量验收未通过。

    两者都会让状态变成 failed，但原因完全不同：一个是"改到没得改
    还是不合格"，另一个是"预算/轮次用完了"。混为一谈会让质量指标失真 ——
    用户看到的"质量未通过"里混进一堆只是跑太久的运行。
    """
    reg = AgentRegistry()
    reg.register(make_stub("p", artifacts={"x": 1}))
    reg.register(make_stub("r", verdict="revise"))
    orch, ctx = build(
        [("np", "p", []), ("nr", "r", ["np"])],
        registry=reg,
        # max_iterations 远大于轮数上限：闸门永远不该触发
        feedback=[FeedbackRule(from_node="nr", to_node="np", max_iterations=999,
                               on_verdicts=["revise"])],
        limits=RunLimits(max_rounds=4),
    )
    res = orch.run()
    assert res.status == "failed", res.status
    assert "max_rounds" in res.reason, res.reason
    assert "质量验收未通过" not in res.reason, (
        f"max_rounds 终止被误标为质量问题：{res.reason}"
    )
    assert res.quality_gate["passed"] is True, res.quality_gate
    return "max_rounds 终止时 quality_gate.passed 仍为 True"


# --- 工具调用登记 ----------------------------------------------------------


@case("工具调用：AgentOutput.usage 里的工具调用被记到步骤记录上")
def t_tool_calls_recorded():
    """``StepRecord.tool_calls`` 必须被真的写入。

    这个字段声明了很久却**从未被任何代码写入** —— 前端"工具调用"一栏
    因此永远是空的。一个永远为空的字段比没有这个字段更糟：它让人以为
    "本次运行没有调用工具"，而实际可能调用了。
    """
    reg = AgentRegistry()

    def with_tools(inp, runtime):
        return AgentOutput(
            ok=True,
            summary="调了工具",
            artifacts={"metrics": {"velocity": 0.5}},
            usage={
                "tool_calls": [
                    {"tool_id": "btc_fit", "seconds": 4.234},
                    {"tool_id": "validate_csv"},
                ]
            },
        )

    spec = make_stub("engineer")
    spec.execution_handler = with_tools
    reg.register(spec)
    reg.register(make_stub("analyst"))
    orch, ctx = build(
        [("e", "engineer", []), ("a", "analyst", ["e"])],
        registry=reg,
    )
    orch.run()
    rec = ctx.steps["e"]
    assert rec.tool_calls, f"步骤记录里没有工具调用：{rec.to_dict()}"
    assert any("btc_fit" in t for t in rec.tool_calls), rec.tool_calls
    # 明细被压成"工具名（耗时）"：耗时是证据的一部分（matplotlib 占了 6 秒
    # 这类事实必须看得见），但完整明细留在 Agent 产物里，不在这份索引里。
    assert any("4.23s" in t for t in rec.tool_calls), rec.tool_calls
    return f"记下 {rec.tool_calls}"


@case("工具调用：没有工具调用时不伪造记录")
def t_tool_calls_empty_when_absent():
    """没调工具就是没调 —— 不能因为"别的节点调了"就补一条。"""
    reg = AgentRegistry()
    reg.register(make_stub("analyst"))
    orch, ctx = build([("a", "analyst", [])], registry=reg)
    orch.run()
    assert ctx.steps["a"].tool_calls == [], ctx.steps["a"].tool_calls
    return "未调用工具时 tool_calls 为空表"


def main() -> int:
    print("=" * 72)
    print(f"编排引擎测试：{len(RESULTS)} 项")
    print("=" * 72)
    width = max(len(n) for n, _, _ in RESULTS) + 2
    ok_n = 0
    for name, ok, detail in RESULTS:
        mark = "[OK]  " if ok else "[FAIL]"
        print(f"  {mark} {name:<{width}} {detail}")
        ok_n += ok
    print("=" * 72)
    print(f"通过 {ok_n}/{len(RESULTS)}")
    return 0 if ok_n == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

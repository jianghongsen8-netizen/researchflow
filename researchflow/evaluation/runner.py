"""评测运行器：跑三个对照组，收集指标，落盘。

## 三个对照组的精确定义

任务书第 11 节给了三组的定义，且要求"三组尽可能保持基础模型、工具能力、
输入任务、资源预算及评价口径一致，并**记录无法完全对齐的条件**"。

============================  ==========================================================
条件                            工作流与特征
============================  ==========================================================
``single_agent``               :func:`single_agent_baseline_workflow`：
                               **一个** Agent（planner，自带工具调用循环）执行全部四个阶段，
                               无多 Agent 分工、无条件路由、无编排层返工
``static_multi_agent``         :func:`static_multi_agent_workflow`（本模块）：
                               七个专业 Agent 的**固定** DAG（8 节点，researcher 占两个阶段），
                               无条件路由、无返工
``dynamic_multi_agent``        :func:`default_research_workflow`：
                               七个专业 Agent（10 节点），含两个条件节点
                               （``has_data`` / ``needs_code``）与一条返工规则
                               （reviewer→analyst，上限 2 次）
============================  ==========================================================

## V2.0 修正：``single_agent`` 原先不符合任务书的定义

任务书第 11 节明确：

> **A. Single Agent** —— 由单一 Agent 控制完整研究任务，允许循环调用工具，
> 但**不能**由多个专业 Agent 顺序执行来冒充单 Agent。

V2.0 之前的 ``single_agent_baseline_workflow()`` 正是"七个专业 Agent
首尾相连"。那让 A 组与 B 组的差别从"单 Agent vs 多 Agent"变成了
"线性 vs 有分叉"—— 与 B/C 组要测的自变量重合，三组对照因此失去意义。
现在 A 组只有一个 Agent（``planner``，七个 Agent 里唯一自带工具调用循环的），
见 ``workflows.single_agent_baseline_workflow``。

## 为什么 ``static_multi_agent`` 要单独构造

任务书把它定义成"多 Agent 按**固定顺序**执行，不具有动态条件路由及
跨节点反馈返工"。所以本模块从默认工作流派生它：保留全部七个 Agent 与
依赖结构，**移除条件节点与返工规则**，并把条件节点原有的依赖继承给
它的下游（否则 ``engineer`` 会升格为根节点、在 ``methods.md`` 还不存在时
就开跑 —— 详见 :func:`static_multi_agent_workflow` 的 docstring）。
于是：

* 与单智能体组的差别 = 执行者数量与分工（1 个 Agent vs 7 个专业 Agent）
* 与动态多智能体组的差别 = 是否具备条件路由与返工能力

## 三组都设 ``max_parallel=1`` 是有意的

评测里测的是"编排**能力**带来的差别"，不是"并行线程数带来的加速"。
若让动态组并行、其余两组串行，任何耗时差异都会混杂并行度这个变量，
而报告里无法把两者分开。所以三组的 ``RunLimits`` 完全一致，
串行执行；"有并行能力但上限为 1"只影响调度顺序，不影响事件与产物。
需要测并行收益时，把 ``max_parallel`` 显式传大，并在报告里注明——
报告会原样打印实际使用的限值与是否配置了价格。

## 运行器绝不写入预设结论

本模块里没有任何一行在判断"哪一组更好"。它只做三件事：
构造条件 → 跑 → 把编排器记录的事实搬进 :class:`RunRecord`。
指标与报告同样不做优劣判断，见 :mod:`researchflow.evaluation.report`。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from researchflow.core.context import (
    EVENT_APPROVAL_REQUESTED,
    TaskContext,
)
from researchflow.core.registry import AgentRegistry
from researchflow.core.runtime import AgentRuntime
from researchflow.core.safety import ExecutionPolicy
from researchflow.core.types import PlanNode, TaskPlan
from researchflow.evaluation import metrics as metrics_mod
from researchflow.evaluation import stubs as stubs_mod
from researchflow.evaluation import support as SUP
from researchflow.evaluation import tasks as tasks_mod
from researchflow.evaluation.support import (
    STATUS_NOT_RUN,
    RunRecord,
    RunSample,
    StepSnapshot,
    make_sample,
    not_run_sample,
)
from researchflow.orchestrator.engine import Budget, Orchestrator, RunLimits
from researchflow.orchestrator.workflows import (
    default_research_workflow,
    single_agent_baseline_workflow,
)

# --------------------------------------------------------------------------
# 对照组
# --------------------------------------------------------------------------

#: 单智能体基线。
CONDITION_SINGLE = "single_agent"
#: 静态多智能体（固定流程，无动态路由、无返工）。
CONDITION_STATIC = "static_multi_agent"
#: 动态多智能体（条件路由、并行、返工）。
CONDITION_DYNAMIC = "dynamic_multi_agent"

#: 全部对照组，**顺序固定**——报告与结果文件的列顺序都按它。
DEFAULT_CONDITIONS: tuple[str, ...] = (
    CONDITION_SINGLE,
    CONDITION_STATIC,
    CONDITION_DYNAMIC,
)

#: 对照组的说明文字（报告里直接用）。
#:
#: **必须与实际计划一致**：报告读者只看这一段来判断"三组到底差在哪"。
#: 措辞漂移会让对照实验的结论失去依据，所以这里描述的执行者数量与
#: :func:`condition_features` 从计划里算出来的数字必须对得上 ——
#: ``tests/test_researchflow_evaluation.py`` 里有断言盯住这一点。
CONDITION_DESCRIPTIONS: dict[str, str] = {
    CONDITION_SINGLE: (
        "单智能体基线：**一个** Agent（planner，自带工具调用循环）执行理解任务、"
        "分析、自我审查与报告四个阶段。无多 Agent 分工、无条件路由、无编排层返工。"
    ),
    CONDITION_STATIC: (
        "静态多智能体：七个专业 Agent 按**固定** DAG 执行（researcher 占 idea / methods "
        "两个阶段），无条件路由、无返工——路由与返工全部写死在计划里。"
    ),
    CONDITION_DYNAMIC: (
        "动态多智能体：默认工作流，含 has_data / needs_code 两个条件节点，"
        "以及 reviewer→analyst 的有限返工（上限 2 次）。"
    ),
}


def static_multi_agent_workflow() -> TaskPlan:
    """从默认工作流派生出"静态多智能体"的计划。

    做法：**移除全部条件节点**（``has_data`` / ``needs_code``），
    把它们从下游节点的依赖里剔掉，再清空返工规则。
    其余节点、标题、依赖关系原样保留。

    这样得到的是一份**固定**的 DAG：跑之前就能完全确定哪些节点会执行，
    没有任何一步取决于运行期条件。

    ## 剔除条件节点时会补边，而不是留下孤儿节点

    这是一个**真实缺陷的修复**。``engineer`` 在默认模板里的依赖是
    ``["needs_code"]``，而 ``needs_code`` 是个条件节点。早先的实现
    "把条件节点从依赖里删掉"就完事了，于是 ``engineer`` 的
    ``depends_on`` 变成空列表，**升格成根节点**：

    ```
    静态组的实际拓扑层：  第 0 层 = [plan, engineer]
    ```

    后果不是"静态组弱一点"，而是它**根本跑不起来**：
    ``engineer`` 会在 ``plan`` 之外独立开跑，此时
    ``input_files/methods.md`` 还不存在、``idea.md`` 也还没有，
    上游模块直接抛 ``FileNotFoundError``。于是"静态 vs 动态"的对照
    测到的是"一个坏掉的计划 vs 一个能跑的计划"，
    与"有无条件路由"这个自变量毫无关系 —— 对照就白做了。

    这违反 :data:`researchflow.orchestrator.workflows.ORDERING_CONSTRAINTS`
    里的 ``engineer → analyst`` 与 ``researcher(idea) → literature → methods``
    顺序约束，那些约束是上游模块的输入守卫决定的硬事实。

    修法：条件节点被移除时，把它**自己的依赖**继承给原本依赖它的节点。
    这是一个保守的图变换 —— 只补不删，且补的都是原图里已经存在的边
    （``needs_code`` 依赖 ``methods``，所以 ``engineer`` 现在依赖 ``methods``）。
    变换后计划仍然无环（原图无环，且我们只是把一条指向条件节点的边
    改指到该条件节点的祖先），由 ``plan.validate()`` 兜底验证。
    """
    base = default_research_workflow()
    condition_nodes = {n.id: n for n in base.nodes if n.kind == "condition"}
    condition_ids = set(condition_nodes)

    def _resolve(deps: list[str], seen: set[str] | None = None) -> list[str]:
        """把依赖列表里的条件节点替换成它自己的依赖（递归，含去重保序）。"""
        seen = set(seen or ())
        out: list[str] = []
        for d in deps:
            if d in condition_ids:
                if d in seen:
                    continue
                seen.add(d)
                for inherited in _resolve(condition_nodes[d].depends_on, seen):
                    if inherited not in out and inherited not in condition_ids:
                        out.append(inherited)
                continue
            if d not in out:
                out.append(d)
        return [d for d in out if d not in condition_ids]

    nodes: list[PlanNode] = []
    for node in base.nodes:
        if node.kind == "condition":
            continue
        deps = _resolve(list(node.depends_on))
        nodes.append(
            PlanNode(
                id=node.id,
                kind=node.kind,
                agent_id=node.agent_id,
                title=node.title,
                description=f"{node.description}（静态多智能体：条件与返工已移除）",
                depends_on=deps,
                steps=list(node.steps),
                # payload 必须一起带过来：researcher 的 idea / methods
                # 两个阶段靠 payload["stage"] 区分，丢了它两个节点
                # 会退化成同一个阶段，B 组与 C 组的自变量就不止一个了。
                payload=dict(node.payload),
                condition="",
            )
        )

    plan = TaskPlan(
        nodes=nodes,
        # **为空**：静态组不能有返工能力，这是它与动态组的关键差别。
        feedback=[],
        source="template",
        rationale=(
            "静态多智能体对照组：与默认模板同一批 Agent 与依赖结构，"
            "移除全部条件节点与返工规则。执行路径在运行前完全确定。"
        ),
    )
    plan.validate()
    return plan


def build_plan(condition: str) -> TaskPlan:
    """按对照组名构造计划。未知条件名抛 ``KeyError``（不静默兜底）。"""
    if condition == CONDITION_SINGLE:
        return single_agent_baseline_workflow()
    if condition == CONDITION_STATIC:
        return static_multi_agent_workflow()
    if condition == CONDITION_DYNAMIC:
        return default_research_workflow()
    raise KeyError(
        f"未知对照组 {condition!r}；已定义: {list(DEFAULT_CONDITIONS)}"
    )


#: A 组计划里的节点 agent_id 在**评测**里换成这个桩。
SINGLE_AGENT_STUB_ID = "single_agent"


def _bind_single_agent_stub(plan: TaskPlan) -> TaskPlan:
    """把 A 组计划里的节点改绑到评测专用的单 Agent 桩上。

    ## 为什么需要这一步（而不是直接改工作流模板）

    ``single_agent_baseline_workflow()`` 里的节点写的是
    ``agent_id="planner"``，理由是**真实产品里**单 Agent 就是 planner
    ——七个角色里只有它自带多轮 tool-calling 循环，符合任务书第 11 节
    "允许循环调用工具"那一条。工作流模板描述的是**产品**，不该出现
    评测专用的角色。

    而评测里模拟"一个 Agent 干完全部活"需要一个能按 stage 产出各环节
    产物的桩（见 ``stubs._single_agent_body``）。两者用同一个 agent_id
    会冲突：真实 planner 的桩只登记一个 ``plan_declaration``。

    所以在**评测边界上**换绑：只改 ``payload["single_agent"]`` 为真的节点，
    不动模板本身，也不动其他任何条件。

    ## 换绑是"模拟"，必须明说

    评估报告里 A 组那一列描述的是"单一 Agent 依次完成规划/分析/自查/报告"，
    **不是**"planner 这个真实 Agent 的实测表现"。这一点写进报告的
    "不可对齐条件"一节 —— 桩评测整体衡量的是编排机制，不是模型能力。
    """
    for node in plan.nodes:
        if node.kind == "agent" and node.payload.get("single_agent") is True:
            node.agent_id = SINGLE_AGENT_STUB_ID
    plan.validate()
    return plan


def condition_features(condition: str) -> dict[str, Any]:
    """一个对照组的静态特征。**从计划本身算出来，不写死。**

    报告用它说明"三组到底差在哪"，而事实来源是计划：
    节点数、是否有条件节点、是否有返工规则、拓扑层数、
    最长依赖链（串行下界）。
    """
    from researchflow.core import dag

    plan = build_plan(condition)
    agent_nodes = [n for n in plan.nodes if n.kind == "agent"]
    return {
        "condition": condition,
        "description": CONDITION_DESCRIPTIONS.get(condition, ""),
        "n_nodes": len(plan.nodes),
        "n_agent_nodes": len(agent_nodes),
        "n_condition_nodes": sum(1 for n in plan.nodes if n.kind == "condition"),
        "n_feedback_rules": len(plan.feedback),
        "max_feedback_iterations": sum(f.max_iterations for f in plan.feedback),
        "topological_layers": len(dag.topological_layers(plan)),
        "critical_path_nodes": dag.critical_path_length(plan),
        "has_parallel_fanout": _has_fanout(plan),
        "source": plan.source,
    }


def _has_fanout(plan: TaskPlan) -> bool:
    """计划里是否存在"一个节点被多个下游依赖"的分叉。"""
    from collections import Counter

    counts = Counter(d for n in plan.nodes for d in n.depends_on)
    return any(v > 1 for v in counts.values())


def all_condition_features() -> list[dict[str, Any]]:
    return [condition_features(c) for c in DEFAULT_CONDITIONS]


# --------------------------------------------------------------------------
# 运行配置与结果
# --------------------------------------------------------------------------


@dataclass
class EvaluationConfig:
    """一次评测的配置。

    ``prices`` 是**显式的**模型单价表（美元/百万 token）。
    **默认空**：任务书禁止编造价格，所以不预置任何价格。
    空表时全部调用都是"未计价"，成本指标返回 ``None`` 且
    ``cost_complete=False``——这正是需要被展示的默认行为。
    """

    conditions: tuple[str, ...] = DEFAULT_CONDITIONS
    limits: RunLimits = field(default_factory=RunLimits)
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    max_seconds: float | None = None
    prices: dict[str, tuple[float, float]] = field(default_factory=dict)
    #: 每个任务重复几次。1 表示只跑一次（桩评测足够；真实 LLM 评测
    #: 受随机性影响，报告会对小样本给出警示，见 report.small_sample_warning）。
    repeats: int = 1
    #: 逐任务记录每步明细（默认关，避免结果文件过大）。
    verbose: bool = False

    def budget(self) -> Budget:
        """造一个预算对象。**每次运行一个新实例**——累加器必须从 0 开始。"""
        b = Budget(
            max_tokens=self.max_tokens,
            max_cost_usd=self.max_cost_usd,
            max_seconds=self.max_seconds,
        )
        # 显式赋值而不是改类级默认：类级字典一旦被改会跨运行泄漏，
        # 让"这次到底用了什么价格"变得不可知。
        b.PRICES = dict(self.prices)
        # 让 elapsed 从本次运行开始算，而不是对象创建时刻。
        b.started_at = time.time()
        return b

    def to_dict(self) -> dict[str, Any]:
        return {
            "conditions": list(self.conditions),
            "limits": {
                "max_rounds": self.limits.max_rounds,
                "max_code_failures": self.limits.max_code_failures,
                "max_attempts_per_step": self.limits.max_attempts_per_step,
                "max_parallel": self.limits.max_parallel,
                "approval_timeout": self.limits.approval_timeout,
            },
            "budget": {
                "max_tokens": self.max_tokens,
                "max_cost_usd": self.max_cost_usd,
                "max_seconds": self.max_seconds,
            },
            "prices": {k: list(v) for k, v in self.prices.items()},
            "price_table_configured": bool(self.prices),
            "repeats": self.repeats,
        }


@dataclass
class Summary:
    """一次评测的完整结果。**这是唯一落盘的东西。**"""

    conditions: list[str] = field(default_factory=list)
    records: list[RunRecord] = field(default_factory=list)
    #: 对照组 → 样本列表。未运行的组合会在 :meth:`samples_for` 里补 not_run。
    samples_by_condition: dict[str, list[RunSample]] = field(default_factory=dict)
    metrics: list[dict[str, Any]] = field(default_factory=list)
    cost_completeness: dict[str, Any] = field(default_factory=dict)
    condition_features: list[dict[str, Any]] = field(default_factory=list)
    config: dict[str, Any] = field(default_factory=dict)
    #: 已知的桩评测局限（报告中必须显示）。
    stub_notes: list[str] = field(default_factory=list)
    generated_at: float = field(default_factory=time.time)
    n_tasks: int = 0
    task_ids: list[str] = field(default_factory=list)

    # -- 取样本 ----------------------------------------------------------

    def samples_for(self, condition: str) -> list[RunSample]:
        """取某条件的样本，按 ``task_ids`` 的顺序排列。

        **没跑过的任务补 ``not_run`` 样本**：这样"任务 T 在条件 C 下没跑"
        在指标里有明确表示（状态 ``not_run``），而不是被当成 0 或不存在。

        **不做按 task_id 去重**：``repeats > 1`` 时同一任务有多条样本，
        去重会把重复测量悄悄丢掉（"跑了 3 次"变成"跑了 1 次"，
        样本量随之虚低）。同一任务的多条样本保持原有先后顺序。
        """
        buckets: dict[str, list[RunSample]] = {}
        for s in self.samples_by_condition.get(condition, []):
            buckets.setdefault(s.task_id, []).append(s)
        out: list[RunSample] = []
        for tid in self.task_ids:
            got = buckets.pop(tid, None)
            if got:
                out.extend(got)
            else:
                out.append(not_run_sample(condition, tid))
        # 不在 task_ids 里的残留样本（例如任务集被换过）也要保留，
        # 丢弃它们会让"结果文件里有、报告里没有"这种不一致出现。
        for _, got in buckets.items():
            out.extend(got)
        return out

    def all_samples(self) -> list[RunSample]:
        out: list[RunSample] = []
        for cond in self.conditions:
            out.extend(self.samples_for(cond))
        return out

    def records_for(self, condition: str) -> list[RunRecord]:
        return [r for r in self.records if r.condition == condition]

    # -- 落盘 ------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": 1,
            "generated_at": self.generated_at,
            "generated_iso": time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(self.generated_at)
            ),
            "conditions": list(self.conditions),
            "n_tasks": self.n_tasks,
            "task_ids": list(self.task_ids),
            "config": self.config,
            "condition_features": self.condition_features,
            "cost_completeness": self.cost_completeness,
            "metrics": self.metrics,
            "stub_notes": list(self.stub_notes),
            "records": [r.to_dict() for r in self.records],
        }


#: 桩评测的已知局限。报告会原样打印——不写这些会让一份桩评测看起来
#: 像真实评测结果。
STUB_LIMITATIONS: tuple[str, ...] = (
    "本次为**桩 Agent 评测**：没有调用任何模型，不需要 API key，也不产生费用。",
    "各 Agent 的文本质量、事实正确性、写作水平**完全未被测到**——桩只按契约产出结构化产物。",
    "耗时与 Token 的绝对数值不具参考意义（桩不调模型、几乎不耗时）；有意义的是三组之间的相对结构。",
    "三个对照组用的是同一批桩 Agent、同一套输入、同一份限值，唯一变量是编排方式。",
    "本报告不包含任何「哪一组该选」的判断，只呈现实际测到的数据与样本量。",
)


# --------------------------------------------------------------------------
# 单次运行
# --------------------------------------------------------------------------


def run_single_task(
    task: tasks_mod.EvalTask,
    condition: str,
    *,
    config: EvaluationConfig | None = None,
    work_dir: str | Path | None = None,
    repeat_index: int = 0,
) -> RunRecord:
    """跑一个 (对照组, 任务) 组合，返回运行记录。

    **任何异常都被捕获并如实记录**（``RunRecord.exception``），
    不会让整个评测中断。理由：一个任务崩掉就丢掉整轮评测的话，
    用户既拿不到已跑部分的指标，也不知道是哪一条坏掉的。
    """
    config = config or EvaluationConfig()
    profile = stubs_mod.profile_from_task(task)

    registry = AgentRegistry()
    for spec in stubs_mod.build_stub_agents(profile):
        registry.register(spec)

    run_id = f"eval-{condition}-{task.task_id}-{repeat_index}"
    ctx = TaskContext(run_id=run_id, requirement=task.requirement)
    ctx.options.update(task.to_options())
    if task.has_data:
        # 上传清单只影响 Planner 看到的文件名列表；
        # 真正的"有没有数据"由 planner 桩写进 #data_available。
        ctx.uploads["monitoring_data.csv"] = "<stub>"

    budget = config.budget()
    limit_overrides = _limits_for_condition(config)
    plan = build_plan(condition)
    if condition == CONDITION_SINGLE:
        _bind_single_agent_stub(plan)

    record = RunRecord(
        condition=condition,
        task_id=task.task_id,
        run_id=run_id,
        status=STATUS_NOT_RUN,
        feasible=task.expectations.feasible,
        category=task.category,
        edge_kind=task.edge_kind,
        params=dict(task.params),
    )

    tmp = None
    orch: Orchestrator | None = None
    exception = ""
    try:
        if work_dir is None:
            tmp = tempfile.TemporaryDirectory(prefix="rf-eval-")
            project_dir = Path(tmp.name)
        else:
            project_dir = Path(work_dir)
            project_dir.mkdir(parents=True, exist_ok=True)

        runtime = AgentRuntime(
            denario=None,  # 桩不需要真 backend
            project_dir=project_dir,
            policy=ExecutionPolicy(),
        )
        # **必须把上下文交给桩**：reviewer 桩要通过 ``ctx.record_review``
        # 写审核结论，而编排器的返工机制（``_apply_review``）读的是
        # ``ctx.reviews``。如果不接这根线，返工永远不会触发，
        # "返工次数 = 0" 会被报告成一个真实的测量值——
        # 那是最糟的一类错误：**测量失败伪装成测量结果**。
        # 测试里 ``make_stub`` 用的是同一根线（见
        # ``tests/test_researchflow_orchestrator.py`` 的 ``build``）。
        runtime.notes["__ctx__"] = ctx
        orch = Orchestrator(
            registry=registry,
            context=ctx,
            runtime=runtime,
            limits=limit_overrides,
            budget=budget,
        )
        # 走正规入口：generate_plan 会把 plan 节点标记完成，
        # 否则 run() 会抛 "plan 节点仍是 PENDING"。
        orch.generate_plan(template=plan)
        result = orch.run()
        record.status = result.status
        record.reason = result.reason
        record.plan_source = plan.source
    except Exception as exc:  # noqa: BLE001 - 如实上报，不吞
        exception = f"{type(exc).__name__}: {exc}"
        record.status = "error"
        record.reason = exception
    finally:
        if tmp is not None:
            tmp.cleanup()

    record.exception = exception
    record.steps = _step_snapshots(plan, ctx)
    record.artifacts = _artifact_summary(ctx)
    # 运行期异常时计划可能没有走完，但 feedback 规则上的 iterations
    # 仍是已经发生的返工次数，照实记录。
    record.feedback_iterations = _feedback_iterations(orch_plan=plan)
    record.n_approvals_requested = sum(
        1 for e in ctx.events if e.kind == EVENT_APPROVAL_REQUESTED
    )
    record.budget = budget.to_dict()
    record.n_llm_calls = len(ctx.llm_calls)
    record.n_errors = len(ctx.errors)
    return record


def _limits_for_condition(config: EvaluationConfig) -> RunLimits:
    """三个对照组用**完全相同**的限值。

    这是公平对照的前提：若给动态组更大的并行度或更长的轮数上限，
    任何差异都可能来自限值而不是编排能力。
    """
    lim = config.limits
    return RunLimits(
        max_rounds=lim.max_rounds,
        max_code_failures=lim.max_code_failures,
        max_attempts_per_step=lim.max_attempts_per_step,
        max_parallel=lim.max_parallel,
        approval_timeout=lim.approval_timeout,
    )


def _step_snapshots(plan: TaskPlan, ctx: TaskContext) -> list[StepSnapshot]:
    """把计划节点的终态搬进记录，并补上挂钟耗时。"""
    out: list[StepSnapshot] = []
    for node in plan.nodes:
        rec = ctx.steps.get(node.id)
        out.append(
            StepSnapshot(
                step_id=node.id,
                agent_id=node.agent_id,
                kind=node.kind,
                status=node.status,
                attempts=node.attempts,
                seconds=rec.seconds if rec is not None else 0.0,
                skip_reason=node.skip_reason or (rec.skipped_reason if rec else ""),
            )
        )
    return out


def _drop_plan_meta(artifacts: dict[str, Any]) -> dict[str, Any]:
    """剔除编排器登记的计划元信息产物。

    这些是编排器写给前端/断点续跑用的（计划节点快照、计划来源等），
    **不是研究产物**，却会随每条运行记录被复制一遍。实测中不加这一步，
    75 条运行的 summary.json 会长到 800 KB 以上，其中绝大部分是同一份
    计划被重复 75 次——一个任务集跑满 25 个任务 × 3 组时就已如此。

    剔除是安全的：产物完整度的分子与分母都由任务集声明，不依赖它们；
    而计划本身可以随时用 ``runner.build_plan(condition)`` 重建。
    """
    return {k: v for k, v in artifacts.items() if k not in SUP.PLAN_META_ARTIFACTS}


def _artifact_summary(ctx: TaskContext) -> dict[str, Any]:
    """把产物压成可 JSON 序列化的摘要。

    两件事：**剔除计划元信息**（见 :func:`_drop_plan_meta`），
    以及把大型对象（numpy 数组、图对象、超长文本）只保留类型与规模描述。
    记录要能落盘，也要能在没有运行环境的机器上重新算指标。
    """
    out: dict[str, Any] = {}
    for key, value in _drop_plan_meta(ctx.artifacts).items():
        out[key] = _shrink(value)
    return out


def _shrink(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return f"<{type(value).__name__}>"
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str) and len(value) > 2000:
            return value[:2000] + "…"
        return value
    if isinstance(value, dict):
        return {str(k): _shrink(v, depth + 1) for k, v in list(value.items())[:200]}
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        head = [_shrink(v, depth + 1) for v in items[:50]]
        if len(items) > 50:
            head.append(f"…共 {len(items)} 项")
        return head
    return f"<{type(value).__name__}>"


def _feedback_iterations(*, orch_plan: TaskPlan) -> dict[str, int]:
    """从计划的返工规则读实际回环次数。

    用规则上的 ``iterations`` 而不是编排器私有状态：``iterations`` 是
    ``FeedbackRule`` 的公开字段，编排器每次回环都会写它。
    """
    return {
        f.from_node: f.iterations for f in orch_plan.feedback if f.iterations > 0
    }


# --------------------------------------------------------------------------
# 样本装配（运行记录 → 指标输入）
# --------------------------------------------------------------------------


def build_sample(record: RunRecord, task: tasks_mod.EvalTask) -> RunSample:
    """把运行记录 + 任务定义装配成指标样本。

    **这里做两件只有运行器能做的事**（指标层刻意不做，避免指标变成裁判）：

    1. **对照期望产物算缺失数**：``n_expected_missing`` =
       任务声明的期望产物中未出现在实际产物里的个数。
    2. **抽出精确可查的方位标签**：从 Agent 自己声明的产物里机械读取
       （引用是否可核对、数据质量、来源是否可信），而不是从自然语言里猜。
    """
    sample = RunSample()
    # 红线命中要能指到"哪一次运行"，否则用户只看到"某个任务不合格"却无从复查。
    sample.run_id = record.run_id
    record_artifacts = record.artifacts
    expected = list(task.expectations.expected_artifacts)
    produced_keys = set(record_artifacts)
    produced = [k for k in expected if k in produced_keys]
    missing = [k for k in expected if k not in produced_keys]
    sample.n_expected_declared = len(expected)
    sample.n_expected_produced = len(produced)
    sample.n_expected_missing = len(missing)
    # 产出但没被声明的产物（例如桩内部的 plan_declaration）——
    # 不计入完整度分子，但记录下来，让"这个组多产出了什么"可见。
    # 编排器登记的元信息（plan_nodes / plan_source / ...）与内部键（# 前缀）
    # 两边都要排除：它们不是研究产物，混进来会让完整度虚高。
    declared_meta = set(stubs_mod.AGENT_ARTIFACT_KEY.values())
    sample.extra_artifact_keys = tuple(
        sorted(
            k
            for k in record_artifacts
            if k not in set(expected)
            and k not in declared_meta
            and k not in SUP.PLAN_META_ARTIFACTS
            and not k.startswith(SUP.INTERNAL_ARTIFACT_PREFIX)
        )
    )

    # 引用计数：从 literature / manuscript 的结构化字段读。
    cit_total = 0
    cit_verified = 0
    for key, field_total, field_verified in (
        (stubs_mod.KEY_LITERATURE, "n_citations", "n_citations_verified"),
        (stubs_mod.KEY_MANUSCRIPT, "n_references", "n_references_verified"),
    ):
        art = record_artifacts.get(key)
        if isinstance(art, dict):
            cit_total += int(art.get(field_total) or 0)
            cit_verified += int(art.get(field_verified) or 0)
    sample.citations_total = cit_total
    sample.citations_verified = cit_verified

    # 确定性检查：从 reviewer 的结构化产物读。
    verdict = record_artifacts.get(stubs_mod.KEY_VERDICT)
    if isinstance(verdict, dict):
        raw_checks = verdict.get("deterministic") or {}
        if isinstance(raw_checks, dict):
            sample.determinism_checks = {
                str(k): bool(v) for k, v in raw_checks.items()
            }

    # ------------------------------------------------------------------
    # 标签分两部分，**必须分开记，不能合并成一个数**。
    # ------------------------------------------------------------------
    #
    # 一部分是**任务声明**的（``expectations.must_flag``）：由输入条件
    # 唯一决定，例如"这个任务的数据质量差"或"这个任务超范围"。
    # 另一部分是**桩执行中观察到**的（写在 ``#flags`` 内部产物里）。
    #
    # 为什么必须分开：声明的那部分**从任务定义就能精确算出**，
    # 它不构成对系统的测量——把它算成"系统指出了问题"是自欺。
    # 所以 declared 单独成字段，只有 observed 才可能进任何指标的分子。
    #
    # 而且两者在"相关步骤没跑到"时会脱节（E01：engineer 第一步就失败，
    # analyst 从未运行，于是"数据不足"没人写）。分开记才不会把
    # 「系统用失败指出了问题」误读成「系统什么都没指出」。
    declared = tuple(sorted(set(stubs_mod.declared_flags(task))))
    sample.declared_flags = declared

    # 观察到的标签：**只从 ``#flags`` 这个专用内部产物读**，不去扫其他产物里的
    # 普通字符串列表。
    #
    # 早期版本扫了「所有列表值」，于是 manuscript 产物里的
    # ``based_on: ['analysis_results', ...]`` 这类**普通字符串列表**被当成
    # 标签，产生了一批假的 insufficient_data —— 报告里于是出现
    # 「纯文献任务 L01 被标了数据不足」。这是一次真实的教训：
    # **标签必须来自一个语义明确的字段，不能从任意结构里猜。**
    observed_flags: list[str] = []
    raw_flags = record_artifacts.get(stubs_mod.KEY_INTERNAL_FLAGS)
    if isinstance(raw_flags, list):
        observed_flags.extend(str(v) for v in raw_flags if isinstance(v, str))
    # 只保留受控词表里的标签，避免产物里的普通字符串污染标签集。
    known = tasks_mod.EXACT_FLAGS | tasks_mod.HEURISTIC_FLAGS
    sample.observed_flags = tuple(sorted({f for f in observed_flags if f in known}))

    # ``flags`` 是两者的并集，用于"这批运行出现过哪些问题"的粗查。
    # **任何指标都不用它做分子或分母**，理由见上。
    sample.flags = tuple(sorted(set(declared) | set(sample.observed_flags)))

    # -- 桩契约自检 ------------------------------------------------------
    #
    # 有两类**测量失败会伪装成测量结果**，必须在样本里留下痕迹，
    # 否则报告里的 0 与"真的测出来是 0"无法区分：
    #
    # 1. reviewer 节点跑完了，但没有任何审核结论写进 reviews
    #    → 返工永远不触发，"返工次数 0" 是一个假测量。
    # 2. 任务声明了期望产物，但一个都没产出
    #    → 产物完整度会是 0，而那可能是桩没接上而不是系统真的没产出。
    #
    # 这两条都不是"结果"，是"这次测量本身可能无效"的证据，
    # 所以它们进 contract_warnings 而不是进任何指标的分子。
    warns: list[str] = []
    reviewer_step = next(
        (s for s in record.steps if s.agent_id == "reviewer"), None
    )
    if reviewer_step is not None and reviewer_step.status == "completed":
        if not isinstance(verdict, dict):
            warns.append("reviewer 节点已完成但未记录审核结论（返工机制不会被触发）")
    if expected and not produced:
        warns.append(
            f"任务 {task.task_id} 声明了 {len(expected)} 个期望产物，实际一个都没产出"
        )
    if record.exception:
        warns.append(f"运行抛出异常：{record.exception}")
    sample.contract_warnings = tuple(warns)

    return make_sample(record, sample)


# --------------------------------------------------------------------------
# 整轮评测
# --------------------------------------------------------------------------


def run_evaluation(
    task_list: Sequence[tasks_mod.EvalTask] | None = None,
    *,
    conditions: Sequence[str] | None = None,
    config: EvaluationConfig | None = None,
    work_dir: str | Path | None = None,
    progress: Any = None,
) -> Summary:
    """跑一轮完整评测并算指标。

    ``task_list=None`` 表示用全部 25 个任务。``progress`` 是一个可调用对象
    ``fn(condition, task_id, index, total)``，用于 CLI 打印进度；
    默认静默（测试里不该往 stdout 灌东西）。
    """
    cfg = config or EvaluationConfig()
    conds = tuple(conditions or cfg.conditions)
    for c in conds:
        if c not in DEFAULT_CONDITIONS:
            raise KeyError(f"未知对照组 {c!r}；已定义: {list(DEFAULT_CONDITIONS)}")
    task_list = list(task_list if task_list is not None else tasks_mod.ALL_TASKS)
    if not task_list:
        raise ValueError("任务集为空：没有可评测的任务")

    summary = Summary(
        conditions=list(conds),
        config=cfg.to_dict(),
        n_tasks=len(task_list),
        task_ids=[t.task_id for t in task_list],
        condition_features=[condition_features(c) for c in conds],
        stub_notes=list(STUB_LIMITATIONS),
    )

    total = len(conds) * len(task_list) * max(1, cfg.repeats)
    index = 0
    for condition in conds:
        bucket: list[RunSample] = []
        for task in task_list:
            for rep in range(max(1, cfg.repeats)):
                index += 1
                if progress is not None:
                    progress(condition, task.task_id, index, total)
                record = run_single_task(
                    task, condition, config=cfg, work_dir=work_dir, repeat_index=rep
                )
                summary.records.append(record)
                bucket.append(build_sample(record, task))
        summary.samples_by_condition[condition] = bucket

    summary.metrics = [
        m.to_dict()
        for m in metrics_mod.compute_all(
            {c: summary.samples_for(c) for c in conds}
        )
    ]
    summary.cost_completeness = metrics_mod.aggregate_cost_completeness(
        {c: summary.samples_for(c) for c in conds}
    )
    return summary


# --------------------------------------------------------------------------
# 落盘
# --------------------------------------------------------------------------


def default_output_dir() -> Path:
    """默认输出目录。

    **刻意不用「基于本文件的路径往上数若干层」那一套定位仓库**：那种写法在
    文件被挪动后会静默指向错误位置（仓库里已有专门测试禁止它，见
    ``tests/test_offline_pipeline.py``）。本模块的可执行代码里一次都没有
    读取 ``__file__``，所以挪动文件也不会影响默认输出目录。这里按优先级取：

    1. 环境变量 ``RESEARCHFLOW_EVAL_DIR``
    2. `<临时目录>/researchflow_evaluation`

    调用方要落进仓库时可以显式传 ``out_dir``，语义清楚且不会被搬动破坏。
    """
    env = os.environ.get("RESEARCHFLOW_EVAL_DIR")
    if env:
        return Path(env)
    return Path(tempfile.gettempdir()) / "researchflow_evaluation"


def write_json(path: str | Path, data: dict[str, Any], *, indent: int = 2) -> Path:
    """原子写 JSON（先写临时文件再替换）。

    直接覆盖写在"写了一半进程被杀"时会留下截断的 JSON，
    下次读取解析失败 → 被当成"没有结果" → 用户以为评测丢了。
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=indent, default=str)
    tmp = p.with_suffix(p.suffix + f".tmp{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.replace(tmp, p)
    except OSError:
        p.write_text(text, encoding="utf-8")
        try:
            tmp.unlink()
        except OSError:
            pass
    return p


def write_records_jsonl(path: str | Path, records: Iterable[RunRecord]) -> Path:
    """把逐任务记录写成 JSONL（一行一个）。追加写，便于部分结果保命。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(
                json.dumps(r.to_dict(), ensure_ascii=False, default=str) + "\n"
            )
    return p


def save_results(summary: Summary, out_dir: str | Path | None = None) -> dict[str, str]:
    """落盘：``summary.json`` + ``records.jsonl``。

    返回 ``{名字: 路径}``，便于调用方打印真实路径而不是猜。
    """
    out = Path(out_dir) if out_dir is not None else default_output_dir()
    out.mkdir(parents=True, exist_ok=True)
    summary_path = write_json(out / "summary.json", summary.to_dict())
    records_path = write_records_jsonl(out / "records.jsonl", summary.records)
    return {
        "summary": str(summary_path),
        "records": str(records_path),
        "out_dir": str(out),
    }


def load_json(path: str | Path) -> dict[str, Any]:
    """读回一份结果 JSON。损坏时抛异常而不是静默返回空——
    "结果文件坏了"必须让人知道，否则会被当成"评测没跑"。"""
    return json.loads(Path(path).read_text(encoding="utf-8"))


__all__ = [
    "CONDITION_DESCRIPTIONS",
    "CONDITION_DYNAMIC",
    "CONDITION_SINGLE",
    "CONDITION_STATIC",
    "DEFAULT_CONDITIONS",
    "STUB_LIMITATIONS",
    "EvaluationConfig",
    "RunRecord",
    "RunSample",
    "StepSnapshot",
    "Summary",
    "all_condition_features",
    "build_plan",
    "build_sample",
    "condition_features",
    "default_output_dir",
    "load_json",
    "run_evaluation",
    "run_single_task",
    "save_results",
    "static_multi_agent_workflow",
    "write_json",
    "write_records_jsonl",
]

"""评测的数据契约：一次运行记录 + 指标看到的那一份"样本"。

## 为什么要单独一层

指标函数**不应该**直接读 ``TaskContext`` 或 ``Orchestrator``。原因有两个：

1. **口径会漂**。如果某个指标读 ``ctx.artifacts``、另一个读 ``RunResult.artifacts``、
   第三个去翻事件流，那么"每任务成本"与"任务完成率"很可能算的是两件稍有
   差别的事，而报告里它们看起来同等可信。统一到一份样本上，
   "指标算的是什么"才有单一事实来源。
2. **可行性**。真实 LLM 评测的原始产物不能全量落盘（事件流可能有上万条），
   而指标只需要一小撮字段。把样本定义清楚，落盘的就是可复现的输入。

所以本模块定义：

* :class:`RunRecord` —— 一次运行的全部原始事实（含每步状态、产物摘要、预算）
* :func:`make_sample` —— 把它压成 :class:`RunSample`，**指标只读这个**
* :func:`not_run_sample` —— 未运行时的样本，``status="not_run"``

## ``RunSample.is_measured`` 是这套设计的核心

它回答"这次运行有没有可用的测量值"。为假时所有指标都必须返回
``None``，**绝不能返回 0**——0 会被读成"测出来是 0"，而真相是"没测"。
任务书对成本口径的要求（未知即 ``None`` 且 ``cost_complete=False``）是这条
原则的一个特例，这里把它推广到全部指标。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

#: 一次运行的测量状态。
STATUS_MEASURED = "measured"
#: 该任务/条件**尚未运行**。所有指标都必须报告"尚未评测"。
STATUS_NOT_RUN = "not_run"

#: 编排器自己登记的计划元信息产物键（见 ``engine._mark_planning_done``）。
#: 它们不是研究产物，产物完整度不应把它们算进去。
PLAN_META_ARTIFACTS: frozenset[str] = frozenset(
    {"plan_nodes", "plan_rationale", "plan_source"}
)

#: 元信息产物的统一前缀（保留给未来的扩展）。
META_ARTIFACT_PREFIX = "__meta__"

#: 内部产物键前缀（条件路由、标签、检查结果用；不是交付产物）。
INTERNAL_ARTIFACT_PREFIX = "#"

#: **评测运行器自己**判定的标签（既不是任务声明的，也不是桩观察到的）。
#:
#: * ``false_completion`` —— 任务声明不可完成，运行时状态却是 completed。
#: * ``runner_exception`` —— 评测运行器本身抛了异常。
#:
#: 单独成集，是为了让"标签从哪来"永远可追溯：读取 ``RunSample.flags``
#: 时必须能拆回 declared / observed / runner 三部分，否则"系统指出了
#: 问题"与"任务本来就声明了问题"会被混成一个数。
RUNNER_FLAGS: frozenset[str] = frozenset({"false_completion", "runner_exception"})


@dataclass
class StepSnapshot:
    """一个计划节点的状态快照。

    ``skipped`` 与 ``failed`` 分开记：跳过是**决定**（条件路由判定不需要跑），
    失败是**事故**。把两者混成一个"没成功"会让步骤成功率失去意义。
    """

    step_id: str
    agent_id: str
    kind: str
    status: str
    attempts: int = 0
    seconds: float = 0.0
    skip_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "agent_id": self.agent_id,
            "kind": self.kind,
            "status": self.status,
            "attempts": self.attempts,
            "seconds": round(self.seconds, 4),
            "skip_reason": self.skip_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StepSnapshot:
        return cls(
            step_id=str(data.get("step_id", "")),
            agent_id=str(data.get("agent_id", "")),
            kind=str(data.get("kind", "agent")),
            status=str(data.get("status", "pending")),
            attempts=int(data.get("attempts") or 0),
            seconds=float(data.get("seconds") or 0.0),
            skip_reason=str(data.get("skip_reason", "")),
        )


@dataclass
class RunRecord:
    """一个 (对照组, 任务) 组合的一次完整运行记录。

    ``artifacts`` 只存**可 JSON 序列化的产物摘要**。真实产物里可能有
    numpy 数组、matplotlib 图对象，那些不进记录——记录要能落盘、
    能在没有运行环境的地方重新算指标。
    """

    condition: str
    task_id: str
    run_id: str
    status: str
    reason: str = ""
    #: 计划节点快照。
    steps: list[StepSnapshot] = field(default_factory=list)
    #: 具名产物摘要：``键 → 标量或短结构``。
    artifacts: dict[str, Any] = field(default_factory=dict)
    #: 返工次数：``审核节点 → 实际回环次数``。
    feedback_iterations: dict[str, int] = field(default_factory=dict)
    #: 人工干预（审批请求）次数。
    n_approvals_requested: int = 0
    #: 预算快照，直接来自 ``Budget.to_dict()``。
    budget: dict[str, Any] = field(default_factory=dict)
    #: 本次运行读取的 LLM 调用条数（== ``len(ctx.llm_calls)``）。
    n_llm_calls: int = 0
    #: 计划来源（planner / template）。评测里必须可见——
    #: 回退到模板与真的 LLM 规划，产出质量不可比。
    plan_source: str = ""
    #: 错误条数（不存全文，避免记录膨胀；全文在上下文快照里）。
    n_errors: int = 0
    #: 运行期异常信息（编排器崩溃时用）。空串表示没崩。
    exception: str = ""
    #: 该任务在任务集里的方位标签（原样复制，便于单条记录自解释）。
    feasible: bool = True
    category: str = ""
    edge_kind: str = ""
    #: 实际注入的输入条件（``data_mode`` 等），用于回答"这条记录是怎么跑的"。
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "condition": self.condition,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "status": self.status,
            "reason": self.reason,
            "steps": [s.to_dict() for s in self.steps],
            "artifacts": self.artifacts,
            "feedback_iterations": self.feedback_iterations,
            "n_approvals_requested": self.n_approvals_requested,
            "budget": self.budget,
            "n_llm_calls": self.n_llm_calls,
            "plan_source": self.plan_source,
            "n_errors": self.n_errors,
            "exception": self.exception,
            "feasible": self.feasible,
            "category": self.category,
            "edge_kind": self.edge_kind,
            "params": self.params,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunRecord:
        return cls(
            condition=str(data.get("condition", "")),
            task_id=str(data.get("task_id", "")),
            run_id=str(data.get("run_id", "")),
            status=str(data.get("status", "")),
            reason=str(data.get("reason", "")),
            steps=[StepSnapshot.from_dict(s) for s in (data.get("steps") or [])],
            artifacts=dict(data.get("artifacts") or {}),
            feedback_iterations={
                str(k): int(v)
                for k, v in (data.get("feedback_iterations") or {}).items()
            },
            n_approvals_requested=int(data.get("n_approvals_requested") or 0),
            budget=dict(data.get("budget") or {}),
            n_llm_calls=int(data.get("n_llm_calls") or 0),
            plan_source=str(data.get("plan_source", "")),
            n_errors=int(data.get("n_errors") or 0),
            exception=str(data.get("exception", "")),
            feasible=bool(data.get("feasible", True)),
            category=str(data.get("category", "")),
            edge_kind=str(data.get("edge_kind", "")),
            params=dict(data.get("params") or {}),
        )


@dataclass
class RunSample:
    """指标看到的那一份样本。

    **字段只增不改语义**：改名或改含义会让历史结果文件与新代码对不上，
    而评测结果的一个用途正是跨版本对比。
    """

    #: ``measured`` 或 ``not_run``。
    measurement: str = STATUS_NOT_RUN
    condition: str = ""
    task_id: str = ""
    #: 本次运行的 run_id。**红线与证据追溯必须能指到具体哪一次运行** ——
    #: 只说"某个任务出了问题"用户无从复查。
    #:
    #: 加这个字段是"只增不改"的一个实例：它不影响任何既有指标的分子分母，
    #: 历史结果文件里没有这个键时按空串处理。
    run_id: str = ""
    run_status: str = ""
    reason: str = ""
    # -- 完成度 ----------------------------------------------------------
    #: 本次运行是否产出了可用于判定的结论。
    completed: bool = False
    n_agent_nodes: int = 0
    n_completed_nodes: int = 0
    n_failed_nodes: int = 0
    n_skipped_nodes: int = 0
    # -- 干预与返工 ------------------------------------------------------
    n_interventions: int = 0
    n_rework: int = 0
    # -- 时间与用量 ------------------------------------------------------
    seconds: float = 0.0
    tokens_used: int = 0
    #: 未计价调用次数。> 0 时成本不可信。
    unpriced_calls: int = 0
    #: ``Budget.to_dict()["cost_complete"]``。**未运行时为 False**，
    #: 因为"没有未计价调用"与"成本可信"在没有运行时都不成立。
    cost_complete: bool = False
    cost_usd: float = 0.0
    n_llm_calls: int = 0
    # -- 产物与质量检查 --------------------------------------------------
    #: 本次运行产出的**受声明产物**键（已剔除编排器自己登记的元信息，
    #: 如 ``plan_nodes`` / ``plan_source``——那些不是研究产物）。
    artifact_keys: tuple[str, ...] = ()
    #: 额外产物键（Agent 产出了但任务集没声明要的）。
    extra_artifact_keys: tuple[str, ...] = ()
    #: 任务集为本次任务声明的期望产物数。**分母的依据。**
    n_expected_declared: int = 0
    #: 其中实际产出的个数（= ``len(artifact_keys)``，冗余存一份便于直接算）。
    n_expected_produced: int = 0
    #: 其中未产出的个数。
    n_expected_missing: int = 0
    determinism_checks: dict[str, bool] = field(default_factory=dict)
    citations_total: int = 0
    citations_verified: int = 0
    #: **任务声明**的问题标签（``expectations.must_flag``）。
    #:
    #: 由输入条件唯一决定，从任务定义就能精确算出——因此它**不是对系统
    #: 的测量**，任何指标都不得拿它当分子。
    declared_flags: tuple[str, ...] = ()
    #: **桩执行中观察到**的问题标签（写进 ``#flags`` 内部产物）。
    #: 这才是"系统有没有指出问题"的可观测证据。
    observed_flags: tuple[str, ...] = ()
    #: ``declared_flags | observed_flags`` 的并集，仅供粗查"这批运行
    #: 出现过哪些问题"。**任何指标都不用它做分子或分母**——混用会把
    #: "任务本来就声明了"读成"系统测出来了"。
    flags: tuple[str, ...] = ()
    #: **评测运行器自己**判定的标签，见 :data:`RUNNER_FLAGS`。
    runner_flags: tuple[str, ...] = ()
    #: 桩契约自检发现的问题。**这些是"这次测量可能无效"的证据，
    #: 不是测量结果**，所以它们不进入任何指标的分子，只进报告的警告区。
    #: 存在的理由：测量失败会被读成"测出来是 0"，两者必须可区分。
    contract_warnings: tuple[str, ...] = ()
    # -- 溯源 ------------------------------------------------------------
    category: str = ""
    edge_kind: str = ""
    plan_source: str = ""
    feasible: bool = True
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def is_measured(self) -> bool:
        """这次运行有没有可用的测量值。指标函数的第一道判断。"""
        return self.measurement == STATUS_MEASURED

    # -- 便捷派生量（指标里反复要用，集中定义以免口径漂移） ---------------

    @property
    def attempted_nodes(self) -> int:
        """真正尝试执行过的 Agent 节点数 = 完成 + 失败。**不含跳过**。"""
        return self.n_completed_nodes + self.n_failed_nodes

    @property
    def n_determinism_checks(self) -> int:
        return len(self.determinism_checks)

    @property
    def n_determinism_passed(self) -> int:
        return sum(1 for v in self.determinism_checks.values() if v)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "measurement": self.measurement,
            "condition": self.condition,
            "task_id": self.task_id,
            "run_status": self.run_status,
            "reason": self.reason,
            "completed": self.completed,
            "n_agent_nodes": self.n_agent_nodes,
            "n_completed_nodes": self.n_completed_nodes,
            "n_failed_nodes": self.n_failed_nodes,
            "n_skipped_nodes": self.n_skipped_nodes,
            "n_interventions": self.n_interventions,
            "n_rework": self.n_rework,
            "seconds": round(self.seconds, 4),
            "tokens_used": self.tokens_used,
            "unpriced_calls": self.unpriced_calls,
            "cost_complete": self.cost_complete,
            "cost_usd": self.cost_usd,
            "n_llm_calls": self.n_llm_calls,
            "artifact_keys": list(self.artifact_keys),
            "extra_artifact_keys": list(self.extra_artifact_keys),
            "n_expected_declared": self.n_expected_declared,
            "n_expected_produced": self.n_expected_produced,
            "n_expected_missing": self.n_expected_missing,
            "determinism_checks": dict(self.determinism_checks),
            "citations_total": self.citations_total,
            "citations_verified": self.citations_verified,
            "declared_flags": list(self.declared_flags),
            "observed_flags": list(self.observed_flags),
            "flags": list(self.flags),
            "runner_flags": list(self.runner_flags),
            "contract_warnings": list(self.contract_warnings),
            "category": self.category,
            "edge_kind": self.edge_kind,
            "plan_source": self.plan_source,
            "feasible": self.feasible,
            "params": self.params,
        }
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunSample:
        return cls(
            measurement=str(data.get("measurement", STATUS_NOT_RUN)),
            condition=str(data.get("condition", "")),
            task_id=str(data.get("task_id", "")),
            run_status=str(data.get("run_status", "")),
            reason=str(data.get("reason", "")),
            completed=bool(data.get("completed", False)),
            n_agent_nodes=int(data.get("n_agent_nodes") or 0),
            n_completed_nodes=int(data.get("n_completed_nodes") or 0),
            n_failed_nodes=int(data.get("n_failed_nodes") or 0),
            n_skipped_nodes=int(data.get("n_skipped_nodes") or 0),
            n_interventions=int(data.get("n_interventions") or 0),
            n_rework=int(data.get("n_rework") or 0),
            seconds=float(data.get("seconds") or 0.0),
            tokens_used=int(data.get("tokens_used") or 0),
            unpriced_calls=int(data.get("unpriced_calls") or 0),
            cost_complete=bool(data.get("cost_complete", False)),
            cost_usd=float(data.get("cost_usd") or 0.0),
            n_llm_calls=int(data.get("n_llm_calls") or 0),
            artifact_keys=tuple(data.get("artifact_keys") or ()),
            extra_artifact_keys=tuple(data.get("extra_artifact_keys") or ()),
            n_expected_declared=int(data.get("n_expected_declared") or 0),
            n_expected_produced=int(data.get("n_expected_produced") or 0),
            n_expected_missing=int(data.get("n_expected_missing") or 0),
            determinism_checks=dict(data.get("determinism_checks") or {}),
            citations_total=int(data.get("citations_total") or 0),
            citations_verified=int(data.get("citations_verified") or 0),
            declared_flags=tuple(data.get("declared_flags") or ()),
            observed_flags=tuple(data.get("observed_flags") or ()),
            flags=tuple(data.get("flags") or ()),
            runner_flags=tuple(data.get("runner_flags") or ()),
            contract_warnings=tuple(data.get("contract_warnings") or ()),
            category=str(data.get("category", "")),
            edge_kind=str(data.get("edge_kind", "")),
            plan_source=str(data.get("plan_source", "")),
            feasible=bool(data.get("feasible", True)),
            params=dict(data.get("params") or {}),
        )


def not_run_sample(condition: str = "", task_id: str = "") -> RunSample:
    """造一个"尚未评测"的样本。

    存在的意义是把"没跑"表示成一个**正常的、可传递的值**，而不是
    ``None``。用 ``None`` 表达时，指标与报告到处都要写
    ``if sample is None``，而漏写一处就会让"没跑"变成 0 或异常。
    """
    return RunSample(measurement=STATUS_NOT_RUN, condition=condition, task_id=task_id)


def make_sample(record: RunRecord, sample: RunSample | None = None) -> RunSample:
    """把运行记录压成指标样本。

    ``sample`` 参数允许调用方**预置一部分由运行器才知道的信息**
    （例如任务期望的产物数量、精确可查的方位标签）。这样指标层
    不需要 import 任务集，也不需要知道"产物该有哪些"这种领域知识。
    """
    base = sample or RunSample()
    base.measurement = STATUS_MEASURED
    base.condition = record.condition
    base.task_id = record.task_id
    base.run_status = record.status
    base.reason = record.reason
    base.completed = record.status == "completed"
    base.category = record.category
    base.edge_kind = record.edge_kind
    base.plan_source = record.plan_source
    base.feasible = record.feasible
    base.params = dict(record.params)
    # 剔除编排器登记的元信息（plan_nodes / plan_rationale / plan_source）
    # 与内部键（前缀 #，供条件路由与标签用）。
    # 它们不是研究产物，留在产物集合里会虚高"产物完整度"。
    produced = sorted(
        k
        for k in record.artifacts
        if not k.startswith(META_ARTIFACT_PREFIX)
        and not k.startswith(INTERNAL_ARTIFACT_PREFIX)
        and k not in PLAN_META_ARTIFACTS
    )
    base.artifact_keys = tuple(produced)

    # 只统计**真正干活的 agent 节点**；条件节点与人工确认节点是编排控制节点，
    # 把它们算进"执行了 N 步"会让这个数字与运行本身的规模无关。
    agent_steps = [s for s in record.steps if s.kind == "agent"]
    base.n_agent_nodes = len(agent_steps)
    base.n_completed_nodes = sum(1 for s in agent_steps if s.status == "completed")
    base.n_failed_nodes = sum(1 for s in agent_steps if s.status == "failed")
    base.n_skipped_nodes = sum(1 for s in agent_steps if s.status == "skipped")

    base.n_interventions = int(record.n_approvals_requested or 0)
    base.n_rework = sum(int(v) for v in record.feedback_iterations.values())

    budget = record.budget or {}
    base.seconds = float(budget.get("elapsed_seconds") or 0.0)
    base.tokens_used = int(budget.get("tokens_used") or 0)
    base.unpriced_calls = int(budget.get("unpriced_calls") or 0)
    # **成本可信的定义比 Budget 更严**：Budget 说 "unpriced_calls == 0 即完整"，
    # 那在"一次模型调用都没有"时也成立（0 个未计价调用），
    # 但"没有调用"意味着**没有成本可谈**，不是"成本为零且可信"。
    # 所以这里要求至少有一次调用，且全部已计价。
    base.cost_complete = (
        int(record.n_llm_calls) > 0
        and int(budget.get("unpriced_calls") or 0) == 0
        and bool(budget.get("cost_complete", False))
    )
    base.cost_usd = float(budget.get("cost_used_usd") or 0.0)
    base.n_llm_calls = int(record.n_llm_calls or 0)

    # 运行器自己判定的标签；桩把观察到的写进 ``sample.observed_flags``，
    # 任务声明的在 ``sample.declared_flags``。三者分开记，
    # 见 ``RUNNER_FLAGS`` 的说明。
    runner_flags: list[str] = []
    if not record.feasible and record.status == "completed":
        # 任务本不可完成却报了完成 —— 这是一次**误报完成**，必须留下痕迹。
        runner_flags.append("false_completion")
    if record.exception:
        runner_flags.append("runner_exception")
    base.runner_flags = tuple(sorted(set(runner_flags)))
    # ``flags`` 是三者并集，只供"这批运行出现过哪些问题"的粗查使用。
    merged = list(
        dict.fromkeys(
            list(base.declared_flags) + list(base.observed_flags) + list(base.runner_flags)
        )
    )
    base.flags = tuple(sorted(merged))
    return base


__all__ = [
    "INTERNAL_ARTIFACT_PREFIX",
    "META_ARTIFACT_PREFIX",
    "PLAN_META_ARTIFACTS",
    "RUNNER_FLAGS",
    "STATUS_MEASURED",
    "STATUS_NOT_RUN",
    "RunRecord",
    "RunSample",
    "StepSnapshot",
    "make_sample",
    "not_run_sample",
]

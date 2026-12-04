"""编排引擎：八种编排模式的统一实现。

## 与现有 `PlanningControl` 的关系

**不复用它，也不改它。** 原因有三，都有代码证据（来自对
`denario/core/planning_control.py` 的逐行审查）：

1. **它的控制智能体不控制。** `control_step` 的返回值在
   `planning_control.py:601` 被赋给 `record`，此后直到 `:670` 再无任何引用。
   ``ControlRecord.next_agent`` 被解析、被写进事件、被写进 plan.json，
   但**从未被读取用于转移**。也就是说路由事实上完全由 planning 阶段
   产出的计划决定，"条件路由"在那一层不存在。
2. **它的轮数上限不封顶真实调用。** `_call`（`:462-473`）只覆盖
   plan_setter / planner / plan_reviewer / control / terminator 五类调用；
   handler 内部的 LLM 调用（如 `analysis.py:377`）直接走
   ``call_llm_stream``，不进 `nrounds` 计数。
3. **它是单指针串行循环**（`:590-670`），没有并行、没有返工回环、
   没有人工确认点、没有预算闸门。

任务书第 3.1 节要求"优先基于现有 PlanningControl 实现"，但也要求
"不要在没有明确必要性的情况下引入其他编排框架"。这里的选择是
**第三种**：不引入框架、也不改造那个类，而是新写一个编排引擎，
把它的**确定性终止规则与 nfails 语义保留下来**（见
:mod:`researchflow.orchestrator.termination`），并补上它缺的能力。

## 八种编排模式怎么落地

任务书第 5.2 节列出 Sequential / Parallel / Conditional / Feedback Loop /
Human-in-the-loop / Retry / Skip / Cancel。它们**不是八个独立的执行器**，
而是同一个主循环里的八种情况：

===========================================  ==========================================
模式                                          在哪个函数
===========================================  ==========================================
Sequential                                    主循环按依赖顺序推进（天然行为）
Parallel                                      主循环每轮取全部就绪节点，可并发派发
Conditional                                   :func:`resolve_condition` + 节点 kind
Feedback Loop                                 :meth:`Orchestrator._apply_review`
Human-in-the-loop                             :meth:`Orchestrator._await_approval`
Retry                                         主循环内的 attempts 判定
Skip                                           :meth:`Orchestrator._skip_node`
Cancel                                        :meth:`Orchestrator.cancel`
===========================================  ==========================================

这样做的理由是它们**共享同一份状态**（计划、上下文、预算、事件流）。
拆成八个执行器会导致状态要跨执行器传递，而"哪些节点已经跑过"这种问题
会在多个地方各有一份答案。
"""

from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, ClassVar

from researchflow.core import dag
from researchflow.core.context import (
    EVENT_APPROVAL_GRANTED,
    EVENT_APPROVAL_REQUESTED,
    EVENT_APPROVAL_RESOLVED,
    EVENT_BUDGET_EXCEEDED,
    EVENT_ERROR,
    EVENT_FEEDBACK_LOOP,
    EVENT_PLAN_APPROVAL_REQUIRED,
    EVENT_ROUTE_DECISION,
    EVENT_RUN_FINISHED,
    EVENT_RUN_STARTED,
    EVENT_STATUS_CHANGED,
    EVENT_STEP_FINISHED,
    EVENT_STEP_RETRY,
    EVENT_STEP_SKIPPED,
    EVENT_STEP_STARTED,
    EVENT_TERMINATED,
    TaskContext,
)
from researchflow.core.protocol import AgentSpec
from researchflow.core.registry import AgentDisabledError, AgentNotFoundError, AgentRegistry
from researchflow.core.status import (
    RunStatus,
    StepStatus,
    check_run_transition,
    check_step_transition,
)
from researchflow.core.types import (
    AgentInput,
    AgentOutput,
    FeedbackRule,
    PlanNode,
    ReviewVerdict,
    TaskPlan,
)

# --------------------------------------------------------------------------
# 终止条件
# --------------------------------------------------------------------------


class TerminationReason(str):
    """终止原因。用字符串子类便于直接序列化，同时提供常量。"""

    PLAN_COMPLETED = "plan_completed"
    MAX_ROUNDS = "max_rounds"
    MAX_CODE_FAILURES = "max_code_failures"
    BUDGET_TOKENS = "budget_tokens"
    BUDGET_COST = "budget_cost"
    BUDGET_SECONDS = "budget_seconds"
    CANCELLED = "cancelled"
    UNRECOVERABLE = "unrecoverable_error"
    #: 收到暂停请求而停下。**与 ``CANCELLED`` 必须分开**：
    #: 取消是终态、不可续跑；暂停只是"现在停下，等用户处理"，
    #: 之后可以带着同一份计划继续。见 ``Orchestrator._halt``。
    HALTED = "halted"


@dataclass
class Budget:
    """Token 与成本预算。

    任务书第 5.4 节要求支持"达到 Token 或成本预算"终止。实测确认
    `denario` 侧**只有单次调用上限，没有累计预算闸门**（`config.py:134`
    的 ``max_tokens`` 是单次；``context_limit`` 与 ``max_recent_messages``
    定义了但全仓无使用点）。所以累计预算必须在本层做。

    ``max_cost_usd`` 为 ``None`` 表示**不设成本闸门**，而不是成本为 0。
    价格未知的模型不计入成本，但会被记录（见 :meth:`is_priced`），
    这样界面能显示"有 N 次调用未计价"而不是假装成本准确。
    """

    max_tokens: int | None = None
    max_cost_usd: float | None = None
    max_seconds: float | None = None

    #: 允许从**外部请求**（HTTP 的 ``budget`` 字段）设置的字段。
    #:
    #: 其余字段是运行期累加的状态（用了多少 token / 多少钱、未计价次数），
    #: 让客户端能传它们等于允许"把已用预算重置成 0" —— 那会直接把预算
    #: 闸门废掉。所以这里显式列出可配置项，而不是"凡是字段就能填"。
    CONFIG_FIELDS: ClassVar[tuple[str, ...]] = (
        "max_tokens", "max_cost_usd", "max_seconds",
    )

    tokens_used: int = 0
    cost_used: float = 0.0
    started_at: float = field(default_factory=time.time)
    #: 未计价调用次数。
    unpriced_calls: int = 0

    #: 单价表（每 100 万 token 的美元价）。**只收录确知的价格。**
    #:
    #: 网关上这三个模型的公开定价我们没有可靠来源，所以这里刻意留空。
    #: 任务书第 9.13 节：缺少可靠价格信息的一律标记为未知，
    #: 不得伪造精确成本。要启用成本统计，用
    #: :meth:`set_price` 显式配置，或设好环境变量后由部署方填充。
    PRICES: dict[str, tuple[float, float]] = field(default_factory=dict)

    def set_price(self, model: str, input_per_mtok: float, output_per_mtok: float) -> None:
        """显式配置某模型的价格（美元/百万 token）。"""
        self.PRICES[model] = (input_per_mtok, output_per_mtok)

    def is_priced(self, model: str) -> bool:
        return bool(model) and model in self.PRICES

    def add_call(self, *, model: str, input_tokens: int, output_tokens: int) -> None:
        self.tokens_used += max(0, input_tokens) + max(0, output_tokens)
        if self.is_priced(model):
            pin, pout = self.PRICES[model]
            self.cost_used += (
                max(0, input_tokens) / 1_000_000 * pin
                + max(0, output_tokens) / 1_000_000 * pout
            )
        else:
            self.unpriced_calls += 1

    @property
    def elapsed(self) -> float:
        return time.time() - self.started_at

    def exceeded(self) -> TerminationReason | None:
        """返回被触发的预算类型，未超则 None。"""
        if self.max_tokens is not None and self.tokens_used >= self.max_tokens:
            return TerminationReason.BUDGET_TOKENS
        if self.max_cost_usd is not None and self.cost_used >= self.max_cost_usd:
            return TerminationReason.BUDGET_COST
        if self.max_seconds is not None and self.elapsed >= self.max_seconds:
            return TerminationReason.BUDGET_SECONDS
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_tokens": self.max_tokens,
            "max_cost_usd": self.max_cost_usd,
            "max_seconds": self.max_seconds,
            "tokens_used": self.tokens_used,
            "cost_used_usd": round(self.cost_used, 6),
            "elapsed_seconds": round(self.elapsed, 1),
            "unpriced_calls": self.unpriced_calls,
            # 成本是否可信：有任何未计价调用时为 False
            "cost_complete": self.unpriced_calls == 0,
        }


@dataclass
class RunLimits:
    """终止相关的上限，集中一处便于审查。

    刻意**不把它们散进主循环**——任务书第 5.4 节列了 7 条终止条件，
    散着写无法回答"到底有几个终止点、各是什么"。
    """

    max_rounds: int = 200
    #: 代码执行失败次数上限。**对应论文的 nfails**，只算代码执行失败，
    #: 不是所有 Agent 的失败（任务书第 5.4 节明确要求不得混为一谈）。
    max_code_failures: int = 3
    #: 单个节点最多尝试几次（含首次）。
    max_attempts_per_step: int = 3
    #: 并行度上限。1 表示串行。
    max_parallel: int = 1
    #: 人工确认超时（秒）。None 表示无限等待。
    approval_timeout: float | None = None
    #: 是否自动修复计划里缺失的阶段顺序依赖（见 ``workflows.enforce_ordering``）。
    #:
    #: **默认开启**，因为不修的话真实运行会失败：实测 Planner 生成过
    #: "literature 与 idea 并列为根节点"的计划，两者被并行调度，
    #: literature 立刻因缺 idea.md 抛 FileNotFoundError，整个运行 failed。
    #:
    #: 关掉它（``False``）时只检测并记录违规、不改计划 ——
    #: **评测"计划质量"这个指标时必须关掉**：那时我们想知道 Planner
    #: 排得对不对，而不是想知道修复器能不能兜住。
    repair_ordering: bool = True
    #: 计划生成后**是否停下等用户确认**（V2.0 人机协同闸门，任务书第 7 节）。
    #:
    #: ``True`` 时 ``generate_plan()`` 在把计划落进上下文之后抛出
    #: :class:`PlanApprovalRequired`，**一个业务 Agent 都不会被调用**。
    #: 调用方（``web/runs.py``）接住它，把运行置为 ``waiting_plan_approval``；
    #: 用户确认后再开线程调 ``Orchestrator.resume_after_plan_approval()`` 继续。
    #:
    #: **默认 False**：评测、离线管线、脚本化验证都不该被一个人工闸门挂住。
    #: 只有"用户点按钮发起的一次研究"才把它打开。
    require_plan_approval: bool = False

    #: 允许从**外部请求**（HTTP 的 ``limits`` 字段）设置的字段。
    #: 见 :attr:`Budget.CONFIG_FIELDS` 的说明：``require_plan_approval``
    #: 不在其中 —— 它由"是不是交互式运行"决定（见 ``web/runs.py``），
    #: 让客户端能传它等于允许绕过人工确认闸门。
    CONFIG_FIELDS: ClassVar[tuple[str, ...]] = (
        "max_rounds",
        "max_code_failures",
        "max_attempts_per_step",
        "max_parallel",
        "approval_timeout",
    )


class PlanApprovalRequired(Exception):
    """计划已生成，正在等待用户确认。**这不是错误，是控制流。**

    刻意用异常而不是返回值：:meth:`Orchestrator.generate_plan` 的调用方
    （``web/runs.py`` 里的 ``worker``）需要在"计划已就绪但还不能跑"这一点上
    交还控制权，同时还要继续走收尾落盘逻辑。用返回值的话，调用方需要层层
    判断；忘了判断的后果是**用户还没确认，代码就已经被执行了** ——
    而"忘了判断"用异常表达时会变成一次显式崩溃，这正是我们要的失败方向。

    任务书第 7 节：

    > 用户提交研究需求后，Planner 生成结构化计划，但**暂不启动后续业务 Agent**。
    > 禁止在用户尚未确认时启动代码执行。
    """

    def __init__(self, plan: Any) -> None:
        n = len(getattr(plan, "nodes", []) or [])
        super().__init__(f"计划已生成（{n} 个节点），等待用户确认后再执行")
        self.plan = plan


#: 支持的条件名 → 判定函数（收上下文，返回 bool）。
#:
#: **刻意不用 eval。** 用受限的具名谓词表，理由：
#:
#: * 计划可能来自 LLM，`eval` 一个模型生成的表达式等于把任意代码执行
#:   权限交给它——而任务书第九节明确禁止 Agent 未经授权执行高风险操作
#: * 具名谓词是可枚举、可文档化、可测试的；表达式不是
#: * 未知条件名会**报错**而不是默默求值为 False——静默 False 会让
#:   "条件写错了"表现成"节点被跳过了"，极难排查
def _cond_has_data(inputs: dict, options: dict) -> bool:
    # ⚠ 已知缺口 D39：在真实运行里这个谓词**恒为真**。
    #
    # ``inputs`` 传进来的是整个 ``ctx.artifacts``（见 _run_condition），
    # 而 _mark_planning_done 会在**主循环开始之前**就往里面写
    # ``plan_nodes`` / ``plan_rationale`` / ``plan_source``。
    # 于是求值那一刻 ``bool(inputs)`` 已恒为真，下面 ``has_uploads``
    # 这个回退分支**永远走不到**。
    #
    # 所以模板里的 check_data 节点在任何真实运行里都只会输出"是"。
    # 它同时也没有下游，因此不控制任何节点（详见 workflows.py 开头一节）。
    #
    # 这里**刻意不修**：把 inputs 收窄成"只看上传的数据"会让
    # "数据由代码自己生成"的任务被判为无数据；若同时把 check_data
    # 接到 engineer 上，那些任务会被误跳。误跳的代价高于多跑一个节点。
    return bool(inputs) or bool(options.get("has_uploads"))


def _cond_has_literature(inputs: dict, options: dict) -> bool:
    return bool(options.get("enable_literature", True))


def _cond_needs_code(inputs: dict, options: dict) -> bool:
    return bool(options.get("enable_code_execution"))


def _cond_has_results(inputs: dict, options: dict) -> bool:
    return bool(inputs.get("results"))


def _cond_always(_inputs: dict, _options: dict) -> bool:
    return True


CONDITIONS: dict[str, Any] = {
    "has_data": _cond_has_data,
    "has_literature": _cond_has_literature,
    "needs_code": _cond_needs_code,
    "has_results": _cond_has_results,
    "always": _cond_always,
}


class UnknownConditionError(KeyError):
    """计划里用了未注册的条件名。"""

    def __init__(self, name: str) -> None:
        known = ", ".join(sorted(CONDITIONS))
        super().__init__(f"未知条件 {name!r}；已注册: {known}")
        self.name = name


def resolve_condition(name: str, inputs: dict, options: dict) -> bool:
    """求值一个具名条件。未知名字直接抛错（见 ``CONDITIONS`` 的说明）。"""
    fn = CONDITIONS.get(name)
    if fn is None:
        raise UnknownConditionError(name)
    return bool(fn(inputs, options))


# --------------------------------------------------------------------------
# 结果
# --------------------------------------------------------------------------


@dataclass
class RunResult:
    """一次编排运行的结果。"""

    run_id: str
    status: str
    reason: str
    rounds: int = 0
    n_steps_run: int = 0
    n_steps_skipped: int = 0
    n_steps_failed: int = 0
    code_failures: int = 0
    feedback_iterations: dict[str, int] = field(default_factory=dict)
    budget: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, Any] = field(default_factory=dict)
    errors: list[dict[str, Any]] = field(default_factory=list)
    #: 质量验收结论。``passed=False`` 表示审核未通过且返工已耗尽。
    #: 单独成字段而不只发事件：界面与评测要能直接读到它，
    #: 不能要求消费者去解析事件流。
    quality_gate: dict[str, Any] = field(
        default_factory=lambda: {"passed": True, "exhausted": []}
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "reason": self.reason,
            "rounds": self.rounds,
            "n_steps_run": self.n_steps_run,
            "n_steps_skipped": self.n_steps_skipped,
            "n_steps_failed": self.n_steps_failed,
            "code_failures": self.code_failures,
            "feedback_iterations": self.feedback_iterations,
            "budget": self.budget,
            "n_artifacts": len(self.artifacts),
            "quality_gate": self.quality_gate,
            "errors": self.errors,
        }


class RunCancelled(Exception):
    """用户主动取消。"""


# --------------------------------------------------------------------------
# 编排器
# --------------------------------------------------------------------------


class Orchestrator:
    """中央编排器。

    ## 确定性控制核心

    任务书第 3.1 节：

    > Orchestrator 应以确定性程序逻辑为控制核心，允许 LLM 提供规划及路由
    > 建议，但不能将全部流程控制权交给 LLM。

    本类的落地方式：

    * **代码决定**：状态转换合法性（`core/status.py`）、依赖是否满足
      （`core/dag.py`）、是否终止（:meth:`_check_termination`）、
      重试次数、预算闸门、返工上限
    * **LLM 建议**：计划内容（Planner）、路由倾向（Control/Reviewer）
    * **非法建议被拒绝并记录**：指向未注册 Agent、超出返工上限、
      跳过必需节点的建议一律不执行，写 ``route_rejected`` 事件
    """

    def __init__(
        self,
        *,
        registry: AgentRegistry,
        context: TaskContext,
        runtime: Any,
        limits: RunLimits | None = None,
        budget: Budget | None = None,
        stream_events: bool = True,
    ) -> None:
        self.registry = registry
        self.ctx = context
        self.runtime = runtime
        self.limits = limits or RunLimits()
        self.budget = budget or Budget()
        self.stream_events = stream_events

        self.plan: TaskPlan | None = None
        self.status = RunStatus.PENDING
        self.reason = ""
        self._rounds = 0
        self._code_failures = 0
        self._cancel = threading.Event()
        #: "立即停下"信号。与 ``_cancel`` 分开是必要的：
        #:
        #: * ``_cancel`` 表达的是"用户取消"，最终状态是 ``cancelled``，
        #:   且取消后**不该再续跑**；
        #: * ``_halt`` 表达的是"现在停下，但任务没被放弃"——V2.0 用它把
        #:   "计划已生成、等待确认"这次停下与真正的取消区分开。
        #:
        #: 一个 Event 只能表达一件事。把两种语义压进 ``_cancel``
        #: 会让"确认计划"这一步在事件流里显示成"用户取消"。
        self._halt = threading.Event()
        self._lock = threading.RLock()
        #: 事件订阅者（SSE 用）。收 (event_dict) 无返回值。
        self._subscribers: list[Any] = []
        #: 人工审批结果：step_id → (approved, comment)
        self._approvals: dict[str, tuple[bool, str]] = {}
        #: 已应用的返工次数：from_node → 次数
        self._feedback_used: dict[str, int] = {}
        #: 已经被"消费"（用来触发或尝试触发返工）的审核结论，按节点 id 记。
        #: 见 ``_sync_review_verdicts`` 里对去重必要性的说明。
        self._review_consumed: set[str] = set()
        #: 返工耗尽仍未通过的审核结论（质量验收未通过的事实记录）。
        #: 见 ``_finalize`` 里"返工耗尽不得放行"的说明。
        self._quality_gate_events: list[dict[str, Any]] = []
        #: 最近一次实际返工的目标节点：from_node → 目标节点 id。
        #: 用来表达"这个审核节点的返工对象已经定下来了"。
        self._review_consumed_targets: dict[str, str] = {}
        #: 本轮循环里"返工次数用尽"的审核节点：from_node → 目标节点 id。
        #:
        #: 与 ``_review_consumed_targets`` 配合使用，缺一不可：
        #: 前者说明"改过了"，后者说明"是因为次数用尽才停的"。
        #: 只有两者同时成立才是**质量验收未通过**；只满足前者会被
        #: ``max_rounds`` / 预算终止误触发（见 ``_apply_review`` 的说明）。
        #: 每次真正应用返工时会把这个节点的记录清掉，所以它表达的是
        #: "**本次**循环结束的原因是返工耗尽"，不是历史事实。
        self._exhausted_feedback_nodes: dict[str, str] = {}
        self._results: list[RunResult] | None = None

    # -- 状态 ------------------------------------------------------------

    def _set_status(self, new: RunStatus, *, reason: str = "") -> None:
        """唯一的状态变更入口，强制走转换表。"""
        with self._lock:
            old = self.status
            self.status = check_run_transition(old, new)
        self.ctx.emit(
            EVENT_STATUS_CHANGED,
            message=f"{old.value} → {self.status.value}" + (f"（{reason}）" if reason else ""),
            old=old.value,
            new=self.status.value,
            reason=reason,
        )
        if reason:
            self.reason = reason

    def _set_step(self, node: PlanNode, new: StepStatus, *, message: str = "") -> None:
        """唯一的状态变更入口，强制走转换表。

        ``node.status`` 与 ``StepRecord.status`` 一律存**字符串**（枚举的
        ``.value``），不存枚举对象本身。理由：计划要序列化成 JSON，
        还有一个 ``from_dict`` 回来的路径；一旦某处存了枚举、某处存了字符串，
        ``StepStatus(node.status)`` 在字符串上会直接抛 ``ValueError``，
        而错误现场与真正的起因隔了好几层，极难定位。
        """
        old = StepStatus(node.status)
        new_status = check_step_transition(old, new)
        node.status = new_status.value
        rec = self.ctx.step(node.id, node.agent_id)
        rec.status = new_status.value
        if message:
            self.ctx.emit(
                EVENT_STATUS_CHANGED,
                step_id=node.id,
                agent_id=node.agent_id,
                message=(
                    f"步骤 {node.id}: {old.value} → {new_status.value}（{message}）"
                ),
                old=old.value,
                new=new_status.value,
            )

    def _claim(self, node: PlanNode) -> None:
        """把一个节点从 PENDING 认领为 RUNNING。

        **必须经过 READY。** 状态机刻意规定 ``PENDING → READY → RUNNING``，
        不允许直接跳到 RUNNING。这不是多余的步骤，它表达的语义是：

        * ``READY`` = 依赖已满足、被编排器选中，但还没开始
        * ``RUNNING`` = 真的在跑了

        合并这两步会让"已选中但卡住"这种状态无法表达——而并行执行时
        正是靠这个区分来判断某个节点到底是"排队中"还是"卡死了"。
        """
        if node.status == StepStatus.PENDING.value:
            self._set_step(node, StepStatus.READY)
        self._set_step(node, StepStatus.RUNNING)

    # -- 事件订阅 --------------------------------------------------------

    def subscribe(self, sink: Any) -> None:
        """注册一个事件订阅者（供 SSE 推送）。"""
        self._subscribers.append(sink)

    def _publish(self, event: Any) -> None:
        if not self.stream_events:
            return
        payload = event.to_dict()
        for sink in list(self._subscribers):
            try:
                sink(payload)
            except Exception:  # noqa: BLE001
                # 订阅者（网络连接）出问题不能影响任务执行。
                # 这里必须吞掉，但**记一条事件**，否则"事件丢了"会无声无息。
                self.ctx.emit(
                    EVENT_ERROR,
                    message=f"事件订阅者推送失败: {type(sink).__name__}",
                )

    # -- 取消与审批 ------------------------------------------------------

    def cancel(self, reason: str = "用户取消") -> None:
        """请求取消（任务书第 5.2 节的 Cancel 模式）。

        只是**置标志**，不直接改状态——状态变更统一由主循环在安全的
        检查点完成，避免从另一个线程改状态导致状态机混乱。
        """
        self._cancel.set()
        self.ctx.emit(EVENT_TERMINATED, message=f"收到取消请求: {reason}")

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def request_halt(self, reason: str = "") -> None:
        """请求**在当前轮次结束后停下**，但任务不算被放弃。

        V2.0 用它实现"计划已生成，等用户确认"这一次停下：运行被置为
        ``waiting_plan_approval``，之后可以带着同一份计划继续跑。
        与 :meth:`cancel` 的区别见 ``_halt`` 的注释。

        同时唤醒可能正在等审批的线程（见 :meth:`_await_approval`），
        否则一个卡在 ``time.sleep(0.2)`` 循环里的线程会让"停下"永远不生效。
        """
        self._halt.set()
        self.ctx.emit(
            EVENT_TERMINATED,
            message=(
                f"收到暂停请求（等待用户处理）: {reason}"
                if reason
                else "收到暂停请求（等待用户处理）"
            ),
        )

    @property
    def halted(self) -> bool:
        return self._halt.is_set()

    def clear_halt(self) -> None:
        """清掉暂停标志，允许继续执行（``resume_after_plan_approval`` 用）。"""
        self._halt.clear()

    def resolve_approval(self, step_id: str, approved: bool, comment: str = "") -> None:
        """外部（Web API）批准或驳回某个等待审批的节点。"""
        self._approvals[step_id] = (approved, comment)
        self.ctx.emit(
            EVENT_APPROVAL_RESOLVED,
            step_id=step_id,
            message=f"{'批准' if approved else '驳回'} {step_id}"
            + (f"：{comment}" if comment else ""),
            approved=approved,
            comment=comment,
        )

    def _await_approval(
        self,
        node: PlanNode,
        timeout: float | None,
        *,
        halt_on_approval: bool = False,
    ) -> tuple[bool, bool]:
        """等待人工审批（Human-in-the-loop）。

        返回 ``(是否通过, 是否自动批准)``。

        **超时不等于批准。** 没等到就返回 False，节点被跳过并记原因。
        "超时视为通过"这类默认会让审批形同虚设。

        ``halt_on_approval=True``（交互式运行）时，**不在这里阻塞等待**：
        立刻发出中断信号并返回未通过，由主循环判定 ``HALTED`` 并退出。
        这纠正了一个真实缺陷：原先 ``web/runs.py`` 调
        ``orch.run(approve_all=True)``，于是计划内的 ``human_approval``
        节点**永远被自动批准**，"人工确认"成了装饰。

        ``approve_all`` 模式（无人值守/测试）下，``run()`` 会在开始前就把
        这批审批结果预置进 ``_approvals``，所以下面的循环**第一次迭代**
        就会命中 —— 不进入 sleep，也不等超时。
        """
        self.ctx.emit(
            EVENT_APPROVAL_REQUESTED,
            step_id=node.id,
            agent_id=node.agent_id,
            message=f"节点 {node.id} 等待人工确认",
        )
        # 状态机规定 PENDING 不能直接到 WAITING_APPROVAL：
        # "审批中"是从"已就绪"进入的运行态，不是从"待处理"直接跳过去的。
        if node.status == StepStatus.PENDING.value:
            self._set_step(node, StepStatus.READY)
        self._claim(node)

        # 预置批准（无人值守）：不再进 WAITING_APPROVAL，
        # 因为根本没有"等待"发生，把它记成等待会污染事件流。
        preset = self._approvals.pop(node.id, None)
        if preset is not None and preset[0]:
            self.ctx.emit(
                EVENT_APPROVAL_RESOLVED,
                step_id=node.id,
                message=f"节点 {node.id} 已批准（无人值守模式，未实际等待）",
                approved=True,
                auto=True,
            )
            return True, True

        self._set_step(node, StepStatus.WAITING_APPROVAL)
        if halt_on_approval:
            # 交互式运行：把控制权交回用户，不占用线程空转等待。
            self.ctx.emit(
                EVENT_APPROVAL_RESOLVED,
                step_id=node.id,
                message=(
                    f"节点 {node.id} 需要用户确认，本次执行在此暂停"
                    "（用户处理后可从该节点继续）"
                ),
                approved=False,
                halted=True,
            )
            self.request_halt(f"节点 {node.id} 需要人工确认")
            return False, False

        deadline = None if timeout is None else time.time() + timeout

        while True:
            if self.cancelled:
                return False, False
            # 暂停请求也要能打断等待。否则一个卡在等审批的线程会让
            # "计划暂停"/"任务暂停"这类操作永远不生效 —— 界面显示已暂停，
            # 线程还在 0.2 秒一轮地空转，服务重启后才发现它从没停过。
            if self.halted:
                self.ctx.emit(
                    EVENT_APPROVAL_RESOLVED,
                    step_id=node.id,
                    message=f"节点 {node.id} 等待被暂停请求打断，未获批",
                    approved=False,
                    halted=True,
                )
                return False, False
            got = self._approvals.pop(node.id, None)
            if got is not None:
                approved, comment = got
                self.ctx.emit(
                    EVENT_APPROVAL_RESOLVED,
                    step_id=node.id,
                    message=(
                        f"节点 {node.id} {'批准' if approved else '驳回'}"
                        + (f"：{comment}" if comment else "")
                    ),
                    approved=approved,
                    comment=comment,
                    auto=False,
                )
                return approved, False
            if deadline is not None and time.time() > deadline:
                self.ctx.emit(
                    EVENT_APPROVAL_RESOLVED,
                    step_id=node.id,
                    message=f"节点 {node.id} 审批超时（{timeout}s），视为未通过",
                    approved=False,
                    timeout=True,
                )
                return False, False
            time.sleep(0.2)

    # -- 终止判定 --------------------------------------------------------

    def _check_termination(self) -> TerminationReason | None:
        """集中判定所有终止条件。返回触发的原因，未触发返回 None。

        顺序有讲究：**取消与预算先查**。如果用户已经取消，再花预算跑一步
        是浪费；如果预算已尽，继续跑会让"超预算"变成"严重超预算"。
        """
        if self.cancelled:
            return TerminationReason.CANCELLED
        # 暂停必须排在预算与轮次之前判定：用户按了"暂停"之后，
        # 再把当前轮的预算花掉、或者因为轮次上限报一个"已达最大轮次"，
        # 都会让界面上显示的原因与真实原因不符。
        if self.halted:
            return TerminationReason.HALTED
        if self._rounds >= self.limits.max_rounds:
            return TerminationReason.MAX_ROUNDS
        if self._code_failures >= self.limits.max_code_failures:
            return TerminationReason.MAX_CODE_FAILURES
        over = self.budget.exceeded()
        if over is not None:
            return over
        return None

    # -- 计划生成 --------------------------------------------------------

    def generate_plan(self, *, template: TaskPlan | None = None) -> TaskPlan:
        """让 Planner 出计划，失败则回退模板。

        ``template`` 非 ``None`` 时**直接用它，完全不调用 Planner**。
        这个语义很重要：调用方给出模板就等于声明"我已决定用这份计划"，
        此时再去调一次 LLM 是浪费，而且会引出一个矛盾 ——
        LLM 若也产出了计划，到底听谁的？早期版本忽略了这个参数，
        结果 ``template_only=True`` 的离线运行仍然真的去调了模型，
        在无 key 环境下白白失败并浪费两次调用。

        Planner 输出不可用时（解析失败、指了未注册的 Agent、造了环），
        **回退必须可见**：``plan.source`` 标为 ``template``，
        并写一条 ``route_decision`` 事件说明回退原因。
        假装 LLM 规划成功了会让评测结果失真。
        """
        from researchflow.core.types import SchemaError

        planner = None
        if (
            template is None
            and self.registry.has("planner")
            and self.registry.get("planner").enabled
        ):
            planner = self.registry.get("planner")
            self.ctx.emit(
                EVENT_ROUTE_DECISION,
                message="调用 Planner 生成计划",
                planner_called=True,
            )

        if planner is not None:
            # 把上游模块的阶段顺序约束显式交给 Planner。
            #
            # 这一步是**必须的，不是锦上添花**：实跑时 Planner 生成了把
            # research_idea 与 literature_search 并行的计划，而
            # run_literature 第一行就要求 idea.md 已存在，于是第二个节点
            # 就抛 FileNotFoundError，整条流程直接断掉。
            # Planner 无法从 Agent 描述里推断出这条约束，只能明确告诉它。
            from researchflow.orchestrator.workflows import ordering_constraints_text
            from researchflow.tools import get_tool_registry

            out = self._invoke(
                planner,
                AgentInput(
                    run_id=self.ctx.run_id,
                    step_id="__planning__",
                    agent_id="planner",
                    payload={
                        "requirement": self.ctx.requirement,
                        "available_agents": self.registry.catalog(enabled_only=True),
                        # 专业工具目录，同样来自注册表而非硬编码。
                        # 计划里能指定的工具因此**必然存在**——
                        # 这条性质由 test_rf_btc_tool.py 的断言钉住。
                        "available_tools": get_tool_registry().catalog(),
                        "options": self.ctx.options,
                        # uploads 是一份 dict（名 → 路径/内容），
                        # Planner 只需要知道有哪些文件，所以给键名列表
                        "uploads": sorted(self.ctx.uploads),
                        "ordering_constraints": ordering_constraints_text(),
                    },
                ),
            )
            if out.ok and out.artifacts.get("plan_nodes"):
                try:
                    nodes = [PlanNode.from_dict(n) for n in out.artifacts["plan_nodes"]]
                    # Planner 可能漏掉 planner 节点自身；补一个，
                    # 否则计划里没有"规划"这一步，可视化会缺头。
                    plan = TaskPlan(
                        nodes=nodes,
                        feedback=_default_feedback(nodes),
                        source="planner",
                        rationale=out.artifacts.get("plan_rationale", ""),
                    )
                    plan.validate()
                    self._validate_plan_agents(plan)
                    self._report_ordering_violations(plan, source="planner")
                    self.plan = plan
                    self.ctx.plan = plan.to_dict()
                    self._mark_planning_done(plan)
                    self._annotate_phases(plan)
                    # 计划确认闸门。放在 _mark_planning_done 之后：
                    # 计划节点必须已标为已完成，否则用户确认后 resume 时
                    # run() 会把 Planner 再调一次，执行的就不是他批准的那份。
                    self._plan_gate(plan)
                    return plan
                except (SchemaError, AgentNotFoundError, AgentDisabledError) as exc:
                    self.ctx.emit(
                        EVENT_ROUTE_DECISION,
                        message=f"Planner 计划不可用，回退到默认模板：{exc}",
                        planner_error=str(exc),
                    )
            else:
                self.ctx.emit(
                    EVENT_ROUTE_DECISION,
                    message=f"Planner 未产出计划，回退到默认模板：{out.error or out.summary}",
                    planner_error=out.error,
                )

        if template is None:
            from researchflow.orchestrator.workflows import default_research_workflow

            template = default_research_workflow()
        template.validate()
        self._validate_plan_agents(template)
        self._report_ordering_violations(template, source="template")
        self.plan = template
        self.ctx.plan = template.to_dict()
        self._mark_planning_done(template)
        self._annotate_phases(template)
        # 回退到模板**不是**跳过审批的理由：模板里同样有会执行代码的
        # engineer 节点，用户没确认之前一样不许跑。
        self._plan_gate(template)
        return template

    # -- V2.0：阶段标注与计划确认闸门 ------------------------------------

    def _annotate_phases(self, plan: TaskPlan) -> None:
        """把用户层阶段写进每个 agent 节点的 ``payload["phase"]``。

        ## 为什么写进 payload 而不是加一个字段

        ``PlanNode`` 的字段集是**落盘协议**（``plan.json``），加字段意味着
        ``from_dict`` 也要跟着改，而 ``from_dict`` 是向后兼容的边界 ——
        旧运行的计划快照没有这个字段，加必填字段会让它们全部读不回来。

        ``payload`` 是计划作者的自由字段，本来就会原样落盘、原样读回，
        所以它是"附加归属信息"最合适的落点。

        ## 为什么是"写进计划"而不是"前端算"

        阶段归属按 ``agent_id`` + ``payload.stage`` 匹配。如果前端自己算，
        就等于前端持有一份"哪个 Agent 属于哪个阶段"的表 ——
        一旦后端新增 Agent 或调整阶段定义，前端会静默显示错误的归属。
        写进计划之后，**计划快照本身就是阶段归属的权威记录**，
        V2.0 之后的运行在 ``plan.json`` 里能直接查到当时是怎么归类的。

        ## 覆盖已有值吗

        不覆盖。Planner 若自己写了 ``payload["phase"]``（我们在提示里
        鼓励它这样做），那是计划作者的显式意图，优先级高于我们的推断。
        """
        from researchflow.product.phases import (
            OTHER_PHASE_ID,
            phase_for_agent,
        )

        for node in plan.nodes:
            if node.kind != "agent" or not node.agent_id:
                continue
            existing = node.payload.get("phase")
            if isinstance(existing, str) and existing:
                continue
            pid = phase_for_agent(node.agent_id, str(node.payload.get("stage") or ""))
            if pid == OTHER_PHASE_ID:
                # 兜底桶不进计划：把"我们没认出来"写成一个看起来像阶段的
                # 名字，之后会被当成一个真实的阶段被统计。
                continue
            node.payload["phase"] = pid

    def _plan_gate(self, plan: TaskPlan) -> None:
        """计划确认闸门：需要用户确认时在这里停下。

        调用点在 :meth:`generate_plan` 的**两个返回分支之前**，所以
        "Planner 出的计划"与"回退的模板计划"都会被同一道闸门拦住 ——
        回退到模板**不是**跳过审批的理由：模板里同样有会执行代码的
        Engineer 节点。

        抛 :class:`PlanApprovalRequired` 之前先把事件写进上下文，
        并**立刻持久化**（由调用方负责）。理由：这次停下之后进程可能被
        重启，而"任务为什么停在这一步"必须能从磁盘上读出来。
        """
        if not self.limits.require_plan_approval:
            return
        self.ctx.emit(
            EVENT_PLAN_APPROVAL_REQUIRED,
            message=(
                f"研究方案已生成（{len(plan.nodes)} 个节点，来源 {plan.source}），"
                "等待用户确认后再执行"
            ),
            plan_source=plan.source,
            n_nodes=len(plan.nodes),
            n_feedback_rules=len(plan.feedback),
        )
        raise PlanApprovalRequired(plan)

    def resume_after_plan_approval(self, plan: TaskPlan | None = None) -> RunResult:
        """用户确认方案之后继续执行。

        ## 为什么是独立入口而不是再调一次 ``run()``

        ``run()`` 里有若干"这是一次全新运行"的假设，其中一条会直接把
        这里卡住：``plan`` 节点若仍是 ``PENDING`` 就报错并要求先
        ``generate_plan()``。计划确认之后再调 ``generate_plan()`` 会
        **再调一次 Planner**，于是用户批准的那份计划与实际执行的不是同一份。

        所以这里：清掉暂停标志、必要时换上新计划（用户改过方案时）、
        然后进主循环。计划里各节点的状态**原样保留** ——
        "已完成的节点不重跑"这条性质由此延续。
        """
        self.clear_halt()
        if plan is not None:
            plan.validate()
            self._validate_plan_agents(plan)
            # 用户改过方案时，之前那些节点状态没有意义了，全部退回待执行。
            # 只保留规划节点为已完成（规划这一步确实已经做过）。
            for node in plan.nodes:
                if node.id == "plan":
                    continue
                if node.status != StepStatus.PENDING.value:
                    node.status = StepStatus.PENDING.value
                    node.attempts = 0
                    node.skip_reason = ""
            self.plan = plan
            self.ctx.plan = plan.to_dict()
            self._mark_planning_done(plan)
            self._annotate_phases(plan)
        if self.plan is None:
            raise ValueError("没有计划可执行：请先调用 generate_plan() 或传入 plan")

        self.ctx.emit(
            EVENT_APPROVAL_GRANTED,
            message="用户已确认研究方案，开始执行",
            n_nodes=len(self.plan.nodes),
            plan_source=self.plan.source,
        )
        return self.run(approve_all=self.approve_all_for_loop())

    def approve_all_for_loop(self) -> bool:
        """``human_approval`` 节点是否走"预置批准、不真的等"。

        由 ``limits.require_plan_approval`` 决定，**不再硬编码 True**：

        * 交互式运行（用户在界面上确认过方案）→ ``False``：
          计划里若还有 ``human_approval`` 节点（需要单独授权代码执行之类），
          它会真的等用户点，节点进入 ``waiting_approval``；
        * 无人值守 / 评测 / 脚本 → ``True``，与原行为完全一致。

        改这一行之前，``web/runs.py`` 里写的是 ``orch.run(approve_all=True)``，
        也就是说**人在界面上点过的"确认"之外，计划内部的人工确认节点
        全部被自动放行**。那让"人工确认"变成了纯装饰。
        """
        return not self.limits.require_plan_approval

    def _report_ordering_violations(self, plan: TaskPlan, *, source: str) -> None:
        """执行前把计划修成满足上游阶段顺序约束，并**如实留痕**。

        ## 为什么是"修 + 留痕"而不是"只报告"

        第一版只检测、把违规写进事件流。结果真实运行失败了：
        Planner 生成了 literature 与 idea 并列为根节点的计划，两者被并行
        调度，literature 立刻因缺 idea.md 抛 ``FileNotFoundError``，
        节点失败 → 依赖被阻断 → 整个运行 ``failed``。

        **"如实记录"保证了诚实，但没保证可运行。** 一个正确性约束在被违反时
        的默认行为应当是"让它变正确并留下痕迹"，而不是"记一笔然后照旧失败"。
        用户点「开始研究」的合理预期是拿到结果，
        不是拿到一份关于 Planner 排错顺序的报告。

        ## 修了什么必须是可见的

        每处修改都写一条 ``route_decision`` 事件，并进 ``ctx.errors``。
        这样"计划被系统改过"不会被误当成 Planner 的原始产出 ——
        评测"计划质量"时可以据此区分。

        ## 评测时怎么关

        ``RunLimits.repair_ordering = False`` 时退化为纯检测：
        只记录违规、不碰计划。评测里要量 Planner 的原始水平，就用这个。
        """
        from researchflow.orchestrator.workflows import check_ordering, enforce_ordering

        if self.limits.repair_ordering:
            changes = enforce_ordering(plan)
            for c in changes:
                self.ctx.emit(
                    EVENT_ROUTE_DECISION,
                    message=f"阶段顺序约束被违反，已自动修复：{c}",
                    plan_source=source,
                    ordering_repair=c,
                )
            if changes:
                self.ctx.errors.append(
                    {
                        "where": "ordering_repair",
                        "step_id": "",
                        "error": (
                            f"计划（来源 {source}）有 {len(changes)} 处违反上游阶段顺序约束，"
                            "已自动补依赖；原始计划为："
                            + "；".join(changes)
                        ),
                    }
                )
                # 补边可能引入环（例如 Planner 已让 A 依赖 B 而约束要求 B 依赖 A）。
                # 这里重新校验一次：真有环就抛出去，由调用方回退到模板 ——
                # **绝不能把一个有环的计划交给主循环**，那会让调度永远转不动。
                plan.validate()

        # 修复后复核。若这里仍有违规，说明 bug 在修复器本身，
        # 而不是 Planner —— 必须让人知道这个区别。
        remaining = check_ordering(plan)
        for v in remaining:
            self.ctx.emit(
                EVENT_ROUTE_DECISION,
                message=f"计划仍违反阶段顺序约束（修复未能解决）：{v}",
                plan_source=source,
                violation=v,
            )
        if remaining:
            self.ctx.errors.append(
                {
                    "where": "ordering_check",
                    "step_id": "",
                    "error": (
                        f"计划（来源 {source}）修复后仍有 {len(remaining)} 处违规："
                        + "；".join(remaining)
                    ),
                }
            )

    def _mark_planning_done(self, plan: TaskPlan) -> None:
        """把"规划"这一步标为已完成。

        ## 为什么需要这个

        规划**已经在本方法里做完了**——计划就在手上。如果 ``plan`` 节点
        仍留作 ``PENDING``，主循环会把它当就绪节点再跑一次 Planner，
        于是同一个 LLM 被调用两次、拿到两份可能不同的计划。

        这不是理论问题：模板计划里 ``plan`` 明确依赖为空，所以它是
        第一轮唯一的就绪节点。早期的验证跑出了
        ``初始就绪节点: ['plan']``，正是这个缺陷的直接证据。

        处理方式是把规划视为**编排器层的一次性动作**，而不是计划里的
        一个执行节点；计划里保留这个节点是为了让可视化有"规划"这一段，
        并且它的产物（计划本身）确实存在于 ``ctx.plan``。
        """
        node = plan.node("plan")
        if node is None or node.kind != "agent":
            return
        # 已经标记过就直接返回。
        #
        # ## 这一条是"确认方案后执行"整条路径的堵点
        #
        # 这个方法会被**调用两次**：一次在计划生成时（``generate_plan``），
        # 一次在用户确认后继续时（``resume_after_plan_approval``）。第二次
        # 进来时 plan 节点已经是 ``COMPLETED``，而下面是
        # ``PENDING → READY → RUNNING → COMPLETED`` 的固定序列 ——
        # ``RUNNING`` 这一步会撞上状态机：``completed`` 是终态，不允许转出去。
        #
        # 后果不是"多打一条日志"，而是：用户在界面上点"确认并开始执行"之后，
        # 运行立刻 ``failed``，理由是一句 ``IllegalTransitionError``，
        # **一个业务节点都没跑**。这条缺陷活了很久没被发现，因为
        # ``resume_after_plan_approval`` 在整个仓库里只有 web 层一个调用点，
        # 而当时没有任何测试走过"确认→执行"这条路。
        if node.status == StepStatus.COMPLETED.value:
            return
        # 走状态机而不是直接赋状态值——直接赋值会绕过合法性检查，
        # 后续任何人想追"这个节点是怎么变成 completed 的"都查不到事件。
        if node.status == StepStatus.PENDING.value:
            self._set_step(node, StepStatus.READY)
        self._set_step(node, StepStatus.RUNNING)
        self._set_step(node, StepStatus.COMPLETED)
        node.attempts = 1
        rec = self.ctx.step("plan", node.agent_id)
        rec.attempts = 1
        rec.output_summary = f"计划来源: {plan.source}；{len(plan.nodes)} 个节点"
        self.ctx.artifacts["plan_nodes"] = [n.to_dict() for n in plan.nodes]
        self.ctx.artifacts["plan_rationale"] = plan.rationale
        self.ctx.artifacts["plan_source"] = plan.source

    def _validate_plan_agents(self, plan: TaskPlan) -> None:
        """计划里的 agent_id 必须都已注册且启用。"""
        ids = [n.agent_id for n in plan.nodes if n.kind == "agent" and n.agent_id]
        self.registry.validate_agent_ids(ids)

    # -- Agent 调用 ------------------------------------------------------

    def _invoke(self, spec: AgentSpec, inp: AgentInput) -> AgentOutput:
        """调一次 Agent，带超时、重试、统计与预算入账。"""
        attempts = max(1, spec.max_retries + 1)
        last: AgentOutput | None = None

        for attempt in range(1, attempts + 1):
            t0 = time.time()
            before_calls = len(self.ctx.llm_calls)
            try:
                out = self._call_with_timeout(spec, inp)
            except TimeoutError as exc:
                out = AgentOutput.failure(f"超时（{spec.timeout}s）: {exc}")
            except Exception as exc:  # noqa: BLE001 - 如实上报，不吞
                out = AgentOutput.failure(f"{type(exc).__name__}: {exc}")

            seconds = time.time() - t0
            # 把这次产生的 LLM 调用计入预算
            tokens = 0
            for call in self.ctx.llm_calls[before_calls:]:
                it = int(call.get("input_tokens") or 0)
                ot = int(call.get("output_tokens") or 0)
                tokens += it + ot
                self.budget.add_call(
                    model=str(call.get("model") or ""), input_tokens=it, output_tokens=ot
                )

            self.registry.record_execution(
                spec.agent_id,
                ok=out.ok,
                seconds=seconds,
                tokens=tokens,
                retries=attempt - 1,
                error=out.error,
                at=time.strftime("%Y-%m-%dT%H:%M:%S"),
            )
            rec = self.ctx.step(inp.step_id, spec.agent_id)
            rec.attempts = attempt
            if not out.ok:
                rec.errors.append(out.error)
                self.ctx.record_error(spec.agent_id, out.error, step_id=inp.step_id)

            last = out
            if out.ok:
                return out

            if attempt < attempts and not self.cancelled:
                self.ctx.emit(
                    EVENT_STEP_RETRY,
                    step_id=inp.step_id,
                    agent_id=spec.agent_id,
                    message=f"{spec.agent_id} 第 {attempt} 次失败，重试：{out.error[:200]}",
                    attempt=attempt,
                    max_attempts=attempts,
                )
                # 指数退避，但很克制——任务是长链条，退避太久不值得
                time.sleep(min(2.0 * attempt, 6.0))

        assert last is not None
        return last

    def _call_with_timeout(self, spec: AgentSpec, inp: AgentInput) -> AgentOutput:
        """在独立线程里跑 handler，实现真实超时。

        **为什么用线程而不是 signal**：signal 只能在主线程用，而 Web
        场景下编排器可能跑在工作线程里。线程方案的已知局限是超时后
        线程仍在跑（Python 无法强杀线程）——这一点必须诚实记录，
        所以超时时我们**不**假装 handler 已经停了，只标记这次尝试失败。
        """
        box: dict[str, Any] = {}

        def target() -> None:
            try:
                box["out"] = spec.execution_handler(inp, self.runtime)  # type: ignore[misc]
            except Exception as exc:  # noqa: BLE001
                box["exc"] = exc

        th = threading.Thread(target=target, daemon=True)
        th.start()
        th.join(timeout=spec.timeout)
        if th.is_alive():
            raise TimeoutError(
                f"Agent {spec.agent_id} 在 {spec.timeout}s 内未返回"
                f"（注意：后台线程仍在运行，本层无法强制终止它）"
            )
        if "exc" in box:
            raise box["exc"]
        out = box.get("out")
        if not isinstance(out, AgentOutput):
            raise TypeError(
                f"Agent {spec.agent_id} 的 handler 返回了 {type(out).__name__}，"
                f"应为 AgentOutput"
            )
        return out

    # -- 单节点执行 ------------------------------------------------------

    def _payload_for(self, node: PlanNode) -> dict[str, Any]:
        """按 Agent 的 ``input_schema`` 决定给它什么。

        这是"按职责读取必要上下文"的落地：:meth:`TaskContext.payload_for`
        只挑出该 Agent 声明的键，其余一概不给。

        ``node.payload`` 在最后并入，且**优先级最高**：它是计划作者
        对这个具体节点写下的静态意图（例如 ``{"stage": "idea"}``），
        比从上游产物里推导出来的值更精确。
        """
        spec = self.registry.get(node.agent_id)
        keys = list(spec.input_schema)
        # "requirement" 与 "options" 是所有 Agent 都可能需要的公共项，
        # 但不强制塞进去——只有声明了才给。
        payload = self.ctx.payload_for(keys)
        payload.setdefault("options", dict(self.ctx.options))
        if node.payload:
            payload.update(node.payload)
        # requirement 始终可用：它是本次任务的原始输入，
        # 任何 Agent 都可能需要引用它，且不会被节点载荷意外覆盖。
        #
        # 这里**必须**无条件注入，不能加 ``if node.payload`` 前置条件。
        # 原先写成 ``if node.payload and "requirement" not in keys``，
        # 于是"节点没有静态载荷"这一情形下 requirement 反而不给 ——
        # 而默认模板的 engineer 节点 payload 恰好是空的，正是最需要它的场合。
        # 后果：降级路径下工具选择看到空文本，所有关键词匹配全部落空
        # （test_rf_btc_tool.py 的降级路径用例钉的就是这个）。
        # 用 ``setdefault`` 保证不覆盖节点载荷里显式写下的值。
        payload.setdefault("requirement", self.ctx.requirement)
        return payload

    def _run_node(self, node: PlanNode) -> AgentOutput:
        """执行一个 agent 节点（含条件求值、审批、跳过判定）。"""
        # 条件节点：不求值 agent，只决定后续
        if node.kind == "condition":
            return self._run_condition(node)

        # 人工审批节点
        if node.kind == "human_approval":
            approved, auto = self._await_approval(
                node,
                self.limits.approval_timeout,
                # 交互式运行：不阻塞等待，而是把控制权交回用户。
                # 判据与 approve_all_for_loop() 同源，避免出现
                # "预置批准"与"暂停等用户"两套逻辑打架。
                halt_on_approval=self.limits.require_plan_approval,
            )
            if not approved:
                if self.halted:
                    # **暂停不是驳回。** 节点留在 WAITING_APPROVAL，
                    # 不标 SKIPPED —— SKIPPED 是终态，一旦标上，
                    # 用户处理完阻塞问题后续跑时这个节点也拿不到第二次机会。
                    # 主循环会在下一轮判定 HALTED 并退出，本次执行到此为止。
                    return AgentOutput(
                        ok=True,
                        summary=f"节点 {node.id} 等待用户确认，本次执行暂停",
                    )
                self._skip_node(node, "人工审批未通过或超时")
                return AgentOutput(ok=True, summary="审批未通过，节点跳过")
            # 完成状态由这里收口，让"审批通过"与"节点完成"各自只有一处负责。
            #
            # 两种路径，状态机的合法转换不同，所以必须分开走：
            #   * 真的等过人 → 节点此刻在 WAITING_APPROVAL，要先 RUNNING 再 COMPLETED
            #   * 无人值守预置批准 → 节点停在 RUNNING（_claim 的结果），直接 COMPLETED
            # 早期版本两种情况都写死"RUNNING → COMPLETED"，
            # 于是自动批准路径在 WAITING_APPROVAL 上被要求跳到 COMPLETED 而报错。
            if node.status == StepStatus.WAITING_APPROVAL.value:
                self._set_step(node, StepStatus.RUNNING)
            self._set_step(node, StepStatus.COMPLETED)
            self.ctx.record_output(
                node.id,
                node.agent_id,
                AgentOutput(
                    ok=True, summary="人工审批已自动通过" if auto else "人工审批已通过"
                ),
            )
            return AgentOutput(
                ok=True, summary="人工审批已自动通过" if auto else "人工审批已通过"
            )

        if not node.agent_id:
            self._skip_node(node, "节点没有 agent_id")
            return AgentOutput(ok=True, summary="无 agent，跳过")

        spec = self.registry.get(node.agent_id, require_enabled=True)
        self._claim(node)
        rec = self.ctx.step(node.id, node.agent_id)
        rec.started_at = time.time()
        rec.input_summary = f"payload keys={sorted(self._payload_for(node))}"
        self.ctx.emit(
            EVENT_STEP_STARTED,
            step_id=node.id,
            agent_id=node.agent_id,
            message=f"开始执行 {node.id}（{spec.name}）",
            attempt=node.attempts + 1,
        )

        inp = AgentInput(
            run_id=self.ctx.run_id,
            step_id=node.id,
            agent_id=node.agent_id,
            payload=self._payload_for(node),
            artifacts=dict(self.ctx.artifacts),
            feedback=rec.errors[-1] if rec.errors else "",
        )
        out = self._invoke(spec, inp)
        rec.finished_at = time.time()

        # ``StepRecord.tool_calls`` 一直以来只是**声明**：字段存在、会序列化、
        # 但全仓库没有一处往里写过东西（`grep '\.tool_calls'` 只命中它自己的
        # ``to_dict``）。于是"任务书第 6.6 节要求记录每个节点的工具调用"
        # 这一条在界面上是空的 —— 而且空得看不出来，因为空列表渲染出来
        # 就是"没有工具调用"，与"根本没记录"长得一样。
        #
        # 这里把它接上：Agent 自己最清楚它调了什么，所以取 ``out.usage``
        # 里登记的 ``tool_calls``。**只读不推断** —— Agent 没登记就是没有，
        # 不由引擎替它猜（引擎猜出来的工具调用等于伪造执行记录）。
        rec.tool_calls = _tool_call_labels(out.usage)

        if out.ok:
            self.ctx.record_output(node.id, node.agent_id, out)
            self._set_step(node, StepStatus.COMPLETED)
            self.ctx.emit(
                EVENT_STEP_FINISHED,
                step_id=node.id,
                agent_id=node.agent_id,
                message=out.summary,
                ok=True,
                seconds=round(rec.seconds, 2),
            )
        else:
            self._set_step(node, StepStatus.FAILED, message=out.error[:120])
            self.ctx.emit(
                EVENT_STEP_FINISHED,
                step_id=node.id,
                agent_id=node.agent_id,
                message=f"失败: {out.error[:200]}",
                ok=False,
                seconds=round(rec.seconds, 2),
            )
        return out

    def _run_condition(self, node: PlanNode) -> AgentOutput:
        """求值一个条件节点，结果决定下游是否跳过。"""
        self._claim(node)
        try:
            value = resolve_condition(node.condition, self.ctx.artifacts, self.ctx.options)
        except UnknownConditionError as exc:
            # 条件名写错是**错误**，不是"条件为假"。若按 False 处理，
            # 表现会是"节点莫名其妙被跳过"，极难查。
            self._set_step(node, StepStatus.FAILED, message=str(exc))
            self.ctx.record_error("condition", str(exc), step_id=node.id)
            return AgentOutput.failure(str(exc))

        self._set_step(node, StepStatus.COMPLETED)
        self.ctx.emit(
            EVENT_ROUTE_DECISION,
            step_id=node.id,
            message=f"条件 {node.condition} = {value}",
            condition=node.condition,
            value=value,
        )
        # 条件结果**必须写进上下文**：级联跳过要靠它判断哪些下游无人供养。
        # 早期版本只把它放进返回的 AgentOutput.artifacts，而条件节点不经过
        # _run_node 的产物登记路径（那条路径只处理 agent 节点），
        # 结果就是这个键永远不会出现在 ctx.artifacts 里，
        # 于是"条件为假 → 下游跳过"整条链路静默失效。
        key = f"__condition__{node.id}"
        self.ctx.artifacts[key] = value
        return AgentOutput(
            ok=True,
            summary=f"条件 {node.condition} = {value}",
            artifacts={key: value},
        )

    def _skip_node(self, node: PlanNode, reason: str) -> None:
        """跳过一个节点并记原因。

        状态机规定 ``PENDING`` 不能直接到 ``SKIPPED``（必须先 ``READY``），
        所以这里先补 READY。这不是形式主义：``READY`` 表示"依赖已满足"，
        而"依赖都没满足就跳过"与"依赖满足了但按规则跳过"是两种不同的情况，
        日志里应当能区分。
        """
        if node.status == StepStatus.PENDING.value:
            self._set_step(node, StepStatus.READY)
        self._set_step(node, StepStatus.SKIPPED, message=reason)
        node.skip_reason = reason
        rec = self.ctx.step(node.id, node.agent_id)
        rec.skipped_reason = reason
        self.ctx.emit(
            EVENT_STEP_SKIPPED,
            step_id=node.id,
            agent_id=node.agent_id,
            message=f"跳过 {node.id}：{reason}",
            reason=reason,
        )

    # -- 条件级联跳过 ----------------------------------------------------

    def _false_conditions(self) -> set[str]:
        """求值为 False 的条件节点的 id 集合。"""
        plan = self.plan
        if plan is None:
            return set()
        out: set[str] = set()
        for n in plan.nodes:
            if n.kind != "condition":
                continue
            # 条件的结果存在 artifacts 里（键 __condition__<id>）。
            # 只有**求值过**的条件才会留下这个键，所以用 in 判断而不是
            # get(...) is False —— 后者会把"还没求值"和"求值为假"混为一谈。
            key = f"__condition__{n.id}"
            if key in self.ctx.artifacts and self.ctx.artifacts[key] is False:
                out.add(n.id)
        return out

    def _cascade_conditional_skips(self) -> None:
        """把"依赖的条件为假"的节点标为跳过。

        规则：一个非条件节点，如果它**全部**依赖都是求值为 False 的条件节点，
        就跳过它（因为它没有任何能带来产物的上游）。

        **刻意保守。** 只在"所有依赖都为假"时跳过：

        * 只要有一个上游能产出东西，就不跳过——让这个节点自己跑，
          由 Agent 自己判断输入够不够。误跳（该跑的不跑）的代价
          比多跑一个节点高得多，而且"为什么这个节点没跑"会让用户困惑。
        * 不做任意深度的图可达性分析：那种实现一旦写错，就会出现
          "依赖里有一个 False 条件但另一个分支能救"的节点被误杀。

        跳过会级联：被跳过的节点本身对它的下游而言**不算产物来源**
        （SKIPPED 满足依赖，但拿不到 artifacts），所以下游若只依赖它，
        也应重新评估。这里用循环而非递归，避免深链条下递归深度问题。
        """
        plan = self.plan
        if plan is None:
            return

        changed = True
        while changed:
            changed = False
            false_conds = self._false_conditions()
            skipped_ids = {
                n.id for n in plan.nodes if n.status == StepStatus.SKIPPED.value
            }
            if not false_conds and not skipped_ids:
                break

            for node in plan.nodes:
                if node.status != StepStatus.PENDING.value:
                    continue
                if node.kind == "condition":
                    continue
                if not node.depends_on:
                    # 无依赖就是根节点，不该被别人的条件牵连
                    continue
                deps = set(node.depends_on)
                if deps <= false_conds:
                    self._skip_node(node, f"上游条件 {sorted(deps)} 均不成立")
                    changed = True
                elif deps <= (false_conds | skipped_ids):
                    # 全部上游要么条件为假、要么已被跳过 —— 那就没有产物可用了
                    blocker = sorted(deps & false_conds) or sorted(deps & skipped_ids)
                    self._skip_node(
                        node, f"上游节点 {blocker} 未产生产物（条件不成立或已跳过）"
                    )
                    changed = True

    # -- 审核返工 --------------------------------------------------------

    def _sync_review_verdicts(self) -> None:
        """把已完成节点产物里的审核结论登记进 ``ctx.reviews``。

        ## 为什么需要这一步（这是一个真实缺陷的修复）

        审核结论有**两条**传递路径，而它们原来没有接上：

        * **Agent → 引擎**：Reviewer 通过 ``AgentOutput.artifacts["verdict"]``
          把结论交出来。这是设计上的正路 —— ``AgentRuntime`` 刻意不包含
          ``TaskContext``（见 `core/runtime.py` 的说明），Agent 只能靠产物
          与引擎通信。
        * **引擎读结论**：``_apply_review`` 读的是 ``ctx.reviews[from_node]``，
          而 ``ctx.reviews`` 只由 ``ctx.record_review()`` 写入。

        ``record_review`` 需要 ``TaskContext``，Agent 拿不到 ——
        所以**真实 Reviewer 从不调用它**，``ctx.reviews`` 永远是空的，
        ``_apply_review`` 每次都在 ``if not verdict_raw: continue`` 处退出，
        返工机制**从未在真实运行中触发过**。

        ## 为什么之前没被发现

        `tests/test_researchflow_orchestrator.py` 的 3 个 Feedback Loop 用例
        用的是 `make_stub(..., verdict=...)`，桩 Agent 里有这句：

        ```python
        if verdict and runtime.notes.get("__ctx__") is not None:
            ctx = runtime.notes["__ctx__"]
            ctx.record_review(inp.step_id, ReviewVerdict(...))
        ```

        ``runtime.notes["__ctx__"]`` 是**测试专用后门**（真实 Agent 不知道
        这个键），桩直接把结论塞进 ``ctx.reviews``，于是测试通过、
        真实链路断开、**两者都没报错**。

        ## 实测证据

        run ``run-1b4c26f08919``：Reviewer 结论 ``revise``，
        模板返工规则 ``on_verdicts=['revise','fail']`` 明确包含 ``revise``，
        但事件流里**没有任何 feedback 事件**，运行直接 completed。

        ## 为什么要用 ``_review_consumed`` 去重

        返工会把审核节点自身也重置为 ``PENDING``（否则下一轮不会重新审核，
        见 `_apply_review` 里的 ``reset_for_rerun(plan, [rule.from_node])``）。
        重跑之后``ctx.reviews`` 里已经有上一次的结论，
        如果只按"键是否存在"判断，就会把**同一轮**的结论反复当成新结论，
        从而绕过 ``max_iterations``：实测 ``max_iterations=1`` 却回环了 2 次。

        所以用 ``_review_consumed`` 记录"这个结论**已经被消费过**"，
        每条结论只允许触发一次返工。
        """
        from researchflow.core.types import ReviewVerdict as _RV

        for node in self.plan.nodes if self.plan else []:
            if node.status != StepStatus.COMPLETED.value:
                continue
            if node.id in self._review_consumed:
                continue  # 这条结论已经用来触发过（或尝试过）返工

            # 产物要**按步骤归属**，不能直接在全局 artifacts 里找 "verdict"：
            # 全局是最后写入者覆盖，多审核节点时会张冠李戴。
            # `ctx.steps[step_id].artifacts` 记录了每个步骤自己交了什么，
            # 这里用它来定位"哪一步产出了审核结论"。
            rec = self.ctx.steps.get(node.id)
            if rec is None or "verdict" not in rec.artifacts:
                continue
            raw = rec.artifacts["verdict"]
            if not isinstance(raw, dict) or "verdict" not in raw:
                continue

            # 标记已消费，然后登记。返工重置后该节点会重跑并交出新结论，
            # 那时 node.status 会重新变成 COMPLETED，但 step 记录里的结论
            # 是**新的** —— 所以返工本身要把这个标记清掉（见 _apply_review）。
            self._review_consumed.add(node.id)
            self.ctx.record_review(node.id, _RV.from_dict(raw))

    def _apply_review(self, plan: TaskPlan) -> bool:
        """处理审核结论：必要时设置返工。

        返回是否触发了返工（主循环据此重新计算就绪节点）。

        **返工与 DAG 依赖严格分开**（见 `core/types.py` 的 ``FeedbackRule``）。
        返工通过把目标节点及其下游重置为 ``PENDING`` 实现，不引入新的
        依赖边，因此不可能造成依赖环。
        """
        # 先把产物里的审核结论登记进来 —— 否则下面永远读不到（见该方法说明）
        self._sync_review_verdicts()

        triggered = False
        for rule in plan.feedback:
            src = plan.node(rule.from_node)
            if src is None or src.status != StepStatus.COMPLETED.value:
                continue
            verdict_raw = self.ctx.reviews.get(rule.from_node)
            if not verdict_raw:
                continue
            verdict = ReviewVerdict.from_dict(verdict_raw)
            if verdict.verdict not in rule.on_verdicts:
                continue

            # 责任节点解析：**按问题类型**定位，而不是永远回退到同一个节点。
            # 见 :func:`resolve_rework_target` 的说明。
            target_node, target_why = resolve_rework_target(
                plan, rule, verdict, registry=self.registry
            )
            if target_node is None:
                continue

            used = self._feedback_used.get(rule.from_node, 0)
            if used >= rule.max_iterations:
                # 达到上限：**不再回环**。任务书第 5.2 节要求反馈回环必须
                # 有次数限制，这里是它的执行点。
                #
                # ## 什么算"质量验收未通过"（任务书第 4 节）
                #
                # 判据只有一条：**这个责任节点已经实际返工改过一轮，而问题
                # 依然存在**。那才叫"改不动了"，也才配得上"不得放行"。
                #
                # 为什么不是"只要返工耗尽就算"：``max_rounds`` / 预算把正常
                # 运行掐断时，``used`` 也会等于上限，但那时**根本没改过**
                # （``_review_consumed_targets`` 里没有这个节点的记录）。
                # 把那种情况报成质量问题，会让"质量未通过"里混进一批只是
                # 跑太久的运行，这个标记就没人信了。
                #
                # 反过来，早期版本写的是"只要目标节点已经被改过就跳过记录"，
                # 结果闸门**永不触发**：返工耗尽事件发了、状态却是 completed，
                # 用户看到绿色"已完成"。那等于这一节的要求完全没有执行。
                # 实测就是靠下面这条测试发现的（t_quality_gate_blocks_release）。
                if self._review_consumed_targets.get(rule.from_node) == target_node.id:
                    self._exhausted_feedback_nodes[rule.from_node] = target_node.id
                    self._quality_gate_events.append(
                        {
                            "node": rule.from_node,
                            "verdict": verdict.verdict,
                            "max_iterations": rule.max_iterations,
                            "target_node": target_node.id,
                            "target_reason": target_why,
                            "issues": [i.to_dict() for i in verdict.issues],
                        }
                    )
                self.ctx.emit(
                    EVENT_FEEDBACK_LOOP,
                    step_id=rule.from_node,
                    message=(
                        f"返工已达上限（{rule.max_iterations} 次），不再回环。"
                        f"审核结论仍为 {verdict.verdict} → 标记为质量验收未通过"
                    ),
                    exhausted=True,
                    verdict=verdict.verdict,
                    target=target_node.id,
                )
                continue

            self._feedback_used[rule.from_node] = used + 1
            rule.iterations = used + 1
            self._review_consumed_targets[rule.from_node] = target_node.id
            # 真的改了：把"本次循环因返工耗尽而停止"的记录清掉。
            # 否则下一轮即使是被 max_rounds 掐断的，也会带着上一轮
            # 残留的耗尽标记，被判成质量未通过。
            self._exhausted_feedback_nodes.pop(rule.from_node, None)

            # 审核节点自身要被重置并**允许重新提交结论**：不清掉消费标记的话，
            # 它重跑后交出的新结论会被当成"已消费"而忽略，回环只发生一次。
            self._review_consumed.discard(rule.from_node)
            self.ctx.reviews.pop(rule.from_node, None)

            # 目标节点 + 其下游一并重置
            targets = [target_node.id] + dag.downstream_of(plan, target_node.id)
            reset = dag.reset_for_rerun(plan, targets)
            # 审核节点自身也要重置，否则下一轮不会重新审核
            reset += dag.reset_for_rerun(plan, [rule.from_node])

            # 把审核意见作为反馈传给被返工的 Agent
            feedback_text = _format_feedback(verdict)
            self.ctx.options.setdefault("__feedback__", {})[target_node.id] = feedback_text
            for nid in targets:
                self.ctx.options["__feedback__"][nid] = feedback_text

            self.ctx.emit(
                EVENT_FEEDBACK_LOOP,
                step_id=rule.from_node,
                message=(
                    f"审核未通过（{verdict.verdict}），第 {used + 1}/"
                    f"{rule.max_iterations} 次返工：定位责任节点 "
                    f"{target_node.id!r}（{target_why}），重置 {reset}"
                ),
                round=used + 1,
                max_iterations=rule.max_iterations,
                reset=reset,
                targets=verdict.reroute_targets(),
                target_node=target_node.id,
                target_reason=target_why,
            )
            triggered = True
        return triggered

    # -- 主循环 ----------------------------------------------------------

    def run(self, plan: TaskPlan | None = None, *, approve_all: bool = True) -> RunResult:
        """执行计划。

        ``approve_all=True`` 时自动批准所有 ``human_approval`` 节点——
        这是**测试与无人值守模式**用的。交互式运行必须传 False，
        否则人工确认形同虚设。
        """
        if plan is not None:
            plan.validate()
            self._validate_plan_agents(plan)
            self.plan = plan
            self.ctx.plan = plan.to_dict()
        if self.plan is None:
            raise ValueError("没有计划可执行；请先调用 generate_plan()")

        plan = self.plan

        # 防线：``plan`` 节点若还是 PENDING，说明调用方直接塞了一份计划进来
        # 却没走 generate_plan()。此时主循环会把 plan 当就绪节点，**再跑一次
        # Planner** —— 多花一次 LLM 调用，还可能拿到一份与手上不同的计划，
        # 而执行的是手上这份，导致"展示的计划"与"执行的计划"不一致。
        # 这种不一致极难发现，所以宁可在这里直接报错。
        plan_node = plan.node("plan")
        if (
            plan_node is not None
            and plan_node.kind == "agent"
            and plan_node.agent_id == "planner"
            and plan_node.status == StepStatus.PENDING.value
        ):
            raise ValueError(
                "计划里的 'plan' 节点仍是 PENDING：请用 Orchestrator.generate_plan() "
                "生成计划（它会把这个节点标为已完成），或先调用 "
                "_mark_planning_done()。直接传入计划会让 Planner 被重复执行。"
            )

        self.ctx.emit(EVENT_RUN_STARTED, message=f"任务开始，共 {len(plan.nodes)} 个节点")
        self._set_status(RunStatus.READY)
        self._set_status(RunStatus.RUNNING)

        if approve_all:
            for node in plan.nodes:
                if node.kind == "human_approval":
                    self._approvals[node.id] = (True, "自动批准（无人值守模式）")

        termination: TerminationReason | None = None
        while True:
            self._rounds += 1

            termination = self._check_termination()
            if termination is not None:
                break

            self._cascade_conditional_skips()

            if dag.is_finished(plan):
                break

            ready = dag.ready_nodes(plan)
            if not ready:
                # 没有就绪节点也没结束：要么在等审批，要么依赖链被失败阻断
                blocked = [
                    n.id
                    for n in plan.nodes
                    if n.status in (StepStatus.PENDING.value, StepStatus.READY.value)
                ]
                if blocked:
                    self.ctx.emit(
                        EVENT_ERROR,
                        message=(
                            f"没有可执行的节点，但仍有 {len(blocked)} 个未完成: {blocked}。"
                            f"通常意味着依赖被失败节点阻断。"
                        ),
                    )
                    termination = TerminationReason.UNRECOVERABLE
                break

            # 并行：本轮所有就绪节点都可以跑（受 max_parallel 限制）
            batch = ready[: max(1, self.limits.max_parallel)]

            if len(batch) > 1:
                self.ctx.emit(
                    EVENT_ROUTE_DECISION,
                    message=f"并行执行 {len(batch)} 个就绪节点: {[n.id for n in batch]}",
                    parallel=True,
                    batch=[n.id for n in batch],
                )
                with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                    list(pool.map(self._run_node, batch))
            else:
                for node in batch:
                    self._run_node(node)

            # 代码执行失败计数（只算 engineer 的失败）
            self._code_failures = sum(
                1
                for n in plan.nodes
                if n.agent_id == "engineer" and n.status == StepStatus.FAILED.value
            )

            if self._apply_review(plan):
                # 触发了返工，本轮结束，下一轮重新计算就绪节点
                continue

        return self._finalize(termination)

    def _finalize(self, termination: TerminationReason | None) -> RunResult:
        """收尾：判定最终状态、聚合结果、发结束事件。

        ``termination is None`` 表示主循环是因为**计划跑完**而退出的，
        不是因为触发了某个上限。这两种情况必须分开报告：
        "跑完了但有两个节点失败" 与 "预算耗尽被强制中断" 是完全不同的结论。
        """
        plan = self.plan
        assert plan is not None

        if termination is None:
            if dag.failed_nodes(plan):
                self._set_status(RunStatus.FAILED, reason="计划执行完毕，但有节点失败")
            elif self._quality_gate_events:
                # 返工耗尽、审核仍未通过 → **不得放行**。
                #
                # 任务书第 4 节：返工达到上限后应标记质量验收未通过，
                # 不得放行错误报告。改造前的行为是"发一条 exhausted 事件，
                # 然后照常 completed"：用户看到的是绿色已完成，
                # 只有去翻事件流才知道审核没过。这是**最危险的一类缺陷**——
                # 报告被当成可用成果交付出去。
                reasons = "；".join(
                    f"{e['node']} 仍为 {e['verdict']}"
                    f"（返工 {e['max_iterations']} 次已用尽）"
                    for e in self._quality_gate_events
                )
                self._set_status(
                    RunStatus.FAILED,
                    reason=f"质量验收未通过：{reasons}",
                )
                self.ctx.emit(
                    EVENT_ERROR,
                    message=(
                        f"质量验收未通过：{reasons}。本次运行不以完成收尾，"
                        f"相关报告不应被当作已验收成果使用。"
                    ),
                    quality_gate=False,
                    events=self._quality_gate_events,
                )
            else:
                self._set_status(
                    RunStatus.COMPLETED, reason="所有节点成功完成或被跳过"
                )
        elif termination == TerminationReason.CANCELLED:
            self._set_status(RunStatus.CANCELLED, reason="用户取消")
        elif termination == TerminationReason.HALTED:
            # 暂停**不是**终态。它落到 RETRYING 而不是 CANCELLED/FAILED：
            # 这一次执行确实停下来了，但计划还在、节点状态还在，
            # 用户处理完阻塞问题后可以继续。把暂停写成 cancelled
            # 会让"任务可以继续"这件事在状态上变成假的。
            self._set_status(RunStatus.RETRYING, reason="已暂停，等待用户处理")
        elif termination == TerminationReason.UNRECOVERABLE:
            self._set_status(
                RunStatus.FAILED, reason="依赖被失败节点阻断，没有可继续的节点"
            )
        else:
            over = self.budget.exceeded()
            if over is not None:
                self.ctx.emit(
                    EVENT_BUDGET_EXCEEDED,
                    message=f"预算耗尽: {over}",
                    budget=self.budget.to_dict(),
                )
            self._set_status(RunStatus.FAILED, reason=f"触发终止条件: {termination}")

        result = RunResult(
            run_id=self.ctx.run_id,
            status=self.status.value,
            reason=self.reason,
            rounds=self._rounds,
            # 只数**真正干活的 agent 节点**。条件节点与人工确认节点是
            # 编排控制节点，把它们算进"执行了 N 个步骤"会让
            # "本次跑了 5 步"这句话失真。
            n_steps_run=sum(
                1
                for n in plan.nodes
                if n.status == StepStatus.COMPLETED.value and n.kind == "agent"
            ),
            n_steps_skipped=sum(
                1
                for n in plan.nodes
                if n.status == StepStatus.SKIPPED.value and n.kind == "agent"
            ),
            n_steps_failed=len(dag.failed_nodes(plan)),
            code_failures=self._code_failures,
            feedback_iterations=dict(self._feedback_used),
            budget=self.budget.to_dict(),
            artifacts=dict(self.ctx.artifacts),
            errors=list(self.ctx.errors),
            quality_gate={
                "passed": not self._quality_gate_events,
                "exhausted": list(self._quality_gate_events),
                "note": (
                    "passed=False 表示审核未通过且返工次数已用尽，"
                    "本次运行不以 completed 收尾"
                    if self._quality_gate_events
                    else "所有审核节点均通过（或本次运行没有触发返工的审核结论）"
                ),
                # 下面这几个字段是**给界面与交付判断用的摘要**，
                # 与 ``exhausted`` 同源（都由 ``_quality_gate_events`` 推导），
                # 不引入第二个事实来源。
                #
                # ``passed=False`` 时 ``resolved`` 必然为 False：质量未通过
                # 的定义就是"问题还在"。两个字段都给出来是因为界面要同时
                # 回答"过没过"与"改了几轮"。
                "rounds": sum(
                    int(self._feedback_used.get(e.get("node") or "", 0))
                    for e in self._quality_gate_events
                ),
                "max_rounds": sum(
                    int(e.get("max_iterations") or 0) for e in self._quality_gate_events
                ),
                "resolved": not self._quality_gate_events,
                "reason": (
                    "；".join(
                        f"{e.get('node')} 的审核结论为 {e.get('verdict')}，"
                        f"返工 {e.get('max_iterations')} 次后仍未解决，"
                        f"已回到 {e.get('target_node')}"
                        for e in self._quality_gate_events
                    )
                    if self._quality_gate_events
                    else ""
                ),
                "events": [
                    {
                        "node": e.get("node"),
                        "target_node": e.get("target_node"),
                        "reason": e.get("target_reason"),
                        "round": e.get("max_iterations"),
                        "from_node": e.get("node"),
                        "verdict": e.get("verdict"),
                    }
                    for e in self._quality_gate_events
                ],
            },
        )
        self.ctx.emit(
            EVENT_RUN_FINISHED,
            message=f"任务结束: {result.status}（{result.reason}）",
            **{k: v for k, v in result.to_dict().items() if k != "artifacts"},
        )
        self._results = [result]
        return result


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------


#: 问题类型 → 责任 Agent 的**语义优先级**。
#:
#: 数值小的表示更上游：计算错了要回到算的人，而不是让分析或撰写的 Agent
#: 去"解释"一个错的结果 —— 后者只会把错误传播成看起来更合理的文字。
#:
#: 任务书第 4 节给出的映射就是这张表：
#:
#: * 计算错误 → Engineer
#: * 分析结论错误 → Analyst
#: * 报告数值错误 → Writer（修订其产物）
REWORK_PRIORITY: dict[str, int] = {
    "engineer": 0,
    "analyst": 1,
    "writer": 2,
    "researcher": 3,
    "literature": 4,
    "planner": 5,
}


def _tool_call_labels(usage: dict[str, Any] | None) -> list[str]:
    """从 ``AgentOutput.usage`` 里取出**本次真实发生的**工具调用标签。

    兼容两种登记形态（都是实际会出现的）：

    * ``{"tool_calls": ["btc_fit"], "n_tool_calls": 1}`` —— 简单标签表
    * ``{"tool_calls": [{"tool_id": "btc_fit", "seconds": 4.2, ...}]}`` —— 明细表

    明细形态压成 ``tool_id``（必要时带上耗时），因为 ``StepRecord.tool_calls``
    是"这个节点调了哪些工具"的**索引**，完整明细在 Agent 自己的产物里
    （例如 ``btc_fit`` 会把命令、退出码、产物哈希写进 processing log），
    在步骤索引里塞一份副本只会让两处不一致时无从判断哪个为准。
    """
    if not isinstance(usage, dict):
        return []
    raw = usage.get("tool_calls")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            label = str(item.get("tool_id") or item.get("name") or "").strip()
            if not label:
                continue
            secs = item.get("seconds")
            if isinstance(secs, (int, float)) and not isinstance(secs, bool):
                out.append(f"{label}（{float(secs):.2f}s）")
            else:
                out.append(label)
    return out


def resolve_rework_target(
    plan: TaskPlan,
    rule: FeedbackRule,
    verdict: ReviewVerdict,
    *,
    registry: Any = None,
) -> tuple[PlanNode | None, str]:
    """决定这次返工该回到哪个节点。返回 ``(节点, 依据说明)``。

    ## 为什么要按"责任 Agent"而不是固定节点

    改造前 :class:`FeedbackRule` 只有一个固定的 ``to_node``：
    审核说"数值算错了"和"报告数字抄错了"都会回到同一个节点。
    后果是**错误类型信息在返工时丢失**：

    * 数值算错却回退到 Analyst → Analyst 没有计算能力，只能再解释一遍
      错的结果，下一轮 Reviewer 大概率仍然不通过，返工次数被白白耗尽；
    * 报告抄错却回退到 Analyst → 真正的错误（Writer 的产品）从未被修改。

    两条都以"返工耗尽、放行一个错的报告"收尾 —— 那正是任务书第 4 节
    明令禁止的。

    ## 解析顺序（每一步都可解释）

    1. **verdict 声明的责任 Agent**（``target_agent`` 与各 issue 的
       ``target_agent``）。这是 Reviewer 自己给出的判断，优先于任何推断。
       若有多个，取 ``REWORK_PRIORITY`` 最小的那个（最上游）——
       上游错了，下游的返工是白做的。
    2. 规则自带的 ``to_node``。
    3. 规则 ``to_node`` 的**上游生产节点**中优先级最高者（只沿依赖回溯，
       不越过分叉）。

    返回 ``None`` 表示这个计划里找不到可返工的生产节点；此时**不回环**，
    由 :meth:`Orchestrator._finalize` 把它记为"质量验收未通过"。

    说明文字会进事件流，所以"为什么回到这个节点"在界面上是可见的。
    """
    declared: list[str] = []
    targets = verdict.reroute_targets()
    by_agent: dict[str, list[PlanNode]] = {}
    for node in plan.nodes:
        if node.kind == "agent" and node.agent_id:
            by_agent.setdefault(node.agent_id, []).append(node)

    for agent in targets:
        # 只认**已知的生产型 Agent**：verdict 里冒出别的名字（模型幻觉、
        # 或评测桩的自定义 agent 名）时不能拿它去定位节点。
        if agent in REWORK_PRIORITY and agent in by_agent:
            declared.append(agent)

    if declared:
        declared.sort(key=lambda a: REWORK_PRIORITY[a])
        agent = declared[0]
        node = _pick_upstream_node(plan, by_agent[agent], rule.from_node)
        if node is not None:
            others = declared[1:]
            extra = f"；verdict 还提到 {others}，按上游优先取 {agent}" if others else ""
            return node, f"verdict 指明的责任 Agent 是 {agent!r}{extra}"

    base = plan.node(rule.to_node)
    if base is None:
        return None, ""

    # **保持既有行为**：规则的 to_node 是自定义/未知 Agent，或它本身
    # 就是生产型 Agent 时，直接用规则的目标。
    #
    # 这一步不能省。评测与测试里用的是自定义 agent 名（``producer`` /
    # ``checker``），它们不在 REWORK_PRIORITY 里；如果不在这里返回，
    # 下面"沿依赖回溯找生产节点"会因为一个都找不到而不回环 ——
    # 表现是"审核给了 revise，返工却完全没发生"，且没有任何报错。
    # 实测：改动初版就是这么挂掉 4 个既有反馈回环用例的。
    if base.agent_id not in REWORK_PRIORITY or base.agent_id in ("engineer", "analyst"):
        if base.agent_id not in ("reviewer", "writer") and base.kind == "agent":
            why = (
                f"verdict 未给出责任 Agent，沿用规则的固定返工目标 {base.id!r}"
                if base.agent_id in REWORK_PRIORITY
                else f"规则的返工目标 {base.id!r} 是非标准 Agent（{base.agent_id}），按其自身语义沿用"
            )
            return base, why

    # 走到这里说明 to_node 指向的是**不产出内容**的节点（writer / reviewer）——
    # 让它们返工修不了"数值算错"这类问题。沿依赖回溯找真正的生产节点。
    upstream = _upstream_producers(plan, base.id)
    if upstream:
        upstream.sort(key=lambda n: (REWORK_PRIORITY.get(n.agent_id, 99), n.id))
        node = upstream[0]
        return node, (
            f"verdict 未给出责任 Agent，且规则的固定目标 {base.id!r}"
            f"（{base.agent_id}）不产出计算结果；"
            f"沿依赖回溯到上游生产节点 {node.id!r}（{node.agent_id}）"
        )
    return base, f"verdict 未给出责任 Agent，沿用规则的固定返工目标 {base.id!r}"


def _pick_upstream_node(
    plan: TaskPlan, candidates: list[PlanNode], reviewer_id: str
) -> PlanNode | None:
    """从候选节点里挑一个**在审核节点上游**的。

    严格性：必须能沿 ``depends_on`` 从 reviewer 传递到达该节点。
    否则"返工"会指向一个与审核结论无关的分支。
    """
    for node in candidates:
        if node.id == reviewer_id:
            continue
        if _reaches_from(plan, reviewer_id, node.id):
            return node
    return candidates[0] if candidates else None


def _reaches_from(plan: TaskPlan, start: str, target: str) -> bool:
    """``start`` 能否沿 ``depends_on`` 传递到达 ``target``。"""
    seen: set[str] = set()
    stack = [start]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        node = plan.node(cur)
        if node is None:
            continue
        for dep in node.depends_on:
            if dep == target:
                return True
            stack.append(dep)
    return False


def _upstream_producers(plan: TaskPlan, node_id: str) -> list[PlanNode]:
    """沿依赖回溯收集上游的生产型 Agent 节点。"""
    out: list[PlanNode] = []
    seen: set[str] = set()
    stack = list(plan.node(node_id).depends_on) if plan.node(node_id) else []
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        node = plan.node(cur)
        if node is None:
            continue
        if node.kind == "agent" and node.agent_id in REWORK_PRIORITY:
            out.append(node)
        stack.extend(node.depends_on)
    return out


def _default_feedback(nodes: list[PlanNode]) -> list[FeedbackRule]:
    """给 Planner 产出的计划补一条默认返工规则。

    规则：如果计划里有 reviewer 节点，且它（直接或间接）依赖某个
    engineer/analyst 节点，则审核不通过时返工到最近的那个上游生产节点，
    最多 2 次。

    **为什么要有这个默认值**：Planner 经常不写返工规则（它被要求产出 DAG，
    而返工不是 DAG 的一部分）。没有默认规则会让"审核不通过"变成一个
    没有后果的信号。上限固定为 2，避免无界回环。

    ``to_node`` 只是**兜底目标**：verdict 若指明了责任 Agent，
    :func:`resolve_rework_target` 会优先按它定位（见该函数的说明）。
    """
    reviewer = next((n for n in nodes if n.agent_id == "reviewer"), None)
    if reviewer is None:
        return []

    # 找 reviewer 的直接依赖，若其 agent 是生产型则用它，否则找它上游
    producers = {"engineer", "analyst", "researcher", "writer"}
    by_id = {n.id: n for n in nodes}
    candidate = None
    for dep in reviewer.depends_on:
        node = by_id.get(dep)
        if node and node.agent_id in producers:
            candidate = node
            break
    if candidate is None:
        return []
    return [
        FeedbackRule(
            from_node=reviewer.id,
            to_node=candidate.id,
            max_iterations=2,
            on_verdicts=["revise", "fail"],
        )
    ]


def _format_feedback(verdict: ReviewVerdict) -> str:
    """把审核结论渲染成给返工 Agent 看的反馈文本。"""
    lines = [f"审核结论: {verdict.verdict}", ""]
    if verdict.issues:
        lines.append("发现的问题:")
        for issue in verdict.issues:
            ev = f"（证据: {issue.evidence}）" if issue.evidence else ""
            lines.append(f"- [{issue.severity}] {issue.description}{ev}")
        lines.append("")
    if verdict.suggested_actions:
        lines.append("建议的修改:")
        for action in verdict.suggested_actions:
            lines.append(f"- {action}")
    return "\n".join(lines)


__all__ = [
    "CONDITIONS",
    "Budget",
    "Orchestrator",
    "PlanApprovalRequired",
    "RunCancelled",
    "RunLimits",
    "RunResult",
    "TerminationReason",
    "UnknownConditionError",
    "resolve_condition",
]

"""任务与步骤的状态定义，以及**合法转换约束**。

## 为什么要单独一个模块放状态

任务书第 5.3 节要求"建立明确的状态转换约束，避免非法状态转换、重复执行和
无限循环"。如果状态转换散落在编排器的各个 `if/else` 里，那么：

* "哪些转换是合法的"这件事没有单一事实来源，无法审查；
* 新增一条路径时很容易绕过约束；
* 测试只能覆盖到写出来的分支。

所以这里把状态和转换表定义成**数据**，由 :func:`check_transition` 强制。
编排器**只能**通过它改状态，非法转换直接抛异常而不是静默继续。

## 一个真实教训

本项目此前在 cmbagent 上踩过一个坑：`final_plan` 报
``TypeError: must be a PlannerResponse...``，看起来像格式错误，实际是
状态机没走完导致值为 ``None``。**报错文本指向的位置与真因可以隔很远。**
显式状态机的一个好处就是这类问题会变成"从 X 到 Y 的转换不合法"，
而不是一个含义模糊的类型错误。
"""

from __future__ import annotations

from enum import Enum


class RunStatus(str, Enum):
    """一个任务（Run）的状态。

    继承 ``str`` 是为了能直接序列化进 JSON 而不用转换器。
    """

    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    #: 计划已生成、**等待用户确认后才开始执行**（V2.0 人机协同闸门）。
    #:
    #: 与 ``WAITING_APPROVAL`` 的区别正是任务书第 7/8 节要求区分的那件事：
    #: 后者是"某个节点在等确认，任务已经在跑"，前者是"任务还没开始、
    #: 一个业务 Agent 都没执行"。界面在这两种状态下该给的按钮完全不同
    #: （"继续执行" vs "确认并开始执行"），所以状态本身必须是两个。
    WAITING_PLAN_APPROVAL = "waiting_plan_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    RETRYING = "retrying"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class StepStatus(str, Enum):
    """单个计划节点（步骤）的状态。

    与 :class:`RunStatus` 分开是有意的：任务是"九个状态"的整体，
    而步骤还需要 ``ready``（依赖已满足、可以开始）这个语义，
    任务级不需要它。
    """

    PENDING = "pending"
    READY = "ready"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    RETRYING = "retrying"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


#: 终止状态：到达后不可再转换出去。
TERMINAL_RUN_STATUSES = frozenset(
    {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
)

#: 任务级合法转换表。
#:
#: 几条设计要点：
#:
#: * ``PENDING`` 不能直接到 ``RUNNING``——必须先 ``READY``，代表"依赖已
#:   检查过"。跳过这一步就意味着可能带着未满足的依赖开跑。
#: * ``COMPLETED`` / ``FAILED`` / ``CANCELLED`` 没有任何出边（终止状态）。
#: * ``WAITING_APPROVAL`` 只能去 ``RUNNING``（批准）或 ``CANCELLED``（拒绝
#:   整个任务），不能直接去 ``COMPLETED``——避免"没批准就当成完成了"。
ALLOWED_RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.PENDING: frozenset({RunStatus.READY, RunStatus.CANCELLED}),
    RunStatus.READY: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
    RunStatus.RUNNING: frozenset(
        {
            RunStatus.WAITING_APPROVAL,
            RunStatus.WAITING_PLAN_APPROVAL,
            RunStatus.RETRYING,
            RunStatus.COMPLETED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }
    ),
    RunStatus.WAITING_APPROVAL: frozenset({RunStatus.RUNNING, RunStatus.CANCELLED}),
    #: 计划确认闸门。合法出路与 ``WAITING_APPROVAL`` 相同，但**多一条
    #: ``FAILED``**：确认后执行失败要能落到 failed，而"已确认"这一次
    #: 状态变更本身走的是 ``WAITING_PLAN_APPROVAL → RUNNING``。
    RunStatus.WAITING_PLAN_APPROVAL: frozenset(
        {RunStatus.RUNNING, RunStatus.CANCELLED}
    ),
    RunStatus.RETRYING: frozenset(
        {RunStatus.RUNNING, RunStatus.FAILED, RunStatus.CANCELLED}
    ),
    RunStatus.COMPLETED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}

#: 步骤级合法转换表。
#:
#: 比任务级多了 ``SKIPPED`` 的来源：任一非终止状态都可以被跳过
#: （条件路由判定该节点不需要执行）。
ALLOWED_STEP_TRANSITIONS: dict[StepStatus, frozenset[StepStatus]] = {
    StepStatus.PENDING: frozenset(
        {StepStatus.READY, StepStatus.SKIPPED, StepStatus.CANCELLED}
    ),
    StepStatus.READY: frozenset(
        {StepStatus.RUNNING, StepStatus.SKIPPED, StepStatus.CANCELLED}
    ),
    StepStatus.RUNNING: frozenset(
        {
            StepStatus.WAITING_APPROVAL,
            StepStatus.COMPLETED,
            StepStatus.FAILED,
            StepStatus.RETRYING,
            StepStatus.SKIPPED,
            StepStatus.CANCELLED,
        }
    ),
    StepStatus.WAITING_APPROVAL: frozenset(
        {StepStatus.RUNNING, StepStatus.SKIPPED, StepStatus.CANCELLED}
    ),
    StepStatus.RETRYING: frozenset(
        {StepStatus.RUNNING, StepStatus.FAILED, StepStatus.CANCELLED}
    ),
    StepStatus.COMPLETED: frozenset(),
    StepStatus.FAILED: frozenset({StepStatus.RETRYING}),  # 仅允许显式重试
    StepStatus.SKIPPED: frozenset(),
    StepStatus.CANCELLED: frozenset(),
}


class IllegalTransitionError(ValueError):
    """尝试了状态转换表之外的转换。

    单独一个异常类型是有用的：它能被测试直接断言，
    也能让编排器区分"我写错了"和"外部输入有问题"。
    """

    def __init__(self, kind: str, old: str, new: str, allowed: frozenset) -> None:
        allowed_txt = ", ".join(sorted(str(a) for a in allowed)) or "（无，终止状态）"
        super().__init__(
            f"{kind} 状态不允许从 {old} 转到 {new}；"
            f"从 {old} 只能转到: {allowed_txt}"
        )
        self.kind = kind
        self.old = old
        self.new = new


def _coerce(value, enum_cls: type[Enum], kind: str):
    if isinstance(value, enum_cls):
        return value
    try:
        return enum_cls(value)
    except ValueError as exc:
        valid = ", ".join(m.value for m in enum_cls)
        raise ValueError(f"{kind} 未知状态 {value!r}；合法值: {valid}") from exc


def check_run_transition(old, new) -> RunStatus:
    """校验任务级转换，合法则返回规范化后的新状态。"""
    o = _coerce(old, RunStatus, "任务")
    n = _coerce(new, RunStatus, "任务")
    allowed = ALLOWED_RUN_TRANSITIONS[o]
    if n not in allowed:
        raise IllegalTransitionError("任务", o.value, n.value, allowed)
    return n


def check_step_transition(old, new) -> StepStatus:
    """校验步骤级转换，合法则返回规范化后的新状态。"""
    o = _coerce(old, StepStatus, "步骤")
    n = _coerce(new, StepStatus, "步骤")
    allowed = ALLOWED_STEP_TRANSITIONS[o]
    if n not in allowed:
        raise IllegalTransitionError("步骤", o.value, n.value, allowed)
    return n


def is_terminal_run(status) -> bool:
    """任务是否已到终止状态。"""
    return _coerce(status, RunStatus, "任务") in TERMINAL_RUN_STATUSES


__all__ = [
    "ALLOWED_RUN_TRANSITIONS",
    "ALLOWED_STEP_TRANSITIONS",
    "IllegalTransitionError",
    "RunStatus",
    "StepStatus",
    "TERMINAL_RUN_STATUSES",
    "check_run_transition",
    "check_step_transition",
    "is_terminal_run",
]

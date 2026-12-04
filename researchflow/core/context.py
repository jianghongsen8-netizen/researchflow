"""任务上下文：按职责裁剪，而不是传递全部历史。

## 这个模块要解决什么

任务书第 5.5 节：

> Agent 应按职责读取必要上下文，而不是默认传递全部历史消息。

以及列出上下文应包含：用户原始需求、上传文件、任务计划、当前执行状态、
Agent 执行结果、中间产物、审核结果、异常记录、模型调用记录、最终交付产物。

## 关键设计：两级视图

``TaskContext`` 是**全量**的（一个任务的所有记录）。但 Agent 拿到的
``AgentInput`` 里只有**裁剪过**的两样东西：

* ``payload`` —— 由编排器按 Agent 的 ``input_schema`` 从上下文里挑出来
* ``artifacts`` —— 上游节点的具名产物

为什么不把整个 ``TaskContext`` 交给 Agent？因为那样每个 Agent 都能看到
全部历史，于是：

1. **提示词会爆炸**。六阶段跑完后历史可能上万 token，而某个 Agent 只需要
   其中三行数值。
2. **职责边界失效**。Writer 能读到原始数据文件路径，就可能"自己算一遍"
   而不是引用 Analyst 的结论——这正好违反任务书第 3.8 节"禁止虚构实验数据"。
3. **复现性变差**。Agent 的输出会依赖它恰好读到了哪些历史，而不是它的
   输入契约。

所以裁剪是**默认行为**，需要额外上下文的 Agent 必须在自己的 handler 里
显式声明并说明理由。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from researchflow.core.types import AgentOutput, ReviewVerdict

#: 事件类型常量。用常量而不是散落的字符串字面量，便于前端与测试引用。
EVENT_RUN_STARTED = "run_started"
EVENT_RUN_FINISHED = "run_finished"
EVENT_STATUS_CHANGED = "status_changed"
EVENT_STEP_STARTED = "step_started"
EVENT_STEP_FINISHED = "step_finished"
EVENT_STEP_SKIPPED = "step_skipped"
EVENT_STEP_RETRY = "step_retry"
EVENT_ROUTE_DECISION = "route_decision"
EVENT_REVIEW_VERDICT = "review_verdict"
EVENT_FEEDBACK_LOOP = "feedback_loop"
EVENT_APPROVAL_REQUESTED = "approval_requested"
EVENT_APPROVAL_RESOLVED = "approval_resolved"
#: 计划生成完毕、**等待用户确认**（V2.0 的人机协同闸门，任务书第 7 节）。
#:
#: 与 ``EVENT_APPROVAL_REQUESTED`` 的区别必须说清楚，它俩不是同一个东西：
#:
#: * ``approval_requested`` —— 计划里某个 ``human_approval`` **节点**在等确认，
#:   此时其他节点可能已在跑，它只是流程中的一环；
#: * ``plan_approval_required`` —— **整个运行**在规划之后停下，
#:   一个业务 Agent 都还没执行。这是"用户先看方案再决定要不要跑"。
#:
#: 混用同一个事件类型会让界面无法区分"任务卡在某一步等确认"
#: 与"任务还没开始、等你点头"，而这两种情况该给的按钮完全不同。
EVENT_PLAN_APPROVAL_REQUIRED = "plan_approval_required"
EVENT_APPROVAL_GRANTED = "approval_granted"
EVENT_BUDGET_EXCEEDED = "budget_exceeded"
EVENT_TERMINATED = "terminated"
EVENT_ERROR = "error"

#: 步骤记录 ``StepRecord.artifacts`` 里存放**工具调用明细**的保留键。
#:
#: 它不是 Agent 的具名产物，只是执行证据的存放位置（理由见
#: :meth:`TaskContext.record_output`）。带 ``__`` 前后缀是为了让人一眼
#: 看出这不是给下游消费的产物键。
TOOL_CALLS_KEY = "__tool_calls__"


@dataclass
class Event:
    """一条执行事件。

    ``seq`` 单调递增，前端据此做增量拉取（``after_seq``），
    也用于 SSE 断线重连时定位续传位置。
    """

    seq: int
    at: float
    kind: str
    step_id: str = ""
    agent_id: str = ""
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at": self.at,
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.at)),
            "kind": self.kind,
            "step_id": self.step_id,
            "agent_id": self.agent_id,
            "message": self.message,
            "data": self.data,
        }


@dataclass
class StepRecord:
    """一个计划节点的执行记录。

    任务书第 6.6 节要求执行时间线记录每个 Agent 的开始/结束时间、输入摘要、
    输出、工具调用、状态变化、路由决策、错误及恢复。这些字段就落在这里。
    """

    step_id: str
    agent_id: str
    status: str = "pending"
    attempts: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0
    #: 输入摘要。**不存完整提示词**——它可能很大且含敏感内容，
    #: 且对"执行监控"这个用途没必要。
    input_summary: str = ""
    output_summary: str = ""
    artifacts: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[str] = field(default_factory=list)
    route_decision: str = ""
    review: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    #: 被跳过时的原因（条件路由判定）。
    skipped_reason: str = ""

    @property
    def seconds(self) -> float:
        if not self.started_at or not self.finished_at:
            return 0.0
        return max(0.0, self.finished_at - self.started_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "agent_id": self.agent_id,
            "status": self.status,
            "attempts": self.attempts,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "seconds": round(self.seconds, 2),
            "input_summary": self.input_summary,
            "output_summary": self.output_summary,
            "artifacts": self.artifacts,
            "tool_calls": list(self.tool_calls),
            "route_decision": self.route_decision,
            "review": self.review,
            "errors": list(self.errors),
            "skipped_reason": self.skipped_reason,
        }


def _deep_safe(obj: Any, _depth: int = 0) -> Any:
    """尽最大努力深拷贝事件载荷，遇到不可拷贝的对象就原样保留。

    为什么不用 ``copy.deepcopy`` 直接上：事件载荷里可能混入路径对象、
    后端句柄、异常实例，``deepcopy`` 可能抛异常或拷出意料之外的东西
    （例如复制一个数据库连接）。这里只处理容器与常见标量，
    其余对象**原样引用**并保持可用——宁可少拷贝，也不要因为拷贝失败
    把一条诊断事件丢掉。
    """
    if _depth > 8:
        return obj
    if isinstance(obj, dict):
        return {k: _deep_safe(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        copied = [_deep_safe(v, _depth + 1) for v in obj]
        return type(obj)(copied) if not isinstance(obj, tuple) else tuple(copied)
    if isinstance(obj, set):
        return {_deep_safe(v, _depth + 1) for v in obj}
    if isinstance(obj, (str, bytes, int, float, bool, type(None))):
        return obj
    # 其他对象（Path、异常、句柄等）原样保留
    return obj


class TaskContext:
    """一个任务的完整上下文。

    全量数据在这里；对外暴露给 Agent 的是**裁剪视图**（:meth:`payload_for`）。
    """

    def __init__(self, run_id: str, requirement: str = "") -> None:
        self.run_id = run_id
        #: 用户原始需求。
        self.requirement = requirement
        #: 用户上传的文件（名 → 路径或内容）。由 Web 层填充。
        self.uploads: dict[str, Any] = {}
        #: 任务计划的可序列化形式。
        self.plan: dict[str, Any] = {}
        #: 结构化选项（任务类型、期刊、预算等）。
        self.options: dict[str, Any] = {}
        #: 每个步骤的执行记录。
        self.steps: dict[str, StepRecord] = {}
        #: 审核结论：step_id → ReviewVerdict.to_dict()。
        self.reviews: dict[str, dict[str, Any]] = {}
        #: 跨步骤共享的具名产物。这是下游 Agent 真正依赖的东西。
        self.artifacts: dict[str, Any] = {}
        #: 事件流。
        self.events: list[Event] = []
        #: 模型调用记录：``{role, agent_id, model, prompt_tokens,
        #: completion_tokens, seconds, ok}``。
        self.llm_calls: list[dict[str, Any]] = []
        #: 异常记录。
        self.errors: list[dict[str, Any]] = []
        self._seq = 0

    # -- 事件 ------------------------------------------------------------

    def emit(
        self,
        kind: str,
        *,
        step_id: str = "",
        agent_id: str = "",
        message: str = "",
        **data: Any,
    ) -> Event:
        """追加一条事件并返回它。

        ## 为什么要深拷贝 ``data``

        ``**data`` 本身会建一个新的顶层字典，所以
        ``d = {"a": 1}; ctx.emit("x", data=d); d["a"] = 2`` 这种**顶层**改动
        不会影响已发事件。但嵌套对象仍然共享引用：

        ``d = {"plan": {"nodes": []}}; ctx.emit(...); d["plan"]["nodes"].append(...)``

        会**静默改掉**已经发出去的历史事件。而事件流的用途是"按 seq 重放
        任务过程"——历史被改写会让 SSE 断线重连后的回放与首次推送不一致，
        这类问题极难排查（历史"自己变了"）。

        深拷贝有成本，但事件都是小结构（字符串、数字、短列表），
        换来的是历史不可变这个强保证。
        """
        self._seq += 1
        ev = Event(
            seq=self._seq,
            at=time.time(),
            kind=kind,
            step_id=step_id,
            agent_id=agent_id,
            message=message,
            data=_deep_safe(data),
        )
        self.events.append(ev)
        return ev

    def events_after(self, after_seq: int = 0) -> list[Event]:
        """取序号大于 ``after_seq`` 的事件。供增量拉取与 SSE 用。"""
        return [e for e in self.events if e.seq > after_seq]

    # -- 步骤记录 --------------------------------------------------------

    def step(self, step_id: str, agent_id: str = "") -> StepRecord:
        """取（必要时创建）某步骤的记录。"""
        rec = self.steps.get(step_id)
        if rec is None:
            rec = StepRecord(step_id=step_id, agent_id=agent_id)
            self.steps[step_id] = rec
        elif agent_id and not rec.agent_id:
            rec.agent_id = agent_id
        return rec

    def record_output(self, step_id: str, agent_id: str, out: AgentOutput) -> None:
        """把一次 Agent 输出落进上下文。

        具名产物合并进 ``self.artifacts``——这是下游 Agent 取数据的唯一途径。
        键冲突时**后写的覆盖先写的**并记一条事件，因为返工重跑本来就该
        覆盖上一版产物。静默覆盖是危险的，所以覆盖行为要被记录。

        另外把该 Agent 登记的**工具调用明细**留在步骤记录里（见下方注释）。
        """
        rec = self.step(step_id, agent_id)
        rec.output_summary = out.summary
        rec.artifacts.update(out.artifacts)
        for key, value in out.artifacts.items():
            if key in self.artifacts:
                self.emit(
                    EVENT_STEP_FINISHED,
                    step_id=step_id,
                    agent_id=agent_id,
                    message=f"产物 {key!r} 被 {agent_id} 覆盖",
                    overwritten=True,
                )
            self.artifacts[key] = value

        # 工具调用明细留在**步骤记录**里，不进 ``self.artifacts``：
        #
        # * ``StepRecord.tool_calls`` 是给界面看的短标签列表（``["btc_fit（4.2s）"]``）；
        # * 明细（命令行、退出码、产物 SHA-256）是执行证据，界面上的"工具调用"
        #   表格要显示它，但它是**这次执行的记录**而不是供下游消费的产物 ——
        #   放进 ``self.artifacts`` 会让下游 Agent 的 payload 里凭空多一个
        #   与它们无关的键（``_payload_for`` 按声明的 schema 取，倒不会误传，
        #   但它会被写进 ctx 快照，让人以为"有个叫 __tool_calls__ 的产物"）。
        #
        # 用 ``__`` 包起来是为了与 Agent 的具名产物在视觉上一眼可分。
        calls = out.usage.get("tool_calls") if isinstance(out.usage, dict) else None
        if isinstance(calls, list) and calls:
            rec.artifacts[TOOL_CALLS_KEY] = [
                dict(c) for c in calls if isinstance(c, dict)
            ] or [str(c) for c in calls]

    def record_review(self, step_id: str, verdict: ReviewVerdict) -> None:
        self.reviews[step_id] = verdict.to_dict()
        self.emit(
            EVENT_REVIEW_VERDICT,
            step_id=step_id,
            message=f"审核结论: {verdict.verdict}",
            verdict=verdict.verdict,
            n_issues=len(verdict.issues),
            targets=verdict.reroute_targets(),
        )

    def record_llm_call(self, **payload: Any) -> None:
        self.llm_calls.append(payload)

    def record_error(self, where: str, error: str, *, step_id: str = "") -> None:
        entry = {"where": where, "error": error, "step_id": step_id, "at": time.time()}
        self.errors.append(entry)
        self.emit(EVENT_ERROR, step_id=step_id, message=error, where=where)

    # -- 裁剪视图 --------------------------------------------------------

    def payload_for(self, keys: list[str], *, extra: dict[str, Any] | None = None) -> dict:
        """按需从上下文挑出字段，组成交给某个 Agent 的输入。

        ``keys`` 里的名字会被解释为：

        * ``"requirement"`` → 用户需求
        * ``"options"`` / ``"uploads"`` / ``"plan"`` → 对应的顶层字段
        * ``"artifact:<name>"`` → 取具名产物
        * ``"step:<step_id>"`` → 取该步骤记录

        认不出的键**不静默忽略**，而是放进 ``__unresolved__`` 并保留原名。
        静默忽略会让 Agent 拿到一个缺字段的输入却不知道，从而输出看起来
        合理但缺少依据的结果——这类失败最难查。

        ## 裸名字的解析规则

        除了上面几种形式，还支持**裸名字**（``"results"``、``"methods"``）。
        解析顺序是「结构化字段 → 具名产物 → 未解析」。命中产物时，
        会把该键的名字记进 ``__artifact_keys__``，让调用方能看出
        "这个名字是按产物解析的"，而不是猜的。

        为什么需要它：Agent 在 ``input_schema`` 里声明的键名是给人看的
        字段名（``results``），不是内部寻址语法（``artifact:results``）。
        强制每个 Agent 都写前缀会把内部实现细节泄露到接口层，
        前后端契约也会变得难看。

        为什么仍要记录：如果 ``results`` 既能是字段又能是产物，
        解析结果就取决于上下文内容。把实际来源显式写出来，
        才能事后回答"这个 Agent 当时拿到的到底是什么"。
        """
        out: dict[str, Any] = {}
        unresolved: list[str] = []
        from_artifacts: list[str] = []

        for key in keys:
            if key == "requirement":
                out["requirement"] = self.requirement
            elif key in ("options", "uploads", "plan"):
                out[key] = getattr(self, key)
            elif key.startswith("artifact:"):
                name = key[len("artifact:") :]
                if name in self.artifacts:
                    out[name] = self.artifacts[name]
                    from_artifacts.append(name)
                else:
                    unresolved.append(key)
            elif key.startswith("step:"):
                sid = key[len("step:") :]
                if sid in self.steps:
                    out[sid] = self.steps[sid].to_dict()
                else:
                    unresolved.append(key)
            elif key in self.artifacts:
                # 裸名字回退到具名产物
                out[key] = self.artifacts[key]
                from_artifacts.append(key)
            else:
                unresolved.append(key)

        if from_artifacts:
            out["__artifact_keys__"] = from_artifacts
        if unresolved:
            out["__unresolved__"] = unresolved
        if extra:
            out.update(extra)
        return out

    def all_artifacts(self) -> dict[str, Any]:
        """全部具名产物。给 Writer 这类确实需要汇总的 Agent 用。"""
        return dict(self.artifacts)

    # -- 序列化 ----------------------------------------------------------

    def to_dict(self, *, include_events: bool = True) -> dict[str, Any]:
        out = {
            "run_id": self.run_id,
            "requirement": self.requirement,
            "uploads": {k: str(v) for k, v in self.uploads.items()},
            "plan": self.plan,
            "options": self.options,
            "steps": {k: v.to_dict() for k, v in self.steps.items()},
            "reviews": self.reviews,
            "artifacts": self.artifacts,
            "llm_calls": self.llm_calls,
            "errors": self.errors,
            "n_events": len(self.events),
        }
        if include_events:
            out["events"] = [e.to_dict() for e in self.events]
        return out

    @classmethod
    def from_dict(cls, data: dict) -> TaskContext:
        ctx = cls(data.get("run_id", ""), data.get("requirement", ""))
        ctx.uploads = dict(data.get("uploads") or {})
        ctx.plan = dict(data.get("plan") or {})
        ctx.options = dict(data.get("options") or {})
        ctx.artifacts = dict(data.get("artifacts") or {})
        ctx.reviews = dict(data.get("reviews") or {})
        ctx.llm_calls = list(data.get("llm_calls") or [])
        ctx.errors = list(data.get("errors") or [])
        for sid, raw in (data.get("steps") or {}).items():
            rec = StepRecord(step_id=sid, agent_id=raw.get("agent_id", ""))
            for k, v in raw.items():
                if hasattr(rec, k) and k not in ("step_id", "seconds"):
                    setattr(rec, k, v)
            ctx.steps[sid] = rec
        for raw in data.get("events") or []:
            ev = Event(
                seq=raw.get("seq", 0),
                at=raw.get("at", 0.0),
                kind=raw.get("kind", ""),
                step_id=raw.get("step_id", ""),
                agent_id=raw.get("agent_id", ""),
                message=raw.get("message", ""),
                data=raw.get("data") or {},
            )
            ctx.events.append(ev)
            ctx._seq = max(ctx._seq, ev.seq)
        return ctx


__all__ = [
    "EVENT_APPROVAL_GRANTED",
    "EVENT_APPROVAL_REQUESTED",
    "EVENT_APPROVAL_RESOLVED",
    "EVENT_BUDGET_EXCEEDED",
    "EVENT_ERROR",
    "EVENT_FEEDBACK_LOOP",
    "EVENT_PLAN_APPROVAL_REQUIRED",
    "EVENT_REVIEW_VERDICT",
    "EVENT_ROUTE_DECISION",
    "EVENT_RUN_FINISHED",
    "EVENT_RUN_STARTED",
    "EVENT_STATUS_CHANGED",
    "EVENT_STEP_FINISHED",
    "EVENT_STEP_RETRY",
    "EVENT_STEP_SKIPPED",
    "EVENT_STEP_STARTED",
    "EVENT_TERMINATED",
    "Event",
    "TOOL_CALLS_KEY",
    "StepRecord",    "TaskContext",
]

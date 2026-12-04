"""结构化协议：Agent 的输入输出、任务计划、审核结论。

## 为什么全部用 dataclass + 显式 schema 校验

任务书第四节要求"所有输入输出具有明确的结构化协议"、第五节要求
"任务计划使用结构化 DAG 表达依赖关系"。把计划写成自然语言再解析，
会引入本项目已经踩过的一类问题：**解析失败时的报错与真因隔得很远**
（参见 ``core/status.py`` 的模块注释里那个 cmbagent 的例子）。

所以这里所有跨模块传递的数据都是 dataclass，且每个都有
``from_dict``，在边界处**一次性**做严格校验并给出可读的错误。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from researchflow.core.status import StepStatus

# --------------------------------------------------------------------------
# 校验辅助
# --------------------------------------------------------------------------


class SchemaError(ValueError):
    """结构化数据不符合协议。"""


def _require(data: dict, key: str, where: str) -> Any:
    if key not in data:
        present = ", ".join(sorted(data)) or "（空）"
        raise SchemaError(f"{where} 缺少必需字段 {key!r}；实际有: {present}")
    return data[key]


def _as_str(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise SchemaError(f"{where} 应为字符串，实际是 {type(value).__name__}")
    return value


def _as_str_list(value: Any, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        # 容忍换行或逗号分隔的字符串写法，但只在此处放宽一次
        parts = [p.strip() for p in value.replace(",", "\n").splitlines()]
        return [p for p in parts if p]
    if isinstance(value, (list, tuple)):
        out = []
        for i, item in enumerate(value):
            if not isinstance(item, str):
                raise SchemaError(f"{where}[{i}] 应为字符串，实际是 {type(item).__name__}")
            out.append(item)
        return out
    raise SchemaError(f"{where} 应为字符串列表，实际是 {type(value).__name__}")


def _as_dict(value: Any, where: str) -> dict[str, Any]:
    """校验一个可选的字典型字段。

    ``None`` 与缺省都归一成空 dict —— 这样调用方永远可以安全地
    ``payload.get(...)``，不必到处判 None。
    这里**刻意不递归校验值类型**：节点载荷是计划作者的自由字段，
    具体键的合法性由各 Agent 的 handler 负责（它才知道自己支持什么）。
    """
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SchemaError(f"{where} 应为对象，实际是 {type(value).__name__}")
    return dict(value)


def _as_optional_number(value: Any, where: str) -> int | float | None:
    """可缺省的数值字段。``None`` 原样返回，``bool`` 被拒绝。

    拒绝 ``bool`` 是因为 Python 里 ``True`` 也是 ``int``：
    ``{"max_retries": true}`` 会被悄悄读成 ``1``，
    而"用布尔值表示重试次数"显然是作者写错了，应该报出来。
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SchemaError(f"{where} 应为数字或 null，实际是 {type(value).__name__}")
    return value


def _as_nonneg_int(value: Any, where: str, default: int = 0) -> int:
    """非负整数字段，缺省时用 ``default``。

    ``attempts`` 走这里：它是"已尝试次数"，负数或小数都没有意义，
    与其让它在运行期变成奇怪的行为，不如在解析时就报出来。
    """
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise SchemaError(f"{where} 应为整数，实际是 {type(value).__name__}")
    if value < 0:
        raise SchemaError(f"{where} 不应为负数，实际是 {value}")
    return value


def _as_step_status(value: Any, where: str, default: str) -> str:
    """步骤状态字段，必须是 :class:`StepStatus` 的合法值。

    校验而不是直接放行：状态字符串会被状态机用来查转换表，
    一个拼错的状态（如 ``"complete"`` 少个 d）会让节点既不被选中
    也不在终结态 —— 表现是"任务卡住不动"，而根因只是一个错别字。
    在这里拦一次，错误信息就能直接指向那个字段。
    """
    if value is None:
        return default
    if not isinstance(value, str):
        raise SchemaError(f"{where} 应为字符串，实际是 {type(value).__name__}")
    legal = {s.value for s in StepStatus}
    if value not in legal:
        raise SchemaError(
            f"{where} 不是合法的步骤状态: {value!r}；合法值: {'/'.join(sorted(legal))}"
        )
    return value


# --------------------------------------------------------------------------
# Agent 输入输出
# --------------------------------------------------------------------------


@dataclass
class AgentInput:
    """交给一个 Agent 执行的一次请求。

    任务书第 5.5 节要求"Agent 应按职责读取必要上下文，而不是默认传递全部
    历史消息"。所以这里 **没有** 通用的 ``context`` 大字典，而是：

    * ``payload`` —— 本次任务需要的结构化输入（由编排器按 Agent 的
      ``input_schema`` 裁剪后放入）
    * ``artifacts`` —— 上游节点产出的**具名产物**（按 key 取，不遍历全部历史）

    如果某个 Agent 需要更多东西，应该在它自己的 handler 里通过
    ``TaskContext`` 显式读取并**说明为什么**，而不是让编排器无差别灌入。
    """

    run_id: str
    step_id: str
    agent_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, Any] = field(default_factory=dict)
    #: 审核返工时带上，让 Agent 知道上一版哪里不行。
    feedback: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AgentOutput:
    """一个 Agent 执行完的产出。

    区分 ``summary`` 与 ``artifacts`` 是有意的：

    * ``summary`` 给**人和日志**看（简短）
    * ``artifacts`` 给**下游 Agent** 用（结构化、具名）

    混成一个字段会导致下游要么读一大段自然语言，要么丢掉可结构化信息。
    """

    ok: bool
    summary: str = ""
    artifacts: dict[str, Any] = field(default_factory=dict)
    #: 本次执行的外部调用记录（LLM 调用次数、工具调用、耗时）。
    usage: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def failure(cls, error: str, **usage: Any) -> AgentOutput:
        return cls(ok=False, error=error, usage=dict(usage))


# --------------------------------------------------------------------------
# 审核结论
# --------------------------------------------------------------------------


@dataclass
class ReviewIssue:
    """审核发现的一个具体问题。"""

    severity: str  # "blocking" | "major" | "minor"
    description: str
    #: 建议由哪个 Agent 修改。空串表示不需要返工。
    target_agent: str = ""
    #: 证据位置（文件路径、产物 key、代码行）。
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> ReviewIssue:
        where = "ReviewIssue"
        severity = _as_str(_require(data, "severity", where), f"{where}.severity")
        if severity not in ("blocking", "major", "minor"):
            raise SchemaError(
                f"{where}.severity 必须是 blocking/major/minor，实际是 {severity!r}"
            )
        return cls(
            severity=severity,
            description=_as_str(_require(data, "description", where), f"{where}.description"),
            target_agent=_as_str(data.get("target_agent", ""), f"{where}.target_agent"),
            evidence=_as_str(data.get("evidence", ""), f"{where}.evidence"),
        )


@dataclass
class ReviewVerdict:
    """Reviewer Agent 的结构化审核结论。

    任务书第 3.7 节规定了字段：pass / revise / fail / issues /
    suggested_actions / target_agent。
    """

    verdict: str  # "pass" | "revise" | "fail"
    issues: list[ReviewIssue] = field(default_factory=list)
    suggested_actions: list[str] = field(default_factory=list)
    #: 返工目标。为空时由编排器按 issues 里的 target_agent 推断。
    target_agent: str = ""
    #: 通过程序化检查得到的确定性结论，与 LLM 判断分开记录。
    deterministic: dict[str, Any] = field(default_factory=dict)

    VALID = ("pass", "revise", "fail")

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["issues"] = [i.to_dict() for i in self.issues]
        return out

    @classmethod
    def from_dict(cls, data: dict) -> ReviewVerdict:
        where = "ReviewVerdict"
        verdict = _as_str(_require(data, "verdict", where), f"{where}.verdict").lower().strip()
        if verdict not in cls.VALID:
            raise SchemaError(
                f"{where}.verdict 必须是 {'/'.join(cls.VALID)}，实际是 {verdict!r}"
            )
        raw_issues = data.get("issues") or []
        if isinstance(raw_issues, dict):
            raw_issues = [raw_issues]
        issues = []
        for i, item in enumerate(raw_issues):
            if isinstance(item, str):
                issues.append(ReviewIssue(severity="major", description=item))
            elif isinstance(item, dict):
                issues.append(ReviewIssue.from_dict(item))
            else:
                raise SchemaError(f"{where}.issues[{i}] 应为对象或字符串")
        return cls(
            verdict=verdict,
            issues=issues,
            suggested_actions=_as_str_list(
                data.get("suggested_actions"), f"{where}.suggested_actions"
            ),
            target_agent=_as_str(data.get("target_agent", ""), f"{where}.target_agent"),
        )

    @property
    def blocking(self) -> list[ReviewIssue]:
        return [i for i in self.issues if i.severity == "blocking"]

    def reroute_targets(self) -> list[str]:
        """需要返工的 Agent 列表（去重、保序）。"""
        targets = []
        if self.target_agent:
            targets.append(self.target_agent)
        for issue in self.issues:
            if issue.target_agent and issue.target_agent not in targets:
                targets.append(issue.target_agent)
        return targets


# --------------------------------------------------------------------------
# 任务计划（结构化 DAG）
# --------------------------------------------------------------------------


@dataclass
class PlanNode:
    """计划中的一个节点。

    ``kind`` 对应任务书第 6.5 节要求的节点类型。**目前真正会被执行的**是
    ``agent``、``condition``、``human_approval``；``tool`` 与 ``parallel``
    是结构标记（并行由编排器按 ``depends_on`` 推断，见 ``orchestrator``）。
    ``start`` / ``end`` 只出现在可视化的模板里，不进入执行计划。
    """

    id: str
    kind: str  # agent | condition | human_approval | tool | review
    agent_id: str = ""
    title: str = ""
    description: str = ""
    depends_on: list[str] = field(default_factory=list)
    #: 该子任务的具体动作清单（Planner 的 bullet_points）。
    #: 存在这里而不是拼进 description，是为了让"完成标准"在前端可独立渲染，
    #: 也便于 Reviewer 审核时逐条对照。
    steps: list[str] = field(default_factory=list)
    #: condition 节点专用：真值表达式名（由编排器解析，不用 eval）。
    condition: str = ""
    #: 节点级静态载荷，编排器会把它并入传给 handler 的 ``payload``。
    #:
    #: 为什么需要这个字段：同一个 Agent 可能在流程里承担**多个阶段**。
    #: 例如 Researcher 的 idea 阶段与 methods 阶段必须拆成两个节点，
    #: 因为上游的 literature 模块要求 idea.md 已存在（见 ``workflows``）。
    #: 没有这个字段时，两个节点无法告诉 handler"你是哪个阶段"，
    #: 只能靠节点 id 猜，或者给同一个 Agent 注册两份 spec —— 两者都更糟。
    #:
    #: 约定：**节点载荷优先级高于上下文派生的载荷**，因为它是计划作者
    #: 对该节点最具体的意图。
    payload: dict[str, Any] = field(default_factory=dict)
    #: 该节点按条件被跳过时，记录原因。
    skip_reason: str = ""
    #: 节点级预算覆盖。
    max_retries: int | None = None
    timeout: float | None = None
    #: 运行期填充。
    status: str = StepStatus.PENDING.value
    attempts: int = 0

    VALID_KINDS = ("agent", "condition", "human_approval", "tool", "review")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> PlanNode:
        where = "PlanNode"
        kind = _as_str(_require(data, "kind", where), f"{where}.kind")
        if kind not in cls.VALID_KINDS:
            raise SchemaError(
                f"{where}.kind 必须是 {'/'.join(cls.VALID_KINDS)}，实际是 {kind!r}"
            )
        node = cls(
            id=_as_str(_require(data, "id", where), f"{where}.id"),
            kind=kind,
            agent_id=_as_str(data.get("agent_id", ""), f"{where}.agent_id"),
            title=_as_str(data.get("title", ""), f"{where}.title"),
            description=_as_str(data.get("description", ""), f"{where}.description"),
            depends_on=_as_str_list(data.get("depends_on"), f"{where}.depends_on"),
            steps=_as_str_list(data.get("steps"), f"{where}.steps"),
            condition=_as_str(data.get("condition", ""), f"{where}.condition"),
            payload=_as_dict(data.get("payload"), f"{where}.payload"),
            max_retries=_as_optional_number(
                data.get("max_retries"), f"{where}.max_retries"
            ),
            timeout=_as_optional_number(data.get("timeout"), f"{where}.timeout"),
            # --- 运行时状态：必须恢复，否则断点续跑是假的 ---
            #
            # 这三个字段 ``to_dict()``（``asdict``）一直都在写，
            # 但 ``from_dict`` 原先**完全不读**。后果很具体：
            #
            # * 落盘的 ``status`` 被丢弃 → 加载回来的计划里所有节点都是
            #   ``pending``。于是 ``TaskStore.resume_plan()`` 看不见
            #   ``running`` 节点（它靠 status 找），一个都退不回去 ——
            #   恢复功能整个失效，而且是**静默**失效：没有异常，
            #   只是"恢复"变成了"从头再来"，或者节点卡在错误状态。
            # * ``attempts`` 丢失 → 重试计数归零，恢复后可以无限重试，
            #   ``max_attempts_per_step`` 形同不存在。
            # * ``skip_reason`` 丢失 → 条件跳过的原因说不清楚。
            #
            # 这是 ``tests/test_researchflow_store.py`` 的断点恢复用例
            # 实际抓出来的（写测试时才发现的，不是推测）。
            status=_as_step_status(data.get("status"), f"{where}.status", default="pending"),
            attempts=_as_nonneg_int(data.get("attempts"), f"{where}.attempts"),
            skip_reason=_as_str(data.get("skip_reason", ""), f"{where}.skip_reason"),
        )
        if node.kind == "agent" and not node.agent_id:
            raise SchemaError(f"{where} {node.id!r} 是 agent 节点但没有 agent_id")
        return node


@dataclass
class FeedbackRule:
    """审核返工规则。

    **刻意与 DAG 依赖分开表达**——任务书第 5.2 节：

    > 不得将存在无限循环可能性的反馈关系直接作为普通 DAG 依赖关系处理。

    所以返工不进 ``depends_on``，不参与拓扑排序，而是由编排器在控制循环里
    按 ``max_iterations`` 硬上限处理。这样"依赖"和"返工"在数据结构上就
    不可能混淆。
    """

    #: 触发本规则的审核节点 id。
    from_node: str
    #: 返工要回到的节点 id。
    to_node: str
    #: 最多返工几次。达到上限后不再回环，按失败或降级处理。
    max_iterations: int = 2
    #: 只有这些 verdict 才触发返工。
    on_verdicts: list[str] = field(default_factory=lambda: ["revise"])
    #: 运行期计数。
    iterations: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> FeedbackRule:
        where = "FeedbackRule"
        max_it = data.get("max_iterations", 2)
        if not isinstance(max_it, int) or max_it < 0:
            raise SchemaError(f"{where}.max_iterations 应为非负整数，实际是 {max_it!r}")
        return cls(
            from_node=_as_str(_require(data, "from_node", where), f"{where}.from_node"),
            to_node=_as_str(_require(data, "to_node", where), f"{where}.to_node"),
            max_iterations=max_it,
            on_verdicts=_as_str_list(
                data.get("on_verdicts") or ["revise"], f"{where}.on_verdicts"
            ),
        )


@dataclass
class TaskPlan:
    """一次任务的结构化计划：节点 + 依赖边 + 返工规则。

    ``edges`` 是从 ``nodes[].depends_on`` 派生出来的显式边列表，
    便于前端与图算法直接使用。两处必须一致，见 :meth:`validate`。
    """

    nodes: list[PlanNode] = field(default_factory=list)
    feedback: list[FeedbackRule] = field(default_factory=list)
    #: 生成本计划的来源：planner（LLM）或 template（模板）。
    source: str = "template"
    #: planner 的理由说明（给人看）。
    rationale: str = ""

    def node(self, node_id: str) -> PlanNode | None:
        for n in self.nodes:
            if n.id == node_id:
                return n
        return None

    def edges(self) -> list[tuple[str, str]]:
        """返回 ``(上游, 下游)`` 边列表。"""
        out: list[tuple[str, str]] = []
        for n in self.nodes:
            for dep in n.depends_on:
                out.append((dep, n.id))
        return out

    def validate(self) -> None:
        """结构校验：id 唯一、依赖存在、无环、返工端点存在。

        **环检测放在这里而不是执行时**——计划一生成就检查，能在花任何
        token 之前报错。这与现有 ``web/worker.py`` 在启动时做阶段依赖检查
        是同一个思路（那里的注释说明：「跑了半天才报一个本可以预防的错」）。
        """
        ids = [n.id for n in self.nodes]
        if len(ids) != len(set(ids)):
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            raise SchemaError(f"计划里有重复的节点 id: {dupes}")
        if not ids:
            raise SchemaError("计划没有任何节点")

        id_set = set(ids)
        for n in self.nodes:
            missing = [d for d in n.depends_on if d not in id_set]
            if missing:
                raise SchemaError(
                    f"节点 {n.id!r} 依赖了不存在的节点 {missing}"
                )
            if n.id in n.depends_on:
                raise SchemaError(f"节点 {n.id!r} 依赖了自己")

        cycle = self.find_cycle()
        if cycle:
            raise SchemaError(
                "计划里存在循环依赖: " + " → ".join(cycle)
                + "。返工回环必须用 feedback 规则表达，不能写成 depends_on。"
            )

        for rule in self.feedback:
            for end, label in ((rule.from_node, "from_node"), (rule.to_node, "to_node")):
                if end not in id_set:
                    raise SchemaError(
                        f"返工规则 {rule.from_node}→{rule.to_node} 的 {label} "
                        f"{end!r} 不是计划里的节点"
                    )
            if rule.max_iterations < 1:
                raise SchemaError(
                    f"返工规则 {rule.from_node}→{rule.to_node} 的 max_iterations "
                    f"必须 ≥ 1，否则这条规则永远不会生效"
                )

    def find_cycle(self) -> list[str]:
        """用 DFS 找一条环，返回环上的节点序列；无环返回空列表。

        用显式三色标记（白/灰/黑）而不是递归深度限制——后者只能发现
        "太深"，不能指出环在哪。
        """
        WHITE, GRAY, BLACK = 0, 1, 2
        color: dict[str, int] = {n.id: WHITE for n in self.nodes}
        by_id = {n.id: n for n in self.nodes}
        stack: list[str] = []

        def visit(node_id: str) -> list[str] | None:
            color[node_id] = GRAY
            stack.append(node_id)
            for dep in by_id[node_id].depends_on:
                if color[dep] == GRAY:
                    idx = stack.index(dep)
                    return stack[idx:] + [dep]
                if color[dep] == WHITE:
                    found = visit(dep)
                    if found:
                        return found
            stack.pop()
            color[node_id] = BLACK
            return None

        for n in self.nodes:
            if color[n.id] == WHITE:
                found = visit(n.id)
                if found:
                    return found
        return []

    def to_dict(self) -> dict[str, Any]:
        return {
            "nodes": [n.to_dict() for n in self.nodes],
            "feedback": [f.to_dict() for f in self.feedback],
            "edges": [{"from": a, "to": b} for a, b in self.edges()],
            "source": self.source,
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, data: dict) -> TaskPlan:
        where = "TaskPlan"
        raw_nodes = _require(data, "nodes", where)
        if not isinstance(raw_nodes, list) or not raw_nodes:
            raise SchemaError(f"{where}.nodes 应为非空列表")
        raw_fb = data.get("feedback") or []
        if not isinstance(raw_fb, list):
            raise SchemaError(f"{where}.feedback 应为列表")
        plan = cls(
            nodes=[PlanNode.from_dict(n) for n in raw_nodes],
            feedback=[FeedbackRule.from_dict(f) for f in raw_fb],
            source=_as_str(data.get("source", "template"), f"{where}.source"),
            rationale=_as_str(data.get("rationale", ""), f"{where}.rationale"),
        )
        plan.validate()
        return plan


__all__ = [
    "AgentInput",
    "AgentOutput",
    "FeedbackRule",
    "PlanNode",
    "ReviewIssue",
    "ReviewVerdict",
    "SchemaError",
    "TaskPlan",
]

"""研究阶段与 DAG 节点的映射：**唯一事实来源在后端**。

## 为什么要有这个模块

任务书第 8 节要求任务详情默认展示"用户层阶段名称"：

    任务规划 / 文献调研 / 研究方案设计 / 代码执行 / 数据分析 / 质量审核 / 报告生成

但紧接着有一条硬性约束：

> 以上为用户层阶段名称，实际 DAG 节点和执行顺序以真实 TaskPlan 为准，
> **不得将动态流程硬编码成固定流水线**。

这两条要求表面上矛盾，实际上界定了一件事：**阶段是"视图"，不是"流程"**。
所以本模块做的是：

* 定义一组**语义阶段**（`Phase`）；
* 定义每个阶段**匹配哪些 DAG 节点**（按 ``agent_id`` + ``payload.stage``，
  绝不按节点 id —— Planner 可以自由命名节点）；
* 提供一个**只读投影**函数，把一个真实 `TaskPlan` 投影成"阶段 → 节点"的
  分组，**不存在的阶段直接不出现**，节点不丢也不臆造。

前端只负责把这个投影画成时间轴。这样：

1. 动态计划（Planner 产出，节点数与 id 都可能不同）能正确投影；
2. 固定模板（10 节点）也能正确投影；
3. **流程本身仍然是 DAG 驱动的**——时间轴上的顺序来自计划里的依赖关系
   （`order` 字段由拓扑层号决定），不是我们写死的流水线。

## 为什么不把阶段写在前端

前端硬编码阶段表会产生两份"阶段是什么意思"的真相。一旦 Planner 改了节点
命名或新增 Agent，前端就会显示错误的阶段归属，而且**没有任何东西会报错**。
所以这里返回给前端的是"已经算好的归属结果"，前端不做匹配逻辑。

## 未知节点怎么办

匹配不上任何阶段的 agent 节点**不会消失**，会落进一个合成的
``other`` 阶段（标签"其他处理"）。宁可显示一个"其他"，也不要让用户
看到一个节点在计划里存在、却在时间轴上凭空消失。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from researchflow.core.types import PlanNode, TaskPlan

#: DAG 里非 agent 节点的来源标记（投影时用来说明"这不是某个 Agent 干的活"）。
SOURCE_AGENT = "agent"
SOURCE_CONDITION = "condition"
SOURCE_CONTROL = "control"

#: 匹配不上任何阶段的 agent 节点归到这里。
OTHER_PHASE_ID = "other"


@dataclass(frozen=True)
class Phase:
    """一个用户层阶段的定义。

    ``matches`` 是 ``(agent_id, stage)`` 二元组列表：

    * ``agent_id`` —— 必填，节点必须由这个 Agent 执行；
    * ``stage``    —— 可选，``None`` 表示不区分阶段；非 ``None`` 时要求
      节点的 ``payload["stage"]`` 等于该值。

    **刻意不支持按节点 id 匹配**：节点 id 是计划作者的命名自由，
    按 id 匹配等于把模板里的名字变成隐性契约。
    """

    #: 稳定的英文 id（前端 hash / 接口字段用，不随文案变化）。
    phase_id: str
    #: 中文业务术语（主显示）。
    label: str
    #: 英文技术名（辅助信息）。
    label_en: str
    #: 一句话说明这个阶段产出什么。
    purpose: str
    matches: tuple[tuple[str, str | None], ...]
    #: 匹配不上时是否隐藏（``other`` 阶段为 False 之外的阶段都为 True）。
    hide_when_empty: bool = True

    def matches_node(self, node: PlanNode) -> bool:
        """这个节点是否属于本阶段。"""
        if node.kind != "agent" or not node.agent_id:
            return False
        for agent_id, stage in self.matches:
            if node.agent_id != agent_id:
                continue
            if stage is None:
                return True
            if str(node.payload.get("stage") or "") == stage:
                return True
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase_id": self.phase_id,
            "label": self.label,
            "label_en": self.label_en,
            "purpose": self.purpose,
            "agents": sorted({a for a, _ in self.matches}),
        }


#: 七个用户层阶段，**顺序即默认时间轴顺序**。
#:
#: 顺序只用于"没有任何两阶段有依赖关系时"的兜底排序；真实顺序来自 DAG
#: 拓扑层号（见 :func:`project_phases` 的 ``order`` 字段）。
PHASES: tuple[Phase, ...] = (
    Phase(
        phase_id="planning",
        label="任务规划",
        label_en="Planning",
        purpose="解析研究需求，拆解为带依赖关系的任务计划",
        matches=(("planner", None),),
    ),
    Phase(
        phase_id="literature",
        label="文献调研",
        label_en="Literature",
        purpose="检索真实文献，判断研究想法的新颖性并提取可借鉴的方法",
        matches=(("literature", None),),
    ),
    Phase(
        phase_id="design",
        label="研究方案设计",
        label_en="Study design",
        purpose="提出可证伪的假设、选择分析方法并定义变量与评价指标",
        matches=(("researcher", None),),
    ),
    Phase(
        phase_id="execution",
        label="代码执行",
        label_en="Code execution",
        purpose="生成分析代码并执行，回收图表与数值结果",
        matches=(("engineer", None),),
    ),
    Phase(
        phase_id="analysis",
        label="数据分析",
        label_en="Analysis",
        purpose="数据质量检查、统计核对与结果解释",
        matches=(("analyst", None),),
    ),
    Phase(
        phase_id="review",
        label="质量审核",
        label_en="Quality review",
        purpose="确定性检查加模型审核，给出 pass/revise/fail 结论",
        matches=(("reviewer", None),),
    ),
    Phase(
        phase_id="report",
        label="报告生成",
        label_en="Reporting",
        purpose="按审核结论组织研究报告与论文草稿",
        matches=(("writer", None),),
    ),
)

#: 合成阶段：匹配不上任何定义的 agent 节点落在这里。
OTHER_PHASE = Phase(
    phase_id=OTHER_PHASE_ID,
    label="其他处理",
    label_en="Other",
    purpose="不属于预定义阶段的 Agent 节点（计划由 Planner 自由命名时可能出现）",
    matches=(),
    hide_when_empty=False,
)

_BY_ID: dict[str, Phase] = {p.phase_id: p for p in PHASES}
_BY_AGENT: dict[str, list[Phase]] = {}
for _p in PHASES:
    for _agent, _stage in _p.matches:
        _BY_AGENT.setdefault(_agent, []).append(_p)


def phase_definitions() -> list[dict[str, Any]]:
    """给前端的阶段定义（只读）。前端据此显示阶段说明，不做匹配。"""
    return [p.to_dict() for p in PHASES]


def phase_of_node(node: PlanNode) -> Phase:
    """一个节点属于哪个阶段。匹配不上返回 :data:`OTHER_PHASE`。"""
    for p in PHASES:
        if p.matches_node(node):
            return p
    return OTHER_PHASE


# --------------------------------------------------------------------------
# 投影
# --------------------------------------------------------------------------


def _topological_layer(plan: TaskPlan) -> dict[str, int]:
    """每个节点所在的拓扑层号（根节点为 0）。

    用 ``core.dag`` 的实现，不另写一套 —— 顺序语义只能有一份。
    取不到时返回空 dict，调用方按定义顺序兜底（宁可顺序保守，
    也不要因为一个拓扑细节让整条时间轴错乱）。
    """
    from researchflow.core import dag as dag_mod

    try:
        layers = dag_mod.topological_layers(plan)
    except Exception:  # noqa: BLE001 - 投影是只读视图，不该因计划格式崩掉
        return {}
    out: dict[str, int] = {}
    for idx, layer in enumerate(layers):
        # ``topological_layers`` 返回的是**节点 id 的列表的列表**
        # （见 ``core/dag.py``），不是 PlanNode 对象。
        for node_id in layer:
            out[str(node_id)] = idx
    return out


@dataclass
class PhaseView:
    """一个阶段的展开视图。"""

    phase: Phase
    nodes: list[dict[str, Any]] = field(default_factory=list)
    order: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase_id": self.phase.phase_id,
            "label": self.phase.label,
            "label_en": self.phase.label_en,
            "purpose": self.phase.purpose,
            "order": self.order,
            "nodes": self.nodes,
            "n_nodes": len(self.nodes),
        }


def _node_view(node: PlanNode, layer: int, ctx: Any | None) -> dict[str, Any]:
    """把一个计划节点投影成前端时间轴需要的形状。

    ``ctx`` 是可选的 :class:`~researchflow.core.context.TaskContext`：
    有它才能填"已用时间 / 本阶段成果 / 异常"；没有（只给计划快照时）
    这些字段为 ``None``，前端显示为空而不是 0。
    """
    rec = None
    if ctx is not None:
        rec = getattr(ctx, "steps", {}).get(node.id)

    seconds: float | None = None
    started_at: float | None = None
    finished_at: float | None = None
    output_summary = ""
    errors: list[str] = []
    skipped_reason = ""
    if rec is not None:
        started_at = rec.started_at or None
        finished_at = rec.finished_at or None
        if rec.started_at and rec.finished_at:
            seconds = round(rec.seconds, 2)
        output_summary = rec.output_summary or ""
        errors = list(rec.errors or [])
        skipped_reason = rec.skipped_reason or ""

    # 本阶段成果：该节点产出过哪些具名产物。
    # 只列**真的存在**的产物名，不推断、不补全。
    artifact_keys: list[str] = []
    if ctx is not None:
        for key in getattr(ctx, "artifacts", {}):
            if key.startswith("__"):
                continue
            # 产物不记录归属节点时无法精确判断，所以这里用 step 记录判断：
            # record_output 会把本次产物写进 StepRecord.artifacts。
            if rec is not None and key in (rec.artifacts or {}):
                artifact_keys.append(key)

    return {
        "node_id": node.id,
        "kind": node.kind,
        "agent_id": node.agent_id,
        "title": node.title or node.id,
        "description": node.description,
        "steps": list(node.steps),
        "stage": str(node.payload.get("stage") or ""),
        "status": node.status,
        "attempts": node.attempts,
        "layer": layer,
        "depends_on": list(node.depends_on),
        "seconds": seconds,
        "started_at": started_at,
        "finished_at": finished_at,
        "output_summary": output_summary,
        "artifact_keys": artifact_keys,
        "errors": errors,
        "skipped_reason": skipped_reason or node.skip_reason,
    }


def project_phases(plan: TaskPlan, ctx: Any | None = None) -> list[dict[str, Any]]:
    """把真实计划投影成"阶段 → 节点"的分组列表。

    ## 关键性质

    * **只出现计划里真有的阶段。** 空阶段不占位置（``other`` 例外）
      —— 一个只有 3 个节点的极简计划不该显示 7 个空行的流水线。
    * **节点一个不丢。** 匹配不上任何阶段的 agent 节点进 ``other``。
    * ``order`` 取该阶段内**最早**节点的拓扑层号，所以时间轴的顺序
      由真实依赖关系决定，不由 :data:`PHASES` 的书写顺序决定。
    * 非 agent 节点（``condition`` / ``human_approval``）单独挂在
      ``control_nodes`` 里，不混进业务阶段。

    ## 返回结构

    ```json
    {
      "phases": [ {"phase_id": "...", "label": "...", "nodes": [...], "order": 0} ],
      "control_nodes": [ ... ],
      "sequential": true,
      "note": "..."
    }
    ```

    ``sequential`` 表示这次投影是否**恰好**是一条没有分支的顺序链。
    前端据此决定要不要在时间轴上显示"并行/分支"提示 —— 这个判断由后端
    给出，因为只有后端看得到完整的依赖图。
    """
    layers = _topological_layer(plan)

    buckets: dict[str, PhaseView] = {}
    control_nodes: list[dict[str, Any]] = []

    for node in plan.nodes:
        layer = layers.get(node.id, 0)
        if node.kind in ("condition", "human_approval"):
            control_nodes.append(_node_view(node, layer, ctx))
            continue

        phase = phase_of_node(node)
        view = buckets.get(phase.phase_id)
        if view is None:
            view = PhaseView(phase=phase, order=layer)
            buckets[phase.phase_id] = view
        view.nodes.append(_node_view(node, layer, ctx))
        # 阶段顺序取该阶段最早节点的层号
        view.order = min(view.order, layer)

    # 阶段内节点按层号、再按计划中的书写顺序排（稳定排序）
    order_index = {n.id: i for i, n in enumerate(plan.nodes)}
    for view in buckets.values():
        view.nodes.sort(key=lambda d: (d["layer"], order_index.get(d["node_id"], 0)))

    def _visible(view: PhaseView) -> bool:
        if view.phase.hide_when_empty and not view.nodes:
            return False
        if not view.phase.hide_when_empty and not view.nodes:
            # other：没有内容就完全不显示（它不是"阶段"，是兜底桶）
            return False
        return True

    ordered = [v for v in buckets.values() if _visible(v)]
    # 同层阶段按定义顺序（PHASES 的书写顺序）稳定排列
    def_index = {p.phase_id: i for i, p in enumerate(PHASES)}
    ordered.sort(key=lambda v: (v.order, def_index.get(v.phase.phase_id, 99)))

    return {
        "phases": [v.to_dict() for v in ordered],
        "control_nodes": control_nodes,
        "sequential": _is_sequential(plan),
        "note": (
            "阶段是**视图**：节点归属由后端按 agent_id + stage 计算，"
            "时间轴顺序取自真实计划的拓扑层号。计划变了，阶段随之变化，"
            "前端不持有任何写死的流水线。"
        ),
    }


def _is_sequential(plan: TaskPlan) -> bool:
    """计划是否是一条**无分支**的顺序链。

    判据：每个节点最多被一个下游依赖（无 fan-out），且每个节点最多依赖
    一个上游（无 fan-in）。两条同时成立才算顺序链。
    """
    from collections import Counter

    fan_out = Counter(d for n in plan.nodes for d in n.depends_on)
    if any(v > 1 for v in fan_out.values()):
        return False
    if any(len(n.depends_on) > 1 for n in plan.nodes):
        return False
    return True


def phase_for_agent(agent_id: str, stage: str = "") -> str:
    """按 ``(agent_id, stage)`` 反查阶段 id（给产物分组用）。

    匹配不上返回 :data:`OTHER_PHASE_ID`。**不抛异常**：产物分组是展示用途，
    一个未知 Agent 不该让整个接口失败。
    """
    for p in _BY_AGENT.get(agent_id, []):
        for a, s in p.matches:
            if a != agent_id:
                continue
            if s is None:
                return p.phase_id
            if str(stage or "") == s:
                return p.phase_id
    return OTHER_PHASE_ID


def get_phase(phase_id: str) -> Phase | None:
    if phase_id == OTHER_PHASE_ID:
        return OTHER_PHASE
    return _BY_ID.get(phase_id)


__all__ = [
    "OTHER_PHASE",
    "OTHER_PHASE_ID",
    "PHASES",
    "SOURCE_AGENT",
    "SOURCE_CONDITION",
    "SOURCE_CONTROL",
    "Phase",
    "PhaseView",
    "get_phase",
    "phase_definitions",
    "phase_for_agent",
    "phase_of_node",
    "project_phases",
]

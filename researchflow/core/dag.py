"""任务计划的依赖图算法：就绪判定、拓扑分层、并行分组。

## 为什么单独一个模块

``TaskPlan`` 负责**表达**依赖（并做环检测），这里负责**用它做决策**：
哪些节点可以跑、哪些要等、哪些能并行。把两者分开的理由是这两件事的
测试方式完全不同——前者测数据结构合法性，后者测图算法。

## 只认"依赖成功完成"

一个容易写错的地方：依赖节点被 ``SKIPPED`` 时，下游该不该跑？

**应该跑。** 跳过（条件路由判定该节点不需要）和失败是两回事。
如果跳过会阻断下游，那么"纯文献综述任务跳过 Engineer"这个需求
（任务书第 5.1 节明确列出）就会导致 Writer 也跑不了。

所以 :func:`dependencies_satisfied` 只把 ``COMPLETED`` **和** ``SKIPPED``
当作满足。``FAILED`` / ``CANCELLED`` 不满足，``PENDING`` / ``RUNNING``
等也不算。

## 并行不是靠显式标记

任务书第 6.5 节把 ``Parallel`` 列为一个节点类型。但**并行其实由图结构
决定**：同一拓扑层内、互不依赖的节点天然可以并行。所以这里用
:func:`ready_nodes` 一次算出"当前所有可跑的节点"，编排器据决定并行度。
这样不需要在计划里手工标注哪里并行——少一个会写错的地方。
"""

from __future__ import annotations

from researchflow.core.status import StepStatus
from researchflow.core.types import PlanNode, TaskPlan

#: 满足下游依赖的状态。
_SATISFIED = frozenset({StepStatus.COMPLETED.value, StepStatus.SKIPPED.value})

#: 已完成（不会再变）的状态。
_FINAL = frozenset(
    {
        StepStatus.COMPLETED.value,
        StepStatus.SKIPPED.value,
        StepStatus.FAILED.value,
        StepStatus.CANCELLED.value,
    }
)


def dependencies_satisfied(node: PlanNode, plan: TaskPlan) -> bool:
    """该节点的全部依赖是否已满足（完成或被跳过）。"""
    for dep_id in node.depends_on:
        dep = plan.node(dep_id)
        if dep is None:
            return False
        if dep.status not in _SATISFIED:
            return False
    return True


def blocked_by(node: PlanNode, plan: TaskPlan) -> list[str]:
    """列出还没满足的依赖 id。用于给出可读的等待原因。"""
    out = []
    for dep_id in node.depends_on:
        dep = plan.node(dep_id)
        if dep is None or dep.status not in _SATISFIED:
            out.append(dep_id)
    return out


def ready_nodes(plan: TaskPlan, *, include_running: bool = False) -> list[PlanNode]:
    """当前可以执行的节点。

    ``PENDING`` 且依赖满足的节点会被列出。已进入 ``RUNNING`` 的不算
    （除非 ``include_running``），否则并行调度会重复派发同一个节点。
    """
    out = []
    for node in plan.nodes:
        if include_running:
            if node.status not in (StepStatus.PENDING.value, StepStatus.READY.value,
                                   StepStatus.RUNNING.value):
                continue
        elif node.status not in (StepStatus.PENDING.value, StepStatus.READY.value):
            continue
        if dependencies_satisfied(node, plan):
            out.append(node)
    return out


def is_finished(plan: TaskPlan) -> bool:
    """计划里是否所有节点都到了终态。"""
    return all(n.status in _FINAL for n in plan.nodes)


def failed_nodes(plan: TaskPlan) -> list[PlanNode]:
    return [n for n in plan.nodes if n.status == StepStatus.FAILED.value]


def topological_layers(plan: TaskPlan) -> list[list[str]]:
    """按拓扑层分组：第 0 层无依赖，第 1 层只依赖第 0 层，依此类推。

    同层节点互不依赖，因此可以并行。这个函数只用于**展示与规划**，
    执行时用 :func:`ready_nodes` 动态判定——因为节点的实际完成顺序可能
    与静态层级不同。
    """
    remaining = {n.id: set(n.depends_on) for n in plan.nodes}
    done: set[str] = set()
    layers: list[list[str]] = []

    while remaining:
        layer = sorted(nid for nid, deps in remaining.items() if deps <= done)
        if not layer:
            # 走到这里说明有环。TaskPlan.validate() 本该已拦下，
            # 所以这是一个"不该发生"的分支，直接报错而不是死循环。
            raise ValueError(
                "拓扑分层失败：剩余节点互相依赖，说明计划里有环。"
                f"剩余: {sorted(remaining)}"
            )
        layers.append(layer)
        done.update(layer)
        for nid in layer:
            del remaining[nid]
    return layers


def critical_path_length(plan: TaskPlan) -> int:
    """最长依赖链的节点数。用于估算串行下界（不涉及耗时估算）。"""
    layers = topological_layers(plan)
    return len(layers)


def downstream_of(plan: TaskPlan, node_id: str) -> list[str]:
    """找出依赖该节点的所有节点（传递闭包），不含它自己。

    审核返工要用：决定某个节点重跑后，哪些下游必须一并重跑。
    """
    children: dict[str, list[str]] = {}
    for node in plan.nodes:
        for dep in node.depends_on:
            children.setdefault(dep, []).append(node.id)

    seen: set[str] = set()
    stack = list(children.get(node_id, []))
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        stack.extend(children.get(cur, []))
    return sorted(seen)


def reset_for_rerun(plan: TaskPlan, node_ids: list[str]) -> list[str]:
    """把指定节点重置为 ``PENDING``，返回实际被重置的 id 列表。

    只在节点当前处于终态时重置。**不重置 ``RUNNING`` 的节点**——
    那会导致同一节点被两个执行流同时跑。
    """
    reset: list[str] = []
    for nid in node_ids:
        node = plan.node(nid)
        if node is None:
            continue
        if node.status in _FINAL:
            node.status = StepStatus.PENDING.value
            node.attempts = 0
            node.skip_reason = ""
            reset.append(nid)
    return reset


__all__ = [
    "blocked_by",
    "critical_path_length",
    "dependencies_satisfied",
    "downstream_of",
    "failed_nodes",
    "is_finished",
    "ready_nodes",
    "reset_for_rerun",
    "topological_layers",
]

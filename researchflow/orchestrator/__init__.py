"""编排层。

对外只导出三样东西：:class:`Orchestrator`（引擎）、:class:`Budget` 与
:class:`RunLimits`（约束）、两个工作流模板。

``budget`` 与 ``termination`` 的历史上曾被计划拆成独立模块，实际实现时
合并进了 :mod:`engine`——因为它们与主循环共享同一份状态（轮数、失败计数、
预算累加器），拆开会造成状态在两个模块间来回传，反而更难保证一致。
**这个合并是有意的**，记录在 IMPLEMENTATION_STATUS.md。
"""

from __future__ import annotations

from researchflow.orchestrator.engine import (
    CONDITIONS,
    Budget,
    Orchestrator,
    RunLimits,
    RunResult,
    TerminationReason,
    UnknownConditionError,
    resolve_condition,
)
from researchflow.orchestrator.workflows import (
    default_research_workflow,
    single_agent_baseline_workflow,
)

__all__ = [
    "CONDITIONS",
    "Budget",
    "Orchestrator",
    "RunLimits",
    "RunResult",
    "TerminationReason",
    "UnknownConditionError",
    "default_research_workflow",
    "resolve_condition",
    "single_agent_baseline_workflow",
]

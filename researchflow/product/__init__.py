"""V2.0 产品化能力层。

这一层**不重建**编排内核（DAG / 状态机 / 条件路由 / 有界返工 / 持久化都在
``researchflow.core`` 与 ``researchflow.orchestrator`` 里，V2.0 原样复用），
它补的是把内核变成"科研用户能用的产品"所缺的三件事：

======================  ==========================================================
模块                     解决什么
======================  ==========================================================
``phases``               把真实 DAG 投影成用户层阶段时间轴（**阶段是视图，不是流程**）
``plan_store``           研究方案的版本、审批与执行授权（任务书第 7 节的 HITL）
``provenance``           把报告里的定量结论关联回**真实存在**的产物（第 9 节）
``uploads``              真实文件上传：类型/大小校验、项目目录隔离、路径穿越防护
``exports``              成果包导出与受控下载（第 9 节）
======================  ==========================================================

设计上的一条硬约束：**这一层不写第二份安全逻辑**。
项目名解析复用 ``denario.web.app._safe_project``，run_id 复用
``TaskStore.safe_run_id``，plan_id 复用 ``PlanStore.safe_plan_id``。
"""

from __future__ import annotations

from researchflow.product.exports import (
    ArtifactPathError,
    ExportResult,
    build_export,
    list_exports,
    resolve_artifact,
    safe_download,
)
from researchflow.product.phases import (
    PHASES,
    Phase,
    phase_definitions,
    phase_for_agent,
    phase_of_node,
    project_phases,
)
from researchflow.product.plan_store import (
    PLAN_STATUSES,
    Decision,
    IllegalPlanTransitionError,
    InvalidPlanIdError,
    PlanRecord,
    PlanStatus,
    PlanStore,
    Revision,
    ValidationIssue,
    blocking_issues,
    check_plan_transition,
    new_plan_id,
    safe_plan_id,
    validate_plan_for_approval,
)
from researchflow.product.provenance import (
    ArtifactRef,
    Claim,
    EvidenceIndex,
    EvidenceLink,
    build_index,
    scan_artifacts,
)

__all__ = [
    "PHASES",
    "PLAN_STATUSES",
    "ArtifactPathError",
    "ArtifactRef",
    "Claim",
    "Decision",
    "EvidenceIndex",
    "EvidenceLink",
    "ExportResult",
    "IllegalPlanTransitionError",
    "InvalidPlanIdError",
    "Phase",
    "PlanRecord",
    "PlanStatus",
    "PlanStore",
    "Revision",
    "ValidationIssue",
    "blocking_issues",
    "build_export",
    "build_index",
    "check_plan_transition",
    "list_exports",
    "new_plan_id",
    "phase_definitions",
    "phase_for_agent",
    "phase_of_node",
    "project_phases",
    "resolve_artifact",
    "safe_download",
    "safe_plan_id",
    "scan_artifacts",
    "validate_plan_for_approval",
]

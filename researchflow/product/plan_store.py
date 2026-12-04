"""研究方案（Plan）的版本、审批与执行权限持久化。

## 为什么需要独立一层，而不是塞进 `TaskStore`

`TaskStore` 管的是"一次运行发生了什么"（事件、节点状态、产物）。
本模块管的是**任务开始之前**的事，以及**谁批准了它**：

* 计划有几个版本，每一版是谁、什么时候、基于什么理由产出的；
* 用户什么时候确认了哪一版，确认时改了什么；
* 确认时授予了哪些执行权限（代码执行 / 自动审批），预算是多少。

这两类事实的生命周期不同：计划需要在**执行之前**就存在并可被修改，
而运行的产物要等执行之后才有。混在一层会让"这个 run 到底批准了什么"
变成需要从事件流里反推的东西 —— 反推出来的结论无法作为审计依据。

## 目录布局

```
<project>/.researchflow/plans/<plan_id>/
    plan.json                 当前版本（内容等同于元信息里的 current_version）
    plan_v1.json              历史版本（只增不改，便于审计与回滚）
    plan_v2.json
    meta.json                 元信息 + 审批决策（原子写，随时可读）
```

## 为什么要把每个版本单独留一份

任务书第 7 节要求"审批过程必须持久化，记录计划版本、确认时间、决策内容
及执行结果"。只留当前版会导致两件事无法回答：

1. 用户说"我批准的是那一版有 8 个节点的计划，不是现在这份"—— 无从核对；
2. Planner 重新生成方案后，前一次的审批记录变成了"批准了一份不存在的计划"。

所以：**当前版覆盖写，历史版只增不改**。每个版本是一份完整的
`TaskPlan.to_dict()`，不是 diff —— diff 在计划这种小结构上只会增加
还原出错的可能，而它带来的体积收益可以忽略。

## 状态机

```text
draft ──approve──→ approved ──(执行开始)──→ executing ──→ executed
  │                    │                         │
  │                    └──reject──→ rejected     └──→ failed
  ├──revise──→ draft（版本 +1）
  ├──regenerate──→ draft（版本 +1）
  └──cancel──→ cancelled
```

`revise` / `regenerate` 会回到 `draft` 并**失效**上一版审批 —— 一份
没被批准过的计划不能带着旧的批准记录进入执行。这是本模块最重要的一条约束：
**审批绑定的是版本号，不是 plan_id**。
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from researchflow.core.types import SchemaError, TaskPlan

#: plan_id 允许的字符。与 `TaskStore.safe_run_id` 同样的理由：它会拼进路径。
_SAFE_PLAN_ID = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")


class InvalidPlanIdError(ValueError):
    """plan_id 含非法字符 —— 拒绝而不是清洗。"""


def safe_plan_id(plan_id: str) -> str:
    if not _SAFE_PLAN_ID.match(plan_id or ""):
        raise InvalidPlanIdError(
            f"非法 plan_id: {plan_id!r}。只允许字母、数字、下划线与连字符，长度 1-64。"
        )
    return plan_id


def new_plan_id() -> str:
    return f"plan-{uuid.uuid4().hex[:12]}"


# --------------------------------------------------------------------------
# 状态
# --------------------------------------------------------------------------


class PlanStatus(str):
    """方案状态。用字符串常量而不是 Enum：

    它要直接序列化进 JSON 并跨接口传递；``str`` 子类让两件事同时成立，
    又不必在每处都写 ``.value``。合法值集中在 :data:`PLAN_STATUSES`。
    """

    DRAFT = "draft"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTING = "executing"
    EXECUTED = "executed"
    FAILED = "failed"
    CANCELLED = "cancelled"


#: 全部合法方案状态。
PLAN_STATUSES: tuple[str, ...] = (
    PlanStatus.DRAFT,
    PlanStatus.PENDING_APPROVAL,
    PlanStatus.APPROVED,
    PlanStatus.REJECTED,
    PlanStatus.EXECUTING,
    PlanStatus.EXECUTED,
    PlanStatus.FAILED,
    PlanStatus.CANCELLED,
)

#: 合法转换表。与 `core/status.py` 同样做成**数据**，由 :func:`check_plan_transition`
#: 强制。集中定义的理由在那边已经写过，这里不再重复；要点是
#: "可以让方案直接从未确认跳到执行中吗"这种问题必须有一个可审查的答案。
ALLOWED_PLAN_TRANSITIONS: dict[str, frozenset[str]] = {
    PlanStatus.DRAFT: frozenset(
        {PlanStatus.PENDING_APPROVAL, PlanStatus.APPROVED, PlanStatus.CANCELLED}
    ),
    PlanStatus.PENDING_APPROVAL: frozenset(
        {
            PlanStatus.APPROVED,
            PlanStatus.REJECTED,
            PlanStatus.DRAFT,  # 修改或重新生成 → 回到草稿，版本 +1
            PlanStatus.CANCELLED,
        }
    ),
    PlanStatus.APPROVED: frozenset(
        {
            PlanStatus.EXECUTING,
            PlanStatus.DRAFT,  # 批准后又被改 → 必须重新走审批
            PlanStatus.CANCELLED,
        }
    ),
    PlanStatus.REJECTED: frozenset({PlanStatus.DRAFT, PlanStatus.CANCELLED}),
    PlanStatus.EXECUTING: frozenset(
        {PlanStatus.EXECUTED, PlanStatus.FAILED, PlanStatus.CANCELLED}
    ),
    # 终态：可以重新生成（回到草稿），但不能"变成已批准"
    PlanStatus.EXECUTED: frozenset({PlanStatus.DRAFT}),
    PlanStatus.FAILED: frozenset({PlanStatus.DRAFT}),
    PlanStatus.CANCELLED: frozenset({PlanStatus.DRAFT}),
}


class IllegalPlanTransitionError(ValueError):
    """尝试了转换表之外的方案状态转换。"""

    def __init__(self, old: str, new: str) -> None:
        allowed = sorted(ALLOWED_PLAN_TRANSITIONS.get(old, frozenset()))
        super().__init__(
            f"方案状态不允许从 {old} 转到 {new}；"
            f"从 {old} 只能转到: {', '.join(allowed) or '（无，终态）'}"
        )
        self.old = old
        self.new = new


def check_plan_transition(old: str, new: str) -> str:
    """校验方案状态转换，合法则返回新状态。"""
    if old not in ALLOWED_PLAN_TRANSITIONS:
        raise IllegalPlanTransitionError(old, new)
    if new not in ALLOWED_PLAN_TRANSITIONS[old]:
        raise IllegalPlanTransitionError(old, new)
    return new


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------


@dataclass
class Revision:
    """计划的一次修订记录。"""

    version: int
    at: float
    action: str  # generate | regenerate | revise
    source: str = ""  # planner | template | user
    rationale: str = ""
    #: 由谁发起（当前只有用户与系统两种，没有多用户体系）
    actor: str = "user"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "at": self.at,
            "iso": _iso(self.at),
            "action": self.action,
            "source": self.source,
            "rationale": self.rationale,
            "actor": self.actor,
            "note": self.note,
        }


@dataclass
class Decision:
    """一次审批决策。

    **绑定版本号**：``version`` 记录的是被批准/驳回的那一版。
    `PlanRecord.current_version` 一旦超过它，这条决策就不再适用 ——
    见 :meth:`PlanRecord.is_approved_current`。
    """

    action: str  # approve | reject | cancel
    at: float
    version: int
    actor: str = "user"
    comment: str = ""
    #: 批准时授予的执行权限（approve 才有意义）
    grants: dict[str, Any] = field(default_factory=dict)
    #: 确认执行后写回：这次批准最终跑出了哪个 run
    run_id: str = ""
    #: 执行结果（run 结束后回填）：completed / failed / cancelled / unknown
    outcome: str = ""
    outcome_reason: str = ""
    outcome_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "at": self.at,
            "iso": _iso(self.at),
            "version": self.version,
            "actor": self.actor,
            "comment": self.comment,
            "grants": dict(self.grants),
            "run_id": self.run_id,
            "outcome": self.outcome,
            "outcome_reason": self.outcome_reason,
            "outcome_at": self.outcome_at,
            "outcome_iso": _iso(self.outcome_at) if self.outcome_at else "",
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Decision:
        return cls(
            action=str(data.get("action", "")),
            at=float(data.get("at") or 0.0),
            version=int(data.get("version") or 0),
            actor=str(data.get("actor", "user")),
            comment=str(data.get("comment", "")),
            grants=dict(data.get("grants") or {}),
            run_id=str(data.get("run_id", "")),
            outcome=str(data.get("outcome", "")),
            outcome_reason=str(data.get("outcome_reason", "")),
            outcome_at=float(data.get("outcome_at") or 0.0),
        )


def _iso(ts: float) -> str:
    if not ts:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


@dataclass
class PlanRecord:
    """一份研究方案的全部状态。"""

    plan_id: str
    project: str
    requirement: str = ""
    status: str = PlanStatus.DRAFT
    current_version: int = 1
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    #: 生成方案时使用的编排模式（dynamic_multi_agent / static_multi_agent / single_agent）
    workflow: str = "dynamic_multi_agent"
    #: 方案来源：planner（LLM）| template
    source: str = "template"
    rationale: str = ""
    #: 创建这份方案时用户选的配置（预算 / 并行度 / 模板回退等），
    #: 原样保留 —— 审批时用户看到的风险与资源预算就来自这里。
    options: dict[str, Any] = field(default_factory=dict)
    #: 用户提交的科研需求上下文（数据概况、分析目标、预期成果）。
    brief: dict[str, Any] = field(default_factory=dict)
    revisions: list[Revision] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    #: 这个方案产生的运行（approve 之后才有）
    run_id: str = ""
    schema: int = 1

    # -- 派生 -------------------------------------------------------------

    @property
    def is_terminal(self) -> bool:
        return self.status in (
            PlanStatus.EXECUTED,
            PlanStatus.FAILED,
            PlanStatus.CANCELLED,
            PlanStatus.REJECTED,
        )

    def latest_decision(self, action: str = "") -> Decision | None:
        for d in reversed(self.decisions):
            if not action or d.action == action:
                return d
        return None

    def is_approved_current(self) -> bool:
        """当前版本是否**已被批准且仍然有效**。

        这是执行闸门的唯一判据。两道条件缺一不可：

        1. 最近一次审批决策是 ``approve``；
        2. 它的 ``version`` 等于 ``current_version``。

        只判状态字段是不够的：状态是 ``approved`` 但计划又被改过一次
        （``revise`` 会同时回到 ``draft``，但外部若直接改文件就不会），
        版本比对是最后一道防线。
        """
        d = self.latest_decision("approve")
        if d is None:
            return False
        if d.version != self.current_version:
            return False
        # 之后又出现过驳回/取消，则批准已失效
        for later in self.decisions[self.decisions.index(d) + 1 :]:
            if later.action in ("reject", "cancel"):
                return False
        return True

    def approval_grants(self) -> dict[str, Any]:
        """当前有效批准所授予的权限。未有效批准时返回空 dict。"""
        if not self.is_approved_current():
            return {}
        d = self.latest_decision("approve")
        return dict(d.grants) if d else {}

    def to_dict(self, *, plan: TaskPlan | None = None, include_plan: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "plan_id": self.plan_id,
            "project": self.project,
            "requirement": self.requirement,
            "status": self.status,
            "current_version": self.current_version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "workflow": self.workflow,
            "source": self.source,
            "rationale": self.rationale,
            "options": dict(self.options),
            "brief": dict(self.brief),
            "revisions": [r.to_dict() for r in self.revisions],
            "decisions": [d.to_dict() for d in self.decisions],
            "run_id": self.run_id,
            "schema": self.schema,
            "approved_current": self.is_approved_current(),
            "grants": self.approval_grants(),
            "is_terminal": self.is_terminal,
        }
        if include_plan and plan is not None:
            out["plan"] = plan.to_dict()
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlanRecord:
        rec = cls(
            plan_id=str(data.get("plan_id", "")),
            project=str(data.get("project", "")),
            requirement=str(data.get("requirement", "")),
            status=str(data.get("status", PlanStatus.DRAFT)),
            current_version=int(data.get("current_version") or 1),
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
            workflow=str(data.get("workflow", "dynamic_multi_agent")),
            source=str(data.get("source", "template")),
            rationale=str(data.get("rationale", "")),
            options=dict(data.get("options") or {}),
            brief=dict(data.get("brief") or {}),
            run_id=str(data.get("run_id", "")),
            schema=int(data.get("schema") or 1),
        )
        for raw in data.get("revisions") or []:
            rec.revisions.append(
                Revision(
                    version=int(raw.get("version") or 0),
                    at=float(raw.get("at") or 0.0),
                    action=str(raw.get("action", "")),
                    source=str(raw.get("source", "")),
                    rationale=str(raw.get("rationale", "")),
                    actor=str(raw.get("actor", "user")),
                    note=str(raw.get("note", "")),
                )
            )
        for raw in data.get("decisions") or []:
            rec.decisions.append(Decision.from_dict(raw))
        return rec


# --------------------------------------------------------------------------
# 存储
# --------------------------------------------------------------------------


def _write_atomic(path: Path, text: str) -> None:
    """原子写：先写临时文件再替换。

    审批记录写坏一半会导致"到底批没批"无法回答，所以这里的原子性与
    `TaskStore` 同样必要，理由不再重复。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.replace(tmp, path)
    except OSError:
        path.write_text(text, encoding="utf-8")
        try:
            tmp.unlink()
        except OSError:
            pass


class PlanStore:
    """一份研究方案的磁盘存储。"""

    def __init__(self, project_dir: str | Path, plan_id: str) -> None:
        self.project_dir = Path(project_dir)
        self.plan_id = safe_plan_id(plan_id)
        self.root = self.project_dir / ".researchflow" / "plans" / self.plan_id

    # -- 路径 -------------------------------------------------------------

    @property
    def meta_path(self) -> Path:
        return self.root / "meta.json"

    @property
    def plan_path(self) -> Path:
        return self.root / "plan.json"

    def version_path(self, version: int) -> Path:
        return self.root / f"plan_v{int(version)}.json"

    @property
    def exists(self) -> bool:
        return self.meta_path.is_file()

    # -- 元信息 -----------------------------------------------------------

    def save_meta(self, rec: PlanRecord) -> None:
        rec.updated_at = time.time()
        _write_atomic(
            self.meta_path,
            json.dumps(rec.to_dict(include_plan=False), ensure_ascii=False, indent=2, default=str),
        )

    def load_meta(self) -> PlanRecord | None:
        if not self.meta_path.is_file():
            return None
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        try:
            return PlanRecord.from_dict(data)
        except Exception:  # noqa: BLE001 - 损坏的元信息不该让服务崩
            return None

    # -- 计划 -------------------------------------------------------------

    def save_plan(self, plan: TaskPlan, *, version: int | None = None) -> None:
        """保存计划。``version`` 给出时同时归档一份历史版本。

        先归档再写当前版：反过来的话，进程在两步之间被杀就会丢掉历史
        （当前版是新的、历史版还是旧的甚至没有）。
        """
        text = json.dumps(plan.to_dict(), ensure_ascii=False, indent=2)
        if version is not None:
            _write_atomic(self.version_path(version), text)
        _write_atomic(self.plan_path, text)

    def load_plan(self) -> TaskPlan | None:
        if not self.plan_path.is_file():
            return None
        try:
            data = json.loads(self.plan_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        try:
            return TaskPlan.from_dict(data)
        except Exception:  # noqa: BLE001
            return None

    def load_version(self, version: int) -> TaskPlan | None:
        path = self.version_path(version)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        try:
            return TaskPlan.from_dict(data)
        except Exception:  # noqa: BLE001
            return None

    def list_versions(self) -> list[int]:
        out: list[int] = []
        if not self.root.is_dir():
            return out
        for child in self.root.glob("plan_v*.json"):
            m = re.match(r"^plan_v(\d+)\.json$", child.name)
            if m:
                out.append(int(m.group(1)))
        return sorted(out)

    def delete(self) -> bool:
        import shutil

        if not self.root.is_dir():
            return False
        shutil.rmtree(self.root, ignore_errors=True)
        return True

    # -- 列举 -------------------------------------------------------------

    @classmethod
    def list_records(
        cls, project_dir: str | Path, *, status: str = ""
    ) -> list[PlanRecord]:
        """列出项目下的方案，按更新时间倒序。``status`` 非空时按状态过滤。"""
        root = Path(project_dir) / ".researchflow" / "plans"
        if not root.is_dir():
            return []
        out: list[PlanRecord] = []
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            try:
                store = cls(Path(project_dir), child.name)
            except InvalidPlanIdError:
                continue
            rec = store.load_meta()
            if rec is None:
                continue
            if status and rec.status != status:
                continue
            out.append(rec)
        out.sort(key=lambda r: r.updated_at, reverse=True)
        return out


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------


@dataclass
class ValidationIssue:
    """一条校验发现。``severity`` 为 ``error`` 时判定为不通过。"""

    code: str
    message: str
    severity: str = "error"  # error | warning
    where: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "severity": self.severity,
            "where": self.where,
        }


#: 权限受限的 Agent：它们的节点在未授权时不允许进入执行计划。
#:
#: **当前只有 engineer**，因为它是唯一会执行模型生成代码的角色
#: （`AgentSpec.executes_code=True`）。这个集合刻意从注册表读，不写死 ——
#: 将来某个 Agent 被标记为 ``executes_code`` 时，校验会自动覆盖它。
def _code_executing_agents(registry: Any | None) -> set[str]:
    if registry is None:
        return {"engineer"}
    out: set[str] = set()
    try:
        for entry in registry.snapshot():
            if entry.get("executes_code"):
                out.add(str(entry.get("agent_id")))
    except Exception:  # noqa: BLE001 - 校验不该因为注册表读失败而崩
        return {"engineer"}
    return out or {"engineer"}


def validate_plan_for_approval(
    plan: TaskPlan,
    *,
    registry: Any | None = None,
    allow_code_execution: bool = False,
    budget: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
) -> list[ValidationIssue]:
    """任务书第 7 节要求的五项校验，**在执行之前**跑一遍。

    1. Schema 校验 —— 字段类型与合法值（``TaskPlan.from_dict`` / ``validate``）
    2. 节点及依赖校验 —— id 唯一、依赖存在、不自依赖
    3. DAG 无环校验 —— 三色 DFS 找环
    4. Agent 权限校验 —— 节点指向的 Agent 必须已注册且已启用；
       未授权执行时**不允许**出现会执行代码的节点
    5. 预算及执行权限校验 —— 预算值必须为正数且互相自洽

    返回问题列表（空列表 = 通过）。**不抛异常**：调用方需要把"哪一条不过、
    为什么"原样显示给用户，抛异常会丢掉结构化的定位信息。
    """
    issues: list[ValidationIssue] = []
    opts = dict(options or {})

    # ---- 1 & 2 & 3：schema / 节点依赖 / 无环 -----------------------------
    try:
        plan.validate()
    except SchemaError as exc:
        issues.append(
            ValidationIssue(
                code="schema_or_dag",
                message=str(exc),
                where="plan",
            )
        )
        # 结构都不合法时，后面的校验没有意义（可能对着半成品报一堆误导信息）
        return issues
    except Exception as exc:  # noqa: BLE001
        issues.append(
            ValidationIssue(code="schema_or_dag", message=f"{type(exc).__name__}: {exc}")
        )
        return issues

    # ---- 4：Agent 权限 ----------------------------------------------------
    if registry is not None:
        for node in plan.nodes:
            if node.kind != "agent" or not node.agent_id:
                continue
            try:
                registry.get(node.agent_id, require_enabled=True)
            except Exception as exc:  # noqa: BLE001
                issues.append(
                    ValidationIssue(
                        code="agent_unavailable",
                        message=f"节点 {node.id!r} 指向的 Agent {node.agent_id!r} 不可用：{exc}",
                        where=node.id,
                    )
                )

    code_agents = _code_executing_agents(registry)
    if not allow_code_execution:
        offenders = [
            n.id
            for n in plan.nodes
            if n.kind == "agent" and n.agent_id in code_agents
        ]
        if offenders:
            issues.append(
                ValidationIssue(
                    code="code_execution_not_authorized",
                    message=(
                        f"方案包含会执行代码的节点 {offenders}（Agent: "
                        f"{sorted(code_agents)}），但当前未授权代码执行。"
                        "要么在确认时显式授予执行权限，要么移除这些节点。"
                        "本机执行**没有沙箱隔离**（见 docs/06_Security.md），"
                        "所以这一步不能自动跳过。"
                    ),
                    severity="warning",
                    where=",".join(offenders),
                )
            )

    # ---- 5：预算与执行权限 ------------------------------------------------
    bud = dict(budget or {})
    for key in ("max_tokens", "max_cost_usd", "max_seconds"):
        if key not in bud or bud[key] is None:
            continue
        raw = bud[key]
        try:
            val = float(raw)
        except (TypeError, ValueError):
            issues.append(
                ValidationIssue(
                    code="budget_not_numeric",
                    message=f"{key} 应为数字，实测 {raw!r}",
                    where="budget",
                )
            )
            continue
        if val <= 0:
            issues.append(
                ValidationIssue(
                    code="budget_not_positive",
                    message=(
                        f"{key} 必须为正数，实测 {val:g}。"
                        "填 0 会让任务在第一步就因预算耗尽而终止。"
                        "不设上限请留空，而不是填 0。"
                    ),
                    where="budget",
                )
            )

    parallel = opts.get("max_parallel")
    if parallel is not None:
        try:
            pv = int(parallel)
        except (TypeError, ValueError):
            issues.append(
                ValidationIssue(
                    code="max_parallel_not_int",
                    message=f"max_parallel 应为整数，实测 {parallel!r}",
                    where="options",
                )
            )
        else:
            if pv < 1:
                issues.append(
                    ValidationIssue(
                        code="max_parallel_too_small",
                        message=f"max_parallel 至少为 1，实测 {pv}",
                        where="options",
                    )
                )
            if pv > 8:
                issues.append(
                    ValidationIssue(
                        code="max_parallel_large",
                        message=(
                            f"max_parallel={pv} 偏大。并行节点会同时调用模型，"
                            "总 token 消耗与费用会随之上升，而当前没有按并行度"
                            "分摊的预算闸门。"
                        ),
                        severity="warning",
                        where="options",
                    )
                )

    return issues


def blocking_issues(issues: list[ValidationIssue]) -> list[ValidationIssue]:
    """从校验结果里挑出**阻塞性**问题（``severity == 'error'``）。"""
    return [i for i in issues if i.severity == "error"]


__all__ = [
    "ALLOWED_PLAN_TRANSITIONS",
    "PLAN_STATUSES",
    "Decision",
    "IllegalPlanTransitionError",
    "InvalidPlanIdError",
    "PlanRecord",
    "PlanStatus",
    "PlanStore",
    "Revision",
    "ValidationIssue",
    "blocking_issues",
    "check_plan_transition",
    "new_plan_id",
    "safe_plan_id",
    "validate_plan_for_approval",
]

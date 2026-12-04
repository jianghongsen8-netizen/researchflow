"""V2.0 产品接口：研究项目、真实上传、方案确认、成果与证据溯源、导出。

挂在 ``/api/rf`` 前缀下（与既有 ``researchflow/web/api.py`` 同一个 router
前缀，但**独立文件**）。分文件的理由：``api.py`` 已经有 741 行，
再把项目管理、上传、方案审批、证据、导出五块塞进去会变成一份没人能读完的
路由表；而它们各自的安全边界与校验都不同，混在一起很难审查。

## 复用而不是重写

| 需要什么 | 复用谁 | 不重写的理由 |
|---|---|---|
| 项目名 → 目录（含越界检查） | ``denario.web.app._safe_project`` | 已有九类 case 与测试覆盖 |
| run_id 校验 | ``TaskStore.safe_run_id`` | 同上 |
| plan_id 校验 | ``PlanStore.safe_plan_id`` | 新写，但只有一处 |
| 计划校验 | ``TaskPlan.validate`` + ``validate_plan_for_approval`` | DAG/环/schema 只有一份实现 |
| 阶段投影 | ``product.phases`` | 前端不持有阶段表 |
| 路径安全 | ``product.exports.resolve_artifact`` | 下载与导出共用一条 |

## 关于成本与模型调用

本文件里**没有**任何"为了演示而调用模型"的接口。唯一会花钱的是
``/plans/generate``，它由用户显式点击触发，且参数由用户填。
凡是无法真实完成的事（真实 LLM 评测），接口如实返回"尚未评测"而不是编一个数。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from researchflow.core.types import TaskPlan
from researchflow.product.exports import (
    ArtifactPathError,
    build_export,
    list_exports,
    resolve_artifact,
    safe_download,
)
from researchflow.product.phases import (
    PHASES,
    get_phase,
    phase_definitions,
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
    blocking_issues,
    new_plan_id,
    validate_plan_for_approval,
)
from researchflow.product.projects import (
    InvalidProjectNameError,
    is_internal_dir,
    project_meta,
    projects_root,
    resolve_project,
    validate_project_name,
)
from researchflow.product.provenance import build_index, scan_artifacts
from researchflow.product.uploads import (
    ALLOWED_SUFFIXES,
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_TOTAL_BYTES,
    UploadRejected,
    list_uploads,
    preview_upload,
    store_uploads,
)
from researchflow.store.task_store import TaskStore, safe_run_id

router = APIRouter(tags=["researchflow-v2"])

#: 允许的编排模式。**三个名字对应三份不同的计划**（见
#: ``web/runs.py::_template_for`` 的说明）。
WORKFLOWS: tuple[str, ...] = (
    "dynamic_multi_agent",
    "static_multi_agent",
    "single_agent",
)

#: 计划生成的最长等待（秒）。Planner 是一次 LLM 调用，正常几秒到一两分钟。
#: 超时不会让计划丢失 —— worker 仍在后台跑，接口返回"仍在生成"，
#: 用户可以刷新查看。
PLAN_GENERATE_TIMEOUT = 240.0


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------


def _project(name: str) -> Path:
    try:
        return resolve_project(name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 非法项目名统一 400
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _plan_store(project_dir: Path, plan_id: str) -> PlanStore:
    try:
        store = PlanStore(project_dir, plan_id)
    except InvalidPlanIdError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not store.exists:
        raise HTTPException(status_code=404, detail=f"找不到研究方案 {plan_id}")
    return store


def _registry() -> Any:
    from researchflow.web.runs import RUNS

    return RUNS.ensure_agents()


def _agent_catalog() -> dict[str, dict[str, Any]]:
    """agent_id → 简要信息。用于把节点上的 agent_id 变成人看得懂的角色名。"""
    out: dict[str, dict[str, Any]] = {}
    try:
        for entry in _registry().snapshot():
            out[str(entry.get("agent_id"))] = {
                "name": entry.get("name", ""),
                "role": entry.get("role", ""),
                "executes_code": bool(entry.get("executes_code")),
                "enabled": bool(entry.get("enabled", True)),
            }
    except Exception:  # noqa: BLE001
        return {}
    return out


def _with_agents(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给节点补上 ``agent_name`` / ``agent_role``。"""
    cat = _agent_catalog()
    for n in nodes:
        entry = cat.get(str(n.get("agent_id") or ""))
        n["agent_name"] = entry["name"] if entry else ""
        n["agent_role"] = entry["role"] if entry else ""
        n["executes_code"] = entry["executes_code"] if entry else False
        if not n.get("phase"):
            ph = get_phase(_phase_id_of(n))
            n["phase_label"] = ph.label if ph else ""
    return nodes


def _phase_id_of(node: dict[str, Any]) -> str:
    from researchflow.product.phases import phase_for_agent

    return str(node.get("phase") or "") or phase_for_agent(
        str(node.get("agent_id") or ""), str(node.get("stage") or "")
    )


def _plan_summary(plan: TaskPlan, ctx: Any | None = None) -> dict[str, Any]:
    """计划的展示摘要：节点、依赖、阶段投影、参与的 Agent、资源预算。"""
    projection = project_phases(plan, ctx)
    for ph in projection["phases"]:
        _with_agents(ph["nodes"])
    _with_agents(projection["control_nodes"])

    from researchflow.core import dag as dag_mod

    layers = dag_mod.topological_layers(plan)
    agents: list[dict[str, Any]] = []
    seen: set[str] = set()
    cat = _agent_catalog()
    for node in plan.nodes:
        if node.kind != "agent" or not node.agent_id or node.agent_id in seen:
            continue
        seen.add(node.agent_id)
        entry = cat.get(node.agent_id, {})
        agents.append(
            {
                "agent_id": node.agent_id,
                "name": entry.get("name", ""),
                "role": entry.get("role", ""),
                "executes_code": bool(entry.get("executes_code")),
                "node_ids": [n.id for n in plan.nodes if n.agent_id == node.agent_id],
            }
        )

    return {
        "n_nodes": len(plan.nodes),
        "n_agent_nodes": sum(1 for n in plan.nodes if n.kind == "agent"),
        "n_condition_nodes": sum(1 for n in plan.nodes if n.kind == "condition"),
        "n_approval_nodes": sum(1 for n in plan.nodes if n.kind == "human_approval"),
        "n_layers": len(layers),
        "layers": layers,
        "sequential": projection["sequential"],
        "phases": projection["phases"],
        "control_nodes": projection["control_nodes"],
        "feedback": [
            {
                "from_node": f.from_node,
                "to_node": f.to_node,
                "on_verdicts": list(f.on_verdicts),
                "max_iterations": f.max_iterations,
            }
            for f in plan.feedback
        ],
        "agents": agents,
        "source": plan.source,
        "rationale": plan.rationale,
        "note": projection["note"],
    }


# ==========================================================================
# 项目
# ==========================================================================


@router.get("/projects")
def list_projects() -> dict[str, Any]:
    """研究项目列表。统计全部来自真实目录，没有维护第二份索引。

    ## 内部项目默认不列出，判据有两个

    1. **名字以下划线开头**。``web_projects/_test_store`` 这类目录是测试
       自己建的工作目录，它以 ``_`` 开头是有约定的
       （见 ``tests/test_researchflow_store.py``：测试目录必须留在仓库内，
       因为 denario 的 ``load_env`` 要沿父链找 ``.env``，放到系统临时目录
       会以"api_key 为空"的形式失败，而那个报错指不到真正原因）。

    2. **项目目录里有 ``.researchflow/internal`` 标记文件**。
       ``RF演示_污染物迁移`` 是 ``tools/verify_rf_api.py`` 造出来的，
       10 条运行全是接口校验残留 —— 但它的名字是合法的产品名字，
       改不了（改名会让文档与脚本引用悬空），更不能删
       （10 条**真实失败记录**是 ``docs/BAD_CASE_REPORT.md`` 里
       "失败不会被篡改成完成"的引用来源；把真实失败擦掉和虚构成功
       是同一种失真）。所以给它加标记，**数据一个字节不动**。

    处理方式一律是**列出时过滤**，不挪目录也不删数据。
    被隐藏的项目与原因通过 ``internal`` / ``n_internal`` 返回 —— 不静默隐藏，
    否则用户遇到"目录里明明有 5 个，界面只显示 2 个"会无从判断。
    """
    root = projects_root()
    items: list[dict[str, Any]] = []
    internal: list[str] = []
    internal_detail: list[dict[str, str]] = []
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            hidden, why = is_internal_dir(child)
            if hidden:
                internal.append(child.name)
                internal_detail.append({"name": child.name, "reason": why})
                continue
            try:
                items.append(project_meta(child))
            except Exception:  # noqa: BLE001 - 一个坏目录不该让整个列表失败
                items.append({"name": child.name, "error": "读取项目信息失败"})
    items.sort(key=lambda d: d.get("updated_at") or 0, reverse=True)
    return {
        "projects": items,
        "root": str(root),
        "n_projects": len(items),
        "internal": sorted(internal),
        "n_internal": len(internal),
        # 带原因的明细：界面上要说明"为什么这些没列出来"，
        # 只说数量不够 —— 用户没法判断那是垃圾还是自己以前的项目。
        "internal_detail": internal_detail,
    }


@router.post("/projects")
def create_project(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """新建研究项目（真实建目录）。

    ``name`` 走白名单校验；``description`` 会写进 ``research_brief.md``，
    作为项目的说明留痕（不是给模型看的提示词，是给人和审计看的）。
    """
    raw = str(payload.get("name") or "")
    try:
        name = validate_project_name(raw)
    except InvalidProjectNameError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    root = projects_root()
    root.mkdir(parents=True, exist_ok=True)
    pdir = root / name
    if pdir.exists():
        raise HTTPException(status_code=409, detail=f"项目已存在: {name}")

    # 最后的越界复核：不依赖 validate_project_name 的正确性
    try:
        pdir.resolve().relative_to(root.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="项目路径越出项目根，已拒绝") from exc

    (pdir / "data").mkdir(parents=True, exist_ok=True)
    desc = str(payload.get("description") or "").strip()
    if desc:
        (pdir / "research_brief.md").write_text(
            f"# {name}\n\n{desc}\n", encoding="utf-8"
        )
    return {"ok": True, "project": project_meta(pdir)}


@router.get("/projects/{name}")
def get_project(name: str) -> dict[str, Any]:
    pdir = _project(name)
    meta = project_meta(pdir)
    meta["uploads"] = list_uploads(pdir)
    meta["exports"] = list_exports(pdir)
    return meta


# ==========================================================================
# 真实上传
# ==========================================================================


@router.get("/upload/limits")
def upload_limits() -> dict[str, Any]:
    """上传约束。前端据此设置 accept 与提示文案，**不重复写一份白名单**。"""
    return {
        "allowed_suffixes": sorted(ALLOWED_SUFFIXES),
        "max_file_bytes": DEFAULT_MAX_FILE_BYTES,
        "max_total_bytes": DEFAULT_MAX_TOTAL_BYTES,
        "max_files": DEFAULT_MAX_FILES,
        "note": (
            "上传的文件真实写入 <项目>/data/ 目录；"
            "文件名会做安全清理，落盘路径经项目范围复核。"
        ),
    }


#: BTC 演示案例：随仓库提供的合成数据。
#:
#: 前端"一键载入 BTC 演示案例"用它把数据**真实上传**进当前项目 ——
#: 走的是与手工上传完全相同的 `store_uploads` 通道。之所以由服务端读文件
#: 而不是把数据内嵌在页面里：数据要能被独立核对（打开 `rf_case/btc_input.csv`
#: 看到的就是实际参与拟合的那份），也从根上避免了"页面上写的数据和实际用的
#: 数据不是同一份"这类无法自查的偏差。
#:
#: 目录按候选列表探测：仓库版放在根目录 `rf_case/`，交付材料里放在
#: `真实案例/ResearchFlow_Anonymous_Case/rf_case/`。两者都会命中。
CASE_DIR_CANDIDATES = (
    "rf_case",
    "真实案例/ResearchFlow_Anonymous_Case/rf_case",
)


def _case_dir() -> Path | None:
    repo = Path(__file__).resolve().parents[2]
    for rel in CASE_DIR_CANDIDATES:
        cand = repo / rel
        if (cand / "btc_input.csv").is_file():
            return cand
    return None


@router.get("/cases/btc")
def btc_case() -> dict[str, Any]:
    """BTC 演示案例的元信息与需求文本。

    需求文本由服务端给出（而不是写在前端里），这样 `POST /plans` 用的
    需求与页面上展示的**必然是同一份字符串**；前端只负责把它填进输入框。
    """
    case = _case_dir()
    if case is None:
        return {
            "available": False,
            "note": (
                "仓库里找不到 BTC 案例数据（预期位置："
                + " 或 ".join(CASE_DIR_CANDIDATES)
                + "）。仍可手工上传任意突破曲线 CSV 走同一条流程。"
            ),
            "requirement": "",
        }
    csv = case / "btc_input.csv"
    rows = 0
    header = ""
    try:
        text = csv.read_text(encoding="utf-8", errors="replace")
        lines = [ln for ln in text.splitlines() if ln.strip()]
        header = lines[0] if lines else ""
        rows = max(0, len(lines) - 1)
    except OSError:
        pass
    return {
        "available": True,
        "case_dir": str(case.relative_to(Path(__file__).resolve().parents[2])).replace("\\", "/"),
        "csv_name": "btc_input.csv",
        "csv_rows": rows,
        "csv_columns": header,
        "csv_bytes": csv.stat().st_size if csv.is_file() else 0,
        "synthetic": True,
        "truth": {"velocity_m_per_d": 0.5, "dispersion_m2_per_d": 0.35, "distance_m": 10.0},
        "requirement": (
            "基于上传的溶质突破曲线观测数据（列：time_d 为时间，单位天；"
            "c_over_c0 为归一化浓度 C/C0，无量纲），采用一维对流弥散方程（ADE）"
            "反演孔隙流速 v 与弥散系数 D。已知条件：观测断面到注入点的迁移距离 "
            "L = 10 m；入口浓度为恒定阶跃；介质按均质一维处理。\n\n"
            "需要拟合的参数：v（m/d）与 D（m2/d）。\n\n"
            "数据校验要求：时间必须为正且严格递增；归一化浓度必须落在 [0, 1]；"
            "缺失或非有限值一律拒绝计算（不静默丢弃）。\n\n"
            "期望产出：参数结果表（含 v、D、RMSE、R² 与单位）、拟合曲线（图像与"
            "逐点数据）、可复现的代码与运行记录、研究分析报告（含误差分析与结论）。\n\n"
            "注意：这份数据是合成数据（同模型生成），只用于验证闭环是否跑通，"
            "不得据此外推真实场地的预测能力。"
        ),
        "note": (
            "数据为合成数据；案例原目录里另有一份独立脚本产出的参考结果，"
            "本次运行**不读取**它，全部数值由本次工具调用重新计算。"
        ),
    }


@router.post("/projects/{name}/cases/btc")
def seed_btc_case(name: str) -> dict[str, Any]:
    """把 BTC 案例数据真实上传到指定项目。

    复用 ``store_uploads``，因此文件上限、后缀白名单、重名处理与手工上传
    完全一致 —— 这条路径**不绕过任何校验**。
    """
    pdir = _project(name)
    case = _case_dir()
    if case is None:
        raise HTTPException(
            status_code=404,
            detail="仓库里找不到 BTC 案例数据（rf_case/btc_input.csv）",
        )
    raw = (case / "btc_input.csv").read_bytes()
    try:
        stored = store_uploads(pdir, [("btc_input.csv", raw)])
    except UploadRejected as exc:
        raise HTTPException(status_code=400, detail=exc.reason) from exc
    return {
        "ok": True,
        "project": name,
        "stored": [s.to_dict() if hasattr(s, "to_dict") else s for s in stored],
        "n_stored": len(stored),
        "source": "rf_case/btc_input.csv",
        "note": "已写入项目数据目录，与手工上传走同一套校验。",
    }


@router.post("/projects/{name}/uploads")
async def upload_files(
    name: str,
    files: list[UploadFile] = File(...),
) -> dict[str, Any]:
    """真实文件上传。

    读进内存后交给 ``store_uploads`` 统一校验与落盘。
    ``max_file_bytes`` 在这里**先粗判一次**（Content-Length 不可信，
    所以读的时候按上限截断），真正的判断在 ``store_uploads`` 里 ——
    那一份是权威的，因为它同时看批次总量与重名。
    """
    pdir = _project(name)
    payload: list[tuple[str, bytes]] = []
    for f in files:
        raw = await f.read(DEFAULT_MAX_FILE_BYTES + 1)
        if len(raw) > DEFAULT_MAX_FILE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"文件 {f.filename!r} 超过单文件上限 "
                    f"{DEFAULT_MAX_FILE_BYTES / 1048576:.0f} MB"
                ),
            )
        payload.append((f.filename or "upload.dat", raw))
    try:
        stored = store_uploads(pdir, payload)
    except UploadRejected as exc:
        raise HTTPException(status_code=400, detail=exc.reason) from exc

    return {
        "ok": True,
        "stored": [s.to_dict() for s in stored],
        "n_stored": len(stored),
        "project": pdir.name,
    }


@router.get("/projects/{name}/uploads")
def get_uploads(name: str) -> dict[str, Any]:
    pdir = _project(name)
    return {"uploads": list_uploads(pdir)}


@router.get("/projects/{name}/preview")
def preview_data_file(
    name: str, rel_path: str = Query(..., description="项目内相对路径，如 data/x.csv")
) -> dict[str, Any]:
    """预览一个数据文件的结构（列名、前几行、解析告警）。"""
    pdir = _project(name)
    try:
        path = resolve_artifact(pdir, rel_path)
    except ArtifactPathError as exc:
        raise HTTPException(status_code=400, detail=exc.reason) from exc
    return {
        "rel_path": rel_path,
        "preview": preview_upload(path),
        "size": path.stat().st_size,
    }


# ==========================================================================
# 研究方案（Human-in-the-loop）
# ==========================================================================


def _build_requirement(brief: dict[str, Any]) -> str:
    """把结构化研究需求拼成给 Planner 的文本。

    ## 为什么要拼而不是直接传 JSON

    Planner 的 handler 收的是 ``requirement`` 字符串。把结构塞进字符串
    看起来"不优雅"，但换来两件必要的事：

    1. **计划与需求一起落盘**：``RunMeta.requirement`` 是文本，
       所以"这次任务到底要什么"在执行记录里是可读的，不需要再查另一张表；
    2. **可复现**：同一段文本给同一个模型，比"一份结构化对象经过某处序列化"
       更容易保证两次运行拿到的是同一个输入。

    拼接顺序固定，字段缺失时**不补默认值**，直接把该段省略 ——
    给模型写"（未填写）"会让它去猜，而省略是明确的。
    """
    parts: list[str] = []
    question = str(brief.get("question") or "").strip()
    if question:
        parts.append(f"## 研究问题与任务描述\n\n{question}")
    goal = str(brief.get("analysis_goal") or "").strip()
    if goal:
        parts.append(f"## 分析目标\n\n{goal}")
    data_note = str(brief.get("data_note") or "").strip()
    if data_note:
        parts.append(f"## 数据概况\n\n{data_note}")
    deliverables = brief.get("expected_deliverables") or []
    if deliverables:
        names = {
            "report": "数据分析报告",
            "stats_table": "统计结果表",
            "figures": "科研可视化图表",
            "code": "可复现分析代码",
            "references": "参考文献清单",
        }
        lines = "\n".join(f"- {names.get(d, d)}" for d in deliverables)
        parts.append(f"## 预期交付成果\n\n{lines}")
    refs = brief.get("references_note") or []
    if refs:
        parts.append("## 参考资料\n\n" + "\n".join(f"- {r}" for r in refs))
    return "\n\n".join(parts)


def _grants_from(payload: dict[str, Any], rec: PlanRecord) -> dict[str, Any]:
    """确认方案时授予的执行权限。

    ## 为什么权限必须由用户在确认页显式勾选

    任务书第 6/7 节：

    > 当前本机代码执行不存在完整沙箱隔离，因此风险说明和明确授权必须保留，
    > **不能因高级设置折叠而隐藏关键安全信息**。

    所以这里**不接受**前端传来的"默认 true"。``allow_code_execution``
    必须显式出现在请求体里，缺省即 False，且会被原样记进审批决策 ——
    "谁在什么时候授权了什么"是可审计的。
    """
    allow_code = payload.get("allow_code_execution")
    grants: dict[str, Any] = {
        # 只有显式 true 才算授权；字符串 "true" 也认（表单提交时会是字符串）
        "allow_code_execution": allow_code is True
        or str(allow_code).lower() in ("true", "1", "on", "yes"),
        "risk_acknowledged": bool(payload.get("risk_acknowledged", False)),
    }
    workflow = str(payload.get("workflow") or rec.workflow or "dynamic_multi_agent")
    if workflow in WORKFLOWS:
        grants["workflow"] = workflow
    else:
        grants["workflow"] = "dynamic_multi_agent"
        grants["workflow_rejected"] = workflow

    limits: dict[str, Any] = {}
    for key in ("max_parallel",):
        if payload.get(key) is not None:
            try:
                limits[key] = int(payload[key])
            except (TypeError, ValueError):
                pass
    budget: dict[str, Any] = {}
    for key in ("max_tokens", "max_cost_usd", "max_seconds"):
        if payload.get(key) is not None and str(payload[key]).strip() != "":
            try:
                budget[key] = float(payload[key])
            except (TypeError, ValueError):
                pass
    # 时间上限在 RunLimits 里没有对应字段，它由 Budget.max_seconds 承担；
    # 这里明确记录用户填了什么，即使当前没有全部生效 —— 当选这项不可用时
    # 如实标注比静默丢弃好。
    if limits:
        grants["limits"] = limits
    if budget:
        grants["budget"] = budget
    if payload.get("template_fallback") is not None:
        grants["template_fallback"] = bool(payload["template_fallback"])
    return grants


def _validation_payload(
    plan: TaskPlan,
    *,
    allow_code_execution: bool,
    budget: dict[str, Any] | None,
    options: dict[str, Any] | None,
) -> dict[str, Any]:
    issues = validate_plan_for_approval(
        plan,
        registry=_registry(),
        allow_code_execution=allow_code_execution,
        budget=budget,
        options=options,
    )
    blocking = blocking_issues(issues)
    return {
        "issues": [i.to_dict() for i in issues],
        "n_errors": len(blocking),
        "n_warnings": len(issues) - len(blocking),
        "passed": not blocking,
    }


@router.get("/plans/meta")
def plans_meta() -> dict[str, Any]:
    """方案相关的能力与约束（前端据此渲染表单，不硬编码）。"""
    from researchflow.core.safety import ExecutionPolicy

    policy = ExecutionPolicy()
    return {
        "statuses": list(PLAN_STATUSES),
        "workflows": list(WORKFLOWS),
        "deliverables": [
            {"key": "report", "label": "数据分析报告", "default": True},
            {"key": "stats_table", "label": "统计结果表", "default": True},
            {"key": "figures", "label": "科研可视化图表", "default": True},
            {"key": "code", "label": "可复现分析代码", "default": True},
            {"key": "references", "label": "参考文献清单", "default": False},
        ],
        "phases": phase_definitions(),
        "execution": policy.describe(),
        "note": (
            "方案生成后**不会立即执行**：需要用户在确认页点「确认并开始执行」。"
            "代码执行默认关闭，开启需用户在确认时显式授权并确认风险说明。"
        ),
    }


@router.get("/plans")
def list_plans(
    project: str = Query("", description="按项目过滤；留空表示全部项目"),
    status: str = Query("", description="按状态过滤"),
) -> dict[str, Any]:
    if status and status not in PLAN_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"未知状态 {status!r}；合法值: {', '.join(PLAN_STATUSES)}",
        )
    records: list[dict[str, Any]] = []
    if project:
        pdir = _project(project)
        records = [r.to_dict(include_plan=False) for r in PlanStore.list_records(pdir, status=status)]
    else:
        root = projects_root()
        if root.is_dir():
            for child in sorted(root.iterdir()):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                records.extend(
                    r.to_dict(include_plan=False)
                    for r in PlanStore.list_records(child, status=status)
                )
    records.sort(key=lambda d: d.get("updated_at") or 0, reverse=True)
    # 待确认的排前面：那是唯一需要用户动手的一类
    records.sort(key=lambda d: 0 if d.get("status") == PlanStatus.PENDING_APPROVAL else 1)
    return {"plans": records, "n_plans": len(records)}


@router.post("/plans")
def create_plan(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """生成研究方案（**只生成，不执行**）。

    流程：
    1. 校验并解析项目与结构化需求；
    2. 起一个后台运行，让它只跑到 ``generate_plan`` 为止（``poll=True``）；
    3. 等它停下，读出计划快照，连同五项校验结果一起返回。

    任务书第 7 节：

    > 用户提交研究需求后，Planner 生成结构化计划，但**暂不启动后续业务 Agent**。

    所以这里返回的是"待确认"状态，且返回体里 ``executed_nodes`` 一定是 0
    （由测试断言）。
    """
    project = str(payload.get("project") or "")
    pdir = _project(project)

    brief = dict(payload.get("brief") or {})
    question = str(brief.get("question") or payload.get("requirement") or "").strip()
    if not question:
        raise HTTPException(
            status_code=400, detail="必须填写「研究问题与任务描述」才能生成方案"
        )
    brief["question"] = question

    workflow = str(payload.get("workflow") or "dynamic_multi_agent")
    if workflow not in WORKFLOWS:
        raise HTTPException(
            status_code=400,
            detail=f"未知编排模式 {workflow!r}；合法值: {', '.join(WORKFLOWS)}",
        )

    requirement = _build_requirement(brief)
    options = dict(payload.get("options") or {})
    options.setdefault("enable_literature", True)
    # 计划的生成阶段**不开代码执行**：开或不开决定 needs_code 条件节点的
    # 真值，从而决定 engineer/analyst/reviewer/writer 是否会被跳过。
    # 用户在确认页授予的权限会在这里被写回，并在执行时生效。
    options["enable_code_execution"] = bool(payload.get("allow_code_execution", False))
    options["allow_code_execution"] = bool(payload.get("allow_code_execution", False))
    options["has_uploads"] = bool(list_uploads(pdir))

    limits = dict(payload.get("limits") or {})
    budget = dict(payload.get("budget") or {})

    from researchflow.web.runs import RUNS

    try:
        live = RUNS.start(
            project_dir=pdir,
            project_name=pdir.name,
            requirement=requirement,
            options=options,
            uploads={u["filename"]: u["rel_path"] for u in list_uploads(pdir)},
            workflow=workflow,
            limits=limits,
            budget=budget,
            # 模板回退：用户要求跳过 Planner 时用它（离线验证 / 可复现计划）
            template_only=bool(payload.get("template_only", False)),
            poll=True,
            timeout=PLAN_GENERATE_TIMEOUT,
        )
    except (ValueError, TypeError) as exc:
        # 参数写错（例如 ``budget={"max_usd": ...}``，正确名是 ``max_cost_usd``）
        # 必须报 400 并说明合法字段名。
        #
        # 不接这个异常的话它会冒成 HTTP 500，而 500 的响应体只有
        # "Internal Server Error" —— 用户看到"服务器坏了"，
        # 真实原因（自己字段名写错）完全不可见。实测踩过这一条。
        #
        # ## 为什么必须连 ``TypeError`` 一起接
        #
        # 上面那句注释举的例子正是 ``budget={"max_usd": ...}`` ——
        # 但**传错关键字参数抛的是 ``TypeError``，不是 ``ValueError``**：
        #
        #     Budget(max_usd=1.0)
        #     → TypeError: Budget.__init__() got an unexpected keyword argument 'max_usd'
        #
        # 第一版只写了 ``except ValueError``，于是这段"防止 500"的代码
        # **在它自己举的那个例子上不生效**，照样返回 500。
        # 实测复现：``POST /api/rf/plans`` 带 ``{"max_usd": 5}`` → 500。
        #
        # 这类"防错的代码本身捕错了异常类型"特别难发现，因为
        # 代码看起来是**专门为这个场景写的**，读注释会以为已经处理了。
        # 所以这里把合法字段名一并回给用户，不要让他靠猜。
        detail = str(exc)
        if "Budget" in detail or "budget" in detail:
            import inspect as _inspect

            from researchflow.orchestrator.engine import Budget as _Budget

            try:
                valid = [
                    p.name
                    for p in _inspect.signature(_Budget.__init__).parameters.values()
                    if p.name != "self"
                ]
                detail = (
                    f"{detail}。budget 的合法字段：{', '.join(valid)}"
                    "（注意是 max_cost_usd，不是 max_usd）"
                )
            except (TypeError, ValueError):  # pragma: no cover - 取签名失败不该盖掉原错
                pass
        raise HTTPException(status_code=400, detail=detail) from None

    # 读回计划快照
    plan = live.store.load_plan()
    if plan is None:
        detail = {
            "run_id": live.run_id,
            "status": live.orchestrator.status.value,
            "error": live.error,
            "note": (
                "计划尚未产出。可能仍在生成（Planner 是一次模型调用），"
                "也可能是生成过程中出错了。请刷新查看。"
            ),
        }
        raise HTTPException(status_code=504, detail=detail)

    # 建方案记录
    plan_id = new_plan_id()
    store = PlanStore(pdir, plan_id)
    rec = PlanRecord(
        plan_id=plan_id,
        project=pdir.name,
        requirement=requirement,
        status=PlanStatus.PENDING_APPROVAL,
        current_version=1,
        workflow=workflow,
        source=plan.source,
        rationale=plan.rationale,
        options={**options, "limits": limits, "budget": budget},
        brief=brief,
        run_id=live.run_id,
    )
    rec.revisions.append(
        Revision(
            version=1,
            at=time.time(),
            action="generate",
            source=plan.source,
            rationale=plan.rationale,
            actor="system",
            note=(
                f"运行 {live.run_id} 由 Planner 产出计划（来源 {plan.source}）"
                if not payload.get("template_only")
                else "使用模板计划（template_only，未调用模型）"
            ),
        )
    )
    store.save_plan(plan, version=1)
    store.save_meta(rec)

    # 把 plan_id 回写到 run 的元信息，两边可以互查
    meta = live.store.load_meta()
    if meta is not None:
        meta.options["plan_id"] = plan_id
        live.store.save_meta(meta)
    live.plan_id = plan_id

    validation = _validation_payload(
        plan,
        allow_code_execution=bool(payload.get("allow_code_execution", False)),
        budget=budget,
        options=options,
    )
    return {
        "plan_id": plan_id,
        "run_id": live.run_id,
        "status": rec.status,
        "record": rec.to_dict(include_plan=False),
        "summary": _plan_summary(plan),
        "validation": validation,
        "executed_nodes": sum(
            1
            for n in plan.nodes
            if n.status not in ("pending", "ready")
        ),
        "note": (
            "方案已生成，**尚未执行任何业务 Agent**。"
            "请在确认页检查分析方法、任务拆解与风险预算后选择"
            "「确认并开始执行」/「修改研究方案」/「重新生成方案」/「取消研究任务」。"
        ),
    }


@router.get("/plans/{plan_id}")
def get_plan(plan_id: str, project: str = Query(...)) -> dict[str, Any]:
    pdir = _project(project)
    store = _plan_store(pdir, plan_id)
    rec = store.load_meta()
    if rec is None:
        raise HTTPException(status_code=500, detail="方案元信息损坏，无法读取")
    plan = store.load_plan()
    if plan is None:
        raise HTTPException(status_code=500, detail="方案没有可读的计划快照")

    # 方案确认页要显示"数据概况"，那份信息在方案的 brief 里
    out: dict[str, Any] = {
        "record": rec.to_dict(include_plan=False),
        "summary": _plan_summary(plan),
        "validation": _validation_payload(
            plan,
            allow_code_execution=bool(rec.approval_grants().get("allow_code_execution")),
            budget=rec.options.get("budget") or {},
            options=rec.options,
        ),
        "versions": store.list_versions(),
        "run": _run_brief(pdir, rec.run_id) if rec.run_id else None,
        "uploads": list_uploads(pdir),
    }
    return out


def _run_brief(project_dir: Path, run_id: str) -> dict[str, Any] | None:
    try:
        rid = safe_run_id(run_id)
    except Exception:  # noqa: BLE001
        return None
    store = TaskStore(project_dir, rid)
    if not store.exists:
        return None
    meta = store.load_meta()
    plan = store.load_plan()
    return {
        "run_id": rid,
        "status": meta.status if meta else "unknown",
        "reason": meta.reason if meta else "",
        "plan_source": meta.plan_source if meta else "",
        "n_nodes": len(plan.nodes) if plan else 0,
        "executed_nodes": (
            sum(1 for n in plan.nodes if n.status not in ("pending", "ready"))
            if plan
            else 0
        ),
    }


@router.get("/plans/{plan_id}/versions/{version}")
def get_plan_version(
    plan_id: str, version: int, project: str = Query(...)
) -> dict[str, Any]:
    """取某个历史版本的计划快照（审计用：用户批准的是哪一版）。"""
    pdir = _project(project)
    store = _plan_store(pdir, plan_id)
    plan = store.load_version(version)
    if plan is None:
        raise HTTPException(status_code=404, detail=f"方案 {plan_id} 没有版本 {version}")
    return {"plan_id": plan_id, "version": version, "summary": _plan_summary(plan)}


@router.put("/plans/{plan_id}")
def revise_plan(plan_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """修改研究方案（任务书第 7 节的「修改研究方案」）。

    修改后**必须重跑五项校验**，并且**版本号 +1、旧审批失效**。
    后者是本接口最重要的一条：一份没被批准过的计划不能带着旧的批准记录
    进入执行，所以 ``is_approved_current()`` 会因版本不匹配而返回 False。

    请求体接受三种改法（可组合）：
    * ``nodes``：完整替换节点列表（前端编辑器提交的就是这个）
    * ``feedback``：替换返工规则
    * ``brief`` / ``requirement``：只改需求文本，计划不动（重新生成才用）
    """
    project = str(payload.get("project") or "")
    pdir = _project(project)
    store = _plan_store(pdir, plan_id)
    rec = store.load_meta()
    if rec is None:
        raise HTTPException(status_code=500, detail="方案元信息损坏")

    if payload.get("brief") is not None:
        brief = dict(payload["brief"])
        if str(brief.get("question") or "").strip():
            rec.requirement = _build_requirement(brief)
            rec.brief = brief

    plan = store.load_plan()
    if plan is None:
        raise HTTPException(status_code=500, detail="方案没有可读的计划快照")

    structure_changed = False
    if payload.get("nodes") is not None:
        try:
            plan = TaskPlan.from_dict(
                {
                    "nodes": payload["nodes"],
                    "feedback": payload.get("feedback", plan.to_dict()["feedback"]),
                    "source": "user",
                    "rationale": str(payload.get("rationale") or rec.rationale),
                }
            )
        except Exception as exc:  # noqa: BLE001 - SchemaError 等统一转 400
            raise HTTPException(
                status_code=400, detail=f"修改后的方案不合法：{exc}"
            ) from exc
        structure_changed = True
    elif payload.get("feedback") is not None:
        try:
            plan = TaskPlan.from_dict(
                {
                    "nodes": plan.to_dict()["nodes"],
                    "feedback": payload["feedback"],
                    "source": "user",
                    "rationale": rec.rationale,
                }
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400, detail=f"修改后的返工规则不合法：{exc}"
            ) from exc
        structure_changed = True

    if rec.status not in (PlanStatus.DRAFT, PlanStatus.PENDING_APPROVAL):
        # 允许修改，但要如实说明这次修改让此前的决策作废
        pass

    if structure_changed:
        rec.current_version += 1
        try:
            rec.status = PlanStatus.DRAFT
        except Exception:  # noqa: BLE001
            rec.status = PlanStatus.PENDING_APPROVAL
        rec.status = PlanStatus.PENDING_APPROVAL
        rec.revisions.append(
            Revision(
                version=rec.current_version,
                at=time.time(),
                action="revise",
                source="user",
                rationale=plan.rationale,
                actor="user",
                note=str(payload.get("note") or "用户在方案确认页修改了计划"),
            )
        )
        store.save_plan(plan, version=rec.current_version)

    store.save_meta(rec)

    grants = rec.approval_grants()
    validation = _validation_payload(
        plan,
        allow_code_execution=bool(grants.get("allow_code_execution")),
        budget=rec.options.get("budget") or {},
        options=rec.options,
    )
    return {
        "ok": True,
        "plan_id": plan_id,
        "record": rec.to_dict(include_plan=False),
        "summary": _plan_summary(plan),
        "validation": validation,
        "note": (
            "方案已更新。版本号 +1，**此前的审批已失效**，需要重新确认。"
            if structure_changed
            else "需求文本已更新；计划结构未变，审批状态保持。"
        ),
    }


@router.post("/plans/{plan_id}/approve")
def approve_plan(plan_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """确认研究方案并**开始执行**。

    ## 这个接口会真的启动执行，所以它有四道前置检查

    1. 方案当前版本必须存在且可解析（``TaskPlan.from_dict``）；
    2. 五项校验必须没有 ``error`` 级问题；
    3. 用户必须显式给出 ``allow_code_execution`` 与 ``risk_acknowledged``
       （若要执行代码）—— 缺任一项直接 400，且报错里说明为什么；
    4. 方案状态必须允许转到 ``approved``。

    检查都通过才落审批记录，然后再起执行线程。顺序不能反：
    先起线程再落记录的话，"执行已经开始但审批记录写失败"会留下
    一个无法解释的运行。
    """
    project = str(payload.get("project") or "")
    pdir = _project(project)
    store = _plan_store(pdir, plan_id)
    rec = store.load_meta()
    if rec is None:
        raise HTTPException(status_code=500, detail="方案元信息损坏")
    plan = store.load_plan()
    if plan is None:
        raise HTTPException(status_code=500, detail="方案没有可读的计划快照")

    if rec.status in (PlanStatus.EXECUTING,):
        raise HTTPException(status_code=409, detail="该方案已经在执行中")
    if rec.status in (PlanStatus.EXECUTED, PlanStatus.CANCELLED):
        raise HTTPException(
            status_code=409,
            detail=f"方案状态为 {rec.status}，不能再确认执行。请重新生成方案。",
        )

    grants = _grants_from(payload, rec)

    # —— 安全提示必须被确认（任务书第 6/7 节） ——
    code_agents = [
        n.id for n in plan.nodes if n.kind == "agent" and n.agent_id == "engineer"
    ]
    if grants["allow_code_execution"] and code_agents and not grants["risk_acknowledged"]:
        raise HTTPException(
            status_code=400,
            detail=(
                "本机代码执行**没有沙箱隔离**：代码以当前用户权限运行，"
                "可读写文件系统、可发起网络请求、继承进程环境变量。"
                "勾选「授权代码执行」时必须同时勾选「我已阅读并理解风险说明」。"
                f"（方案里有 {len(code_agents)} 个会执行代码的节点：{code_agents}）"
            ),
        )

    validation = _validation_payload(
        plan,
        allow_code_execution=grants["allow_code_execution"],
        budget=rec.options.get("budget") or {},
        options=rec.options,
    )
    if not validation["passed"]:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "方案未通过执行前校验，已阻止执行。",
                "validation": validation,
            },
        )

    # —— 落审批记录 ——
    decision = Decision(
        action="approve",
        at=time.time(),
        version=rec.current_version,
        actor=str(payload.get("actor") or "user"),
        comment=str(payload.get("comment") or ""),
        grants=grants,
    )
    rec.decisions.append(decision)
    try:
        # 审批只从两个状态进来（见 ALLOWED_PLAN_TRANSITIONS）：
        #   draft / pending_approval → approved
        # 其他状态（executing / executed / cancelled）在前面已被拦下。
        from researchflow.product.plan_store import check_plan_transition

        rec.status = check_plan_transition(rec.status, PlanStatus.APPROVED)
    except IllegalPlanTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    store.save_meta(rec)

    # —— 起执行 ——
    from researchflow.web.runs import RUNS

    options = dict(rec.options)
    options["workflow"] = grants.get("workflow", rec.workflow)
    options["allow_code_execution"] = grants["allow_code_execution"]
    options["enable_code_execution"] = grants["allow_code_execution"]
    options["plan_approved"] = True
    options["plan_id"] = plan_id

    run_id = rec.run_id
    live = RUNS.get(run_id) if run_id else None
    resumed = False
    if live is not None and live.awaiting_plan_approval:
        # 计划生成时那个被闸门停下的运行还在内存里：直接继续它。
        # 复用同一个 Orchestrator 才能保住节点状态与预算已用量。
        RUNS.resume_plan_run(run_id, project_dir=pdir, plan=plan, plan_id=plan_id)
        resumed = True
    else:
        # 服务重启过，或最初的运行已经结束：新起一个只负责执行的运行，
        # 计划用用户批准的那一份（不再调 Planner）。
        live = RUNS.start(
            project_dir=pdir,
            project_name=pdir.name,
            requirement=rec.requirement,
            options=options,
            uploads={u["filename"]: u["rel_path"] for u in list_uploads(pdir)},
            workflow=grants.get("workflow", rec.workflow),
            limits=dict(grants.get("limits") or {}),
            budget=dict(grants.get("budget") or {}),
            plan_id=plan_id,
        )
        rec.run_id = live.run_id
        decision.run_id = live.run_id
        store.save_meta(rec)

    try:
        rec.status = check_plan_transition(rec.status, PlanStatus.EXECUTING)
        store.save_meta(rec)
    except IllegalPlanTransitionError:
        pass

    return {
        "ok": True,
        "plan_id": plan_id,
        "run_id": live.run_id,
        "resumed_existing_run": resumed,
        "status": rec.status,
        "grants": grants,
        "validation": validation,
        "note": (
            "方案已确认，开始执行。"
            "执行进度见「任务中心」；如需停下可点「取消任务」。"
        ),
    }


@router.post("/plans/{plan_id}/reject")
def reject_plan(plan_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """驳回研究方案（不执行）。"""
    project = str(payload.get("project") or "")
    pdir = _project(project)
    store = _plan_store(pdir, plan_id)
    rec = store.load_meta()
    if rec is None:
        raise HTTPException(status_code=500, detail="方案元信息损坏")
    rec.decisions.append(
        Decision(
            action="reject",
            at=time.time(),
            version=rec.current_version,
            actor=str(payload.get("actor") or "user"),
            comment=str(payload.get("comment") or ""),
        )
    )
    try:
        from researchflow.product.plan_store import check_plan_transition

        rec.status = check_plan_transition(rec.status, PlanStatus.REJECTED)
    except IllegalPlanTransitionError:
        rec.status = PlanStatus.REJECTED
    store.save_meta(rec)
    return {"ok": True, "plan_id": plan_id, "status": rec.status, "record": rec.to_dict(include_plan=False)}


@router.post("/plans/{plan_id}/regenerate")
def regenerate_plan(plan_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """重新生成研究方案。

    ## 语义

    * 版本号 +1，旧审批失效（与「修改方案」一致）；
    * 默认**再次让 Planner 出计划**；``template_only=True`` 时用模板；
    * 旧版本的快照**保留**（``plan_v1.json``），所以"上一版长什么样"
      随时可查 —— 重新生成不该销毁证据。

    ## 为什么重新生成而不是原地改

    用户点这个按钮的意图是"这一版整体不行"。原地改意味着系统要猜
    "哪一部分该留"；重新生成是明确的：整份重来。两种操作对应两个按钮，
    也对应两条审计轨迹。
    """
    project = str(payload.get("project") or "")
    pdir = _project(project)
    store = _plan_store(pdir, plan_id)
    rec = store.load_meta()
    if rec is None:
        raise HTTPException(status_code=500, detail="方案元信息损坏")

    workflow = str(payload.get("workflow") or rec.workflow)
    if workflow not in WORKFLOWS:
        raise HTTPException(status_code=400, detail=f"未知编排模式 {workflow!r}")

    options = dict(rec.options)
    options["enable_code_execution"] = bool(
        payload.get("allow_code_execution", options.get("allow_code_execution", False))
    )
    options["allow_code_execution"] = bool(
        payload.get("allow_code_execution", options.get("allow_code_execution", False))
    )

    from researchflow.web.runs import RUNS

    live = RUNS.start(
        project_dir=pdir,
        project_name=pdir.name,
        requirement=rec.requirement,
        options=options,
        uploads={u["filename"]: u["rel_path"] for u in list_uploads(pdir)},
        workflow=workflow,
        limits=dict(rec.options.get("limits") or {}),
        budget=dict(rec.options.get("budget") or {}),
        template_only=bool(payload.get("template_only", False)),
        poll=True,
        timeout=PLAN_GENERATE_TIMEOUT,
    )
    plan = live.store.load_plan()
    if plan is None:
        raise HTTPException(
            status_code=504,
            detail={
                "run_id": live.run_id,
                "error": live.error,
                "note": "重新生成未产出计划，可能是模型调用失败。",
            },
        )

    rec.current_version += 1
    rec.status = PlanStatus.PENDING_APPROVAL
    rec.source = plan.source
    rec.rationale = plan.rationale
    rec.workflow = workflow
    rec.run_id = live.run_id
    rec.revisions.append(
        Revision(
            version=rec.current_version,
            at=time.time(),
            action="regenerate",
            source=plan.source,
            rationale=plan.rationale,
            actor=str(payload.get("actor") or "user"),
            note=str(payload.get("note") or "用户重新生成方案"),
        )
    )
    store.save_plan(plan, version=rec.current_version)
    store.save_meta(rec)

    meta = live.store.load_meta()
    if meta is not None:
        meta.options["plan_id"] = plan_id
        live.store.save_meta(meta)
    live.plan_id = plan_id

    grants = rec.approval_grants()
    return {
        "ok": True,
        "plan_id": plan_id,
        "run_id": live.run_id,
        "version": rec.current_version,
        "record": rec.to_dict(include_plan=False),
        "summary": _plan_summary(plan),
        "validation": _validation_payload(
            plan,
            allow_code_execution=bool(grants.get("allow_code_execution")),
            budget=rec.options.get("budget") or {},
            options=rec.options,
        ),
        "note": (
            f"已重新生成方案（版本 {rec.current_version}）。"
            "旧版本快照保留，可查。**审批已失效，需要重新确认。**"
        ),
    }


@router.post("/plans/{plan_id}/cancel")
def cancel_plan(plan_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """取消研究任务（方案 + 正在执行的运行）。"""
    project = str(payload.get("project") or "")
    pdir = _project(project)
    store = _plan_store(pdir, plan_id)
    rec = store.load_meta()
    if rec is None:
        raise HTTPException(status_code=500, detail="方案元信息损坏")

    rec.decisions.append(
        Decision(
            action="cancel",
            at=time.time(),
            version=rec.current_version,
            actor=str(payload.get("actor") or "user"),
            comment=str(payload.get("comment") or ""),
        )
    )
    try:
        from researchflow.product.plan_store import check_plan_transition

        rec.status = check_plan_transition(rec.status, PlanStatus.CANCELLED)
    except IllegalPlanTransitionError:
        rec.status = PlanStatus.CANCELLED
    store.save_meta(rec)

    cancelled_run = False
    if rec.run_id:
        from researchflow.web.runs import RUNS

        cancelled_run = RUNS.cancel(rec.run_id, "用户取消了研究任务")

    return {
        "ok": True,
        "plan_id": plan_id,
        "status": rec.status,
        "run_cancelled": cancelled_run,
        "note": (
            "研究任务已取消。已产出的图与中间结果仍保留在项目目录，"
            "可以从「研究成果」查看 —— 取消不等于删除。"
        ),
    }


# ==========================================================================
# 阶段定义
# ==========================================================================


@router.get("/workflows")
def get_workflows() -> dict[str, Any]:
    """三份工作流模板的真实结构。**后端是单一事实来源。**

    ## 为什么必须有这个接口（V2.0 修的真实缺陷）

    在这之前，界面上的"编排模式"只有三个字符串，用户无从知道
    ``dynamic_multi_agent`` 与 ``static_multi_agent`` 到底差在哪。
    更糟的是 ``web/runs.py::_template_for`` 曾经把这两个名字**映射到
    同一份模板**，于是：

    * 用户在界面上选了不同的模式，得到的是同一条执行路径；
    * 任务书要求的"三对照组"在**产品里**根本不存在，只在评测代码里存在。

    那是"界面在撒谎"的一种：用户以为自己在做选择，其实没有。

    现在这个接口直接读真实模板并算出结构特征（节点数、条件节点数、
    返工规则数、拓扑层数、最长依赖链、执行者 Agent 集合），
    与 ``evaluation/runner.py::condition_features`` 用的是同一批判据。
    界面只渲染这里返回的内容，**不写死任何数字**。

    ## 与 ``/info`` 的关系

    ``/info`` 里的 ``workflows`` 是历史遗留的简化字段（只有名字与节点数）。
    两组节点数相同而结构不同时，那里看不出差别 —— 这正是本次要修的。
    新界面用本接口，``/info`` 保留是为了不破坏既有调用方。
    """
    from researchflow.core import dag
    from researchflow.evaluation.runner import build_plan, condition_features
    from researchflow.orchestrator.workflows import ORDERING_CONSTRAINTS

    items: list[dict[str, Any]] = []
    for name in WORKFLOWS:
        plan = build_plan(name)
        feats = condition_features(name)
        agent_nodes = [n for n in plan.nodes if n.kind == "agent" and n.agent_id]
        agents = sorted({n.agent_id for n in agent_nodes})
        layers = dag.topological_layers(plan)
        items.append(
            {
                **feats,
                "name": name,
                "agents": agents,
                "n_agents": len(agents),
                "layers": layers,
                "n_parallel_layers": sum(1 for layer in layers if len(layer) > 1),
                "max_layer_width": max((len(layer) for layer in layers), default=0),
                "nodes": [
                    {
                        "id": n.id,
                        "kind": n.kind,
                        "agent_id": n.agent_id or "",
                        "title": n.title,
                        "depends_on": list(n.depends_on),
                        "stage": str(n.payload.get("stage") or ""),
                        "condition": n.condition or "",
                    }
                    for n in plan.nodes
                ],
                "feedback": [
                    {
                        "from_node": f.from_node,
                        "to_node": f.to_node,
                        "max_iterations": f.max_iterations,
                        "on_verdicts": list(f.on_verdicts),
                    }
                    for f in plan.feedback
                ],
            }
        )

    return {
        "workflows": items,
        "ordering_constraints": [
            {
                "before": list(before),
                "after": list(after),
                "why": why,
            }
            for before, after, why in ORDERING_CONSTRAINTS
        ],
        "note": (
            "三份模板的结构由后端算出，界面不写死。"
            "dynamic 与 static 的差别不只是名字：前者有条件节点与返工规则，"
            "后者两者都没有；single_agent 只有一个执行者。"
        ),
    }


@router.get("/evaluation/rubric")
def evaluation_rubric() -> dict[str, Any]:
    """质量评分标准：六个维度、四条红线、质量与效率分离的说明。

    ## 为什么标准要单独开一个接口

    评测中心要展示的**不只是分数，还有"这个分数是按什么规则算的"**。
    只给分数不给规则，用户无法判断分数是否可信，也无法知道
    "为什么这个维度是空的"。

    特别是这里会如实标出**哪些维度当前测不了**（数据分析正确性与
    报告表达质量需要真实案例运行或 LLM 评审）。标出来之后，
    "界面上少一项"就是一个已知边界，而不是看起来像实现遗漏。

    ``GET /evaluation`` 返回的是历史结果文件（效率与完成度指标），
    本接口返回的是**评分标准**，两者互补：
    标准是代码里的事实，结果是上一次跑出来的事实，不能混在一个响应里。
    """
    from researchflow.evaluation import rubric

    return {
        "dimensions": rubric.dimensions(),
        "red_lines": rubric.red_lines(),
        "total_weight": rubric.total_weight(),
        "measurement_labels": rubric.MEASUREMENT_LABELS,
        "separation_note": (
            "质量维度与效率指标分开计算、并排展示，**不合并成总分**。"
            "合并会得出「省一半 Token 可以抵消结论错误」这种没有依据的结论，"
            "且总分下降时无法归因。"
        ),
        "unmeasurable_note": (
            "标着「需要真实案例」或「需要 LLM 评审」的维度当前**没有数据来源**，"
            "界面上显示「尚无该数据」，**不是 0 分**。"
            "0 分表示「测了，很差」，没数据显示「不知道」，两者必须可区分。"
        ),
    }


@router.get("/phases")
def get_phases() -> dict[str, Any]:
    """用户层阶段定义。**单一事实来源在后端**（见 product/phases.py）。"""
    return {
        "phases": phase_definitions(),
        "note": (
            "阶段是视图，不是流程：任务详情页的阶段时间轴由后端按真实 TaskPlan "
            "投影得出（/runs/{run_id}/phases），前端不持有写死的流水线。"
        ),
    }


# ==========================================================================
# 成果与证据溯源
# ==========================================================================


@router.get("/runs/{run_id}/phases")
def run_phases(run_id: str, project: str = Query(...)) -> dict[str, Any]:
    """把一个运行的真实计划投影成阶段时间轴。"""
    pdir = _project(project)
    rid, store = _store_for(pdir, run_id)
    plan = store.load_plan()
    if plan is None:
        raise HTTPException(status_code=404, detail=f"运行 {rid} 没有计划快照")
    ctx = store.load_context()
    projection = project_phases(plan, ctx)
    for ph in projection["phases"]:
        _with_agents(ph["nodes"])
    _with_agents(projection["control_nodes"])
    projection["run_id"] = rid
    meta = store.load_meta()
    projection["status"] = meta.status if meta else "unknown"
    projection["status_reason"] = meta.reason if meta else ""
    projection["plan_source"] = meta.plan_source if meta else ""
    return projection


def _store_for(project_dir: Path, run_id: str) -> tuple[str, TaskStore]:
    try:
        rid = safe_run_id(run_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    store = TaskStore(project_dir, rid)
    if not store.exists:
        raise HTTPException(status_code=404, detail=f"找不到运行 {rid}")
    return rid, store


@router.get("/projects/{name}/artifacts")
def project_artifacts(
    name: str,
    run_id: str = Query("", description="只看某个运行；留空看整个项目"),
    limit: int = Query(400, ge=1, le=2000),
) -> dict[str, Any]:
    """项目/运行的产物清单（真实扫描磁盘）。

    这是「研究成果」页右侧「证据与产物」面板的数据源。
    **只列真实存在的文件**，不推断、不补全。
    """
    pdir = _project(name)
    if run_id:
        try:
            rid = safe_run_id(run_id)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        roots = [pdir / ".researchflow" / "runs" / rid, pdir]
    else:
        roots = [pdir]
    refs = scan_artifacts(roots, base=pdir, max_files=limit)
    groups: dict[str, list[dict[str, Any]]] = {}
    for ref in refs:
        groups.setdefault(ref.source_type, []).append(ref.to_dict())
    return {
        "project": pdir.name,
        "run_id": run_id,
        "n_artifacts": len(refs),
        "groups": groups,
        "artifacts": [r.to_dict() for r in refs],
    }


@router.get("/runs/{run_id}/evidence")
def run_evidence(
    run_id: str,
    project: str = Query(...),
    report: str = Query("", description="报告文件的项目内相对路径；留空自动找"),
    max_claims: int = Query(300, ge=10, le=1000),
) -> dict[str, Any]:
    """报告 → 产物的证据索引。

    ## 关键诚实性约束

    * ``grounded`` 只表示"这个数值能在真实产物里检索到"，**不表示计算正确**；
    * 找不到时返回 ``unverified``，并在 ``note`` 里明确写
      "本系统只报告未找到证据，不判定它错"；
    * 结果里**没有任何字段是从模型来的** —— 全部是磁盘上的文本检索结果。

    如果报告不存在，接口返回 404 并说明去哪儿找，而不是返回一个空索引
    （空的索引会被读成"报告里没有可核对的结论"）。
    """
    pdir = _project(project)
    rid, store = _store_for(pdir, run_id)

    report_rel = report
    report_path: Path | None = None
    if report_rel:
        try:
            report_path = resolve_artifact(pdir, report_rel)
        except ArtifactPathError as exc:
            raise HTTPException(status_code=400, detail=exc.reason) from exc
    else:
        # 自动找：优先 input_files/results.md，其次任何 md 报告
        #
        # ``input_files/btc_report.md`` 加在 ``results.md`` **之前**：
        # 拟合类任务的报告由 Writer 以这个固定名字落盘（见
        # ``agents/writer._btc_report_path``）。不加这一条时，报告明明
        # 存在，证据接口却回 404 说"还没有可读取的研究报告" ——
        # 用户看到的是"报告没生成"，而实际只是找错了文件名。
        for cand in (
            "input_files/btc_report.md",
            "input_files/results.md",
            "analysis_output/results.md",
            "input_files/idea.md",
        ):
            p = pdir / cand
            if p.is_file():
                report_path = p
                report_rel = cand
                break
    if report_path is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "本次运行还没有可读取的研究报告。"
                "报告由「报告生成」阶段产出，通常位于 input_files/results.md。"
                "请在任务执行完成后重试，或显式指定 report 参数。"
            ),
        )

    text = report_path.read_text(encoding="utf-8", errors="replace")
    idx = build_index(
        project_dir=pdir,
        run_id=rid,
        report_text=text,
        report_name=report_path.name,
        max_claims=max_claims,
    )
    out = idx.to_dict()
    out["report_rel_path"] = report_rel
    out["report_text"] = text
    return out


@router.get("/projects/{name}/report")
def project_report(
    name: str,
    rel_path: str = Query(..., description="报告文件的项目内相对路径"),
) -> dict[str, Any]:
    """读一份报告正文（供研究成果页的阅读区渲染）。"""
    pdir = _project(name)
    try:
        path = resolve_artifact(pdir, rel_path)
    except ArtifactPathError as exc:
        raise HTTPException(status_code=400, detail=exc.reason) from exc
    if path.suffix.lower() not in (".md", ".txt", ".tex", ".json", ".csv", ".bib"):
        raise HTTPException(
            status_code=400,
            detail=f"{rel_path!r} 不是可阅读的文本类文件（{path.suffix}）",
        )
    text = path.read_text(encoding="utf-8", errors="replace")
    return {
        "rel_path": rel_path,
        "name": path.name,
        "size": path.stat().st_size,
        "text": text,
        "format": path.suffix.lower().lstrip("."),
        "note": (
            "正文以纯文本返回，由前端做**安全渲染**（不执行 HTML、"
            "不使用 innerHTML 注入模型输出）。"
        ),
    }


@router.get("/projects/{name}/download")
def download_artifact(name: str, rel_path: str = Query(...)) -> FileResponse:
    """下载单个产物。

    路径经 ``resolve_artifact`` 四道校验（拒绝绝对路径 / ``..`` /
    符号链接 / 越界），再经 ``safe_download`` 判大小。
    """
    pdir = _project(name)
    try:
        path, _size = safe_download(pdir, rel_path)
    except ArtifactPathError as exc:
        raise HTTPException(status_code=400, detail=exc.reason) from exc
    return FileResponse(
        path=str(path),
        filename=path.name,
        media_type="application/octet-stream",
    )


@router.post("/projects/{name}/export")
def export_package(name: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """导出研究成果包（真实 zip）。

    返回包里**包含什么、跳过了什么**的完整清单。跳过项必须显示给用户 ——
    一个"少了几个文件但没说"的成果包会让人误解研究的产出范围。
    """
    pdir = _project(name)
    run_id = str(payload.get("run_id") or "")
    if run_id:
        try:
            safe_run_id(run_id)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        result = build_export(
            pdir,
            run_id=run_id,
            extra_manifest={
                "requested_by": str(payload.get("actor") or "user"),
                "plan_id": str(payload.get("plan_id") or ""),
            },
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"导出失败: {exc}") from exc
    return {"ok": True, **result.to_dict()}


@router.get("/projects/{name}/exports")
def get_exports(name: str) -> dict[str, Any]:
    pdir = _project(name)
    return {"exports": list_exports(pdir)}


@router.get("/projects/{name}/download-export")
def download_export(name: str, zip_name: str = Query(...)) -> FileResponse:
    """下载已生成的成果包。"""
    pdir = _project(name)
    rel = f".researchflow/exports/{Path(zip_name).name}"
    try:
        path, _size = safe_download(pdir, rel)
    except ArtifactPathError as exc:
        raise HTTPException(status_code=400, detail=exc.reason) from exc
    return FileResponse(
        path=str(path),
        filename=path.name,
        media_type="application/zip",
    )


__all__ = ["WORKFLOWS", "router"]

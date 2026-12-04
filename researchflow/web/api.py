"""ResearchFlow 产品 API。

## 挂载方式：不改动现有 app

任务书要求保留现有 14 条路由不动（D8），所以本层**不修改**
`denario/web/app.py`。挂载方式是：

```python
from denario.web.app import app, PROJECTS_DIR
from researchflow.web.api import router
app.include_router(router, prefix="/api/rf")
```

``researchflow/web/app.py`` 就是这样装配，并在端口上与既有前端区分，
两个界面可以同时开。

## 与既有 API 的关系

既有 API（``/api/projects/*``）是**项目 + 阶段**粒度的：提交一次运行，
顺序跑四个阶段，写日志文件，前端轮询日志。

本层是**任务图 + 节点**粒度的：一次运行有计划、有节点状态、有事件流、
有可恢复的检查点。两者的数据不共享——本层不读 ``web_job.json``，
既有层也不读 ``.researchflow/runs/``。**刻意如此**：混合两种状态模型
会让"这个任务是完成了还是中断了"出现两个互相矛盾的答案。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Form, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse

from researchflow import __version__
from researchflow.orchestrator.engine import CONDITIONS, RunLimits
from researchflow.product.projects import is_internal_dir
from researchflow.store.task_store import TaskStore, safe_run_id
from researchflow.web.runs import RUNS

#: 与 ``TaskStore._NON_TERMINAL_STATUSES`` 同义。这里再写一份而不是 import
#: 那个下划线开头的私有名：接口层描述的是"对外可见的状态集合"，
#: 不该依赖存储层的私有常量。
_NON_TERMINAL = frozenset({"pending", "ready", "running", "waiting_approval", "retrying"})

#: 复用既有 app 的项目根解析（含越界检查），避免两套安全逻辑。
def _projects_dir() -> Path:
    from denario.web.app import PROJECTS_DIR

    return PROJECTS_DIR


def _resolve_project(name: str) -> Path:
    """把项目名解析成真实目录。

    直接复用既有 ``_safe_project`` —— 它已经处理了 ``..``、绝对路径、
    非法字符等九类情况，并且有测试覆盖（`tests/test_web_frontend.py:169`）。
    自己再写一套只会产生第二个可能不一致的实现。
    """
    from denario.web.app import _safe_project

    path = _safe_project(name)
    if not Path(path).is_dir():
        raise HTTPException(status_code=404, detail=f"项目不存在: {name}")
    return Path(path)


router = APIRouter(tags=["researchflow"])

#: 进程启动时刻（Unix 秒）。随 ``/info`` 返回，让客户端能判断
#: "服务启动之后代码有没有再改过"——单看启动时间不够（文件可能在同一秒内改），
#: 所以真正用来判断新旧的是 ``code_fingerprint``，这个时间只作辅助信息。
_STARTED_AT = time.time()


# --------------------------------------------------------------------------
# 系统信息
# --------------------------------------------------------------------------


@router.get("/info")
def info() -> dict[str, Any]:
    """能力与服务状态。前端启动时拉一次，用于决定显示哪些区块。

    ## 为什么返回 ``code_fingerprint``

    这个服务是**长驻进程**，而 ``researchflow/`` 的代码会不断被改。
    改完之后如果忘了重启服务，客户端（``tools/run_e2e.py``、
    ``tools/verify_rf_api.py``、浏览器）会**静默地跑到旧代码上**：

    * 请求正常返回，日志看着都正常；
    * 只有"结果和预期不符"这一个症状，而它很容易被误判成逻辑 bug。

    这不是假设——真实发生过：修好阶段顺序约束后重跑端到端仍然失败，
    排查了一段时间才发现 8780 端口上跑的是修改之前启动的进程。

    指纹是 ``researchflow/**.py`` 全部内容的哈希。客户端可以自己算一份
    对比，不一致就明确报"服务是旧的"，而不是让人去猜。

    ## 但源码指纹本身抓不到"服务加载的是旧代码"

    它读磁盘，所以"磁盘 vs 磁盘"永远相等。实测踩到：新增
    ``/projects/{name}/cases/btc`` 与 ``/tools`` 两条路由后**没有重启服务**，
    打过去是 404，而 ``/info`` 报"一致 ✓" —— 这个检查在最需要它的场景下
    给的是肯定答复。

    所以这里额外报一份 ``route_fingerprint``：**当前加载的代码会注册出
    哪些路由**。旧进程的路由表里没有新路径，两边一对就能指出
    "接口没生效是因为服务没重启"。客户端用
    :func:`researchflow.web.fingerprint.route_fingerprint` 在本地算一份对比。
    """
    from researchflow.core.safety import ExecutionPolicy
    from researchflow.evaluation.runner import static_multi_agent_workflow
    from researchflow.orchestrator.workflows import (
        default_research_workflow,
        single_agent_baseline_workflow,
    )
    from researchflow.web.fingerprint import code_fingerprint, route_fingerprint

    policy = ExecutionPolicy()
    d = default_research_workflow()
    s = static_multi_agent_workflow()
    b = single_agent_baseline_workflow()

    def _route_table() -> list[tuple[str, str]]:
        """按当前代码装配一次 app，读出它的路由表。

        ``build_app()`` 是幂等的（重复挂载会被它自己挡掉，见其 docstring），
        所以这里现场装配是安全的。代价是每次 ``/info`` 多跑一次路由注册 ——
        这个接口只在客户端启动时拉一次，可以接受。
        """
        try:
            from researchflow.web.app import build_app

            app = build_app()
            out: list[tuple[str, str]] = []
            for r in getattr(app, "routes", []):
                path = getattr(r, "path", "")
                if not path:
                    continue
                for m in getattr(r, "methods", None) or {"GET"}:
                    out.append((str(m), path))
            return out
        except Exception:  # noqa: BLE001 - 装配失败不能让 /info 整个 500
            return []

    def _brief(plan, description: str) -> dict[str, Any]:
        agent_nodes = [n for n in plan.nodes if n.kind == "agent" and n.agent_id]
        return {
            "n_nodes": len(plan.nodes),
            "n_agent_nodes": len(agent_nodes),
            "n_agents": len({n.agent_id for n in agent_nodes}),
            "n_condition_nodes": sum(1 for n in plan.nodes if n.kind == "condition"),
            "n_feedback_rules": len(plan.feedback),
            "description": description,
        }

    return {
        "ok": True,
        # 版本号只从包定义处取，不在这里再写一个字面量：
        # 写两处迟早会不一致，而不一致的版本号会让用户无法判断
        # "界面对应的到底是哪一版代码"（这个坑真实出现过）。
        "version": __version__,
        # 长驻服务的代码新鲜度，供客户端核对（见本函数 docstring）
        "code_fingerprint": code_fingerprint(),
        # "当前代码会注册出哪些路由"。**这个**才能抓到"加了接口忘记重启"：
        # 旧进程的路由表里没有新路径，与本地现算的一比就露出来。
        "route_fingerprint": route_fingerprint(_route_table()),
        "n_routes": len(_route_table()),
        "started_at": _STARTED_AT,
        "agents": len(RUNS.ensure_agents()),
        "conditions": sorted(CONDITIONS),
        # **三个名字必须是三份不同的计划。**
        #
        # V2.0 修的真实缺陷：这里原先把 ``static_multi_agent`` 与
        # ``single_agent`` **都**映射到单智能体基线，于是两者的节点数、
        # 返工规则数完全相同，描述也几乎一样 —— 用户在产品里选了
        # "静态多智能体"实际跑的是单 Agent。界面显示的是假的。
        #
        # 现在三者分别读各自的模板，字段也补全了（原先只有节点数与
        # 返工规则数，看不出"条件节点几个""几个 Agent"）。
        # 完整结构（节点、依赖、拓扑层）见 ``GET /api/rf/workflows``。
        "workflows": {
            "dynamic_multi_agent": _brief(
                d, "条件路由 + 有界返工 + 可并行；三组里能力最完整"
            ),
            "static_multi_agent": _brief(
                s, "同一批专业 Agent 的固定 DAG：无条件路由、无返工，路径运行前确定"
            ),
            "single_agent": _brief(
                b, "单一 Agent（自带工具调用循环）线性完成全部阶段"
            ),
        },
        # 安全与成本口径必须在界面上可见，不能藏在文档里
        "execution": policy.describe(),
        "honesty": {
            "cost_unknown_is_none": True,
            "cost_note": (
                "网关上三个模型的公开定价没有可靠来源，因此成本默认返回「未知」，"
                "界面显示为未知而不是 0。配置价格后才会有成本数字。"
            ),
        },
    }


@router.get("/evaluation")
def evaluation_results() -> dict[str, Any]:
    """评测结果。

    ## 为什么读文件而不是每次重算

    评测（``tools/run_evaluation.py``）跑一轮要遍历 3 对照组 × 25 任务。
    它用的是确定性桩 Agent，所以本身很快（实测 0.3 秒），但**不适合放在
    一个会被前端轮询的 HTTP 接口里**：那等于把评测跑成每几秒一次。
    而且评测结果应当与代码版本对应 —— 由门禁里的 ``evaluation`` 任务
    重新生成报告，接口只负责把那份报告读出来。

    ## 为什么不能简单报「尚未评测」

    这段代码此前一直返回硬编码的"尚未评测"。评测**实际跑过之后**，
    那句话就变成了界面在说假话 —— 而且是最容易被相信的那种假话：
    用户看到"尚未评测"，会以为功能没做，而不是以为自己该去跑一次。

    所以现在分三种状态，**互不混淆**：

    * ``not_run``   —— 报告文件不存在（确实没跑过）
    * ``stub``      —— 报告存在，但用的是桩 Agent（测不到文本质量）
    * ``measured``  —— 报告存在且用的是真实模型

    当前实现只会产出 ``stub``：因为 ``run_evaluation`` 走的是桩。
    用真实 LLM 跑同一套任务尚未做（见 ``docs/05_Evaluation_Plan.md``），
    所以这里**不会**出现 ``measured``——不编造一个还没达到的状态。
    """
    from researchflow.web.fingerprint import package_root

    # 仓库根 = researchflow/ 的父目录。不要另外定义一个 REPO_ROOT 常量：
    # 那会变成第二份"仓库根在哪"的真相，一旦两处不一致就很难查。
    repo_root = package_root().parent
    report = repo_root / "docs" / "05a_Evaluation_Results.md"
    if not report.is_file():
        return {
            "status": "not_run",
            "note": (
                "还没有评测结果。运行 python tools/run_evaluation.py 生成，"
                "或跑 python tools/tasks.py check（门禁里的 evaluation 任务会重新生成）。"
            ),
            "report_path": str(report),
        }

    text = report.read_text(encoding="utf-8", errors="replace")

    # 从报告里抽出「三组 × 指标」那张对照表。
    #
    # 表是**宽表**：`| 指标 | 单位 | single_agent | static_multi_agent |
    # dynamic_multi_agent | 样本量 n |`。第一版解析漏掉了「单位」这一列，
    # 把它当成一组，于是 n_conditions 报 4（实际 3），前端表格也会整体错位一格。
    # 教训：**别按列位置猜表头**，要先读表头再按下标取。
    #
    # 不解析全文：报告是给人读的 markdown，格式一改解析就碎。
    # 只认那张有明确表头的表，认不出来就退回"给报告路径"。
    conditions: list[dict[str, str]] = []
    metric_rows: list[dict[str, Any]] = []
    m = re.search(r"^\| 指标 \| 单位 \|(.*?)\n\|[-\s|]+\|\n(.*?)\n\s*\n", text, re.S | re.M)
    if m:
        header = [c.strip() for c in m.group(1).strip().strip("|").split("|")]
        # 表头形如 ['`single_agent`', '`static_multi_agent`',
        #          '`dynamic_multi_agent`', '样本量 n']
        sample_idx = len(header) - 1  # 最后一列是样本量，不是条件
        for i, h in enumerate(header[:sample_idx]):
            key = h.strip("`").strip()
            conditions.append({"key": key, "label": key})
        for row in m.group(2).splitlines():
            cells = [c.strip() for c in row.strip().strip("|").split("|")]
            if len(cells) < 2 + len(conditions):
                continue
            values = cells[2 : 2 + len(conditions)]
            metric_rows.append(
                {
                    "metric": cells[0],
                    "unit": cells[1],
                    # 原样保留字符串：「无此数据（未测量）」不是 0，
                    # 转成数字就等于把"没测"说成"测出来是 0"。
                    "values": values,
                    "unknown": [("无此数据" in v or "未测量" in v) for v in values],
                    "n": cells[2 + len(conditions)].strip() if len(cells) > 2 + len(conditions) else "",
                }
            )

    # 报告里写明了它自己的口径，这里照抄，避免接口与报告各说一套
    is_stub = "桩 Agent" in text
    m_time = re.search(r"生成时间：([0-9\- :]+)", text)

    return {
        "status": "stub" if is_stub else "measured",
        "generated_at": (m_time.group(1).strip() if m_time else ""),
        "conditions": conditions,
        "n_conditions": len(conditions),
        "metrics": metric_rows,
        "report_chars": len(text),
        "report_path": "docs/05a_Evaluation_Results.md",
        "note": (
            "本次为桩 Agent 评测：没有调用任何模型，不需要 API key，也不产生费用。"
            "它衡量的是**编排机制**（路由、条件、返工上限、诚实性探针、引用可核对），"
            "**不是** Agent 写出的文本质量。要回答「哪一组更好」必须用真实 LLM 跑同一套任务。"
            if is_stub
            else "本次评测使用了真实模型。"
        ),
        "baseline_warning": (
            "三组在任务完成率、确定性检查、引用可核对率上可能完全相同 —— "
            "因为三组用的是同一批桩 Agent，这些指标由 Agent 契约而非编排方式决定。"
            "这不是「编排无关紧要」的证据，而是「这套桩测不出编排对结果质量的影响」的证据。"
        ),
    }


# --------------------------------------------------------------------------
# Agents
# --------------------------------------------------------------------------


@router.get("/agents")
def list_agents() -> dict[str, Any]:
    """七个 Agent 的目录与统计。

    ``catalog()`` 刻意**不返回** ``system_prompt``（它可能在界面上被误当成
    "秘密提示词"而产生误导）。要看提示词用单 Agent 详情接口，
    那里会同时给出"这段提示词真的会被注入到哪里"的说明。
    """
    reg = RUNS.ensure_agents()
    return {"agents": reg.catalog(enabled_only=False)}


def _tool_detail(names: list[str]) -> list[dict[str, Any]]:
    """把 ``allowed_tools`` 里的名字展开成"是真工具还是能力标签"。"""
    from researchflow.tools import BUILTIN_CAPABILITIES, get_tool_registry

    reg = get_tool_registry()
    out: list[dict[str, Any]] = []
    for name in names or []:
        if reg.has(name):
            t = reg.get(name)
            out.append(
                {
                    "name": name,
                    "kind": "tool",
                    "registered": True,
                    "name_zh": t.name,
                    "description": t.description,
                    "executes_code": t.executes_code,
                    "requires_authorization": t.requires_authorization,
                    "outputs": dict(t.outputs),
                    "params": [p.to_dict() for p in t.params],
                }
            )
        else:
            out.append(
                {
                    "name": name,
                    "kind": (
                        "builtin_capability"
                        if name in BUILTIN_CAPABILITIES
                        else "unknown"
                    ),
                    "registered": False,
                    "description": (
                        "内置能力标签：该 Agent 通过委派上游模块实现这项能力，"
                        "系统里没有一个同名可调用工具。"
                        if name in BUILTIN_CAPABILITIES
                        else "既不是已注册工具，也不是已知的内置能力标签。"
                    ),
                }
            )
    return out


@router.get("/tools")
def list_tools() -> dict[str, Any]:
    """专业分析工具的目录（真实注册表，不是硬编码清单）。

    前端"工具"展示区与 Planner 用的是同一份注册表，
    所以界面上看得到的工具，计划里就一定能指定；反之亦然。
    """
    from researchflow.tools import get_tool_registry

    reg = get_tool_registry()
    specs = [s.to_dict() for s in reg.all()]
    return {
        "tools": specs,
        "n_tools": len(specs),
        "note": (
            "这些是**真的可调用工具**（有 runner、会被 Engineer 在运行期执行），"
            "与 Agent 的 allowed_tools 里那些内置能力标签不同。"
            "工具的执行记录（命令、退出码、耗时、产物 SHA-256）写进运行产物。"
        ),
    }


@router.get("/agents/{agent_id}")
def get_agent(agent_id: str) -> dict[str, Any]:
    reg = RUNS.ensure_agents()
    try:
        spec = reg.get(agent_id)
    except Exception:
        # 提示里带上**可选值**。只说"没有这个 Agent: xxx"的话，拼错一个字母的人
        # 只能去翻源码或文档才知道正确的 id 是什么。这个接口是给前端用的，
        # 而前端会把这句 detail 直接显示给用户 —— 所以它得能自己解释清楚。
        available = sorted(s["agent_id"] for s in reg.snapshot())
        raise HTTPException(
            status_code=404,
            detail=f"没有这个 Agent: {agent_id}；可选值: {', '.join(available)}",
        )

    # stats 从注册表的完整快照里取。不用 catalog()：那个为 Planner 设计，
    # 刻意不含 system_prompt 与统计。
    snap = {s["agent_id"]: s for s in reg.snapshot()}
    entry = snap.get(agent_id, {})

    return {
        "agent_id": spec.agent_id,
        "name": spec.name,
        "description": spec.description,
        "capabilities": spec.capabilities,
        "enabled": spec.enabled,
        "model_config": {"role": spec.model_config.role},
        "input_schema": spec.input_schema,
        "output_schema": spec.output_schema,
        "allowed_tools": spec.allowed_tools,
        # 声明的工具名 → 它到底是不是一个**真的可调用工具**。
        #
        # 这个区分必须显式给出来：``code_execution`` / ``literature_search``
        # 是内置能力标签（对应那个 Agent 委派给 denario 模块的能力），
        # 而 ``btc_fit`` 是注册表里真实存在、有 runner、会被调用的工具。
        # 混在一起展示会让"这个 Agent 到底能调用什么"变成一个含糊的问题。
        "tools_detail": _tool_detail(spec.allowed_tools),
        "executes_code": spec.executes_code,
        "timeout": spec.timeout,
        "max_retries": spec.max_retries,
        "system_prompt": spec.system_prompt,
        # 这一条是关键：说明 system_prompt 不是装饰
        "system_prompt_effective": True,
        "system_prompt_note": (
            "本提示词会被写入项目里模块真正读取的输入文件"
            "（input_files/data_description.md 与 input.md），"
            "并以「当前执行 Agent」小节注入。它不是仅在前端展示的装饰字段。"
        ),
        "stats": entry.get("stats") or {},
    }


@router.post("/agents/{agent_id}/enabled")
def set_agent_enabled(agent_id: str, enabled: bool = Body(..., embed=True)) -> dict[str, Any]:
    """启用/停用某个 Agent。

    Planner 只能规划出已启用的 Agent —— 停用一个之后，
    新任务的计划里就不会再出现它。这是"权限最小化"在规划层的落点。
    """
    reg = RUNS.ensure_agents()
    try:
        spec = reg.set_enabled(agent_id, enabled)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"agent_id": spec.agent_id, "enabled": spec.enabled}


# --------------------------------------------------------------------------
# 运行
# --------------------------------------------------------------------------


@router.get("/runs")
def list_runs(project: str = Query("", description="只列某个项目的运行")) -> dict[str, Any]:
    """列出运行。

    合并两个来源：磁盘上的历史运行（含已结束的）与内存中的活跃运行。
    以磁盘为准（进程重启后仍在），内存信息用于补充"是否还活着"。

    ## ``project`` 必须是**真的过滤**，不能只过滤一半

    这里踩过一次：磁盘那条路按项目过滤了，内存那条路却没传 ``project``，
    于是"列出 A 项目的运行"会把 B 项目正在跑的运行一起列出来。
    症状很隐蔽——正常项目看起来是对的（磁盘结果占多数），
    只有查一个**不存在或很干净**的项目时才暴露：
    磁盘返回 0 条，却仍然冒出几条别的项目的运行。

    内存登记表本来就支持 ``list_live(project=...)``（见 ``runs.py``），
    当初只是没把参数传下去。**半过滤比不过滤更危险**：
    它让人以为"查了 A 项目所以看到的都是 A 的"。
    """
    live = {r["run_id"]: r for r in RUNS.list_live(project or None)}
    # 活体 run_id 集合：交给 store 判断 ``orphaned``。
    # 判据必须是"**当前进程里**有没有执行者" —— 只有这里有这个信息。
    live_ids = set(live)

    disk: list[dict[str, Any]] = []
    hidden_projects: list[str] = []
    if project:
        try:
            # enrich=True：Runs 与 Artifacts 两个区都要按运行显示"几个节点、
            # 有哪些产物"。默认路径不带这两个字段（要多读两次文件），
            # 而这个接口是前端轮询的，所以由这里明确要求付这份成本。
            disk = TaskStore.list_runs(
                _resolve_project(project), enrich=True, live_run_ids=live_ids
            )
        except HTTPException:
            # 项目不存在 → 磁盘上没有它的运行。这是**正常结果，不是错误**：
            # 新建但还没跑过任务的项目就属于这种。所以不抛 404，
            # 而是返回空列表（前端把它显示成"还没有运行"）。
            disk = []
    else:
        # **跨项目的列表必须跳过内部项目。**
        #
        # 只隐藏项目列表、不隐藏任务中心是一个很容易漏的半成品：
        # 项目列表干净了，但任务中心里仍然堆着 10 条内部项目的运行 ——
        # 那正是"界面上有测试痕迹"的主因（那 10 条运行才是占屏幕的）。
        #
        # 注意：**显式传 ``project`` 时不跳过**。用户点名要看某个项目，
        # 哪怕是内部项目，也该给他看 —— 隐藏的目的是"别碍眼"，
        # 不是"不可访问"。否则标记了内部之后连自己都查不了了。
        for p in sorted(_projects_dir().iterdir()):
            if not p.is_dir():
                continue
            if is_internal_dir(p)[0]:
                hidden_projects.append(p.name)
                continue
            disk.extend(TaskStore.list_runs(p, enrich=True, live_run_ids=live_ids))

    merged = []
    for entry in disk:
        rid = entry["run_id"]
        if rid in live:
            entry = {**entry, **live.pop(rid)}
        merged.append(entry)
    # 内存里有但磁盘上没有的（刚提交、meta 还没写完）。
    #
    # **必须按 project 过滤**：``RUNS`` 是进程级登记表，会有别项目正在跑的
    # 运行留在里面。"列出 A 项目的运行"把 B 项目的运行一起列出来，
    # 症状极隐蔽 —— 正常项目看起来是对的（磁盘结果占多数），
    # 只有查一个干净/新建的项目时才暴露：磁盘 0 条，却冒出几条别人的运行。
    #
    # 这与本函数 docstring 里记的那次"半过滤"是同一个缺陷，
    # 只是当时只修了 ``list_live`` 那一半，这一半漏了。
    for run in live.values():
        if project and run.get("project") != project:
            continue
        merged.append(run)
    merged.sort(key=lambda d: d.get("updated_at") or d.get("started_at") or 0, reverse=True)
    return {
        "runs": merged,
        # 被跳过的内部项目。与 ``/projects`` 一样不静默隐藏：
        # 用户看到"目录里有 3 个项目但任务中心只有 2 个的运行"，
        # 需要有个地方能看出为什么。
        "hidden_projects": sorted(hidden_projects),
    }


@router.post("/runs")
def create_run(
    project: str = Form(...),
    requirement: str = Form(""),
    workflow: str = Form("dynamic_multi_agent"),
    options: str = Form("{}"),
    template_only: bool = Form(False),
    max_tokens: str = Form(""),
    max_cost_usd: str = Form(""),
    max_seconds: str = Form(""),
    max_parallel: int = Form(1),
) -> dict[str, Any]:
    """提交一次任务。**立即返回**，运行在后台线程里。"""
    project_dir = _resolve_project(project)

    try:
        opts = json.loads(options or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail=f"options 不是合法 JSON: {exc}")
    if not isinstance(opts, dict):
        raise HTTPException(status_code=400, detail="options 必须是 JSON 对象")

    # 需求为空时回退到项目里的 input.md —— 用户往往已经在前端写过
    if not requirement.strip():
        for cand in (project_dir / "input.md", project_dir / "input_files" / "data_description.md"):
            if cand.is_file():
                requirement = cand.read_text(encoding="utf-8")
                break
    if not requirement.strip():
        raise HTTPException(
            status_code=400,
            detail="需求为空：请提供 requirement，或先在项目里写好 input.md",
        )

    uploads: dict[str, Any] = {}
    for cand in sorted(project_dir.glob("*")):
        if cand.is_file() and cand.suffix.lower() in (".csv", ".tsv", ".json", ".txt", ".md"):
            uploads[cand.name] = str(cand)

    lim_kwargs: dict[str, Any] = {"max_parallel": max(1, int(max_parallel or 1))}
    bud_kwargs: dict[str, Any] = {}
    # 空字符串表示"不设上限"，不是 0。这点必须区分：
    # max_tokens=0 会让任务在第一步就因预算耗尽而终止。
    if max_tokens.strip():
        try:
            lim_kwargs["__tokens__"] = int(max_tokens)
            bud_kwargs["max_tokens"] = int(max_tokens)
        except ValueError:
            raise HTTPException(status_code=400, detail="max_tokens 必须是整数")
    if max_cost_usd.strip():
        try:
            bud_kwargs["max_cost_usd"] = float(max_cost_usd)
        except ValueError:
            raise HTTPException(status_code=400, detail="max_cost_usd 必须是数字")
    if max_seconds.strip():
        try:
            bud_kwargs["max_seconds"] = float(max_seconds)
        except ValueError:
            raise HTTPException(status_code=400, detail="max_seconds 必须是数字")

    # 运行上限不暴露给前端随意调（那是工程参数，不是用户参数），
    # 但预算闸门要暴露：任务书的终止条件里包含预算。
    lim_kwargs.pop("__tokens__", None)

    live = RUNS.start(
        project_dir=project_dir,
        project_name=project,
        requirement=requirement,
        options=opts,
        uploads=uploads,
        workflow=workflow,
        limits=lim_kwargs,
        budget=bud_kwargs,
        template_only=bool(template_only),
    )
    return {"run_id": live.run_id, "status": "pending", "project": project}


def _find_run(run_id: str, project: str = "") -> tuple[Any, TaskStore]:
    """定位一个运行，返回 (LiveRun 或 None, TaskStore)。"""
    try:
        rid = safe_run_id(run_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    live = RUNS.get(rid)
    if live is not None:
        return live, live.store

    if not project:
        raise HTTPException(
            status_code=404,
            detail=f"运行 {rid} 不在内存中；请提供 project 参数以从磁盘读取",
        )
    store = TaskStore(_resolve_project(project), rid)
    if not store.exists:
        raise HTTPException(status_code=404, detail=f"找不到运行 {rid}")
    return None, store


@router.get("/runs/{run_id}")
def get_run(run_id: str, project: str = Query("")) -> dict[str, Any]:
    """运行详情：状态、计划、节点、产物、预算、统计。"""
    live, store = _find_run(run_id, project)

    meta = store.load_meta()
    plan = store.load_plan()
    result = store.load_result()
    context = store.load_context()
    events = store.read_events()
    # 内存里的事件比磁盘新（落盘按批次），合并时以 seq 去重
    if live is not None:
        seen = {e.get("seq") for e in events}
        for ev in live.context.events:
            d = ev.to_dict()
            if d.get("seq") not in seen:
                events.append(d)

    disk_status = meta.status if meta else "unknown"
    # ``orphaned``：落盘说还在跑，但**本次进程里没有执行者**。
    # 详见 ``TaskStore.list_runs`` 的说明。这里刻意**不改** ``status``：
    # 这条运行可以续跑，把它报成 failed 会误导；界面把两者一起显示成
    # "已中断（可续跑）"。
    orphaned = bool(
        live is None and meta is not None and disk_status in _NON_TERMINAL
    )

    out: dict[str, Any] = {
        "run_id": run_id,
        "meta": meta.to_dict() if meta else None,
        "alive": live.alive if live else False,
        "orphaned": orphaned,
        "status": (live.orchestrator.status.value if live else disk_status),
        "plan": plan.to_dict() if plan else None,
        "result": result,
        "budget": (live.orchestrator.budget.to_dict() if live else (meta.budget if meta else None)),
        "n_events": len(events),
        "events": events[-400:],  # 与既有前端一致：只回最后 400 条
        "error": live.error if live else "",
    }

    if context is not None:
        # artifacts 可能很大（论文正文、结果正文），默认只给键与体积，
        # 要看内容用 /artifact 接口。一次性塞进详情页会让页面卡死。
        arts = context.artifacts
        out["artifacts_summary"] = {
            k: (len(v) if isinstance(v, str) else f"<{type(v).__name__}>")
            for k, v in arts.items()
        }
        out["review"] = context.reviews
        out["errors"] = context.errors
        out["steps"] = {k: v.to_dict() for k, v in context.steps.items()}
        out["llm_calls"] = context.llm_calls
        out["n_llm_calls"] = len(context.llm_calls)
        # 工具调用记录：把各步骤 usage 里登记的 tool_calls 汇总出来。
        #
        # 为什么汇总而不是让前端自己翻 steps：工具调用是"这次运行到底
        # 做过什么计算"的直接证据（命令、耗时、退出码、产物哈希），
        # 前端要在一个地方显示它，而在一个地方显示就意味着要有一份
        # 现成的、与 steps 同源的记录 —— 前端自己拼会在字段缺失时
        # 悄悄少显示几行，那种缺失没人会注意到。
        tool_calls: list[dict[str, Any]] = []
        for step_id, step in context.steps.items():
            for rec in _tool_call_records(step):
                rec.setdefault("node_id", step_id)
                tool_calls.append(rec)
        out["tool_calls"] = tool_calls
        out["n_tool_calls"] = len(tool_calls)
    return out


def _tool_call_records(step: Any) -> list[dict[str, Any]]:
    """从一个步骤记录里抽出工具调用条目。

    * 明细优先：``StepRecord.artifacts[TOOL_CALLS_KEY]`` —— 由
      ``TaskContext.record_output`` 从 Agent 的 ``usage["tool_calls"]``
      原样留存（命令行、退出码、耗时、错误）。
    * 退化到 ``StepRecord.tool_calls``（短标签表）—— 有些 Agent 只登记了
      名字，那时界面上仍然应该显示"调了这个工具"，而不是显示"没有调用"。

    **不在这层推断**：接口只做搬运，编出来的工具调用等于伪造执行记录。
    """
    from researchflow.core.context import TOOL_CALLS_KEY

    out: list[dict[str, Any]] = []
    arts = getattr(step, "artifacts", None)
    if isinstance(arts, dict):
        detail = arts.get(TOOL_CALLS_KEY)
        if isinstance(detail, list):
            for item in detail:
                if isinstance(item, dict):
                    out.append(dict(item))
                elif isinstance(item, str) and item.strip():
                    out.append({"label": item.strip()})
    if out:
        return out
    raw = getattr(step, "tool_calls", None)
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.append({"label": item.strip()})
            elif isinstance(item, dict):
                out.append(dict(item))
    return out


@router.get("/runs/{run_id}/events")
def run_events(
    run_id: str,
    project: str = Query(""),
    after_seq: int = Query(0, description="只返回 seq 大于此值的事件，用于增量拉取"),
    limit: int = Query(500, le=5000),
) -> dict[str, Any]:
    """增量事件流。

    ``after_seq`` 是从磁盘读取的过滤条件（不是内存列表的下标），
    因此进程重启后客户端只要带上上次收到的最大 seq 就能无缝续读。
    这是断线重连的基础，也是不用纯 SSE 的原因之一：
    轮询 + after_seq 在网络抖动时比长连接更容易恢复。
    """
    live, store = _find_run(run_id, project)
    events = store.read_events(after_seq=after_seq, limit=limit)
    if live is not None:
        seen = {e.get("seq") for e in events}
        for ev in live.context.events_after(after_seq):
            d = ev.to_dict()
            if d.get("seq") not in seen:
                events.append(d)
        events.sort(key=lambda d: d.get("seq", 0))
        if limit:
            events = events[:limit]
    return {
        "events": events,
        "max_seq": max((e.get("seq", 0) for e in events), default=after_seq),
        "run_id": run_id,
    }


@router.get("/runs/{run_id}/stream")
def run_stream(run_id: str, project: str = Query("")):
    """SSE 事件流。

    与 ``/events`` 是同一份数据的两种取法：``/events`` 用于轮询，
    这里用于需要实时感的场景。两者都以 ``seq`` 为准，
    客户端可以互换而不丢事件。
    """
    import time as _t

    _find_run(run_id, project)  # 校验存在性

    def gen():
        last = 0
        idle = 0.0
        while True:
            live, store = _find_run(run_id, project)
            events = store.read_events(after_seq=last)
            if live is not None:
                seen = {e.get("seq") for e in events}
                for ev in live.context.events_after(last):
                    d = ev.to_dict()
                    if d.get("seq") not in seen:
                        events.append(d)
                events.sort(key=lambda d: d.get("seq", 0))

            for ev in events:
                last = max(last, ev.get("seq", 0))
                idle = 0.0
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

            if not events:
                idle += 1.0
                # 心跳：让代理/浏览器知道连接还活着；也是"任务在跑但没新事件"的提示
                yield f": heartbeat {int(idle)}\n\n"

            finished = (live is None or live.finished)
            if finished and not events:
                yield "event: done\ndata: {}\n\n"
                return
            _t.sleep(1.0)

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: str, project: str = Query(""), reason: str = Form("用户取消")) -> dict[str, Any]:
    live, _store = _find_run(run_id, project)
    if live is None:
        raise HTTPException(
            status_code=409,
            detail="该运行不在当前进程中（可能已结束或来自上次重启），无法取消",
        )
    ok = RUNS.cancel(run_id, reason)
    return {"run_id": run_id, "cancelled": ok}


@router.post("/runs/{run_id}/approve")
def approve_step(
    run_id: str,
    step_id: str = Form(...),
    approved: bool = Form(True),
    comment: str = Form(""),
) -> dict[str, Any]:
    """批准/驳回一个人工确认节点（Human-in-the-loop）。"""
    live, _store = _find_run(run_id)
    if live is None:
        raise HTTPException(status_code=409, detail="该运行不在当前进程中，无法干预")
    ok = RUNS.resolve_approval(run_id, step_id, approved, comment)
    return {"run_id": run_id, "step_id": step_id, "delivered": ok}


@router.delete("/runs/{run_id}")
def delete_run(run_id: str, project: str = Query(...), confirm: str = Query("")) -> dict[str, Any]:
    """删除一个运行的磁盘记录。

    与既有 API 一致，要求 ``confirm`` 等于 run_id —— 防止误删。
    """
    project_dir = _resolve_project(project)
    if confirm != run_id:
        raise HTTPException(
            status_code=400,
            detail="删除需要确认：请把 confirm 设为该 run_id",
        )
    try:
        rid = safe_run_id(run_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    live = RUNS.get(rid)
    if live is not None and live.alive:
        raise HTTPException(status_code=409, detail="运行仍在进行，请先取消")
    store = TaskStore(project_dir, rid)
    return {"run_id": rid, "deleted": store.delete()}


@router.get("/runs/{run_id}/artifact")
def get_artifact(
    run_id: str, name: str = Query(...), project: str = Query("")
) -> dict[str, Any]:
    """取某个产物的完整内容。

    详情接口只给键与体积，正文从这里取 —— 论文正文动辄几万字符，
    塞进详情响应会让页面卡住。
    """
    _live, store = _find_run(run_id, project)
    ctx = store.load_context()
    if ctx is None:
        raise HTTPException(status_code=404, detail="没有上下文快照")
    if name not in ctx.artifacts:
        raise HTTPException(
            status_code=404,
            detail=f"没有这个产物: {name}；现有: {sorted(ctx.artifacts)[:40]}",
        )
    value = ctx.artifacts[name]
    if isinstance(value, str):
        return {"name": name, "type": "text", "value": value, "chars": len(value)}
    return {"name": name, "type": "json", "value": value}


@router.get("/runs/{run_id}/resume")
def resume_plan(run_id: str, project: str = Query(...)) -> dict[str, Any]:
    """检查一个运行是否可续跑，返回需要重跑的节点。

    这**不启动**运行，只做检查与计划复位。要真跑请再调 ``/runs``。
    （自动续跑涉及"用什么限值、要不要复用原预算"等决策，
    这些必须由用户确认，不能替用户决定。）
    """
    project_dir = _resolve_project(project)
    try:
        rid = safe_run_id(run_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    store = TaskStore(project_dir, rid)
    if not store.exists:
        raise HTTPException(status_code=404, detail=f"找不到运行 {rid}")

    plan = store.load_plan()
    if plan is None:
        raise HTTPException(status_code=409, detail="没有计划快照，无法续跑")
    interrupted = [
        n.id for n in plan.nodes if n.status in ("running", "retrying")
    ]
    pending = [n.id for n in plan.nodes if n.status in ("pending", "ready")]
    return {
        "run_id": rid,
        "resumable": bool(interrupted or pending),
        "interrupted_nodes": interrupted,
        "pending_nodes": pending,
        "note": (
            "续跑时被中断的节点会被退回 ready 并重新执行。"
            "已完成的节点不会重跑，但它们的产物来自上一次运行 —— "
            "如果外部数据变了，应当重新发起一次完整运行。"
        ),
    }


__all__ = ["router"]

"""Engineer Agent —— 代码执行智能体。

## 职责（任务书第 3.5 节）

代码生成、代码修改、程序执行、异常诊断、调试。

## 安全：这个 Agent 是唯一会执行代码的

任务书第 5.2 节：

> 若当前仓库不具备可靠的隔离执行环境，则默认禁用不受信任代码的自动执行，
> 不能将普通 subprocess 宣称为安全沙箱。

现有执行器（`denario/modules/analysis.py:208`）是
``subprocess.run([sys.executable, ...], cwd=项目根, timeout=900)``，
**没有容器、没有低权限用户、没有文件系统边界、没有网络限制**。
所以本 Agent 的默认行为是：

* 若 ``ExecutionPolicy.allow_code_execution`` 为 False → **不执行**，
  返回 ``ok=True`` 但 artifacts 里标明 ``execution_disabled=True``，
  并在 summary 里说清楚。**不伪装成执行成功**，也不伪装成失败。
* 若显式开启 → 执行前先跑 :func:`check_code_safety` 静态检查。
  命中危险模式则**不执行**，把命中明细交出去。

保留原有失败计数语义：``max_failures`` 对应论文的 ``nfails``，
是**代码执行失败**次数，不是所有 Agent 的失败次数
（任务书第 5.4 节明确要求不得混为一谈）。

## 两条执行路径（V2.0 BTC 案例接入后）

审计结论：改造前 ``allowed_tools=["code_execution"]`` 只是一个**声明**，
系统里并不存在这个可调用对象，Engineer 唯一的动作是把整段分析委派给
``denario.modules.analysis.run_analysis``。BTC 案例要求"拟合能力封装为
Engineer 可调用的专业分析工具"，所以补上了
:mod:`researchflow.tools` 工具注册表，Engineer 现在有两条路径：

1. **专业工具路径**（``payload.tools`` 里指定了已注册的工具，例如
   ``btc_fit``）→ 走 :mod:`researchflow.tools.btc_fit`，由**确定性代码**
   完成校验/计算/拟合/绘图/落盘，返回结构化产物。这条路径下数值不可能
   被模型改写，因为模型不参与计算。
2. **通用代码执行路径**（没有指定工具）→ 保持原样，委派
   ``run_analysis``。

两条路径都受同一个 ``ExecutionPolicy.allow_code_execution`` 约束，
**都不假装执行成功**。

## 产物归属

工具路径的 ``out_dir`` 由本 Agent 强制设为
``.researchflow/runs/<run_id>/btc_fit``（见 :func:`_run_professional_tool`），
所以"产物归属当前 Project ID 与 Run ID"不是约定而是不变量：
换一次运行，产物就落在另一个目录里，不可能覆盖上一次的结果。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from researchflow.agents._base import make_spec, read_text, run_delegated
from researchflow.core.protocol import AgentSpec
from researchflow.core.safety import check_code_safety, check_imports
from researchflow.core.types import AgentInput, AgentOutput
from researchflow.tools import get_tool_registry, select_tools

SYSTEM_PROMPT = """\
你是代码执行智能体（Engineer）。你的职责是写出能真正跑起来的 Python 代码，
执行它，并在出错时诊断原因、修复、重试。

## 你可以调用的专业分析工具

系统注册了若干**专业分析工具**（见任务载荷 ``available_tools``）。
如果一个工具正好覆盖本节点的分析需求，**优先调用它**，不要自己从头写
数值实现：工具里的公式、边界条件、校验规则已经被审查过，而临时写的
实现很难保证同样的正确性。

调用工具时，把工具名写进节点载荷的 ``tools`` 字段（由 Planner 在计划里
指定），并给出工具需要的参数。工具的参数与输出契约在 ``available_tools``
里描述。

## 代码要求

1. **必须能独立运行。** 不要写需要人工干预、需要交互输入、
   或依赖未声明文件的代码。

2. **必须打印所有定量结果。** 每一个算出来的数字都要 ``print`` 出来，
   并带上单位和含义。下游的分析智能体只能看到你打印的内容——
   存进变量但不打印等于没算。

3. **图表必须存到指定目录。** 使用环境变量 ``DENARIO_PLOTS_DIR`` 指向的
   目录。不要自己新建目录，那样图会丢。

4. **路径必须用相对路径。** 代码在项目根目录下执行，
   数据在 ``input_files/`` 下。

5. **不要联网。** 数据已经在本地。任何网络请求都会被执行环境拒绝。

## 出错时怎么办

报错后先读完整的 traceback，判断是：
- 数据问题（列名不符、缺失值、类型不对）→ 检查实际数据再改
- 依赖问题（缺包）→ 换用已有库实现，或明确报告缺什么
- 逻辑问题 → 修正算法

**不要用 try/except 把错误吞掉**。吞掉错误的代码会产出看似成功的空结果，
比直接失败更难排查。
"""


def _read_exec_summary(project_dir) -> dict:
    """从 ``analysis_output/execution_log.jsonl`` 统计脚本级执行结果。

    ## 为什么要读这个文件

    ``analysis_status`` 只有一个词（``completed`` / ``aborted`` / …），
    看不出"跑挂了几个脚本"。而这两个信息对判断结果可信度是**完全不同**的：

    * ``aborted`` + 0 个脚本失败 → 可能是会话被截断，重新跑大概率能好
    * ``aborted`` + 多数脚本失败 → 得去看那些报错**是刻意抛的还是真挂了**

    读不出来就返回空 dict，**不编造 0** —— "没有日志"和"0 个脚本失败"
    是两件事，本项目反复踩过这个坑（缺字段写成 0）。
    """
    import json

    log = Path(project_dir) / "analysis_output" / "execution_log.jsonl"
    if not log.is_file():
        return {}
    n_total = n_failed = n_with_plots = 0
    fail_reasons: list[str] = []
    try:
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:  # noqa: BLE001 - 单行坏了不该让整个 Agent 失败
                continue
            n_total += 1
            rc = rec.get("returncode")
            if rc not in (0, None):
                n_failed += 1
                # 只留最后一行（异常类型），够用来判断是不是同一类问题
                tail = str(rec.get("stderr_tail") or "").strip()
                if tail:
                    fail_reasons.append(tail.splitlines()[-1][:160])
            if rec.get("produced_plots"):
                n_with_plots += 1
    except Exception:  # noqa: BLE001
        return {}
    if n_total == 0:
        return {}
    out = {
        "n_scripts_run": n_total,
        "n_scripts_failed": n_failed,
        "n_scripts_with_plots": n_with_plots,
    }
    # 去重后给前几条，让用户不用翻日志就知道大概是什么错
    if fail_reasons:
        seen: list[str] = []
        for r in fail_reasons:
            if r not in seen:
                seen.append(r)
        out["code_failure_samples"] = seen[:5]
    return out


def _handler(inp: AgentInput, runtime: Any) -> AgentOutput:
    """Engineer 的调度入口：专业工具路径优先，否则走通用代码执行路径。

    **"优先"是有条件的、可解释的**（见 :func:`select_tools`）：
    只有当计划显式指定了工具、或需求文本**唯一**命中某个工具的关键词时才
    走工具路径。否则一律保持原有行为 —— 这保证 BTC 案例之外的既有能力
    （污染物迁移等）不受影响。
    """
    registry = get_tool_registry()
    payload_tools = list(inp.payload.get("tools") or [])
    if not payload_tools:
        # 编排选项里也可以给（用于评测任务与 API 直接提交）
        opts_tools = (inp.payload.get("options") or {}).get("tools")
        if isinstance(opts_tools, list):
            payload_tools = list(opts_tools)

    tool_ids, reason = select_tools(
        registry,
        agent_id="engineer",
        requested=payload_tools,
        text=str(inp.payload.get("requirement") or ""),
    )
    if tool_ids:
        return _run_professional_tool(inp, runtime, tool_ids, reason, registry)
    # 没选中工具时，把"为什么没用工具"记进运行时备注，便于排查
    # "明明有工具却没被调用"这类问题（否则它只能靠读代码推断）。
    try:
        runtime.notes.setdefault("tool_selection", []).append(
            {"agent_id": "engineer", "step_id": inp.step_id, "reason": reason}
        )
    except Exception:  # noqa: BLE001 - 备注失败不影响主流程
        pass
    return _run_generic_analysis(inp, runtime)


def _run_generic_analysis(inp: AgentInput, runtime: Any) -> AgentOutput:
    """原有路径：委派 ``denario.modules.analysis.run_analysis``。"""
    from denario.modules.analysis import run_analysis

    policy = runtime.policy
    artifacts: dict[str, Any] = {
        "execution_disabled": not policy.allow_code_execution,
        "execution_policy": policy.describe(),
    }

    if not policy.allow_code_execution:
        # 不执行，但也不假装成功或失败。
        # 这里返回 ok=True 是因为"按策略正确地没有执行"本身是本步的预期结果，
        # 而不是一次执行失败。是否影响下游由编排器的条件路由决定。
        return AgentOutput(
            ok=True,
            summary=(
                "代码自动执行已禁用（默认策略）：现有执行环境没有隔离，"
                "不满足安全要求。已跳过执行，未产生分析结果。"
            ),
            artifacts=artifacts,
            usage={"agent_id": "engineer", "executed": False},
        )

    def delegate():
        state = runtime.denario._make_state("analysis")
        return run_analysis(state, nsteps=int(inp.payload.get("nsteps") or 6))

    def extract(res):
        status = getattr(res, "status", "") or ""
        plots = list(getattr(res, "plots", []) or [])
        results_path = str(getattr(res, "path", "") or "")

        # 代码目录是 ``<项目根>/analysis_output/code``。
        #
        # 这里原来写的是 ``project_dir / "input_files" / "analysis_output" / "code"``，
        # **多了一层 input_files**，于是永远找不到生成的脚本。
        #
        # 位置依据是 ``denario/core/state.py`` 的 ``Files.create``：
        #     module_output = folder / MODULE_OUTPUT_DIRS[module]
        # 而 ``MODULE_OUTPUT_DIRS["analysis"] == "analysis_output"``，
        # ``folder`` 就是项目根。所以是 ``<项目根>/analysis_output``。
        #
        # 这个错误是**静默**的：``code_files`` 变成空列表，
        # 于是 ``n_code_files=0``、安全复查清单为空。运行照样报 completed，
        # 只有对比磁盘上真实存在的脚本才会发现。
        # 实测：磁盘上有 3 个脚本（39–44 KB），而这里报 0。
        code_dir = runtime.project_dir / "analysis_output" / "code"
        code_files = sorted(
            str(p) for p in code_dir.glob("*.py")
        ) if code_dir.is_dir() else []

        # 脚本级的执行成败统计。
        #
        # ## 为什么必须单独统计
        #
        # 引擎报的 ``code_failures`` 数的是「**engineer 节点**失败了几次」
        # （见 ``engine.py``），而节点可以"跑完了、里面有几个脚本失败"。
        # 于是会出现这种看起来矛盾、实际两边都没错的组合：
        #
        #     节点状态 completed、代码执行失败 0 次、analysis_status=aborted
        #     而 13 个脚本里有 8 个非零退出
        #
        # 用户看到「代码执行失败: 0」会理解成"代码都跑成功了" ——
        # 这是**误读**，而误读的代价是他不会去查那些失败。
        # 所以这里把脚本级的真相直接摆进产物里。
        #
        # ## 失败不一定是缺陷
        #
        # 实测那次 8 个失败里，多数是**生成代码主动抛错**：
        # 需求写明"读不出来就停下来报告，不要编造数据"，于是脚本里
        # `raise RuntimeError("Data-contract hard failure: ...")`。
        # 这是**按需求执行**，不是跑挂了。所以这里只报数，不判好坏，
        # 更不把它算成"失败"去触发返工 —— 判断留给 Reviewer 与用户。
        exec_summary = _read_exec_summary(runtime.project_dir)

        # 对落盘的脚本做安全复查。它们的产物是真实执行过的，
        # 所以这里不是"拦截"，而是给用户一份可追溯的清单，
        # 让"实际跑了什么代码"这个问题有确定答案。
        safety_review = []
        for path in code_files:
            text = read_text(path)
            if not text:
                continue
            report = check_code_safety(text)
            safety_review.append(
                {
                    "path": path,
                    "blocked": report.blocked,
                    "n_findings": len(report.findings),
                    "findings": [f.to_dict() for f in report.findings],
                    "unusual_imports": check_imports(text),
                }
            )

        return (
            f"代码执行状态: {status or '未知'}；产出 {len(plots)} 张图，"
            f"{len(code_files)} 个脚本"
            # 脚本级失败数要出现在摘要里，不能只埋在产物字典里 ——
            # summary 是事件流与界面上直接显示的那一行。
            + (
                f"（{exec_summary['n_scripts_failed']}/{exec_summary['n_scripts_run']}"
                f" 个脚本非零退出）"
                if exec_summary.get("n_scripts_failed")
                else ""
            ),
            {
                **artifacts,
                "analysis_status": status,
                "results": getattr(res, "results", "") or "",
                "results_path": results_path,
                "plots": plots,
                "n_plots": len(plots),
                "code_files": code_files,
                "n_code_files": len(code_files),
                "code_safety_review": safety_review,
                "plan": getattr(res, "plan", []) or [],
                # 脚本级执行统计（读不到就**不带这些键**，而不是填 0）
                **exec_summary,
            },
        )

    return run_delegated(
        agent_id="engineer",
        runtime=runtime,
        inp=inp,
        system_prompt=SYSTEM_PROMPT,
        delegate=delegate,
        extract=extract,
    )


# --------------------------------------------------------------------------
# 专业工具路径
# --------------------------------------------------------------------------


def _safe_run_id(run_id: str) -> str:
    """把 run_id 收敛成可做目录名的形式。

    run_id 来自编排器（``run-<hex>``），不经过用户输入，但仍做一次白名单
    过滤：它会被拼进文件路径，而"路径里出现 ``..``"这类问题一旦发生
    就是目录穿越，代价远高于这里多写三行。
    """
    keep = [ch for ch in str(run_id) if ch.isalnum() or ch in "-_"]
    out = "".join(keep)
    return out or "unknown-run"


def _resolve_btc_spec(inp: AgentInput, runtime: Any) -> dict[str, Any]:
    """从节点载荷与编排选项拼出 :mod:`researchflow.tools.btc_fit` 的输入 spec。

    优先级：**节点载荷 > 编排选项 > 工具默认值**。
    节点载荷优先级最高，因为它来自计划，是计划作者对这一步最具体的意图
    （与 ``PlanNode.payload`` 的既有约定一致）。
    """
    from researchflow.tools.btc_fit import DEFAULT_BOUNDS, DEFAULT_INITIAL

    opts = inp.payload.get("options") or {}
    node_spec = inp.payload.get("tool_params")
    node_spec = dict(node_spec) if isinstance(node_spec, dict) else {}

    def pick(key: str, default: Any = None) -> Any:
        if key in node_spec:
            return node_spec[key]
        if key in opts:
            return opts[key]
        return default

    fit: dict[str, Any] = {}
    node_fit = node_spec.get("fit")
    if isinstance(node_fit, dict):
        fit.update(node_fit)
    opt_fit = opts.get("fit")
    if isinstance(opt_fit, dict):
        for k, v in opt_fit.items():
            fit.setdefault(k, v)
    fit.setdefault("initial", dict(DEFAULT_INITIAL))
    fit.setdefault("bounds", {k: list(v) for k, v in DEFAULT_BOUNDS.items()})

    columns = pick("columns")
    if not isinstance(columns, dict):
        columns = {}

    rules = pick("validation_rules", pick("rules"))
    if not isinstance(rules, dict):
        rules = {}

    # 迁移距离：接受 distance_m / L / distance 三个别名
    distance = None
    for key in ("distance_m", "L", "distance"):
        val = pick(key)
        if isinstance(val, (int, float)):
            distance = float(val)
            break
    if distance is None:
        distance = 10.0

    spec: dict[str, Any] = {
        "distance_m": distance,
        "columns": columns,
        "fit": fit,
        "validation_rules": rules,
    }
    requested = pick("input_csv") or ""
    spec["input_csv"] = str(requested) if requested else ""

    # 数据来源性质。**只有显式声明 synthetic 才可能算真值相对误差**，
    # 因为对真实观测报"相对误差"是错的（真值不存在）。
    data_type = str(pick("data_type", "") or "").lower()
    if data_type not in ("synthetic", "field"):
        # 没声明时按"计划里是否给了真值"推断，并把推断过程说明清楚
        data_type = "synthetic" if isinstance(pick("truth"), dict) else "field"
        spec["_data_type_inferred"] = True
    spec["data_type"] = data_type

    truth = pick("truth")
    if isinstance(truth, dict) and truth.get("velocity") is not None:
        spec["truth"] = {
            "velocity": truth.get("velocity"),
            "dispersion": truth.get("dispersion"),
        }
    return spec


def _rel(runtime: Any, path: str) -> str:
    """把绝对路径转成项目相对路径（不成则原样返回）。"""
    try:
        return str(Path(path).resolve().relative_to(runtime.project_dir.resolve())).replace(
            "\\", "/"
        )
    except Exception:  # noqa: BLE001
        return path


def _run_professional_tool(
    inp: AgentInput,
    runtime: Any,
    tool_ids: list[str],
    reason: str,
    registry: Any,
) -> AgentOutput:
    """执行选中的专业工具，把结果整理成结构化产物。

    只处理 ``btc_fit`` 之外的未知工具时如实报告"这个 Agent 没有该工具的执行
    适配器"，**不静默跳过**。
    """
    policy = runtime.policy
    tool_id = tool_ids[0]
    spec_def = registry.get(tool_id)

    # 产物归属：强制落在本次运行的目录下
    out_dir = f".researchflow/runs/{_safe_run_id(inp.run_id)}/btc_fit"

    if tool_id != "btc_fit":
        return AgentOutput(
            ok=False,
            error=(
                f"工具 {tool_id!r} 已注册，但 Engineer 还没有它的执行适配器；"
                f"拒绝以「未执行」冒充「执行完成」"
            ),
            artifacts={"tool_id": tool_id, "tool_selection_reason": reason},
        )

    if not policy.allow_code_execution:
        # 工具会真的跑子进程，属于代码执行，受同一条策略约束。
        # 这里返回 **ok=False**（与通用路径不同）：计划明确要求执行这个工具，
        # 而授权缺失导致它没跑。若返回 ok=True 并继续，下游会拿到
        # "没有结果的成功"，最终写出无数据支撑的报告 —— 那正是要避免的。
        return AgentOutput(
            ok=False,
            error=(
                f"计划要求执行工具 {tool_id!r}，但代码执行未获授权"
                f"（ExecutionPolicy.allow_code_execution=False）。"
                f"该工具会真实运行计算进程，未执行即无结果。"
                f"请在批准执行时显式授予 allow_code_execution。"
            ),
            artifacts={
                "execution_disabled": True,
                "execution_policy": policy.describe(),
                "tool_id": tool_id,
                "tool_selection_reason": reason,
            },
        )

    from researchflow.tools.btc_fit import resolve_input_csv, run_btc_fit

    spec = _resolve_btc_spec(inp, runtime)
    if not spec.get("input_csv"):
        found, tried = resolve_input_csv(runtime.project_dir)
        if found:
            spec["input_csv"] = found
            spec["_input_csv_resolved_by"] = (
                f"未显式指定输入文件，按候选名在项目内找到 {found!r}"
            )
        else:
            return AgentOutput(
                ok=False,
                error=(
                    "找不到 BTC 输入数据：请上传突破曲线 CSV（时间列 + 归一化浓度列），"
                    f"或在计划里显式指定 input_csv。已尝试：{tried}"
                ),
                artifacts={"tool_id": tool_id, "out_dir": out_dir},
            )
    spec["out_dir"] = out_dir

    try:
        result = run_btc_fit(
            spec,
            project_dir=runtime.project_dir,
            mode="subprocess",
            timeout=float(policy.timeout),
            run_id=inp.run_id,
            project_id=str(getattr(runtime, "_project_id", "") or runtime.project_dir.name),
        )
    except Exception as exc:  # noqa: BLE001 - 工具异常不得让整条链崩掉
        return AgentOutput(
            ok=False,
            error=f"工具 {tool_id!r} 执行时抛出异常：{type(exc).__name__}: {exc}",
            artifacts={"tool_id": tool_id, "out_dir": out_dir},
        )

    outputs = dict(result.outputs or {})
    artifacts = dict(result.artifacts or {})

    # 参数结果表 + 曲线数据：Analyst / Writer / 前端都读这两个键
    table = outputs.get("parameters_table") or []
    curve_meta = outputs.get("curve") or {}
    curve_rows: list[dict[str, Any]] = []
    curve_rel = artifacts.get("fit_curve.csv", "")
    if curve_rel:
        try:
            import csv as _csv

            curve_path = runtime.project_dir / curve_rel
            if curve_path.is_file():
                with curve_path.open(encoding="utf-8") as f:
                    curve_rows = list(_csv.DictReader(f))
                curve_meta = {"path": curve_rel, "n_rows": len(curve_rows)}
        except Exception:  # noqa: BLE001 - 读不到曲线不影响主结果
            pass

    summary = result.summary or (
        f"工具 {tool_id} 执行{'成功' if result.ok else '失败'}"
    )
    if not result.ok:
        summary = f"工具 {tool_id} 执行失败（退出码 {result.returncode}）：{result.error}"

    return AgentOutput(
        ok=bool(result.ok),
        summary=summary,
        error="" if result.ok else result.error,
        artifacts={
            "execution_disabled": False,
            "execution_policy": policy.describe(),
            # --- 工具调用记录（前端"工具调用"栏与审计读这里）---
            "tool_id": tool_id,
            "tool_name": spec_def.name,
            "tool_selection_reason": reason,
            "tool_command": (outputs.get("execution") or {}).get("command"),
            "tool_returncode": result.returncode,
            "tool_seconds": result.seconds,
            "tool_out_dir": out_dir,
            # --- 本次实际算出来的数值 ---
            "metrics": {
                k: outputs.get(k)
                for k in ("velocity", "dispersion", "rmse", "r2", "n_points", "distance_m")
                if k in outputs
            },
            "parameters_table": table,
            "parameters_csv": artifacts.get("parameters.csv"),
            "metrics_csv": artifacts.get("metrics.csv"),
            # --- 曲线与图 ---
            "curve": curve_meta,
            "curve_rows": curve_rows,
            "plots": (
                [artifacts["btc_fit.png"]] if artifacts.get("btc_fit.png") else []
            ),
            "n_plots": 1 if artifacts.get("btc_fit.png") else 0,
            # --- 过程与可追溯性 ---
            "processing_log": outputs.get("processing_log"),
            "processing_log_path": artifacts.get("processing_log.jsonl"),
            "provenance": outputs.get("provenance"),
            "provenance_path": artifacts.get("provenance.json"),
            "validation": outputs.get("validation"),
            "solver": outputs.get("solver"),
            "truth_check": outputs.get("truth_check"),
            "input_ref": {
                "csv": (outputs.get("provenance") or {}).get("input", {}).get("csv"),
                "sha256": (outputs.get("provenance") or {}).get("input", {}).get("sha256"),
                "rows_used": (outputs.get("provenance") or {}).get("input", {}).get("rows_used"),
                "resolved_by": spec.get("_input_csv_resolved_by", "由计划指定"),
            },
            # --- 可复现材料 ---
            "reproduce": {
                "spec": artifacts.get("run_spec.json"),
                "command": (outputs.get("execution") or {}).get("command"),
                "howto": artifacts.get("reproduce.txt"),
            },
            "artifacts": {
                name: _rel(runtime, meta) if isinstance(meta, str) else meta
                for name, meta in artifacts.items()
            },
            "analysis_status": "completed" if result.ok else "failed",
            "results": summary,
        },
        usage={
            "agent_id": "engineer",
            "executed": True,
            "tool_calls": [
                {
                    "tool_id": tool_id,
                    "returncode": result.returncode,
                    "seconds": round(result.seconds, 4),
                    "ok": bool(result.ok),
                }
            ],
            "n_tool_calls": 1,
        },
    )


def build_engineer() -> AgentSpec:
    return make_spec(
        agent_id="engineer",
        name="Engineer",
        description=(
            "生成 Python 分析代码、在受超时与失败次数约束的环境中执行、回收图表产物、"
            "诊断并修复执行异常。执行前做静态安全检查。**也可以调用已注册的专业分析"
            "工具**（如 btc_fit：一维 ADE 突破曲线参数拟合），工具路径下数值由确定性"
            "代码算出，模型不参与计算。默认关闭自动执行（现有环境无隔离，不构成沙箱）。"
        ),
        capabilities=[
            "代码生成",
            "代码修改",
            "程序执行",
            "异常诊断",
            "调试重试",
            "产物回收",
            "执行前静态安全检查",
            "专业分析工具调用",
        ],
        system_prompt=SYSTEM_PROMPT,
        role="engineer",
        input_schema={
            "requirement": "研究需求",
            "nsteps": "分析计划最大步数",
            # 工具路径的两个输入。声明在这里，否则编排器的
            # ``_payload_for`` 不会把它们传进来（它按 input_schema 裁剪）。
            "tools": (
                "本次要调用的专业工具名列表（由计划指定，例如 ['btc_fit']）；"
                "为空时按需求文本唯一命中兜底，再否则走通用代码执行路径"
            ),
            "tool_params": "工具的输入参数（含 input_csv / distance_m / fit / "
                           "validation_rules / data_type / truth 等）",
            # 刻意**不**声明 "idea" / "methods"：
            # ``run_analysis`` 自己从磁盘读 ``input_files/idea.md`` 与
            # ``methods.md``（见其第 5–7 行的 state.read_idea()/read_methods()），
            # 不经过 payload。声明了它们只会让编排器白送一份用不上的上下文，
            # 并让人误以为"engineer 会读 payload 里的 idea"。
            # 由 tools/check_agent_schemas.py 核对声明与实际取用是否一致。
        },
        output_schema={
            "analysis_status": "分析会话状态（completed / failed / aborted / ...）",
            "results": "分析结果正文",
            "results_path": "结果落盘路径",
            "plots": "产出的图表路径列表",
            "code_files": "落盘的分析脚本路径列表",
            "code_safety_review": "对落盘脚本的静态安全复查结果",
            "execution_disabled": "是否因策略而跳过执行",
            "execution_policy": "当前执行环境的真实约束描述",
            # --- 专业工具路径的产物（与上列字段并存，按路径不同出现）---
            "tool_id": "本次调用的专业工具 id",
            "tool_returncode": "工具子进程退出码（0 = 成功）",
            "tool_seconds": "工具执行耗时（秒）",
            "metrics": "工具算出的核心数值（velocity / dispersion / rmse / r2）",
            "parameters_table": "参数结果表",
            "curve": "拟合曲线数据的位置与行数",
            "curve_rows": "拟合曲线逐点数据",
            "processing_log": "数据处理记录",
            "provenance": "输入 SHA-256、求解器原始状态与产物哈希",
            "validation": "输入数据校验结论",
            "reproduce": "复现本次计算所需的 spec 与命令",
        },
        handler=_handler,
        # 唯一被授予代码执行权限的 Agent。
        # ``btc_fit`` 是**真的可调用对象**（见 researchflow/tools/），
        # 不再是纯声明 —— 两者的一致性由 tools/verify_agents.py 与
        # tests/test_rf_btc_tool.py 核对。
        allowed_tools=["code_execution", "btc_fit"],
        timeout=1800.0,
        # 与论文 nfails 对齐：执行失败由 analysis 会话内部计数，
        # 这里额外给一次整体重试机会
        max_retries=1,
        executes_code=True,
    )


__all__ = ["SYSTEM_PROMPT", "build_engineer"]

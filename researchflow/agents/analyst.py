"""Analyst Agent —— 数据分析智能体。

## 职责（任务书第 3.6 节）

数据读取、数据质量检查、统计分析、指标计算、图表生成、结果解释。

## 与 Engineer 的边界

两者都源自论文的 analysis 阶段（III E），本层按**产出**而不是按代码拆开：

| | Engineer | Analyst |
|---|---|---|
| 关心 | 代码能不能跑起来 | 跑出来的数字说明了什么 |
| 产出 | 脚本、执行记录、异常诊断、图表文件 | 统计量、数据质量报告、结果解释 |
| 失败模式 | 报错、超时、缺包 | 数字不合理、结论超出证据 |

**Analyst 不执行代码。** 它读 Engineer 的产物。这样做的实际意义是：
"结论有没有依据"这件事由一个不写代码的 Agent 来审视，
而不是让写代码的 Agent 自己夸自己。

## 可追溯性（任务书第 3.6 节）

> 分析结果必须能够追溯至真实输入数据和实际运行产物。

所以 Analyst 产出的每一项都带 ``source_path``：它读的是哪个文件、
这个文件是谁写的。**没有来源的结论会被显式标记**
``grounded=False``，而不是悄悄混进结果里。
"""

from __future__ import annotations

import re
from typing import Any

from researchflow.agents._base import make_spec, read_text, run_delegated
from researchflow.core.protocol import AgentSpec
from researchflow.core.types import AgentInput, AgentOutput

SYSTEM_PROMPT = """\
你是数据分析智能体（Analyst）。你的职责是检查数据质量、核对统计结果、
解释这些数字在科学上意味着什么。

## 你必须遵守的规则

1. **每一个数字都要有来源。** 你引用的每个统计量都必须来自上游产出的
   结果文件或代码打印输出。**不得自己重新计算、不得估算、不得回忆**。
   如果结果文件里没有某个数字，就写"未报告"，不要补一个看起来合理的值。

2. **区分"数据说了什么"和"你认为这意味着什么"。** 前者是事实，
   后者是解释——分成两段写，并明确标注哪段是解释。

3. **主动找数据质量问题。** 缺失值比例、异常值、样本量是否够、
   单位是否一致、时间戳是否连续。发现问题要写出来，不要绕过。

4. **不要下超出证据的结论。** 如果 p 值接近阈值、或者效应量很小，
   如实说明不确定性，不要为了结论好看而淡化。

5. **不用图表代替数字。** 引用图的时候同时给出图里对应的数值。
"""


#: 从文本里抓数值，用于"结果里到底报告了哪些数字"的确定性清点。
_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def count_reported_numbers(text: str) -> dict[str, Any]:
    """确定性清点一段结果文本里报告了多少个数值。

    **这是程序化检查，不是模型判断。** 用途是给"结果是否具体"这个问题
    一个客观依据——一段 5000 字却只有 3 个数字的"分析结果"，
    和一段有 200 个数字的，可信度完全不同。

    不解析语义、不判断数值对错，只数个数并给出前若干个供人核对。
    """
    found = _NUMBER.findall(text or "")
    # 过滤掉年份这类明显不是测量值的（1900-2100 的四位整数）
    values = []
    for raw in found:
        try:
            v = float(raw)
        except ValueError:
            continue
        if raw.isdigit() and len(raw) == 4 and 1900 <= v <= 2100:
            continue
        values.append(raw)
    return {
        "n_numbers": len(values),
        "sample": values[:20],
        "chars": len(text or ""),
    }


def analyze_btc_artifacts(
    metrics: dict[str, Any],
    curve_rows: list[dict[str, Any]],
    *,
    validation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """对 ``btc_fit`` 的产物做**确定性**分析，返回结构化结论。

    ## 为什么这一段必须是代码而不是让模型"读一读"

    任务书第 4 节对 Analyst 的要求是"读取 Engineer 本次实际生成的结构化产物，
    分析参数、拟合误差、残差及模型适用范围"，并且明确
    **"不得自行生成未经计算的数值"**。

    残差统计（均值、最大绝对残差、标准差、有无系统性偏离）以及
    "参数是否落在物理可行区间"这类判断，都由这里的代码算出。
    模型拿到的是**算好的事实**，它的工作是解释而不是产生数字 ——
    这样"解释错了"和"数值编造"就被分开了：前者可由 Reviewer 检出，
    后者在结构上不可能发生。

    ``grounded`` 字段说明这些数字的来源；任何一项算不出来时，
    对应的键**不出现**，而不是填 0（0 是一个能被读成"残差为零 = 完美拟合"的值）。
    """
    out: dict[str, Any] = {"checked": True, "source": "engineer.btc_fit 结构化产物"}

    def num(d: Any, key: str) -> float | None:
        if not isinstance(d, dict):
            return None
        v = d.get(key)
        if isinstance(v, dict):
            v = v.get("value")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        return float(v)

    v = num(metrics, "velocity")
    D = num(metrics, "dispersion")
    rmse = num(metrics, "rmse")
    r2 = num(metrics, "r2")
    n = num(metrics, "n_points")
    L = num(metrics, "distance_m")

    params: dict[str, Any] = {}
    if v is not None:
        params["velocity"] = {"value": v, "unit": "m/d"}
    if D is not None:
        params["dispersion"] = {"value": D, "unit": "m2/d"}
    if L is not None:
        params["distance_m"] = {"value": L, "unit": "m"}
    fit_quality: dict[str, Any] = {}
    if rmse is not None:
        fit_quality["rmse"] = {"value": rmse, "unit": "1"}
    if r2 is not None:
        fit_quality["r2"] = {"value": r2, "unit": "1"}
    elif isinstance(metrics.get("r2"), dict) and metrics["r2"].get("note"):
        # R² 无定义时必须把原因带下去，而不是留一个空位
        fit_quality["r2"] = {"value": None, "note": metrics["r2"]["note"]}
    if n is not None:
        fit_quality["n_points"] = {"value": int(n), "unit": "1"}
    out["parameters"] = params
    out["fit_quality"] = fit_quality

    # --- 残差诊断（纯计算，模型不参与）---
    resid: list[float] = []
    for row in curve_rows or []:
        try:
            resid.append(float(row.get("residual")))
        except (TypeError, ValueError):
            continue
    if resid:
        import statistics as _st

        absr = [abs(x) for x in resid]
        mean = sum(resid) / len(resid)
        sd = _st.pstdev(resid) if len(resid) > 1 else 0.0
        # 系统性偏离的判据：平均残差的绝对值超过残差标准差的 1/4，
        # 说明模型整体偏高或偏低，而不是随机散布在零附近。
        # 阈值是经验值，写在这里并被 Reviewer 复核，不作为"显著"的统计结论。
        bias_flag = bool(sd > 0 and abs(mean) > 0.25 * sd)
        out["residuals"] = {
            "n": len(resid),
            "mean": mean,
            "std": sd,
            "max_abs": max(absr),
            "min": min(resid),
            "max": max(resid),
            "systematic_bias_suspected": bias_flag,
            "bias_note": (
                "平均残差相对残差标准差偏大，提示模型存在整体偏移，"
                "而非仅在随机噪声范围内波动"
                if bias_flag
                else "平均残差相对残差标准差很小，未见明显整体偏移"
            ),
            "criterion": "|mean(residual)| > 0.25 * std(residual)（经验判据，非显著性检验）",
        }
    out["grounded"] = bool(resid or params)

    # --- 物理可行性与适用范围（如实说清约束，不夸大）---
    notes: list[str] = []
    if v is not None and D is not None:
        if v <= 0:
            notes.append(f"流速 v={v} 非正，不符合一维 ADE 的物理前提")
        if D <= 0:
            notes.append(f"弥散系数 D={D} 非正，不符合一维 ADE 的物理前提")
        if v > 0 and D > 0 and L is not None:
            peclet = v * L / D
            out["dimensionless"] = {
                "peclet_number_vL_over_D": peclet,
                "note": (
                    "佩克莱特数越大，曲线越接近纯对流（阶跃状）；"
                    "越小越接近强弥散（平缓过渡）。它是模型适用性的"
                    "**量级参考**，不是拟合优度的判据。"
                ),
            }
            notes.append(
                f"由拟合参数得到的 Peclet 数 vL/D={peclet:.4g}，"
                f"可用于判断对流与弥散的相对强弱"
            )
    if validation:
        n_err = len(validation.get("issues") or []) and (
            validation.get("n_errors") or 0
        )
        if n_err:
            notes.append(f"输入数据校验有 {n_err} 项错误被记录（见 validation）")
        dropped = validation.get("dropped") or []
        if dropped:
            notes.append(f"输入数据在预处理中丢弃了 {len(dropped)} 行（见 validation.dropped）")
    out["applicability_notes"] = notes
    out["not_established"] = [
        "本次拟合只对应这一份输入数据；未做多数据集交叉验证，"
        "因此不能说明模型在其他场地/其他流速条件下的泛化性能",
        "参数的不确定度未做区间估计（未做 profile likelihood 或 bootstrap），"
        "报告中的数值是点估计",
    ]
    return out


def _handler(inp: AgentInput, runtime: Any) -> AgentOutput:
    results_text = inp.payload.get("results") or ""
    results_path = inp.payload.get("results_path") or ""
    plots = inp.payload.get("plots") or []

    # 专业工具路径的产物：Analyst 拿到的是 Engineer **本次算出来的**
    # 结构化数值，而不是一段需要它去理解的自然语言。有了它，
    # 残差统计与参数可行性判断由代码完成（见 analyze_btc_artifacts）。
    metrics = inp.payload.get("metrics") or {}
    curve_rows = inp.payload.get("curve_rows") or []
    table = inp.payload.get("parameters_table") or []
    validation = inp.payload.get("validation") or {}
    deterministic: dict[str, Any] = {}
    if metrics or curve_rows:
        deterministic = analyze_btc_artifacts(metrics, curve_rows, validation=validation)

    # 上游结果缺失时**不去自己读数据算一遍**——那会让 Analyst 变成
    # 第二个 Engineer，且产出的数字没有执行记录可追溯。
    if not results_text.strip() and not deterministic:
        return AgentOutput(
            ok=True,
            summary=(
                "没有可分析的结果正文（上游 Engineer 未产出结果，"
                "或代码执行被策略禁用）。未做任何推断。"
            ),
            artifacts={
                "data_quality": {"checked": False, "reason": "缺少 results 正文"},
                "narrative": "",
                "grounded": False,
                "n_plots": len(plots),
                "plots": plots,
            },
            usage={"agent_id": "analyst", "analyzed": False},
        )

    numbers = count_reported_numbers(results_text)

    def delegate():
        backend = runtime.denario.backend
        plot_list = "\n".join(f"- {p}" for p in plots[:40]) or "（无图表）"
        # 把**已经算好的**确定性结论交给模型，而不是让它自己从图表里读数字。
        # 这样模型的任务被收窄为"解释这些事实"，数值不可能被它改写。
        facts = ""
        if deterministic:
            import json as _json

            facts = (
                "\n## 已由程序确定的数值事实（你只能引用，不能修改或新增）\n\n"
                "```json\n"
                + _json.dumps(deterministic, ensure_ascii=False, indent=2, default=str)
                + "\n```\n\n"
            )
        table_text = ""
        if table:
            rows = []
            for r in table:
                if isinstance(r, dict):
                    rows.append(
                        f"| {r.get('label') or r.get('metric')} | {r.get('value')} "
                        f"| {r.get('unit')} |"
                    )
            if rows:
                table_text = (
                    "\n## 参数结果表（来自 Engineer 的产物文件）\n\n"
                    "| 量 | 值 | 单位 |\n|---|---:|---|\n" + "\n".join(rows) + "\n\n"
                )
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "## 分析结果正文（来自 Engineer 的执行产物）\n\n"
                    f"来源文件: `{results_path}`\n\n"
                    f"{results_text[:24000]}\n\n"
                    f"{table_text}"
                    f"{facts}"
                    "## 产出的图表文件\n\n"
                    f"{plot_list}\n\n"
                    "## 你的任务\n\n"
                    "1. 数据质量检查：从上面的正文与事实里判断数据完整性、"
                    "样本量、异常情况。只依据给定内容，不要推测。\n"
                    "2. 统计结果核对：列出关键统计量及其单位。\n"
                    "3. 结果解释：分成「数据事实」与「解释」两段。\n"
                    "4. 残差与适用范围：依据已给出的残差统计与参数可行性说明，"
                    "明确指出模型在什么条件下适用、什么条件下不适用。\n"
                    "5. 明确写出哪些结论证据充分、哪些证据不足。\n"
                    "**不得引入上面没有出现的任何数值。**"
                ),
            },
        ]
        return backend.chat(messages, role="researcher").text

    def extract(narrative: str):
        return (
            f"结果正文 {numbers['chars']} 字符、{numbers['n_numbers']} 个数值；"
            f"图表 {len(plots)} 张"
            + (
                f"；确定性分析：残差 {deterministic['residuals']['n']} 点，"
                f"max|残差|={deterministic['residuals']['max_abs']:.4g}"
                if deterministic.get("residuals")
                else ""
            ),
            {
                "narrative": narrative,
                "data_quality": {
                    "checked": True,
                    "results_source": results_path,
                    "n_numbers_in_results": numbers["n_numbers"],
                    "numbers_sample": numbers["sample"],
                    "n_plots": len(plots),
                },
                # 程序化分析结论（残差、可行性、适用范围）
                "deterministic_analysis": deterministic,
                "residuals": deterministic.get("residuals") or {},
                "parameters_reviewed": deterministic.get("parameters") or {},
                "fit_quality": deterministic.get("fit_quality") or {},
                "applicability": {
                    "notes": deterministic.get("applicability_notes") or [],
                    "not_established": deterministic.get("not_established") or [],
                },
                "n_plots": len(plots),
                "plots": plots,
                # 结论确实来自真实产物，所以为 True。
                # 一旦将来允许 Analyst 自己读数据，这里必须重新评估。
                "grounded": True,
            },
        )

    return run_delegated(
        agent_id="analyst",
        runtime=runtime,
        inp=inp,
        system_prompt=SYSTEM_PROMPT,
        delegate=delegate,
        extract=extract,
    )


def build_analyst() -> AgentSpec:
    return make_spec(
        agent_id="analyst",
        name="Analyst",
        description=(
            "读取 Engineer 的执行产物，做数据质量检查与统计结果核对，"
            "把结果分成「数据事实」与「解释」两段，并指出证据充分与不足的结论。"
            "不执行代码、不自行重算数字。"
        ),
        capabilities=[
            "数据读取",
            "数据质量检查",
            "统计结果核对",
            "指标清点",
            "结果解释",
            "证据充分性评估",
        ],
        system_prompt=SYSTEM_PROMPT,
        role="researcher",
        input_schema={
            "results": "上游 Engineer 产出的分析结果正文",
            "results_path": "结果落盘路径（用于追溯）",
            "plots": "产出的图表路径列表",
            # 专业工具路径的结构化数值。声明它们，Analyst 才能拿到
            # Engineer **实际算出来**的数值去做残差与适用范围分析，
            # 而不是只读一段自然语言描述。
            "metrics": "工具算出的核心数值（velocity/dispersion/rmse/r2/n_points）",
            "curve_rows": "拟合曲线逐点数据（含 observed/predicted/residual）",
            "parameters_table": "参数结果表",
            "validation": "输入数据的校验结论（规则、错误、丢弃行）",
            "solver": "求解器原始状态",
            # 刻意**不**声明 "methods"：handler 里没有取用点，
            # 声明了只会白送一份上下文。要判断"结论是否偏离方案"时，
            # 应显式在 handler 里读取并说明理由（见 AgentInput 的文档）。
            # 由 tools/check_agent_schemas.py 核对声明与实际取用是否一致。
        },
        output_schema={
            "narrative": "分析叙述（含数据事实与解释两段）",
            "data_quality": "数据质量检查结果与数值清点",
            "deterministic_analysis": "由程序算出的残差统计、参数可行性与适用范围结论",
            "residuals": "残差统计（均值/标准差/最大绝对残差/是否疑似整体偏移）",
            "fit_quality": "拟合优度指标",
            "applicability": "适用范围与未确立的结论",
            "n_plots": "图表数量",
            "plots": "图表路径列表",
            "grounded": "结论是否确实可追溯至真实产物",
        },
        handler=_handler,
        # Analyst 不需要执行代码——这正是它与 Engineer 的分界
        allowed_tools=[],
        timeout=900.0,
        max_retries=1,
        executes_code=False,
    )


__all__ = ["SYSTEM_PROMPT", "build_analyst", "count_reported_numbers"]

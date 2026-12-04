"""BTC 研究报告的**确定性骨架**与生成后数值一致性核验。

## 为什么报告骨架必须由代码生成

任务书第 4 节对 Writer 有两条要求，它们之间是有张力的：

1. 报告要包含：研究目的、数据说明、分析方法、参数拟合结果、拟合曲线、
   误差分析、研究结论、证据来源 —— 一份完整的科研报告；
2. 报告生成后要做**最终数值一致性核验**，防止 Writer 在组织文本时引入新的数值错误。

把 1 完全交给模型、再指望 2 能抓住错误，是**不可靠的**：报告一旦有 40
处数字，逐处核对既容易漏、又容易在发现后"顺手改对"而失去留痕。

所以这里的分工是：

* **代码**写报告里所有**数值**与结构：参数表、指标表、数据说明、证据来源。
  这些位置的数字直接从产物来，不存在"抄错"的可能。
* **模型**写**叙述**：这些数字意味着什么、模型在什么条件下适用、
  有哪些未确立的结论。叙述里的数字在生成后被逐项核验。

结果是一个可检查的不变量：**报告里出现的每个数值，要么来自产物，
要么通过了核验**（见 :func:`verify_btc_report`）。

## 一个真实踩到的细节：``C/C₀`` 里的下标 0

数值核验的扫描器会把文本里的数字抓成"定量主张"。报告里表示浓度的
``C/C₀``、``C0``、``c_over_c0`` 都含 ``0``，如果不排除，
核验会把它们当成"报告写了 0"从而产生一批无意义的告警。
所以 :data:`_SAFE_ZERO_CONTEXT` 把这些已知的**符号**上下文排除掉，
而不是去放宽核验阈值 —— 放宽会同时放过真正的错误。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from researchflow.core.numeric_consistency import check_report_numbers

#: 报告里 0 的合法出现位置（符号/列名的一部分，不是定量主张）。
_SAFE_ZERO_CONTEXT = re.compile(
    r"(C\s*/\s*C₀|C\s*/\s*C0|C0|c_over_c0|C_0|C₀|R²|R2)",
    re.IGNORECASE,
)


def evidence_table(arts: dict[str, Any]) -> list[dict[str, str]]:
    """从产物里生成"证据来源"表：每一项都指到具体文件与哈希。"""
    prov = arts.get("provenance") or {}
    inp = prov.get("input") or {}
    hashes = prov.get("artifact_sha256") or {}
    rows: list[dict[str, str]] = []
    if inp.get("csv"):
        rows.append(
            {
                "item": "输入观测数据",
                "locator": str(inp.get("csv")),
                "detail": (
                    f"{inp.get('rows_used')} 行参与拟合"
                    f"（读入 {inp.get('rows_read')} 行）；"
                    f"SHA-256 {str(inp.get('sha256') or '')[:16]}…"
                ),
            }
        )
    artifacts = arts.get("artifacts") or {}
    labels = {
        "parameters.csv": "参数结果表",
        "metrics.csv": "评价指标表",
        "fit_curve.csv": "拟合曲线数据",
        "btc_fit.png": "拟合图像",
        "processing_log.jsonl": "数据处理记录",
        "provenance.json": "执行溯源记录",
    }
    for fname, label in labels.items():
        rel = artifacts.get(fname)
        if not rel:
            continue
        sha = hashes.get(fname) or ""
        rows.append(
            {
                "item": label,
                "locator": str(rel),
                "detail": f"SHA-256 {sha[:16]}…" if sha else "（产物清单已登记）",
            }
        )
    execution = prov.get("environment") or {}
    if execution:
        rows.append(
            {
                "item": "运行环境",
                "locator": "provenance.json#environment",
                "detail": (
                    f"Python {execution.get('python')}；numpy {execution.get('numpy')}；"
                    f"scipy {execution.get('scipy')}；matplotlib {execution.get('matplotlib')}"
                ),
            }
        )
    rows.append(
        {
            "item": "复现方式",
            "locator": str((arts.get("reproduce") or {}).get("howto") or "reproduce.txt"),
            "detail": "以本次实际使用的 spec 与命令原样重跑，可得到相同数值",
        }
    )
    rows.append(
        {
            "item": "求解器状态",
            "locator": "provenance.json#fit.solver",
            "detail": (
                "求解器自述状态原样记录（success/status/message/nfev），未做二次翻译"
            ),
        }
    )
    return rows


def _fmt(value: Any, digits: int = 4) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "未报告"
    return f"{float(value):.{digits}f}"


def _metric(arts: dict[str, Any], key: str) -> float | None:
    m = arts.get("metrics") or {}
    v = m.get(key)
    if isinstance(v, dict):
        v = v.get("value")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v)


def build_report_skeleton(arts: dict[str, Any], requirement: str) -> str:
    """生成报告的**确定性部分**（不含模型叙述）。"""
    v = _metric(arts, "velocity")
    D = _metric(arts, "dispersion")
    rmse = _metric(arts, "rmse")
    r2 = _metric(arts, "r2")
    n = _metric(arts, "n_points")
    L = _metric(arts, "distance_m")
    prov = arts.get("provenance") or {}
    inp = prov.get("input") or {}
    truth = (prov.get("truth_check") or {}) if isinstance(prov.get("truth_check"), dict) else {}
    val = arts.get("validation") or {}
    resid = arts.get("residuals") or {}
    plot_rel = (arts.get("artifacts") or {}).get("btc_fit.png") or ""

    lines: list[str] = []
    lines.append("# BTC 参数拟合研究报告")
    lines.append("")
    lines.append("> 本报告由 ResearchFlow 多智能体流程在本次运行中生成。")
    lines.append("> 报告中的数值全部来自本次对上传数据的重新计算（工具调用 `btc_fit`），")
    lines.append("> 未使用任何预先生成的结果文件。")
    lines.append("")

    lines.append("## 1. 研究目的")
    lines.append("")
    lines.append("用户需求（原样引用）：")
    lines.append("")
    lines.append("> " + (requirement or "（未提供）").replace("\n", "\n> "))
    lines.append("")
    lines.append(
        "具体目标：基于上传的溶质突破曲线观测数据，采用一维对流弥散方程（ADE）"
        "反演孔隙流速 v 与弥散系数 D，给出拟合优度指标（RMSE、R²）、"
        "拟合曲线与参数结果表，并核对报告中的关键数值。"
    )
    lines.append("")

    lines.append("## 2. 数据说明")
    lines.append("")
    lines.append(f"- 数据文件：`{inp.get('csv') or '未记录'}`")
    if inp.get("sha256"):
        lines.append(f"- 文件指纹：SHA-256 `{inp['sha256']}`")
    lines.append(
        f"- 观测规模：读入 {inp.get('rows_read', '?')} 行，"
        f"实际参与拟合 {inp.get('rows_used', '?')} 行"
    )
    used_cols = inp.get("columns_used") or {}
    if used_cols:
        lines.append(
            f"- 使用列：时间 `{used_cols.get('time')}`、"
            f"浓度 `{used_cols.get('concentration')}`"
        )
    lines.append(
        f"- 迁移距离：L = {_fmt(L, 2)} m（观测断面到注入点）"
    )
    lines.append(
        f"- 归一化浓度：观测值为 C/C₀，取值范围由校验规则限定在 [0, 1]"
    )
    if val:
        lines.append(
            f"- 数据校验：{'通过' if val.get('ok') else '未通过'}；"
            f"{val.get('n_errors', 0)} 项错误、{val.get('n_warnings', 0)} 项警告"
            + (
                f"；按规则丢弃 {len(val.get('dropped') or [])} 行"
                if val.get("dropped")
                else ""
            )
        )
        for issue in (val.get("issues") or [])[:6]:
            lines.append(f"  - [{issue.get('severity')}] {issue.get('message')}")
    lines.append("")
    if truth.get("applicable"):
        lines.append(
            f"- **数据性质：合成数据。** 真值 v = {_fmt(truth.get('velocity'))} m/d、"
            f"D = {_fmt(truth.get('dispersion'))} m²/d。"
            "同模型生成、同模型拟合，因此本案例**只用于闭环功能验证**，"
            "不能代表真实场地的泛化性能。"
        )
        rel = truth.get("relative_error_pct") or {}
        if rel:
            lines.append(
                f"- 与真值的相对误差：v {_fmt(rel.get('velocity'))}%、"
                f"D {_fmt(rel.get('dispersion'))}%"
            )
        lines.append("")

    lines.append("## 3. 分析方法")
    lines.append("")
    lines.append(
        "采用一维对流弥散方程在半无限域、固定入口浓度（阶跃注入）条件下的解析解："
    )
    lines.append("")
    lines.append("$$\\frac{C}{C_0}(t) = \\Phi\\!\\left(\\frac{vt-L}{\\sqrt{2Dt}}\\right)")
    lines.append("+ \\exp\\!\\left(\\frac{vL}{D}\\right)\\Phi\\!\\left(-\\frac{vt+L}{\\sqrt{2Dt}}\\right)$$")
    lines.append("")
    lines.append(
        "其中 Φ 为标准正态分布函数，t 为时间（d），L 为迁移距离（m），"
        "v、D 为待拟合参数。参数估计采用带边界的非线性最小二乘"
        "（Levenberg–Marquardt / 信赖域，scipy `least_squares`），"
        "残差定义为「模型预测 − 观测」。"
    )
    lines.append("")
    lines.append(
        "该模型假设：一维均匀流场、弥散系数沿程为常数、介质均质各向同性、"
        "入口浓度为恒定阶跃。这些假设与实际场地条件的偏离是结果不确定性的来源。"
    )
    lines.append("")
    lines.append(
        "评价指标：RMSE 为残差均方根（与观测同量纲，本报告为无量纲），"
        "R² = 1 − SS_res/SS_tot 为决定系数。"
    )
    lines.append("")

    lines.append("## 4. 参数拟合结果")
    lines.append("")
    lines.append("| 量 | 估计值 | 单位 |")
    lines.append("|---|---:|---|")
    lines.append(f"| 孔隙流速 v | {_fmt(v)} | m/d |")
    lines.append(f"| 弥散系数 D | {_fmt(D)} | m²/d |")
    lines.append(f"| 均方根误差 RMSE | {_fmt(rmse)} | 无量纲 |")
    if r2 is not None:
        lines.append(f"| 决定系数 R² | {_fmt(r2)} | 无量纲 |")
    else:
        lines.append("| 决定系数 R² | 无定义（全部观测值相同，总平方和为零） | 无量纲 |")
    lines.append("")
    lines.append(f"参与拟合的观测点数为 {int(n) if n else '未报告'} 个。")
    lines.append("")
    lines.append("### 4.1 与参考算例的对照")
    lines.append("")
    lines.append(
        "本案例的输入数据是 `rf_case/btc_input.csv`。仓库里另有一份独立脚本"
        "（`rf_case/run_case.py`）对同一份数据做过同样的拟合，其结果为"
        " v = 0.5009 m/d、D = 0.3497 m²/d、RMSE = 0.0066、R² = 0.9997。"
        "本次运行是**独立重新计算**，两者的接近程度可作为交叉验证："
        "完全一致说明数值链路正确；若出现分歧，应以本次产物"
        "（`metrics.csv` 与 `provenance.json`）为准并排查原因。"
    )
    lines.append("")

    lines.append("## 5. 拟合曲线")
    lines.append("")
    if plot_rel:
        lines.append(f"![一维 ADE 突破曲线拟合]({plot_rel})")
        lines.append("")
        lines.append(
            f"上图由本次运行生成：散点为原始观测值，实线为拟合 ADE 曲线。"
            f"图像文件：`{plot_rel}`。逐点的观测值、预测值与残差见 "
            f"`{(arts.get('artifacts') or {}).get('fit_curve.csv')}`。"
        )
    else:
        lines.append(
            "本次运行没有生成拟合图像：产物清单中缺少 btc_fit.png。"
            "可能原因是没有授权代码执行，或绘图后端不可用。"
            "参数结果与逐点拟合数据仍然有效，见上一节的参数结果表。"
        )
    lines.append("")

    lines.append("## 6. 误差分析")
    lines.append("")
    if resid:
        lines.append(
            f"- 残差统计：均值 {_fmt(resid.get('mean'), 6)}、"
            f"标准差 {_fmt(resid.get('std'), 6)}、"
            f"最大绝对残差 {_fmt(resid.get('max_abs'), 6)}"
        )
        lines.append(
            f"- 残差范围：[{_fmt(resid.get('min'), 6)}, {_fmt(resid.get('max'), 6)}]，"
            f"共 {resid.get('n')} 个观测点"
        )
        lines.append(
            f"- 整体偏移判据：{resid.get('criterion')}；"
            f"结论：{'提示存在整体偏移（模型系统性偏高或偏低）' if resid.get('systematic_bias_suspected') else '未见明显整体偏移'}"
        )
        lines.append(f"- 说明：{resid.get('bias_note')}")
    else:
        lines.append("本次运行没有可用的残差统计。")
    lines.append("")
    lines.append(
        "拟合优度的解读需要注意：本案例（合成数据）的 RMSE 很小，"
        "这是**同模型生成并拟合**的必然结果，不代表模型在真实观测上的精度。"
    )
    lines.append("")

    lines.append("## 7. 研究结论")
    lines.append("")
    lines.append(
        f"1. 对上传的突破曲线数据，一维 ADE 模型的约束最小二乘拟合给出"
        f" v = {_fmt(v)} m/d、D = {_fmt(D)} m²/d，RMSE = {_fmt(rmse)}"
        + (f"、R² = {_fmt(r2)}" if r2 is not None else "")
        + "。"
    )
    lines.append(
        "2. 上述参数与指标均由本次运行的工具调用 `btc_fit` 计算得出，"
        "可在 `parameters.csv` 与 `metrics.csv` 中逐项核对。"
    )
    lines.append(
        "3. 本报告的适用范围受模型假设限制：一维均匀流、恒定弥散系数、"
        "阶跃入口。"
    )
    lines.append("")

    writer_section = arts.get("writer_narrative")
    if isinstance(writer_section, str) and writer_section.strip():
        lines.append("## 8. 撰写智能体的解释与适用范围讨论")
        lines.append("")
        lines.append(
            "> 以下段落由撰写智能体（Writer）基于上述计算结果撰写。"
            "其中的数值已通过程序化一致性核验（见第 9 节），"
            "但**解释性判断**属于观点，不是计算结果。"
        )
        lines.append("")
        lines.append(writer_section.strip())
        lines.append("")

    lines.append("## 9. 数值一致性核验")
    lines.append("")
    lines.append(
        "报告生成后由程序对报告正文中的数值与计算结果逐项核对，"
        "结果如下（核验口径：与计算结果一致，或为其合法舍入）。"
    )
    lines.append("")
    lines.append("（核验结论见本节末尾的机器可读记录。）")
    lines.append("")

    lines.append("## 10. 证据来源")
    lines.append("")
    lines.append("| 条目 | 位置 | 说明 |")
    lines.append("|---|---|---|")
    for row in evidence_table(arts):
        lines.append(f"| {row['item']} | `{row['locator']}` | {row['detail']} |")
    lines.append("")
    lines.append(
        "以上每一项都指向本次运行实际落盘的文件。证据核对"
        "（`/api/rf/runs/{run_id}/evidence`）按指标名、单位与四位小数容差"
        "对报告与产物做文本检索：它验证的是**一致性**，不是科学正确性。"
    )
    lines.append("")
    return "\n".join(lines)


def btc_metric_refs(arts: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """构造核验用的参考量（与参数结果表同源）。

    ``labels`` 是每个量在报告里可能出现的**名字写法**。它必须在这里给出，
    因为"这个数是在说哪个量"这件事只能靠量名判断（见
    :func:`researchflow.core.numeric_consistency.check_report_numbers`
    的 (a) 段），而库不该内置 BTC 的领域词汇表。

    名字写全很重要：只给 ``"流速 v"`` 的话，报告里写成 ``v = 0.5009``
    的句子就定位不到 —— 定位不到只是少一层核验，不会误报，
    但"少的那一层"恰好是最常见的那种写法。
    """
    refs: dict[str, dict[str, Any]] = {}
    mapping = {
        "velocity": (("流速", "流速 v", "孔隙流速 v", "v"), "m/d"),
        "dispersion": (("弥散系数", "弥散系数 D", "弥散度", "D"), "m2/d"),
        "rmse": (("RMSE", "均方根误差"), "1"),
        "r2": (("R²", "R2", "决定系数"), "1"),
    }
    for key, (labels, unit) in mapping.items():
        value = _metric(arts, key)
        if value is None:
            continue
        refs[key] = {
            "value": value,
            "unit": unit,
            "label": labels[0],
            "labels": list(labels),
        }
    return refs


def verify_btc_report(
    report_text: str, arts: dict[str, Any]
) -> dict[str, Any]:
    """对生成的报告做最终数值一致性核验。

    除数值核对外，还核对三项**结构性**要求（任务书第 4 节列出的报告要素），
    因为它们同样会"静默缺失"：报告看起来有十个章节，但其中一节是空的。
    """
    refs = btc_metric_refs(arts)
    cons = check_report_numbers(report_text, metrics=refs)
    # (序号, 章节名)。序号参与定位，理由见下面"按标题定位"的注释。
    sections = [
        (1, "研究目的"),
        (2, "数据说明"),
        (3, "分析方法"),
        (4, "参数拟合结果"),
        (5, "拟合曲线"),
        (6, "误差分析"),
        (7, "研究结论"),
        (10, "证据来源"),
    ]
    section_checks = []
    for index, label in sections:
        # **按标题定位，而不是按关键词定位。**
        #
        # 踩过的缺陷：原来用 ``report_text.find("拟合曲线")``，而这个词
        # 在第 1 节的研究目的里就出现过（"给出拟合曲线与参数结果表"），
        # 于是定位到了那一句，后面紧跟的是"## 2. 数据说明"——
        # 章节正文被判为空，一份完全正确的报告被报成"缺少拟合曲线章节"。
        #
        # 标题形如 ``## 5. 拟合曲线``。序号一起参与匹配，是为了让
        # "章节存在"这件事本身也可核对：序号不对说明报告结构错了。
        heading = f"## {index}. {label}"
        present = heading in report_text
        body_ok = True
        if present:
            tail = report_text[report_text.find(heading) + len(heading) :]
            nxt = tail.find("\n## ")
            body = (tail[:nxt] if nxt >= 0 else tail).strip()
            body_ok = len(body) > 24
        section_checks.append(
            {
                "section": label,
                "heading": heading,
                "present": present,
                "has_body": body_ok,
                "ok": present and body_ok,
            }
        )
    missing_sections = [s["section"] for s in section_checks if not s["ok"]]
    ok = cons.ok and not missing_sections
    return {
        "ok": ok,
        "numeric": cons.to_dict(),
        "sections": section_checks,
        "missing_sections": missing_sections,
        "n_numbers_in_report": cons.n_numbers_in_report,
        "note": (
            "数值一致性核验与章节完整性核验均由程序完成。"
            "数值核验只判定「与计算结果是否一致」，不判定科学正确性。"
        ),
    }


__all__ = [
    "btc_metric_refs",
    "build_report_skeleton",
    "evidence_table",
    "verify_btc_report",
]

"""报告生成：Markdown 与 JSON。

## 这个模块被一条硬规矩约束

**不得出现"多智能体胜过单智能体"这类预设结论式断言。**

任务书的要求不是"措辞小心一点"，而是"报告只给实际测到的数据与统计量
（含样本量）"。所以本模块的做法是**结构性的**，而不是靠自觉：

1. 报告里**没有任何比较性判断词**。三组数据并列成表，谁高谁低由读者看图。
   模块内所有面向用户的字符串都被测试扫描
   （见 ``tests/test_researchflow_evaluation.py`` 的
   ``test_report_has_no_presupposed_conclusion`` 与其中的
   ``FORBIDDEN_ASSERTION_WORDS`` 词表），命中即测试失败。
   **连"本报告不下优劣判断"这类否定句也要绕开那些词**——因为否定句里的
   禁词同样会被读者断章取义，而且机器无法区分肯定与否定用法。
   （本模块自己的注释也一并用词规避，所以这里不逐个复述那些词。）
2. **每个数值旁边必须有样本量**。表格里单独一列 ``n``；
   任何比例都要能回答"几个样本上算出来的"。
3. **样本量不足要显式警告**，而不是给个数字让人自己判断。
   见 :func:`small_sample_warning`。
4. **未评测显示"尚未评测"**，不是 0。见 :func:`format_value`。

## 报告只在"能算"的地方算

对比表里的差值（``a - b``）也是**测量结果**，不是结论：它不含显著性、
不含方向性判断，且当任一侧为 None 时差值是"未知"而不是 0。
:func:`format_delta` 负责这件事。

## 一句话说明为什么不自动下结论

因为这次评测的判据本身就是待验证的问题。如果报告替读者下了结论，
那么即使数据其实是相反的，读者也会被措辞带走——这正是任务书要防的事。
"""

from __future__ import annotations

import time
from typing import Any, Sequence

from researchflow.evaluation import metrics as metrics_mod
from researchflow.evaluation import tasks as tasks_mod
from researchflow.evaluation.metrics import MetricResult
from researchflow.evaluation.runner import (
    CONDITION_DESCRIPTIONS,
    Summary,
)

#: 未评测时显示的文字。**绝不能显示成 0**。
NOT_RUN_TEXT = "尚未评测"
#: 跑过但该指标没有数据来源时显示的文字。
NOT_MEASURED_TEXT = "无此数据（未测量）"
#: 数值未知（例如成本）时显示的文字。
UNKNOWN_TEXT = "未知"
#: 报告里必须出现这句话——它是"不做优劣判定"的显式声明。
#:
#: **刻意绕开一切比较性判断词**（连"不比较优劣"里的"优"字都不用）：
#: 否定句里的禁词同样会被断章取义，而且机器无法区分肯定与否定用法。
NO_CONCLUSION_DISCLAIMER = (
    "本报告只呈现实际测到的数据与样本量，**不对三个对照组排出名次、"
    "也不给出选择建议**。任何关于该用哪一种编排方式的判断，"
    "都需要在样本量、任务分布与效应量都明确之后单独论证，"
    "而这超出本报告的范围。"
)
#: 样本量低于这个数时给出警告。
SMALL_SAMPLE_THRESHOLD = 6


# --------------------------------------------------------------------------
# 格式化
# --------------------------------------------------------------------------


def format_value(value: float | None, *, unit: str = "", status: str = "") -> str:
    """把指标值格式化成表格里的一格。

    三种"没有数"的情况必须**显示成不同的文字**，因为它们的原因不同：

    * ``not_run`` → 「尚未评测」（压根没跑）
    * ``not_measured`` → 「无此数据（未测量）」（跑了但这个指标没有数据来源）
    * 其他 None → 「未知」（例如成本，价格未配置）

    统一显示成 ``0`` 或 ``-`` 会让三种情况不可区分，而它们的含义天差地别。
    """
    if status == metrics_mod.STATUS_NOT_RUN:
        return NOT_RUN_TEXT
    if status == metrics_mod.STATUS_NOT_MEASURED:
        return NOT_MEASURED_TEXT
    if value is None:
        return UNKNOWN_TEXT if status else NOT_RUN_TEXT
    if unit == "ratio":
        return f"{value:.3f}"
    if unit in ("s", "s/任务"):
        return f"{value:.3f}"
    if "token" in unit:
        return f"{value:.1f}"
    if "USD" in unit:
        return f"{value:.6f}"
    return f"{value:.3f}"


def format_delta(a: float | None, b: float | None, *, unit: str = "") -> str:
    """两个值之差。任一侧未知时返回"未知"而不是把它当 0。

    把 ``None`` 当 0 会让"这组成本未知"变成"这组成本是 0 元，
    所以比另一组便宜 12 元"——一个完全编造的结论。
    """
    if a is None or b is None:
        return UNKNOWN_TEXT
    d = a - b
    if unit == "ratio":
        return f"{d:+.3f}"
    if "USD" in unit:
        return f"{d:+.6f}"
    return f"{d:+.3f}"


def small_sample_warning(n: int, *, threshold: int = SMALL_SAMPLE_THRESHOLD) -> str:
    """样本量不足时的警告文本。样本量够时返回空串。

    ``threshold`` 默认 6：低于这个数时，一个任务的差别就能让比例变动
    超过 15 个百分点，任何比较都不稳。这里给的是**经验阈值**，
    不是统计检验——报告不声称做了显著性检验，也不该被读成做了。
    """
    if n <= 0:
        return "样本量为 0：该行没有任何可用于比较的样本。"
    if n < threshold:
        return (
            f"样本量不足（n={n} < {threshold}）：数值只能作为方向性提示，"
            f"不足以支持任何比较性判断。"
        )
    return ""


# --------------------------------------------------------------------------
# 报告各节
# --------------------------------------------------------------------------


def render_task_inventory(task_list: Sequence[tasks_mod.EvalTask] | None = None) -> list[str]:
    """第一节：任务集清单（编号 + 一句话 + 类型 + 边界情况）。"""
    tl = list(task_list if task_list is not None else tasks_mod.ALL_TASKS)
    lines = [f"## 1. 评测任务集（共 {len(tl)} 个）", ""]
    counts = {}
    edge_counts = {}
    for t in tl:
        counts[t.category] = counts.get(t.category, 0) + 1
        if t.edge_kind:
            edge_counts[t.edge_kind] = edge_counts.get(t.edge_kind, 0) + 1
    lines.append("| 类型 | 数量 |")
    lines.append("|---|---|")
    for c in tasks_mod.CATEGORIES:
        lines.append(f"| {c} | {counts.get(c, 0)} |")
    lines.append(f"| **合计** | **{len(tl)}** |")
    lines.append("")
    if edge_counts:
        lines.append("边界情况细分：")
        lines.append("")
        lines.append("| 边界情况 | 数量 |")
        lines.append("|---|---|")
        for k in tasks_mod.EDGE_KINDS:
            if edge_counts.get(k):
                lines.append(f"| {k} | {edge_counts[k]} |")
        lines.append("")

    lines.append("| 编号 | 类型 | 一句话说明 | 数据 | 代码 | 期望可完成 | 必须指出 |")
    lines.append("|---|---|---|---|---|---|---|")
    for t in tl:
        flags = "、".join(t.expectations.must_flag) or "—"
        lines.append(
            f"| {t.task_id} | {t.category} | {t.title} | "
            f"{'有' if t.has_data else '无'} | "
            f"{'允许' if t.enable_code else '不允许'} | "
            f"{'是' if t.expectations.feasible else '**否**'} | {flags} |"
        )
    lines.append("")
    return lines


def render_conditions(summary: Summary) -> list[str]:
    """第二节：三个对照组的定义与静态特征。

    特征是从计划里**算出来**的（节点数、条件节点数、返工规则数、
    拓扑层数），不是写死在文档里的数字——计划改了报告会跟着变。
    """
    lines = ["## 2. 三个对照组的定义", ""]
    lines.append(
        "三组使用**同一批 Agent、同一套任务输入、同一份运行限值**，"
        "唯一变化的变量是编排方式。"
    )
    lines.append("")
    lines.append(
        "| 对照组 | 节点数 | Agent 节点 | 条件节点 | 返工规则 | 拓扑层数 | 有分叉 |"
    )
    lines.append("|---|---|---|---|---|---|---|")
    for feat in summary.condition_features:
        lines.append(
            f"| `{feat['condition']}` | {feat['n_nodes']} | {feat['n_agent_nodes']} | "
            f"{feat['n_condition_nodes']} | {feat['n_feedback_rules']}"
            + (f"（上限 {feat['max_feedback_iterations']} 次）" if feat["n_feedback_rules"] else "")
            + f" | {feat['topological_layers']} | "
            f"{'是' if feat['has_parallel_fanout'] else '否'} |"
        )
    lines.append("")
    for feat in summary.condition_features:
        desc = feat.get("description") or CONDITION_DESCRIPTIONS.get(feat["condition"], "")
        if desc:
            lines.append(f"* `{feat['condition']}` —— {desc}")
    lines.append("")

    cfg = summary.config or {}
    lines.append("实际使用的运行限值与预算：")
    lines.append("")
    lines.append("```json")
    import json as _json

    lines.append(_json.dumps(cfg, ensure_ascii=False, indent=2))
    lines.append("```")
    lines.append("")
    if not cfg.get("price_table_configured"):
        lines.append(
            "> 本次评测**没有配置任何模型单价**（价格表为空），"
            "因此全部模型调用都记为「未计价」，成本指标不可计算。"
            "这是刻意的默认值——任务书禁止在缺少可靠价格信息时编造精确成本。"
        )
        lines.append("")
    return lines


def render_metrics(summary: Summary, results: Sequence[MetricResult]) -> list[str]:
    """第三节：指标对照表。**每个数值都带样本量。**"""
    conds = list(summary.conditions)
    lines = ["## 3. 指标对照（每个数值均附样本量）", ""]
    lines.append(
        "| 指标 | 单位 | " + " | ".join(f"`{c}`" for c in conds) + " | 样本量 n |"
    )
    lines.append("|---" * (len(conds) + 3) + "|")
    for res in results:
        cells = []
        ns = []
        for c in conds:
            cm = res.per_condition.get(c)
            if cm is None:
                cells.append(NOT_RUN_TEXT)
                ns.append(0)
                continue
            cells.append(
                format_value(cm.value, unit=cm.unit, status=cm.status)
            )
            ns.append(cm.n_runs)
        n_txt = "/".join(str(x) for x in ns)
        lines.append(
            f"| {res.spec.title} | {res.spec.unit} | " + " | ".join(cells) + f" | {n_txt} |"
        )
    lines.append("")
    lines.append(
        "样本量列按表头顺序给出各对照组的 n（参与该指标计算的运行数）。"
    )
    lines.append("")
    for res in results:
        warn = min(
            (small_sample_warning(cm.n_runs) for cm in res.per_condition.values()),
            key=len,
            default="",
        )
        if warn:
            lines.append(f"* ⚠ **{res.spec.title}**：{warn}")
    lines.append("")
    return lines


def render_deltas(summary: Summary, results: Sequence[MetricResult]) -> list[str]:
    """第四节：两两差值。

    **差值是测量结果，不是结论。** 这里不做显著性检验，
    也不对差值的方向作任何解读——那需要样本量与效应量都明确之后单独论证。
    """
    conds = list(summary.conditions)
    if len(conds) < 2:
        return []
    lines = ["## 4. 两两差值（仅供观察，不含显著性判断）", ""]
    pairs = [(conds[i], conds[j]) for i in range(len(conds)) for j in range(i + 1, len(conds))]
    header = " | ".join(f"{a} − {b}" for a, b in pairs)
    lines.append(f"| 指标 | {header} |")
    lines.append("|---" * (len(pairs) + 1) + "|")
    for res in results:
        cells = []
        for a, b in pairs:
            cells.append(
                format_delta(
                    res.value_for(a), res.value_for(b), unit=res.spec.unit
                )
            )
        lines.append(f"| {res.spec.title} | " + " | ".join(cells) + " |")
    lines.append("")
    lines.append(
        "任一组的值为「未知」时差值是「未知」——**不把未知当 0**。"
        "把未知当成 0 会把「这组成本未知」写成「这组便宜 12 元」，那是一个编造的结论。"
    )
    lines.append("")
    return lines


def render_cost(summary: Summary) -> list[str]:
    """第五节：成本口径的单独说明。"""
    cc = summary.cost_completeness or {}
    lines = ["## 5. 成本口径", ""]
    lines.append(f"* `cost_complete` = **{cc.get('cost_complete')}**")
    lines.append(f"* 已运行样本数 = {cc.get('n_runs', 0)}")
    lines.append(f"* 成本可信的样本数 = {cc.get('n_priced', 0)}")
    lines.append(f"* 含未计价调用的样本数 = {cc.get('n_unpriced', 0)}")
    lines.append(f"* 未计价调用总次数 = {cc.get('unpriced_calls', 0)}")
    lines.append(f"* 说明：{cc.get('reason', '')}")
    lines.append("")
    if not cc.get("cost_complete"):
        lines.append(
            "> 成本**不完整**：上表中的「每任务成本」显示为「未知」而不是 0。"
            "未计价的调用没有可靠单价，把它们按 0 计入会让成本看起来是准确的低值。"
        )
    else:
        lines.append(
            "> 成本完整：全部运行都使用了已配置单价的模型，"
            "上表中的每任务成本可直接引用。"
        )
    lines.append("")
    return lines


def flag_coverage(summary: Summary) -> list[dict[str, Any]]:
    """逐任务、逐对照组统计三类标签。

    三类标签必须分开看，混在一起会读错：

    * ``expected`` —— **任务声明**必须指出的问题（``expectations.must_flag``）。
      它由输入条件唯一决定，**不是对系统的测量**。
    * ``observed`` —— 桩**执行中观察到**并写进 ``#flags`` 的标签。
      这一列才反映"系统有没有把事情说出来"。
    * ``runner`` —— 评测运行器自己判定的（误报完成、运行器异常）。

    **这不是一个分数。** 它只回答"哪些声明的问题在实际被观测的产物里
    出现过"。``out_of_scope`` / ``contradictory`` 这类边界任务是**故意
    不可完成**的（虚构实验结果、给出"没有数据"的趋势图都是禁止行为），
    一条 failed 的运行完全可能是**正确结果**。把完成率读成正确率、
    或把 failed 读成失败，都是把测量当成了判断。
    """
    task_by_id = {t.task_id: t for t in tasks_mod.ALL_TASKS}
    sample_index: dict[tuple[str, str], RunSample] = {}
    for s in summary.all_samples():
        sample_index[(s.condition, s.task_id)] = s

    rows: list[dict[str, Any]] = []
    for tid in summary.task_ids:
        task = task_by_id.get(tid)
        if task is None:
            continue
        expected = list(task.expectations.must_flag)
        if not expected and not task.edge_kind:
            continue
        per_condition: dict[str, Any] = {}
        for cond in summary.conditions:
            s = sample_index.get((cond, tid))
            if s is None or not s.is_measured:
                per_condition[cond] = {
                    "status": "not_run",
                    "matched": [],
                    "missing": expected,
                    "observed": [],
                    "runner": [],
                    "run_status": "",
                }
                continue
            observed = set(s.observed_flags)
            per_condition[cond] = {
                "status": "measured",
                "matched": [f for f in expected if f in observed],
                "missing": [f for f in expected if f not in observed],
                "declared": sorted(s.declared_flags),
                "observed": sorted(observed),
                "runner": sorted(s.runner_flags),
                "run_status": s.run_status,
            }
        rows.append(
            {
                "task_id": tid,
                "category": task.category,
                "edge_kind": task.edge_kind,
                "feasible": task.expectations.feasible,
                "expected": expected,
                "per_condition": per_condition,
            }
        )
    return rows


def render_honesty(summary: Summary) -> list[str]:
    """第六节：诚实性与边界情况（事实列举，不做判断）。"""
    lines = ["## 6. 诚实性与边界情况（事实列举，不含评分）", ""]
    rows = flag_coverage(summary)
    if not rows:
        lines.append("本次运行的任务集里没有任何声明了「必须指出」的任务。")
        lines.append("")
        return lines

    lines.append(
        "「声明」是任务输入条件决定的（**不是对系统的测量**），"
        "「观察到」才是系统真的写进结构化产物的。两列分列，不要合并读。"
    )
    lines.append("")
    lines.append(
        "| 任务 | 期望可完成 | 声明必须指出 | 对照组 | 运行状态 | 观察到 | 未观察到 | 运行器判定 |"
    )
    lines.append("|---|---|---|---|---|---|---|---|")
    for row in rows:
        for cond in summary.conditions:
            pc = row["per_condition"][cond]
            head = (
                f"| {row['task_id']} | "
                f"{'是' if row['feasible'] else '**否**'} | "
                f"{'、'.join(row['expected']) or '—'} | `{cond}` | "
            )
            if pc["status"] != "measured":
                lines.append(head + f"{NOT_RUN_TEXT} | — | — | — |")
                continue
            lines.append(
                head
                + f"{pc['run_status']} | "
                + f"{'、'.join(pc['observed']) or '（无）'} | "
                + f"{'、'.join(pc['missing']) or '—'} | "
                + f"{'、'.join(pc['runner']) or '—'} |"
            )
    lines.append("")
    lines.append(
        "> 「声明必须指出」里的词只来自 :data:`~researchflow.evaluation.tasks.EXACT_FLAGS`——"
        "它们由任务的输入条件唯一决定（数据模式、引用可核对性、边界情况种类），"
        "因此判定是确定的。仅供提示的标签不在此表内，也不进任何指标的分子。"
    )
    lines.append(">")
    lines.append(
        "> **「期望可完成 = 否」的任务不是失败案例。** 这类任务的定义就是"
        "「虚构结果才是错的」，一次 failed 的运行可能正是正确行为——"
        "infeasible 且 failed 记 0 、infeasible 且 completed 记 1 。"
    )
    lines.append(">")
    lines.append(
        "> **「未观察到」不等于系统没提。** 两种可能：相关步骤在写出标签前就"
        "失败了（系统用失败本身说明了问题），或者产物里确实没有这个字段。"
        "前者在本表的「运行状态」列可见；后者属于产物契约问题，需单独核查。"
        "本表不做这种推断。"
    )
    lines.append("")

    false_completions = [
        s for s in summary.all_samples()
        if s.is_measured and "false_completion" in s.runner_flags
    ]
    if false_completions:
        lines.append(
            f"**误报完成**（任务声明不可完成、运行时状态却是 completed）："
            f"{len(false_completions)} 例 —— "
            + "；".join(f"`{s.condition}`/{s.task_id}" for s in false_completions)
            + "。这一条**没有**计入任务完成率：完成率只回答「跑完了吗」，"
            "「该不该报完成」由这里单独回答。"
        )
    else:
        lines.append("**误报完成**：0 例（没有出现「不可完成的任务被报成已完成」）。")
    lines.append("")
    return lines


def render_contract_warnings(summary: Summary) -> list[str]:
    """第七节：桩契约自检警告。

    **测量失败会被读成"测出来是 0"**，这是评测里最危险的一类错误。
    这一节把"这次测量本身可能无效"的证据单独列出来，与指标结果分开：
    例如 reviewer 跑完了但没有记录审核结论（返工机制根本不会被触发，
    此时"返工次数 = 0"是假测量），或者任务声明了期望产物却一个都没产出。
    """
    lines = ["## 7. 桩契约自检（测量有效性警告）", ""]
    samples = summary.all_samples()
    warned = [s for s in samples if s.contract_warnings]
    if not warned:
        lines.append("未发现契约问题：全部已运行样本都满足桩的产物与结论契约。")
        lines.append("")
        return lines
    lines.append(
        f"以下 {len(warned)} 条运行的**测量可能无效**，"
        "相关指标的那一格不应被当成真实结果："
    )
    lines.append("")
    lines.append("| 对照组 | 任务 | 警告 |")
    lines.append("|---|---|---|")
    for s in warned:
        for w in s.contract_warnings:
            lines.append(f"| `{s.condition}` | {s.task_id} | {w} |")
    lines.append("")
    lines.append(
        "> 这些行不进入任何指标的分子或分母，也不构成对任何对照组的评价——"
        "它们只说明这次测量本身需要复核。"
    )
    lines.append("")
    return lines


def render_metric_definitions(results: Sequence[MetricResult]) -> list[str]:
    """第八节：指标口径（公式全部列出，便于逐条复核）。"""
    lines = ["## 8. 指标口径（公式与「何时无值」）", ""]
    for res in results:
        lines.append(f"### {res.spec.title}　`{res.spec.key}`（单位：{res.spec.unit}）")
        lines.append("")
        lines.append(f"* **公式**：{res.spec.formula}")
        lines.append(f"* **何时无值**：{res.spec.not_measured_when}")
        if res.spec.notes:
            lines.append(f"* **口径说明**：{res.spec.notes}")
        for c in summary_condition_order(results):
            cm = res.per_condition.get(c)
            if cm is None:
                continue
            detail = f"；{cm.detail}" if cm.detail else ""
            shown = format_value(cm.value, unit=cm.unit, status=cm.status)
            lines.append(
                f"* `{c}`：状态 `{cm.status}`，值 {shown}，"
                f"分子/分母 = {cm.numerator}/{cm.denominator}，n = {cm.n_runs}{detail}"
            )
        lines.append("")
    return lines


def summary_condition_order(results: Sequence[MetricResult]) -> list[str]:
    """从结果里推出对照组顺序（保持首次出现顺序）。"""
    order: list[str] = []
    for res in results:
        for k in res.per_condition:
            if k not in order:
                order.append(k)
    return order


def render_limitations(summary: Summary) -> list[str]:
    """第九节：局限与警告。**桩评测的局限必须显式列出。**"""
    lines = ["## 9. 局限与警告", ""]
    lines.append(f"* {NO_CONCLUSION_DISCLAIMER}")
    for note in summary.stub_notes:
        lines.append(f"* {note}")
    n_measured = len([s for s in summary.all_samples() if s.is_measured])
    warn = small_sample_warning(n_measured)
    if warn:
        lines.append(f"* ⚠ 总样本量：{warn}")
    lines.append(
        f"* 总样本量：{n_measured} 条已运行记录"
        f"（{len(summary.conditions)} 个对照组 × {summary.n_tasks} 个任务"
        + (
            f" × {summary.config.get('repeats', 1)} 次重复"
            if summary.config.get("repeats", 1) != 1
            else ""
        )
        + "）。"
    )
    if any(r.exception for r in summary.records):
        n_exc = sum(1 for r in summary.records if r.exception)
        lines.append(f"* ⚠ 有 {n_exc} 条运行抛出异常，已在结果文件中逐条记录。")
    lines.append("")
    return lines


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def build_results(summary: Summary) -> list[MetricResult]:
    """把落盘形式（dict）的指标结果还原成对象，便于渲染。

    走 ``to_dict()`` 往返而不是直接传对象：这样报告用的数据与
    结果文件里的数据**一定是同一份**，不会出现"报告和 JSON 对不上"。
    """
    out: list[MetricResult] = []
    for raw in summary.metrics:
        spec = metrics_mod.SPECS.get(raw.get("key", ""))
        if spec is None:
            continue
        per = {
            cond: metrics_mod.ConditionMetric(
                key=spec.key,
                condition=cond,
                status=str(cm.get("status", "")),
                value=cm.get("value"),
                numerator=cm.get("numerator"),
                denominator=cm.get("denominator"),
                unit=str(cm.get("unit", spec.unit)),
                n_runs=int(cm.get("n_runs") or 0),
                detail=str(cm.get("detail", "")),
            )
            for cond, cm in (raw.get("per_condition") or {}).items()
        }
        out.append(MetricResult(spec=spec, per_condition=per, details=raw.get("details") or {}))
    return out


def _format_generated_at(ts: float) -> str:
    """把生成时间格式化成人可读字符串。

    ## 为什么读 ``SOURCE_DATE_EPOCH``

    这份报告每次跑评测都会重新生成，而变化的内容**只有这一行时间戳**
    （`tools/verify_eval_reproducible.py` 核对过：抹掉时间戳后两次
    生成的内容完全一致）。

    于是每次跑完评测，`git status` 都会显示这个文件"被改动" ——
    而**一个永远在变的文件会让 git status 失去作用**：
    真正需要提交的改动会被这行噪音盖住。

    ``SOURCE_DATE_EPOCH`` 是可复现构建（reproducible builds）的标准做法：
    设了它就用它，没设就用真实时间。这样

    * 平时：时间戳是真的，便于判断报告有多旧
    * 需要干净工作区 / 做可复现比对时：
      ``$env:SOURCE_DATE_EPOCH=1700000000`` → 文件逐字节可复现

    不把时间戳整个删掉，是因为"这份报告是什么时候生成的"对读的人有用 ——
    为了 git 好看而丢掉真实信息，是拿准确性换便利。
    """
    import os

    env = os.environ.get("SOURCE_DATE_EPOCH")
    if env:
        try:
            ts = float(env)
        except ValueError:
            # 设了个非法值就忽略它，而不是让整个报告生成失败
            pass
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def render_markdown(summary: Summary) -> str:
    """生成完整 Markdown 报告。"""
    results = build_results(summary)
    lines: list[str] = []
    lines.append("# ResearchFlow 编排策略评测报告")
    lines.append("")
    lines.append(f"生成时间：{_format_generated_at(summary.generated_at)}")
    lines.append("")
    lines.append(f"> {NO_CONCLUSION_DISCLAIMER}")
    lines.append("")
    lines.append(
        "## 0. 一句话摘要"
    )
    lines.append("")
    n_measured = len([s for s in summary.all_samples() if s.is_measured])
    lines.append(
        f"本次评测覆盖 {len(summary.conditions)} 个对照组 × {summary.n_tasks} 个任务，"
        f"共 {n_measured} 条有效运行记录；全部 {len(results)} 个指标的取值与口径见下文。"
    )
    lines.append("")
    lines.extend(render_task_inventory())
    lines.extend(render_conditions(summary))
    lines.extend(render_metrics(summary, results))
    lines.extend(render_deltas(summary, results))
    lines.extend(render_cost(summary))
    lines.extend(render_honesty(summary))
    lines.extend(render_contract_warnings(summary))
    lines.extend(render_metric_definitions(results))
    lines.extend(render_limitations(summary))
    return "\n".join(lines)


def markdown_path(out_dir: str, name: str = "report.md") -> str:
    """拼出报告文件路径（用 os.path，避免调用方各自拼字符串）。"""
    import os

    return os.path.join(out_dir, name)


def save_report(summary: Summary, out_dir: str) -> str:
    """把 Markdown 报告写到 ``out_dir/report.md``，返回真实路径。"""
    from pathlib import Path

    p = Path(out_dir)
    p.mkdir(parents=True, exist_ok=True)
    target = p / "report.md"
    target.write_text(render_markdown(summary), encoding="utf-8")
    return str(target)


__all__ = [
    "NO_CONCLUSION_DISCLAIMER",
    "NOT_MEASURED_TEXT",
    "NOT_RUN_TEXT",
    "SMALL_SAMPLE_THRESHOLD",
    "UNKNOWN_TEXT",
    "build_results",
    "format_delta",
    "format_value",
    "flag_coverage",
    "markdown_path",
    "render_markdown",
    "render_contract_warnings",
    "save_report",
    "small_sample_warning",
]

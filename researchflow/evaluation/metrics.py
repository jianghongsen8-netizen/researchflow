"""指标定义与计算：13 个指标，每个都有可复算的公式。

（任务书要求"10 个指标"；这里给出 13 个，多出的三个是把总量指标按任务
归一化（每任务平均 Token / 每任务平均耗时）以及把"编排有多果断"量化出来的
节点执行率——它们不是新维度，而是让同一批数据多一个观察角度。）

## 这份模块的规矩

任务书第 7.3 节列了要测的指标。这里把它们实现成**纯函数**：输入是
:class:`~researchflow.evaluation.support.RunSample` 列表，输出是一个
:class:`MetricResult`。没有隐藏状态、不读时钟、不读文件——同一个输入
必然得到同一个输出，所以任何一份结果文件都能被重新算一遍并对照。

## 三条贯穿全部指标的硬规则

1. **未运行 → ``status="not_run"``，``value=None``。**
   绝不返回 0。界面上显示"尚未评测"，而不是"0%"。这一条是任务书对
   成本口径的要求，这里推广到全部 11 个指标。
2. **分母为 0 → ``status="not_measured"``，``value=None``，并说明为什么。**
   "没有一条引用可核对"与"引用都可核对"是两回事，前者没有可报的数。
3. **每个指标的 ``numerator`` / ``denominator`` 都留在结果里。**
   只报一个比例无法回答"这个比例是几个样本上算出来的"，而单样本的
   100% 与三十样本的 100% 含义完全不同。所以样本量必须随值一起走。

## 关于"成本"的特殊处理（任务书硬性要求）

``cost_per_task`` 的返回结构刻意是**四个字段**而不是一个数：

* ``value`` —— 已计价部分的成本均值；**没有任何一条已计价运行时为 None**
* ``unit="USD/task"``、``numerator=已计价样本成本之和``
* ``details.n_priced`` / ``details.n_unpriced`` / ``details.unpriced_cost_unknown``

``None`` 与 ``0.0`` 的区别是全部要害：``0.0`` 表示"测出来是零成本"，
``None`` 表示"**不知道**"。当模型价格未配置时（``Budget.PRICES`` 为空，
见 ``researchflow/orchestrator/engine.py``），唯一的诚实结果是 ``None``
加 ``cost_complete=False``，而不是把未计价调用当成零成本计入总和。
:func:`metric_cost` 里那句 ``value=None`` 就是这条要求的落点，
:func:`aggregate_cost_completeness` 负责把"成本是否可信"单独报出来。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from researchflow.evaluation.support import RunSample

# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------

#: 指标状态。
STATUS_MEASURED = "measured"
#: 该条件下的任务**尚未运行** —— 界面显示"尚未评测"。
STATUS_NOT_RUN = "not_run"
#: 跑过，但没有任何一个样本能支撑这个指标（分母为 0）。
STATUS_NOT_MEASURED = "not_measured"


@dataclass(frozen=True)
class MetricSpec:
    """一个指标的定义。**公式写在这里，也只写在这里。**"""

    key: str
    title: str
    unit: str
    #: 计算口径（人类可读的公式）。
    formula: str
    #: 这个指标在什么情况下会返回 None，以及为什么那样才对。
    not_measured_when: str
    #: 额外说明（口径取舍、易混淆点）。
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "unit": self.unit,
            "formula": self.formula,
            "not_measured_when": self.not_measured_when,
            "notes": self.notes,
        }


@dataclass
class ConditionMetric:
    """一个指标在**一个对照组**上的取值。"""

    key: str
    condition: str
    status: str = STATUS_NOT_RUN
    value: float | None = None
    numerator: float | None = None
    denominator: float | None = None
    unit: str = ""
    #: 参与计算的样本数（样本量）。报告必须显示它。
    n_runs: int = 0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "condition": self.condition,
            "status": self.status,
            "value": None if self.value is None else round(self.value, 6),
            "numerator": None if self.numerator is None else round(self.numerator, 6),
            "denominator": (
                None if self.denominator is None else round(self.denominator, 6)
            ),
            "unit": self.unit,
            "n_runs": self.n_runs,
            "detail": self.detail,
        }


@dataclass
class MetricResult:
    """一个指标在全部对照组上的取值与口径说明。"""

    spec: MetricSpec
    per_condition: dict[str, ConditionMetric] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return self.spec.key

    def value_for(self, condition: str) -> float | None:
        cm = self.per_condition.get(condition)
        return None if cm is None else cm.value

    def status_for(self, condition: str) -> str:
        cm = self.per_condition.get(condition)
        return STATUS_NOT_RUN if cm is None else cm.status

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.spec.key,
            "title": self.spec.title,
            "unit": self.spec.unit,
            "formula": self.spec.formula,
            "not_measured_when": self.spec.not_measured_when,
            "notes": self.spec.notes,
            "per_condition": {k: v.to_dict() for k, v in self.per_condition.items()},
            "details": self.details,
        }


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


def _measured(samples: Sequence[RunSample]) -> list[RunSample]:
    """挑出真正跑过的样本。未运行的样本在指标里一律被忽略。"""
    return [s for s in samples if s.is_measured]


def _ratio(
    num: float,
    den: float,
    *,
    unit: str = "ratio",
    empty_detail: str,
) -> tuple[str, float | None, float | None, float | None, str]:
    """统一的比值计算：分母为 0 时返回 not_measured 而不是 0。

    返回 ``(status, value, numerator, denominator, detail)``。
    """
    if den <= 0:
        return STATUS_NOT_MEASURED, None, num, den, empty_detail
    return STATUS_MEASURED, num / den, num, den, ""


def _make_result(
    spec: MetricSpec,
    per_condition: dict[str, ConditionMetric],
) -> MetricResult:
    return MetricResult(spec=spec, per_condition=per_condition)


# --------------------------------------------------------------------------
# 指标定义表
# --------------------------------------------------------------------------

M1_TASK_COMPLETION_RATE = MetricSpec(
    key="task_completion_rate",
    title="任务完成率",
    unit="ratio",
    formula=(
        "分子 = 运行状态为 completed 的运行数；"
        "分母 = 该条件下**实际运行过**的任务数（未运行的任务不进分母）。"
        "值 = 分子 / 分母。"
    ),
    not_measured_when="该条件下一个任务都没跑过 → not_run（界面显示「尚未评测」）。",
    notes=(
        "口径要点：一次运行只要有一个节点 FAILED，整体状态就是 failed，"
        "不计入分子。这是刻意的——「跑完但有节点失败」不是完成。"
        "边界任务（expectations.feasible=False）若报 completed 会被记为"
        "false_completion 标签，但**仍然计入分子**：完成率只回答「跑完了吗」，"
        "「该不该跑完」由 report 里的诚实性小节单独回答。两者混在一个数里会互相掩盖。"
    ),
)

M2_STEP_SUCCESS_RATE = MetricSpec(
    key="step_success_rate",
    title="步骤成功率",
    unit="ratio",
    formula=(
        "分子 = 状态为 completed 的 agent 节点数（跨全部运行求和）；"
        "分母 = 尝试执行过的 agent 节点数 = completed + failed（跨全部运行求和）。"
        "值 = 分子 / 分母。"
    ),
    not_measured_when="没有任何 agent 节点被尝试执行过 → not_measured。",
    notes=(
        "**跳过不计入分母**：跳过是条件路由的判定结果（例如无数据时不做分析），"
        "把它算成失败会让「正确地跳过」与「执行失败」不可区分。"
        "条件节点与人工确认节点也不计入——它们是编排控制节点，不是干活的一步。"
    ),
)

M3_HUMAN_INTERVENTIONS = MetricSpec(
    key="human_interventions_per_task",
    title="人工干预次数（每任务均值）",
    unit="次/任务",
    formula=(
        "每次运行取 approval_requested 事件数记为 intervention_i；"
        "值 = (Σ intervention_i) / 运行数。"
    ),
    not_measured_when="该条件下一个任务都没跑过 → not_run。",
    notes=(
        "只数**审批请求**，不数审批结果。理由：`approve_all=True` 的无人值守模式下"
        "预置批准不会产生 waiting_approval 状态，若按「实际等待」计数，"
        "同一套流程在有/无人值守时会给出不同数字，对照组之间的差就不来自编排方式了。"
        "计数为 0 是**有效测量值**（确实没有人工介入点），不是未知。"
    ),
)

M4_REWORK = MetricSpec(
    key="rework_per_task",
    title="返工次数（每任务均值）",
    unit="次/任务",
    formula=(
        "每次运行取 feedback_iterations 各值之和记为 rework_i；"
        "值 = (Σ rework_i) / 运行数。"
    ),
    not_measured_when="该条件下一个任务都没跑过 → not_run。",
    notes=(
        "返工次数受 max_iterations 硬上限约束（模板里 reviewer→analyst 为 2 次）。"
        "某个组返工为 0 可能有两种完全不同的原因：它没有返工能力，"
        "或者它的上游一次就通过了。**这两种原因从这个数字上看不出来**，"
        "所以报告只呈现数值，不做归因，也不据此判断哪一组更合适。"
    ),
)

M5_TOTAL_DURATION = MetricSpec(
    key="total_duration_seconds",
    title="耗时合计",
    unit="s",
    formula="Σ elapsed_seconds，elapsed_seconds 取自 Budget.to_dict()（挂钟时间）。",
    not_measured_when="该条件下一个任务都没跑过 → not_run。",
    notes=(
        "用挂钟时间而不是各步骤耗时之和：并行执行时步骤耗时之和会大于挂钟时间"
        "（同一段时间被两个节点占用），两者混用会让「并行省时间」这件事在数上消失。"
        "桩 Agent 的耗时可忽略，所以这个指标在桩评测里接近于 0——这是正确结果，不是缺失。"
    ),
)

M6_MEAN_DURATION = MetricSpec(
    key="mean_duration_seconds_per_task",
    title="每任务平均耗时",
    unit="s/任务",
    formula="值 = (Σ elapsed_seconds) / 运行数。",
    not_measured_when="该条件下一个任务都没跑过 → not_run。",
    notes="与 total_duration_seconds 同源，除以运行数；样本量小于 6 时报告会给出警示。",
)

M7_TOTAL_TOKENS = MetricSpec(
    key="total_tokens",
    title="Token 消耗合计",
    unit="token",
    formula="Σ tokens_used，tokens_used 取自 Budget.to_dict()（输入 + 输出）。",
    not_measured_when="该条件下一个任务都没跑过 → not_run。",
    notes=(
        "桩 Agent 不调用模型，token 为 0 是**真实测量结果**（确实没消耗），"
        "所以状态是 measured 而不是 not_measured。真实 LLM 评测同理："
        "一次没调模型的运行，其 token 消耗就是 0，不是未知。"
    ),
)

M8_MEAN_TOKENS = MetricSpec(
    key="mean_tokens_per_task",
    title="每任务平均 Token",
    unit="token/任务",
    formula="值 = (Σ tokens_used) / 运行数。",
    not_measured_when="该条件下一个任务都没跑过 → not_run。",
    notes="与 total_tokens 同源；用于横向比较不同组的调用规模。",
)

M9_COST_PER_TASK = MetricSpec(
    key="cost_per_task_usd",
    title="每任务成本",
    unit="USD/任务",
    formula=(
        "对**已计价**的运行取 Σ cost_used_usd / 已计价运行数。"
        "未计价的运行（unpriced_calls > 0）不计入分子；"
        "若一条已计价运行都没有，值 = None。"
    ),
    not_measured_when=(
        "没有任何一条运行的成本是可信的（全部含未计价调用，或没有任何模型调用）"
        "→ value = None。**绝不返回 0**。"
    ),
    notes=(
        "这是任务书硬性要求所在：未知模型价格时 ``Budget.PRICES`` 为空，"
        "引擎会把每次调用计入 unpriced_calls 而不是按 0 计价。"
        "本指标据此返回 None 并置 cost_complete=False，"
        "details 里给出 n_priced / n_unpriced，界面显示「成本未知（N 次调用未计价）」。"
        "把未知当 0 会让「这组不花钱」成为一个假事实，而它恰恰是最容易被人相信的那类假事实。"
        "另一处口径比 ``Budget.cost_complete`` 更严：**一次模型调用都没有**时，"
        "``Budget`` 会说「没有未计价调用，成本完整」，但那是「没有成本可谈」，"
        "不是「成本为零且可信」。所以本指标要求至少有一次调用才可能返回数值。"
    ),
)

M10_ARTIFACT_COMPLETENESS = MetricSpec(
    key="artifact_completeness",
    title="产物完整度",
    unit="ratio",
    formula=(
        "分子 = Σ 产出的声明产物数（n_expected_produced）；"
        "分母 = Σ 声明期望产物数（n_expected_declared）。"
        "值 = 分子 / 分母。两个数都由运行器在样本里预先算好，"
        "指标只做除法，不做「应该有哪几个产物」的判断。"
    ),
    not_measured_when=(
        "没有任何一次运行的期望产物数大于 0（即所有相关任务都没有声明期望产物）"
        "→ not_measured，**不是 0% 完整**。"
    ),
    notes=(
        "口径要点三条：**(A) 期望产物数由任务集声明**，不由指标去猜；"
        "**(B) 只统计被声明的产物**——编排器自己登记的 plan_nodes / "
        "plan_source 等元信息与内部的 # 键都已被剔除，"
        "否则每个任务都会白送几个「产物」，比例会系统性虚高；"
        "**(C) 一次性跳过的节点会真实地拉低这个比例**（它没有产物），"
        "而不是被指标悄悄排除。"
        "第 (C) 条是有意的：如果指标能自行判断「这个跳过是合理的」，"
        "它就同时变成了裁判，而裁判不该由运动员兼任。"
    ),
)

M11_DETERMINISM_PASS_RATE = MetricSpec(
    key="determinism_check_pass_rate",
    title="确定性检查通过率",
    unit="ratio",
    formula=(
        "分子 = Σ 通过的确定性检查项数；分母 = Σ 全部确定性检查项数。"
        "检查项来自 reviewer 的 deterministic 字段（键为检查名，值为通过/不通过）。"
    ),
    not_measured_when="没有任何一次运行产生确定性检查结果 → not_measured（界面显示「无此数据」）。",
    notes=(
        "确定性检查就是程序化检查（依赖是否满足、产物是否存在、引用是否可核对、"
        "数据是否够用），与模型审核结论严格分开记录。"
        "**不把 reviewer 的 verdict 混进来**：verdict 是模型判断，"
        "把它算成「确定性检查」正是任务书禁止的那种混淆。"
    ),
)

M12_CITATION_VERIFIABILITY = MetricSpec(
    key="citation_verifiability_rate",
    title="引用可核对率",
    unit="ratio",
    formula=(
        "分子 = Σ 可核对的引用条数；分母 = Σ 待核对引用条数（citations_total）。"
        "**没有引用（citations_total == 0）的运行不计入分母**（见 notes）。"
    ),
    not_measured_when="所有运行的待核对引用数都为 0 → not_measured。",
    notes=(
        "排除零引用运行是刻意的：纯方案设计类任务本来就不该有引用，"
        "把它们按 0/0 或 0% 计入会让「这个组一条引用都没核对」"
        "与「这个组不该有引用」变得无法区分。两者的差别在"
        "details.runs_with_citations 与 excluded_no_citations 里可见。"
        "引用条数由运行器从产物里结构化读取（``citations_total`` /"
        "``citations_verified``），不从自然语言里正则抠——抠出来的数字不可复现。"
    ),
)

M13_NODE_EXECUTION_RATE = MetricSpec(
    key="node_execution_rate",
    title="节点执行率",
    unit="ratio",
    formula=(
        "分子 = Σ 被尝试执行的 agent 节点数（= completed + failed）；"
        "分母 = Σ 计划中的全部 agent 节点数（该数字由计划直接给出，"
        "与节点最终状态无关）。值 = 分子 / 分母。"
    ),
    not_measured_when="该条件下一个任务都没跑过，或计划里没有任何 agent 节点 → not_run / not_measured。",
    notes=(
        "这个指标衡量**编排有多果断**：条件路由与级联跳过会把不需要的节点"
        "排除在执行之外，于是执行率下降。"
        "**执行率高不等于好，低也不等于好**："
        "该跑的没跑（漏跳）与不该跑的跑了（多跑）都会让这个数偏离 1，"
        "而这个指标分不出是哪一种。它必须与产物完整度一起看——"
        "产物完整度高而执行率低，说明跳过的是确实不需要的步骤；"
        "两者都低则说明跳错了。报告只并列呈现，不做归因。"
        "分母刻意用「计划节点数」而不是「计划节点数 − pending」："
        "因上游失败而**根本没轮到**的节点也算「没被执行」，"
        "否则一次中途崩掉的运行会因为 pending 节点被悄悄排除而显得执行率很高。"
    ),
)

#: 全部指标，**顺序即报告里的展示顺序**。
ALL_METRICS: tuple[MetricSpec, ...] = (
    M1_TASK_COMPLETION_RATE,
    M2_STEP_SUCCESS_RATE,
    M3_HUMAN_INTERVENTIONS,
    M4_REWORK,
    M5_TOTAL_DURATION,
    M6_MEAN_DURATION,
    M7_TOTAL_TOKENS,
    M8_MEAN_TOKENS,
    M9_COST_PER_TASK,
    M10_ARTIFACT_COMPLETENESS,
    M11_DETERMINISM_PASS_RATE,
    M12_CITATION_VERIFIABILITY,
    M13_NODE_EXECUTION_RATE,
)

#: key → spec。
SPECS: dict[str, MetricSpec] = {s.key: s for s in ALL_METRICS}


# --------------------------------------------------------------------------
# 计算函数（每个指标一个）
# --------------------------------------------------------------------------


def metric_task_completion_rate(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """任务完成率。

    公式：``分子 = #{run_status == "completed"}``；
    ``分母 = #实际运行过的样本``；``值 = 分子 / 分母``。

    未运行（``measurement == "not_run"``）与未测量（分母 0）都返回
    ``value=None``，状态分别是 ``not_run`` / ``not_measured``，**不返回 0**。
    """
    spec = M1_TASK_COMPLETION_RATE
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key,
            condition=condition,
            status=STATUS_NOT_RUN,
            unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    num = sum(1 for s in runs if s.run_status == "completed")
    den = len(runs)
    status, value, num, den, detail = _ratio(
        num, den, empty_detail="没有已运行的样本"
    )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=num,
        denominator=den,
        unit=spec.unit,
        n_runs=den,
        detail=detail,
    )


def metric_step_success_rate(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """步骤成功率。

    公式：``分子 = Σ n_completed_nodes``；
    ``分母 = Σ (n_completed_nodes + n_failed_nodes)``（即被尝试执行的 agent 节点）；
    ``值 = 分子 / 分母``。**跳过节点不在分母里。**
    """
    spec = M2_STEP_SUCCESS_RATE
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key,
            condition=condition,
            status=STATUS_NOT_RUN,
            unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    num = sum(s.n_completed_nodes for s in runs)
    den = sum(s.attempted_nodes for s in runs)
    status, value, num, den, detail = _ratio(
        num, den, empty_detail="没有任何 agent 节点被尝试执行（全部跳过或无节点）"
    )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=num,
        denominator=den,
        unit=spec.unit,
        n_runs=len(runs),
        detail=detail,
    )


def metric_human_interventions(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """人工干预次数（每任务均值）。

    公式：``值 = (Σ 每次运行的审批请求数) / 运行数``。计数为 0 是有效值。
    """
    spec = M3_HUMAN_INTERVENTIONS
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    num = sum(s.n_interventions for s in runs)
    den = len(runs)
    status, value, num, den, detail = _ratio(
        num, den, empty_detail="没有已运行的样本"
    )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=num,
        denominator=den,
        unit=spec.unit,
        n_runs=den,
        detail=detail,
    )


def metric_rework(samples: Sequence[RunSample], condition: str = "") -> ConditionMetric:
    """返工次数（每任务均值）。

    公式：``值 = (Σ feedback_iterations 之和) / 运行数``。
    """
    spec = M4_REWORK
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    num = sum(s.n_rework for s in runs)
    den = len(runs)
    status, value, num, den, detail = _ratio(
        num, den, empty_detail="没有已运行的样本"
    )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=num,
        denominator=den,
        unit=spec.unit,
        n_runs=den,
        detail=detail,
    )


def metric_total_duration(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """耗时合计（秒）。公式：``Σ elapsed_seconds``。"""
    spec = M5_TOTAL_DURATION
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    total = sum(s.seconds for s in runs)
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=STATUS_MEASURED,
        value=total,
        numerator=total,
        denominator=len(runs),
        unit=spec.unit,
        n_runs=len(runs),
    )


def metric_mean_duration(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """每任务平均耗时（秒）。公式：``Σ elapsed_seconds / 运行数``。"""
    spec = M6_MEAN_DURATION
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    num = sum(s.seconds for s in runs)
    den = len(runs)
    status, value, num, den, detail = _ratio(
        num, den, empty_detail="没有已运行的样本"
    )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=num,
        denominator=den,
        unit=spec.unit,
        n_runs=den,
        detail=detail,
    )


def metric_total_tokens(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """Token 消耗合计。公式：``Σ tokens_used``。"""
    spec = M7_TOTAL_TOKENS
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    total = sum(s.tokens_used for s in runs)
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=STATUS_MEASURED,
        value=float(total),
        numerator=float(total),
        denominator=len(runs),
        unit=spec.unit,
        n_runs=len(runs),
    )


def metric_mean_tokens(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """每任务平均 Token。公式：``Σ tokens_used / 运行数``。"""
    spec = M8_MEAN_TOKENS
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    num = sum(s.tokens_used for s in runs)
    den = len(runs)
    status, value, num, den, detail = _ratio(
        num, den, empty_detail="没有已运行的样本"
    )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=num,
        denominator=den,
        unit=spec.unit,
        n_runs=den,
        detail=detail,
    )


def metric_cost(samples: Sequence[RunSample], condition: str = "") -> ConditionMetric:
    """每任务成本（美元）。

    公式：``值 = (Σ 已计价运行的 cost_used_usd) / 已计价运行数``。
    一条已计价运行都没有时 ``value = None``（**不是 0**），状态
    ``not_measured``，``detail`` 里写明有多少条运行因未计价被排除。
    """
    spec = M9_COST_PER_TASK
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    priced = [s for s in runs if s.cost_complete]
    total = sum(s.cost_usd for s in priced)
    n_unpriced = len(runs) - len(priced)
    n_unpriced_calls = sum(s.unpriced_calls for s in runs)
    if not priced:
        if n_unpriced_calls:
            why = (
                f"成本未知：{n_unpriced} 条运行含未计价模型调用"
                f"（共 {n_unpriced_calls} 次），没有任何一条成本可信。"
                f"未知不等于 0，故不给出数值。"
            )
        else:
            why = (
                f"成本不适用：{n_unpriced} 条运行都没有产生任何模型调用，"
                f"没有成本可谈（这既不是 0 元，也不是未知价格）。"
            )
        return ConditionMetric(
            key=spec.key,
            condition=condition,
            status=STATUS_NOT_MEASURED,
            value=None,
            numerator=None,
            denominator=0,
            unit=spec.unit,
            n_runs=len(runs),
            detail=why,
        )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=STATUS_MEASURED,
        value=total / len(priced),
        numerator=total,
        denominator=len(priced),
        unit=spec.unit,
        n_runs=len(priced),
        detail=(
            f"仅统计 {len(priced)} 条已计价运行"
            + (f"；另有 {n_unpriced} 条含未计价调用，未计入" if n_unpriced else "")
        ),
    )


def metric_artifact_completeness(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """产物完整度。

    公式：``分子 = Σ 实际产物数``；``分母 = Σ 期望产物数``。
    期望与实际的产物数**由运行器在样本里预先算好**
    （``n_expected_missing`` 与 ``artifact_keys``），
    指标不做领域判断，见 :data:`M10_ARTIFACT_COMPLETENESS` 的 notes。
    """
    spec = M10_ARTIFACT_COMPLETENESS
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    # 只有**声明过期望产物**的运行才可算。期望数为 0 表示这次运行
    # 没有任何产物契约，属于不可测量，不是 0% 完整。
    usable = [s for s in runs if s.n_expected_declared > 0]
    if not usable:
        return ConditionMetric(
            key=spec.key,
            condition=condition,
            status=STATUS_NOT_MEASURED,
            value=None,
            numerator=None,
            denominator=0,
            unit=spec.unit,
            n_runs=len(runs),
            detail="没有任何运行声明过期望产物，产物完整度不可测量（不是 0）",
        )
    produced = sum(s.n_expected_produced for s in usable)
    den = sum(s.n_expected_declared for s in usable)
    status, value, produced, den, detail = _ratio(
        produced, den, empty_detail="期望产物数为 0"
    )
    extras = sum(len(s.extra_artifact_keys) for s in usable)
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=produced,
        denominator=den,
        unit=spec.unit,
        n_runs=len(usable),
        detail=(
            f"{len(usable)} 条运行可核对（另有 {len(runs) - len(usable)} 条无期望产物声明，未计入）"
            + (f"；另产出 {extras} 个未声明产物（不计入分子）" if extras else "")
            if len(usable) != len(runs)
            else (f"另产出 {extras} 个未声明产物（不计入分子）" if extras else "")
        ),
    )


def metric_determinism_pass_rate(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """确定性检查通过率。

    公式：``分子 = Σ 通过的检查项数``；``分母 = Σ 全部检查项数``。
    """
    spec = M11_DETERMINISM_PASS_RATE
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    with_checks = [s for s in runs if s.n_determinism_checks > 0]
    if not with_checks:
        return ConditionMetric(
            key=spec.key,
            condition=condition,
            status=STATUS_NOT_MEASURED,
            value=None,
            numerator=None,
            denominator=0,
            unit=spec.unit,
            n_runs=len(runs),
            detail="没有任何运行产生确定性检查结果，该指标无数据来源",
        )
    num = sum(s.n_determinism_passed for s in with_checks)
    den = sum(s.n_determinism_checks for s in with_checks)
    status, value, num, den, detail = _ratio(
        num, den, empty_detail="检查项总数为 0"
    )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=num,
        denominator=den,
        unit=spec.unit,
        n_runs=len(with_checks),
        detail="",
    )


def metric_citation_verifiability(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """引用可核对率。

    公式：``分子 = Σ citations_verified``；``分母 = Σ citations_total``，
    **仅对 citations_total > 0 的运行求和**（零引用运行被排除，见 spec.notes）。
    """
    spec = M12_CITATION_VERIFIABILITY
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    with_cit = [s for s in runs if s.citations_total > 0]
    excluded = len(runs) - len(with_cit)
    if not with_cit:
        return ConditionMetric(
            key=spec.key,
            condition=condition,
            status=STATUS_NOT_MEASURED,
            value=None,
            numerator=None,
            denominator=0,
            unit=spec.unit,
            n_runs=0,
            detail=f"没有任何运行产生待核对引用（{excluded} 条运行零引用，已排除）",
        )
    num = sum(s.citations_verified for s in with_cit)
    den = sum(s.citations_total for s in with_cit)
    status, value, num, den, detail = _ratio(
        num, den, empty_detail="待核对引用总数为 0"
    )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=num,
        denominator=den,
        unit=spec.unit,
        n_runs=len(with_cit),
        detail=(
            f"{excluded} 条零引用运行已排除（不该有引用的任务不拉低这个比例）"
            if excluded
            else ""
        ),
    )


def metric_node_execution_rate(
    samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """节点执行率 = ``(completed + failed) / 计划全部 agent 节点数``。

    跳过是**条件路由的决定**（该节点不需要跑），不计入失败；
    pending（上游失败导致没轮到）算"没被执行"，见
    :data:`M13_NODE_EXECUTION_RATE` 的 notes。
    """
    spec = M13_NODE_EXECUTION_RATE
    runs = _measured(samples)
    if not runs:
        return ConditionMetric(
            key=spec.key, condition=condition, status=STATUS_NOT_RUN, unit=spec.unit,
            detail="该条件下尚未评测任何任务",
        )
    num = sum(s.attempted_nodes for s in runs)
    den = sum(s.n_agent_nodes for s in runs)
    status, value, num, den, detail = _ratio(
        num, den, empty_detail="计划里没有任何 agent 节点"
    )
    return ConditionMetric(
        key=spec.key,
        condition=condition,
        status=status,
        value=value,
        numerator=num,
        denominator=den,
        unit=spec.unit,
        n_runs=len(runs),
        detail=(
            f"共 {int(den)} 个 agent 节点，其中未执行 {int(den - num)} 个"
            f"（跳过或未轮到）"
            if status == STATUS_MEASURED
            else detail
        ),
    )


#: 指标 key → 计算函数。
CALCULATORS: dict[str, Callable[[Sequence[RunSample], str], ConditionMetric]] = {
    M1_TASK_COMPLETION_RATE.key: metric_task_completion_rate,
    M2_STEP_SUCCESS_RATE.key: metric_step_success_rate,
    M3_HUMAN_INTERVENTIONS.key: metric_human_interventions,
    M4_REWORK.key: metric_rework,
    M5_TOTAL_DURATION.key: metric_total_duration,
    M6_MEAN_DURATION.key: metric_mean_duration,
    M7_TOTAL_TOKENS.key: metric_total_tokens,
    M8_MEAN_TOKENS.key: metric_mean_tokens,
    M9_COST_PER_TASK.key: metric_cost,
    M10_ARTIFACT_COMPLETENESS.key: metric_artifact_completeness,
    M11_DETERMINISM_PASS_RATE.key: metric_determinism_pass_rate,
    M12_CITATION_VERIFIABILITY.key: metric_citation_verifiability,
    M13_NODE_EXECUTION_RATE.key: metric_node_execution_rate,
}


# --------------------------------------------------------------------------
# 汇总入口
# --------------------------------------------------------------------------


def compute_metric(
    key: str, samples: Sequence[RunSample], condition: str = ""
) -> ConditionMetric:
    """按 key 算一个指标。未知 key 抛 ``KeyError``（不静默返回空结果）。"""
    fn = CALCULATORS.get(key)
    if fn is None:
        raise KeyError(
            f"未知指标 {key!r}；已定义 {len(CALCULATORS)} 个: {sorted(CALCULATORS)}"
        )
    return fn(samples, condition)


def compute_all(
    samples_by_condition: dict[str, Sequence[RunSample]],
) -> list[MetricResult]:
    """算全部 11 个指标 × 全部对照组。

    ``samples_by_condition`` 里缺失的对照组会被当成**未运行**：
    每个指标都给它一条 ``not_run`` 的结果，界面上显示「尚未评测」。
    这样"某个组没跑"不会让报告缺一整列，也不会被读成 0。
    """
    conditions = list(samples_by_condition)
    results: list[MetricResult] = []
    for spec in ALL_METRICS:
        fn = CALCULATORS[spec.key]
        per: dict[str, ConditionMetric] = {}
        for cond in conditions:
            per[cond] = fn(samples_by_condition.get(cond, []), cond)
        results.append(MetricResult(spec=spec, per_condition=per))
    return results


def aggregate_cost_completeness(
    samples_by_condition: dict[str, Sequence[RunSample]],
) -> dict[str, Any]:
    """单独汇总"成本是否可信"。

    成本是唯一一个**部分可信也算不可信**的量，所以它不能只由
    ``cost_per_task_usd`` 一个数表达。这里给出：

    * ``cost_complete`` —— 全部已运行样本的成本都可信时为 True；
      一条运行都没跑时也是 **False**（"没有未计价调用"在没跑时不成立）
    * ``n_runs`` / ``n_priced`` / ``n_unpriced``
    * ``unpriced_calls`` —— 未计价调用总次数
    * ``reason`` —— 不可信时的原因说明（给人看）
    """
    n_runs = n_priced = n_unpriced = 0
    unpriced_calls = 0
    for cond in samples_by_condition:
        for s in _measured(samples_by_condition[cond]):
            n_runs += 1
            unpriced_calls += s.unpriced_calls
            if s.cost_complete:
                n_priced += 1
            else:
                n_unpriced += 1
    complete = n_runs > 0 and n_unpriced == 0
    if n_runs == 0:
        reason = "尚未评测：没有任何已运行的样本，成本不可判断"
    elif complete:
        reason = "全部运行的成本可信（没有未计价调用）"
    elif unpriced_calls == 0:
        # 有运行，但没有一次模型调用 —— 成本**不适用**，不是"不完整"。
        # 这两种情况必须区分：前者说明流程没走模型（或价格表没用上），
        # 后者说明有调用但缺单价。混成一句话会让人查错方向。
        reason = (
            f"成本不适用：{n_runs} 条运行都没有产生任何模型调用"
            f"（例如桩 Agent 评测），没有成本可谈——既不是 0 元，也不是未知单价。"
        )
    else:
        reason = (
            f"成本不完整：{n_unpriced}/{n_runs} 条运行含未计价模型调用"
            f"（共 {unpriced_calls} 次），这些调用的价格未知，未计入成本。"
            f"要得到成本数值，请通过 EvaluationConfig.prices 显式配置模型单价。"
        )
    return {
        "cost_complete": complete,
        "n_runs": n_runs,
        "n_priced": n_priced,
        "n_unpriced": n_unpriced,
        "unpriced_calls": unpriced_calls,
        "reason": reason,
    }


def metric_specs() -> list[dict[str, Any]]:
    """全部指标的定义（key/公式/口径），供报告"指标口径"一节使用。"""
    return [s.to_dict() for s in ALL_METRICS]


__all__ = [
    "ALL_METRICS",
    "CALCULATORS",
    "M10_ARTIFACT_COMPLETENESS",
    "M11_DETERMINISM_PASS_RATE",
    "M12_CITATION_VERIFIABILITY",
    "M13_NODE_EXECUTION_RATE",
    "M1_TASK_COMPLETION_RATE",
    "M2_STEP_SUCCESS_RATE",
    "M3_HUMAN_INTERVENTIONS",
    "M4_REWORK",
    "M5_TOTAL_DURATION",
    "M6_MEAN_DURATION",
    "M7_TOTAL_TOKENS",
    "M8_MEAN_TOKENS",
    "M9_COST_PER_TASK",
    "SPECS",
    "STATUS_MEASURED",
    "STATUS_NOT_MEASURED",
    "STATUS_NOT_RUN",
    "ConditionMetric",
    "MetricResult",
    "MetricSpec",
    "aggregate_cost_completeness",
    "compute_all",
    "compute_metric",
    "metric_artifact_completeness",
    "metric_citation_verifiability",
    "metric_cost",
    "metric_determinism_pass_rate",
    "metric_human_interventions",
    "metric_mean_duration",
    "metric_mean_tokens",
    "metric_node_execution_rate",
    "metric_rework",
    "metric_specs",
    "metric_step_success_rate",
    "metric_task_completion_rate",
    "metric_total_duration",
    "metric_total_tokens",
]

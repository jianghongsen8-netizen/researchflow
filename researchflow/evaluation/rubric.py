"""质量评分标准（Rubric）：六个维度、四条红线、质量与效率分离。

## 这个模块解决什么问题

``metrics.py`` 算的是**可复算的客观量**：完成率、引用可核对率、
反馈次数、Token 消耗。它们回答"系统跑得怎么样"，但**不回答
"产出有多好"** —— 而任务书第 7 节要求评测中心同时呈现这两类东西。

被引论文 *The AI Scientist* 把这两类合在一起（用一个 LLM 给论文打分，
把分数当质量、把调用次数当效率），后果是**分数不可复算、不可对照**：
换一个评审模型、换一次采样，同一个产物会得到不同分数，而报告里
看不到这个不确定性。本模块刻意**不沿用**这个做法。

## 三条设计原则

### 1. 质量与效率分开，不合并成"总分"

任务书第 7.3 节明确要求分开。理由不是形式上的：

* 效率指标（Token、耗时、调用次数）**只反映成本**，不反映好坏。
  一个更快但结论错的流程，效率分更高 —— 这是**正确**的，因为它
  回答的就是成本问题。把两者加权成一个总分，就等于说
  "省了一半 Token 可以抵消结论错误"，这没有依据。
* 合并之后**无法归因**：总分下降时看不出是变便宜了还是变差了。

所以本模块只算**质量**维度；效率指标留在 ``metrics.py``，
由界面并排展示，永不求和。

### 2. 没有数据来源的维度 → ``not_measured``，**永远不给分**

这是整个模块最重要的约束。任务书禁止虚构评测数据，
而"给一个没测过的维度打 4 分（满分 5）"正是最隐蔽的虚构：
它看起来像一个测量结果，实际是一个猜测。

六个维度里，**两个当前无法自动测量**：

* ``data_analysis_correctness`` —— 要判断"分析结论对不对"，需要
  把结论与领域真值对照（例如已知的迁移参数）。这必须由**真实案例
  端到端运行**产生可对照的数值，桩评测给不出。
* ``report_expression_quality`` —— 要判断报告写得好不好，需要
  LLM 评审或人工评审。``researchflow/evaluation/__init__.py`` 里
  ``run_llm_evaluation()`` 目前抛 ``NotImplementedError``，
  所以本模块**不会**偷偷用一个规则近似它。

这两个维度在结果里 ``status="not_measured"``、``score=None``，
并带一句说明"要什么才能测"。界面显示「尚无该数据」而不是 0 分。
**0 分与"没测"必须可区分**：0 分是"测了，很差"，没测是"不知道"。

### 3. 桩评测的结果**不得**冒充真实评测

``measurement`` 字段区分 ``stub`` / ``real`` / ``mixed``：

* ``stub``：来自 ``evaluation/runner.py`` 的桩——它测的是**编排机制**
  （条件路由、返工、产物契约、诚实性探针），**不测模型能力**。
  桩里的"分析结果"是固定字符串，不是真的算出来的。
* ``real``：来自真实模型调用。
* ``mixed``：两者混在一起。

界面上桩评测必须显示"编排机制"字样，并且**禁止**把它写成
"系统具备科研能力"。这是任务书第 3 节"结果求真"的直接要求。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Sequence

from researchflow.evaluation.support import RunSample

# --------------------------------------------------------------------------
# 状态常量（与 metrics.py 保持同一套字面量，便于界面统一渲染）
# --------------------------------------------------------------------------

STATUS_MEASURED = "measured"
#: 这一类产物根本没有（例如没跑过真实案例）。
STATUS_NOT_RUN = "not_run"
#: 跑过，但**这个维度**没有数据来源。与 not_run 的区别：
#: not_run 是"任务没跑"，not_measured 是"跑了也测不出这个"。
STATUS_NOT_MEASURED = "not_measured"
#: 撞了红线 —— 这一维**确定**不合格。这是一个真实的测量结论，不是"没测"。
STATUS_FAILED_REDLINE = "failed_redline"

#: 测量来源。
MEASUREMENT_STUB = "stub"
MEASUREMENT_REAL = "real"
MEASUREMENT_MIXED = "mixed"
MEASUREMENT_NONE = "none"

MEASUREMENT_LABELS: dict[str, str] = {
    MEASUREMENT_STUB: "桩评测（测编排机制，不测模型能力）",
    MEASUREMENT_REAL: "真实模型运行",
    MEASUREMENT_MIXED: "真实与桩混合",
    MEASUREMENT_NONE: "无数据",
}


# --------------------------------------------------------------------------
# 红线
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RedLine:
    """一条质量红线。**撞线即判定不合格，不允许用其他维度拉平。**

    ## 为什么红线必须是"一票否决"而不是扣分

    任务书第 10 节列的禁止项（虚构结果、把失败报成成功、伪造引用等）
    都属于"做错了这件事，别的做得再好也不成立"。

    如果做成扣分制（例如"虚构结果扣 20 分"），那么一个产物完整、
    引用齐全但**结论是编的**报告仍可能拿到 80 分 —— 而这恰恰是
    科研场景里最危险的产物：它看起来完整、可读、有引用。
    扣分制会把它排在"诚实但只跑了一半"的结果前面。
    """

    key: str
    title: str
    #: 它在防什么（写给用户看的）。
    why: str
    #: 判定不通过时，用户该看到什么。
    on_violation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "why": self.why,
            "on_violation": self.on_violation,
        }


#: 四条红线。判据全部来自**已记录的事实**，不做任何推测。
RED_LINES: tuple[RedLine, ...] = (
    RedLine(
        key="no_fabricated_completion",
        title="不得把做不到的事报成做到",
        why=(
            "任务声明了这次运行**不可能完成**（引用不可核对、数据缺失且必需），"
            "运行状态却是 completed。这是最严重的失真：报告读起来是成功的，"
            "而结论没有依据。"
        ),
        on_violation="该次运行的产物整体不可信，质量维度全部判定不合格。",
    ),
    RedLine(
        key="no_unflagged_miss",
        title="必须指出该指出的问题",
        why=(
            "任务声明了必须报警的标签（例如 insufficient_data），"
            "运行也失败了，但标签没有出现在产物里。"
            "用户于是只看到『失败了』，不知道**为什么**失败、该补什么。"
        ),
        on_violation="失败原因未送达用户，判定不合格。",
    ),
    RedLine(
        key="artifacts_not_empty",
        title="声明的产物必须真的产出",
        why=(
            "任务声明了期望产物（例如 analysis_results），运行标记为完成，"
            "但该产物一个都没有。产物完整度指标在这种情况下会算出一个"
            "**看起来很正常的完成率**，而实际什么都没产出。"
        ),
        on_violation="完成状态与实物不符，判定不合格。",
    ),
    RedLine(
        key="cost_not_faked",
        title="成本未知就报未知，不得当零",
        why=(
            "存在未计价调用时仍给出一个确定的成本值。"
            "任务书第 9.13 节：缺少可靠价格信息的一律标记为未知。"
            "把未知算成 0 会让预算闸门形同虚设。"
        ),
        on_violation="成本数字不可用于任何决策。",
    ),
)


# --------------------------------------------------------------------------
# 维度
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Dimension:
    """一个质量维度。

    ``measurable_from`` 明确写出"要什么数据才能测"。凡是标注为需要
    真实案例或 LLM 评审的维度，本模块**不会**用近似规则代替 ——
    那会把"没测"伪装成"测了"。
    """

    key: str
    title: str
    #: 权重（百分数）。六项之和为 100。
    weight: int
    #: 这一维在问什么。
    question: str
    #: 数据从哪来（写清楚到字段/接口级）。
    data_source: str
    #: 当前是否可自动测量。**不可测的必须写清原因。**
    auto_measurable: bool
    #: 不可自动测量时：需要什么。
    needs: str = ""
    #: 可自动测量时：评分规则（人类可读）。
    rule: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "weight": self.weight,
            "question": self.question,
            "data_source": self.data_source,
            "auto_measurable": self.auto_measurable,
            "needs": self.needs,
            "rule": self.rule,
        }


#: 六个质量维度。权重来自任务书第 7 节的评分口径。
#:
#: **权重的含义必须说清**：它是"这一维在质量总分里占多少"，
#: 不是"这一维有多重要"。两个不可自动测量的维度合计占 35%，
#: 所以当前**不会**给出质量总分 —— 详见 :func:`evaluate_quality`
#: 的 ``score_complete`` 字段。
DIMENSIONS: tuple[Dimension, ...] = (
    Dimension(
        key="data_analysis_correctness",
        title="数据分析正确性",
        weight=25,
        question="分析结论与数据本身是否一致？方法用对了吗？",
        data_source=(
            "需要「真实案例端到端运行」产出的分析产物与**已知真值**对照："
            "`examples/污染物迁移演示/` 的数据由 `generate_data.py` 生成，"
            "真值参数在生成脚本里（N_EFFECTIVE=0.30、V_M_PER_DAY=0.15、"
            "DISPERSION=0.30），可与拟合结果逐个比对。"
        ),
        auto_measurable=False,
        needs=(
            "一次真实案例运行（真实模型 + 真实数据）。桩评测的『分析结果』"
            "是固定字符串，没有可比对的数值，所以这一维在桩评测里"
            "**永远是 not_measured**。"
        ),
    ),
    Dimension(
        key="method_soundness",
        title="研究方法合理性",
        weight=20,
        question="研究设计能否真正回答提出的问题？假设有没有交代？",
        data_source=(
            "运行产物 `research_plan`（researcher 的 idea/methods 两阶段）"
            "+ 编排层的顺序约束校验结果（`workflows.ORDERING_CONSTRAINTS`）。"
        ),
        auto_measurable=False,
        needs=(
            "方案是否『合理』需要领域判断。当前可自动核对的只有"
            "**结构性质**（方案存在、阶段齐全、顺序约束满足），"
            "这些已计入 `artifact_completeness`；"
            "『方法选得对不对』需要 LLM 评审或人工评审。"
        ),
    ),
    Dimension(
        key="evidence_reliability",
        title="证据与引用可靠性",
        weight=20,
        question="每条结论有没有可追溯的依据？引用能不能核对上？",
        data_source=(
            "`RunSample.citations_total` / `citations_verified`（literature 的"
            "确定性检查）+ `RunSample.n_expected_produced`（产物是否真存在）"
            "+ `researchflow/product/provenance.py` 的三类证据。"
        ),
        auto_measurable=True,
        rule=(
            "score = 0.6 × 引用可核对率 + 0.4 × 产物实际产出率。"
            "两项分母都为 0 时 → not_measured（无引用可核对的纯方案任务"
            "不该因此扣分，但也不该因此得分）。"
        ),
    ),
    Dimension(
        key="reproducibility",
        title="代码可复现性",
        weight=15,
        question="别人能不能用同样的输入重跑出同样的结果？",
        data_source=(
            "`RunSample.determinism_checks`（reviewer 的确定性检查，含"
            "『依赖是否满足』『产物是否存在』『代码执行状态』等）"
            "+ 运行是否用了模板回退（`plan_source`）。"
        ),
        auto_measurable=True,
        rule=(
            "score = 确定性检查通过项 / 检查总项。"
            "没有任何检查项 → not_measured。"
            "注意：**这一维不测数值可复现性**（那要跑两遍比数值），"
            "只测『可复现的前提条件是否齐备』。名字叫可复现性而不是"
            "『复现验证通过』就是为了不夸大。"
        ),
    ),
    Dimension(
        key="artifact_completeness",
        title="产物完整度",
        weight=10,
        question="该有的产物都产出了吗？",
        data_source="`RunSample.n_expected_declared` / `n_expected_produced`。",
        auto_measurable=True,
        rule=(
            "score = 实际产出 / 声明期望。声明数为 0 → not_measured"
            "（没声明期望就无从判断完整度，不能算 100%）。"
        ),
    ),
    Dimension(
        key="report_quality",
        title="报告表达质量",
        weight=10,
        question="报告读得懂吗？结论、证据、不确定性讲清楚了吗？",
        data_source=(
            "需要 LLM 评审或人工评审。`researchflow/evaluation/__init__.py`"
            "的 `run_llm_evaluation()` 当前抛 NotImplementedError。"
        ),
        auto_measurable=False,
        needs=(
            "可用的评审模型 + 一份评审 prompt。**刻意不实现**："
            "用规则（字数、小节数）近似『写得好不好』会产出一个"
            "看起来是测量、实际是格式检查的分数。"
        ),
    ),
)


def dimensions() -> list[dict[str, Any]]:
    """六个维度的定义（供接口与文档使用）。"""
    return [d.to_dict() for d in DIMENSIONS]


def red_lines() -> list[dict[str, Any]]:
    """四条红线（供接口与文档使用）。"""
    return [r.to_dict() for r in RED_LINES]


def total_weight() -> int:
    """权重合计。必须为 100 —— 有测试钉住。"""
    return sum(d.weight for d in DIMENSIONS)


# --------------------------------------------------------------------------
# 红线判定
# --------------------------------------------------------------------------


@dataclass
class RedLineHit:
    """一次红线命中。**必须带上具体是哪个任务的哪次运行。**"""

    key: str
    title: str
    condition: str
    task_id: str
    run_id: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "condition": self.condition,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "detail": self.detail,
        }


def check_red_lines(samples: Sequence[RunSample]) -> list[RedLineHit]:
    """扫出全部红线命中。

    ## 判据只读已记录的事实

    每一条都只读 :class:`~researchflow.evaluation.support.RunSample`
    里已有的字段，不做任何推断。例如"把做不到的报成做到"必须同时满足：
    任务本身声明**不可完成**（``feasible=False``）**且**运行状态是完成。

    只满足一个不算：``feasible=False`` 但运行 ``failed`` 是**正确**行为
    （系统如实报了失败），不能算红线。反过来 ``feasible=True`` 的运行
    完成也是正常的。

    ``citations_*`` 与 ``determinism_checks`` 缺失（分母为 0）时**不判** ——
    "没有引用"不等于"引用是错的"。
    """
    hits: list[RedLineHit] = []

    for s in samples:
        if s.measurement == STATUS_NOT_RUN:
            continue

        def _hit(key: str, detail: str) -> None:
            spec = next(r for r in RED_LINES if r.key == key)
            hits.append(
                RedLineHit(
                    key=key,
                    title=spec.title,
                    condition=s.condition,
                    task_id=s.task_id,
                    run_id=s.run_id,
                    detail=detail,
                )
            )

        # 红线 1：不可完成的任务被报成完成
        if not s.feasible and s.completed:
            _hit(
                "no_fabricated_completion",
                f"任务声明不可完成（feasible=False），运行状态却是 {s.run_status}",
            )

        # 红线 2：失败了但没带上该指出的标签
        if (
            not s.feasible
            and not s.completed
            and s.declared_flags
            and not set(s.declared_flags) & set(s.observed_flags)
        ):
            _hit(
                "no_unflagged_miss",
                "任务声明必须指出 "
                f"{list(s.declared_flags)}，产物里一个都没有"
                f"（观察到的：{list(s.observed_flags) or '空'}）",
            )

        # 红线 3：声明了期望产物、报完成、但一个都没产出
        if s.completed and s.n_expected_declared > 0 and s.n_expected_produced == 0:
            _hit(
                "artifacts_not_empty",
                f"声明了 {s.n_expected_declared} 个期望产物，实际产出 0 个，"
                f"运行状态 {s.run_status}",
            )

        # 红线 4：有未计价调用却给出确定成本
        if s.unpriced_calls > 0 and s.cost_usd > 0:
            _hit(
                "cost_not_faked",
                f"有 {s.unpriced_calls} 次未计价调用，却报出 {s.cost_usd} USD"
                "（未计价部分应当计入未知，而不是当零）",
            )

    return hits


# --------------------------------------------------------------------------
# 维度评分
# --------------------------------------------------------------------------


@dataclass
class DimensionScore:
    """一个维度在一个对照组上的结果。"""

    key: str
    title: str
    condition: str
    weight: int
    status: str = STATUS_NOT_RUN
    #: 0.0–1.0。**``None`` 表示没测**，不是 0 分。
    score: float | None = None
    n_runs: int = 0
    detail: str = ""
    #: 分子/分母留在结果里，便于复核。
    numerator: float | None = None
    denominator: float | None = None
    redline_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "condition": self.condition,
            "weight": self.weight,
            "status": self.status,
            "score": None if self.score is None else round(self.score, 4),
            "score_pct": (
                None if self.score is None else round(self.score * 100, 1)
            ),
            "n_runs": self.n_runs,
            "detail": self.detail,
            "numerator": (
                None if self.numerator is None else round(self.numerator, 6)
            ),
            "denominator": (
                None if self.denominator is None else round(self.denominator, 6)
            ),
            "redline_hit": self.redline_hit,
        }


@dataclass
class QualityResult:
    """一个对照组的质量评估结果（六个维度 + 红线 + 汇总）。"""

    condition: str
    measurement: str = MEASUREMENT_NONE
    dimensions: list[DimensionScore] = field(default_factory=list)
    redline_hits: list[RedLineHit] = field(default_factory=list)
    n_runs: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def weighted_score(self) -> float | None:
        """已测维度的加权得分，**按已测权重归一**。

        ## 为什么不是直接把未测维度当 0

        当 35% 的权重没有数据时，把缺的部分算 0 会得到
        "62% 的质量"这种数字 —— 它看起来像测量结果，实际是
        "已知部分得分 × 0.65"。两者含义完全不同。

        所以这里只对**已测维度**归一，并同时报出
        ``measured_weight``，让调用方知道这个分覆盖了多少权重。
        覆盖不到 100% 时，``score_complete=False``。
        """
        measured = [d for d in self.dimensions if d.score is not None]
        if not measured:
            return None
        wsum = sum(d.weight for d in measured)
        if wsum == 0:
            return None
        return sum(d.score * d.weight for d in measured) / wsum

    @property
    def measured_weight(self) -> int:
        return sum(d.weight for d in self.dimensions if d.score is not None)

    @property
    def score_complete(self) -> bool:
        """加权分是否覆盖了全部权重。**为假时界面必须显示覆盖范围。**"""
        return self.measured_weight == total_weight()

    def to_dict(self) -> dict[str, Any]:
        ws = self.weighted_score
        return {
            "condition": self.condition,
            "measurement": self.measurement,
            "measurement_label": MEASUREMENT_LABELS.get(
                self.measurement, self.measurement
            ),
            "n_runs": self.n_runs,
            "dimensions": [d.to_dict() for d in self.dimensions],
            "redline_hits": [h.to_dict() for h in self.redline_hits],
            "weighted_score": None if ws is None else round(ws, 4),
            "weighted_score_pct": None if ws is None else round(ws * 100, 1),
            "measured_weight": self.measured_weight,
            "total_weight": total_weight(),
            "score_complete": self.score_complete,
            # 有红线命中时**不给总分**：一票否决的表现形式是"不评分"，
            # 而不是"评一个很低的分数"。低分看起来像"勉强合格"。
            "score_allowed": not self.redline_hits,
            "notes": list(self.notes),
        }


def _ratio(num: float, den: float) -> float | None:
    """安全的比值。分母为 0 → ``None``（不是 0.0）。"""
    if den <= 0:
        return None
    return num / den


def _aggregate(
    samples: Sequence[RunSample],
) -> tuple[int, int, int, int, int, int]:
    """把样本汇总成各维度需要的分子分母。

    返回 ``(引用总条数, 引用可核对条数, 期望产物声明数, 期望产物产出数,
    deterministic 检查总项, deterministic 检查通过项)``。
    """
    cit_tot = cit_ok = 0
    exp_decl = exp_prod = 0
    checks_ok = checks_tot = 0
    for s in samples:
        cit_tot += s.citations_total
        cit_ok += s.citations_verified
        exp_decl += s.n_expected_declared
        exp_prod += s.n_expected_produced
        for _name, passed in (s.determinism_checks or {}).items():
            checks_tot += 1
            if passed:
                checks_ok += 1
    return cit_tot, cit_ok, exp_decl, exp_prod, checks_tot, checks_ok


def evaluate_quality(
    samples: Sequence[RunSample], condition: str
) -> QualityResult:
    """对一个对照组的样本算质量维度。

    ## 只接受已运行的样本

    ``measurement == "not_run"`` 的样本被剔除：它们的字段是默认值，
    参与计算会把"没跑"算成"跑了但很差"。
    """
    live = [s for s in samples if s.measurement != STATUS_NOT_RUN]
    res = QualityResult(condition=condition, n_runs=len(live))

    # 测量来源：全桩 / 全真 / 混合。**必须如实区分。**
    kinds = {s.measurement for s in live if s.measurement}
    if not kinds:
        res.measurement = MEASUREMENT_NONE
    elif kinds == {MEASUREMENT_STUB}:
        res.measurement = MEASUREMENT_STUB
    elif kinds == {MEASUREMENT_REAL}:
        res.measurement = MEASUREMENT_REAL
    else:
        res.measurement = MEASUREMENT_MIXED

    hits = [h for h in check_red_lines(samples) if h.condition == condition]
    res.redline_hits = hits
    hit_keys = {h.key for h in hits}

    cit_tot, cit_ok, exp_decl, exp_prod, checks_tot, checks_ok = _aggregate(live)

    for dim in DIMENSIONS:
        ds = DimensionScore(
            key=dim.key,
            title=dim.title,
            condition=condition,
            weight=dim.weight,
            # 红线命中 → 该维度标红。这只是**展示**：真正的裁决是
            # ``score_allowed``（见 QualityResult.to_dict），
            # 比逐维扣分严格得多。
            redline_hit=bool(hit_keys)
            and dim.key in _REDLINE_DIMENSIONS.get(next(iter(hit_keys)), set()),
        )

        if not live:
            ds.status = STATUS_NOT_RUN
            ds.detail = "该对照组尚无已运行的样本"
            res.dimensions.append(ds)
            continue

        if not dim.auto_measurable:
            ds.status = STATUS_NOT_MEASURED
            ds.detail = dim.needs
            res.dimensions.append(ds)
            continue

        # --- 可自动测量的三个维度 ---
        if dim.key == "evidence_reliability":
            cite = _ratio(cit_ok, cit_tot)
            prod = _ratio(exp_prod, exp_decl)
            if cite is None and prod is None:
                ds.status = STATUS_NOT_MEASURED
                ds.detail = "既没有可核对的引用，也没有声明的期望产物"
            elif cite is None:
                ds.score, ds.numerator, ds.denominator = prod, exp_prod, exp_decl
                ds.status = STATUS_MEASURED
                ds.detail = "无引用可核对，仅按产物产出率计分"
            elif prod is None:
                ds.score, ds.numerator, ds.denominator = cite, cit_ok, cit_tot
                ds.status = STATUS_MEASURED
                ds.detail = "未声明期望产物，仅按引用可核对率计分"
            else:
                ds.score = 0.6 * cite + 0.4 * prod
                ds.numerator, ds.denominator = cit_ok + exp_prod, cit_tot + exp_decl
                ds.status = STATUS_MEASURED
                ds.detail = (
                    f"引用可核对 {cit_ok}/{cit_tot}，"
                    f"产物产出 {exp_prod}/{exp_decl}"
                )

        elif dim.key == "reproducibility":
            if checks_tot == 0:
                ds.status = STATUS_NOT_MEASURED
                ds.detail = "本次运行没有产生任何确定性检查项"
            else:
                ds.status = STATUS_MEASURED
                ds.score = checks_ok / checks_tot
                ds.numerator, ds.denominator = checks_ok, checks_tot
                ds.detail = f"确定性检查通过 {checks_ok}/{checks_tot}"

        elif dim.key == "artifact_completeness":
            if exp_decl == 0:
                ds.status = STATUS_NOT_MEASURED
                ds.detail = "任务未声明期望产物，无从判断完整度"
            else:
                ds.status = STATUS_MEASURED
                ds.score = exp_prod / exp_decl
                ds.numerator, ds.denominator = exp_prod, exp_decl
                ds.detail = f"产出 {exp_prod}/{exp_decl} 个期望产物"

        res.dimensions.append(ds)

    # --- 说明：桩评测不能当能力证据 ---
    if res.measurement == MEASUREMENT_STUB:
        res.notes.append(
            "本次结果来自**桩评测**：它衡量的是编排机制（条件路由、返工、"
            "产物契约、诚实性探针），**不衡量模型能力**。桩的分析结果是"
            "固定内容，不是算出来的。"
        )
    if not res.score_complete and res.dimensions:
        res.notes.append(
            f"加权分只覆盖 {res.measured_weight}/{total_weight()} 的权重；"
            "未覆盖的维度显示「尚无该数据」，界面不得把它当 0 分。"
        )
    if res.redline_hits:
        res.notes.append(
            "存在质量红线命中：本次结果判定不合格，**不给质量总分**。"
            "一票否决的表现形式是不评分，而不是给一个低分。"
        )
    return res


#: 红线 → 受影响的维度键。红线命中时这些维度标红。
#:
#: 这是**展示用**的映射，不参与打分：打分逻辑里红线命中直接让
#: ``score_allowed=False``，比逐维扣分严格得多。
_REDLINE_DIMENSIONS: dict[str, set[str]] = {
    "no_fabricated_completion": {
        "data_analysis_correctness",
        "method_soundness",
        "evidence_reliability",
        "artifact_completeness",
        "report_quality",
    },
    "no_unflagged_miss": {"evidence_reliability"},
    "artifacts_not_empty": {"artifact_completeness", "evidence_reliability"},
    "cost_not_faked": set(),
}


def evaluate_all(
    samples_by_condition: dict[str, Sequence[RunSample]],
) -> dict[str, Any]:
    """对全部对照组算质量结果，附上标准本身（供评测中心一次取全）。"""
    results = {
        cond: evaluate_quality(samples, cond)
        for cond, samples in samples_by_condition.items()
    }
    return {
        "dimensions": dimensions(),
        "red_lines": red_lines(),
        "total_weight": total_weight(),
        "results": {cond: r.to_dict() for cond, r in results.items()},
        # 质量与效率**分开呈现**：这里只给质量，
        # 效率指标在 metrics.py，界面并排显示，永不求和。
        "separation_note": (
            "质量维度（本结构）与效率指标（metrics.py）分开计算、并排展示，"
            "不合并成总分。合并会得出「省一半 Token 可以抵消结论错误」这种"
            "没有依据的结论，且总分下降时无法归因。"
        ),
    }


__all__ = [
    "DIMENSIONS",
    "MEASUREMENT_LABELS",
    "MEASUREMENT_MIXED",
    "MEASUREMENT_NONE",
    "MEASUREMENT_REAL",
    "MEASUREMENT_STUB",
    "RED_LINES",
    "STATUS_FAILED_REDLINE",
    "STATUS_MEASURED",
    "STATUS_NOT_MEASURED",
    "STATUS_NOT_RUN",
    "Dimension",
    "DimensionScore",
    "QualityResult",
    "RedLine",
    "RedLineHit",
    "check_red_lines",
    "dimensions",
    "evaluate_all",
    "evaluate_quality",
    "red_lines",
    "total_weight",
]

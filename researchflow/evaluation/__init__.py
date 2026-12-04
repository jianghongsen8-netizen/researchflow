"""评测框架：三个对照组的指标化对照。

## 这个包解决什么

任务书第 7 节要求"通过定量实验对比不同编排方案的效果"，并明确列出三个
对照组（单智能体 / 静态多智能体 / 动态多智能体）与一组指标。这个包就是
那件事的实现，而不是一份写在文档里的评测计划。

## 为什么不预设结论

任务书里有一条硬性要求：**不得假设动态多智能体一定优于其他两组**。
这条要求在本包里是通过四件具体的事落实的，不是靠措辞小心：

1. **未运行 → "尚未评测"**。``RunSample.measurement == "not_run"`` 时，
   全部指标返回 ``value=None`` + ``status="not_run"``，
   报告显示「尚未评测」。**绝不返回 0 或默认值冒充结果。**
2. **成本未知 → None + cost_complete=False**。
   与 ``orchestrator/engine.py`` 的 ``Budget`` 口径一致：
   未计价的调用计入 ``unpriced_calls`` 而不是按 0 计价。
   ``metrics.metric_cost`` 在没有任何一条已计价运行时刻意返回 ``None``。
3. **报告不下结论**。``report.render_markdown`` 只输出数值表、样本量、
   差值（差值也标注"不含显著性判断"）与口径说明；
   面向用户的字符串常量里不出现比较级判断词，且由测试扫描保证。
4. **样本量必须随值出现**。每条指标结果都带 ``n_runs``；
   样本量不足时 ``report.small_sample_warning`` 给出显式警告。

## 三层分工

```
tasks.py     任务集（纯数据，不依赖本包其他模块）
   ↓
runner.py    构造对照组 → 跑 → 收集事实 → 装配样本
   ↓
metrics.py   12 个指标的公式与计算（纯函数，只读样本）
   ↓
report.py    Markdown / JSON 呈现（只呈现，不判断）
```

``stubs.py`` 提供无 API key、无网络也能跑通的桩 Agent；
``support.py`` 定义"指标看到的那一份样本"，是三层之间唯一的接缝。

## 真实 LLM 评测怎么接

:func:`run_evaluation` 通过 ``stubs.build_stub_agents`` 造桩。
真实评测在同一层替换掉这一步即可——把 ``researchflow.agents.build_all()``
的七个 Agent 放进注册表，其余（计划构造、限值、指标、报告）全部复用。
接口留在这里，不在本次实现范围内：

* :func:`run_llm_evaluation` —— 真实 LLM 入口（需要 API key 与网络，
  会产生费用，所以与桩评测分开）

## 快速上手

```python
from researchflow.evaluation import run_evaluation, save_results, save_report

summary = run_evaluation()                       # 25 个任务 × 3 个对照组
paths = save_results(summary, out_dir=".eval")   # 落盘 summary.json + records.jsonl
save_report(summary, out_dir=".eval")            # 生成 report.md
print(summary.cost_completeness["reason"])       # 成本为什么是未知
```
"""

from __future__ import annotations

from typing import Any, Sequence

from researchflow.evaluation.metrics import (
    ALL_METRICS,
    STATUS_MEASURED,
    STATUS_NOT_MEASURED,
    STATUS_NOT_RUN,
    ConditionMetric,
    MetricResult,
    MetricSpec,
    aggregate_cost_completeness,
    compute_all,
    compute_metric,
    metric_specs,
)
from researchflow.evaluation.report import (
    NO_CONCLUSION_DISCLAIMER,
    NOT_MEASURED_TEXT,
    NOT_RUN_TEXT,
    UNKNOWN_TEXT,
    flag_coverage,
    render_markdown,
    save_report,
    small_sample_warning,
)
from researchflow.evaluation.runner import (
    CONDITION_DESCRIPTIONS,
    CONDITION_DYNAMIC,
    CONDITION_SINGLE,
    CONDITION_STATIC,
    DEFAULT_CONDITIONS,
    STUB_LIMITATIONS,
    EvaluationConfig,
    Summary,
    all_condition_features,
    build_plan,
    build_sample,
    condition_features,
    default_output_dir,
    run_evaluation,
    run_single_task,
    save_results,
    static_multi_agent_workflow,
)
from researchflow.evaluation.support import (
    RunRecord,
    RunSample,
    StepSnapshot,
    make_sample,
    not_run_sample,
)
from researchflow.evaluation.tasks import (
    ALL_TASKS,
    CATEGORIES,
    EDGE_KINDS,
    EvalTask,
    TaskExpectations,
    by_category,
    by_edge_kind,
    category_counts,
)

__all__ = [
    "ALL_METRICS",
    "ALL_TASKS",
    "CATEGORIES",
    "CONDITION_DESCRIPTIONS",
    "CONDITION_DYNAMIC",
    "CONDITION_SINGLE",
    "CONDITION_STATIC",
    "DEFAULT_CONDITIONS",
    "EDGE_KINDS",
    "NO_CONCLUSION_DISCLAIMER",
    "NOT_MEASURED_TEXT",
    "NOT_RUN_TEXT",
    "STATUS_MEASURED",
    "STATUS_NOT_MEASURED",
    "STATUS_NOT_RUN",
    "STUB_LIMITATIONS",
    "UNKNOWN_TEXT",
    "ConditionMetric",
    "EvalTask",
    "EvaluationConfig",
    "MetricResult",
    "MetricSpec",
    "RunRecord",
    "RunSample",
    "StepSnapshot",
    "Summary",
    "TaskExpectations",
    "aggregate_cost_completeness",
    "all_condition_features",
    "build_plan",
    "build_sample",
    "by_category",
    "by_edge_kind",
    "category_counts",
    "compute_all",
    "compute_metric",
    "condition_features",
    "default_output_dir",
    "flag_coverage",
    "make_sample",
    "metric_specs",
    "not_run_sample",
    "render_markdown",
    "run_evaluation",
    "run_llm_evaluation",
    "run_single_task",
    "save_report",
    "save_results",
    "small_sample_warning",
    "static_multi_agent_workflow",
]


def run_llm_evaluation(
    *,
    build_agents: Any = None,
    task_list: Sequence[EvalTask] | None = None,
    conditions: Sequence[str] | None = None,
    config: EvaluationConfig | None = None,
    work_dir: str | None = None,
    progress: Any = None,
) -> Summary:
    """真实 LLM 评测入口（**接口占位，本次未实现**）。

    ## 为什么只留接口

    真实评测需要 API key、网络，并且**会花钱**。任务书要求评测框架能在
    无 key、无网络下跑通，所以桩评测是默认路径；真实评测必须是显式的
    另一个入口，由人决定什么时候付这笔钱。

    ## 调用方需要提供什么

    ``build_agents`` 是一个 ``() -> list[AgentSpec]`` 的可调用对象，
    默认用 :func:`researchflow.agents.build_all`（七个真实 Agent）。
    真实 Agent 的 handler 会委派给 ``denario`` 模块，因此还需要一个真实的
    ``AgentRuntime``（带 backend 与工作目录）——这一层适配放在调用方，
    因为它涉及模型配置与密钥，不属于评测框架的职责。

    ## 明确不做的事

    * **不伪造价格**。要让成本指标有值，必须通过
      ``EvaluationConfig.prices`` 显式配置单价；否则结果里
      ``cost_complete`` 为 False、每任务成本为 None。
    * **不因为接口没实现就返回空结果**。这里直接抛
      ``NotImplementedError``，而不是返回一个空的 Summary——
      空 Summary 会被下游读成"跑过了但没有数据"。
    """
    raise NotImplementedError(
        "真实 LLM 评测入口尚未实现。"
        "当前可用的路径是 run_evaluation()（桩 Agent，无需 API key 与网络）。"
        "接通真实模型需要提供 build_agents 与带 backend 的 AgentRuntime，"
        "以及通过 EvaluationConfig.prices 显式配置模型单价——"
        "缺少价格时必须让成本显示为未知，不得编造。"
    )

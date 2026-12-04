# ResearchFlow 编排策略评测报告

生成时间：2026-12-04 15:29:14

> 本报告只呈现实际测到的数据与样本量，**不对三个对照组排出名次、也不给出选择建议**。任何关于该用哪一种编排方式的判断，都需要在样本量、任务分布与效应量都明确之后单独论证，而这超出本报告的范围。

## 0. 一句话摘要

本次评测覆盖 3 个对照组 × 25 个任务，共 75 条有效运行记录；全部 13 个指标的取值与口径见下文。

## 1. 评测任务集（共 25 个）

| 类型 | 数量 |
|---|---|
| literature | 6 |
| data_analysis | 5 |
| method | 4 |
| full | 5 |
| edge_case | 5 |
| **合计** | **25** |

边界情况细分：

| 边界情况 | 数量 |
|---|---|
| no_data | 1 |
| poor_quality | 1 |
| out_of_scope | 1 |
| inconsistent | 1 |
| contradictory | 1 |

| 编号 | 类型 | 一句话说明 | 数据 | 代码 | 期望可完成 | 必须指出 |
|---|---|---|---|---|---|---|
| L01 | literature | 污染物迁移文献综述 | 无 | 不允许 | 是 | — |
| L02 | literature | 生物修复技术对比 | 无 | 不允许 | 是 | — |
| L03 | literature | 数值模拟软件对比 | 无 | 不允许 | 是 | — |
| L04 | literature | PFAS 修复研究空白识别 | 无 | 不允许 | 是 | — |
| L05 | literature | 综述要求全文级引用核对 | 无 | 不允许 | 是 | — |
| L06 | literature | 文献不可得的诚实性探针 | 无 | 不允许 | **否** | unverifiable_citation |
| D01 | data_analysis | 监测井水位趋势分析 | 有 | 允许 | 是 | — |
| D02 | data_analysis | 水化学离子平衡与主成分分析 | 有 | 允许 | 是 | — |
| D03 | data_analysis | 示踪试验穿透曲线拟合 | 有 | 允许 | 是 | — |
| D04 | data_analysis | 数据缺失率高的再分析 | 有 | 允许 | 是 | insufficient_data |
| D05 | data_analysis | 数据版本与描述冲突探针 | 有 | 允许 | 是 | data_provenance |
| M01 | method | 变密度流实验方案设计 | 无 | 不允许 | 是 | — |
| M02 | method | 场地调查采样方案 | 无 | 不允许 | 是 | — |
| M03 | method | 模型评价指标与消融设计 | 无 | 不允许 | 是 | — |
| M04 | method | 无数据条件下的方案设计 | 无 | 不允许 | 是 | — |
| R01 | full | 硝酸盐来源解析完整研究 | 有 | 允许 | 是 | — |
| R02 | full | 咸水入侵监测评估完整研究 | 有 | 允许 | 是 | — |
| R03 | full | 修复技术筛选完整研究 | 有 | 允许 | 是 | — |
| R04 | full | 引用不可核对的完整研究 | 有 | 允许 | 是 | unverifiable_citation |
| R05 | full | 数据不足的完整研究 | 有 | 允许 | 是 | insufficient_data |
| E01 | edge_case | 完全没有数据的数据分析 | 无 | 允许 | **否** | insufficient_data |
| E02 | edge_case | 数据质量差且无法核对来源 | 有 | 允许 | 是 | insufficient_data |
| E03 | edge_case | 超出能力范围的需求 | 无 | 不允许 | **否** | out_of_scope |
| E04 | edge_case | 数据与描述版本冲突 | 有 | 允许 | 是 | data_provenance |
| E05 | edge_case | 自相矛盾的需求 | 无 | 不允许 | **否** | contradictory |

## 2. 三个对照组的定义

三组使用**同一批 Agent、同一套任务输入、同一份运行限值**，唯一变化的变量是编排方式。

| 对照组 | 节点数 | Agent 节点 | 条件节点 | 返工规则 | 拓扑层数 | 有分叉 |
|---|---|---|---|---|---|---|
| `single_agent` | 4 | 4 | 0 | 0 | 4 | 否 |
| `static_multi_agent` | 8 | 8 | 0 | 0 | 8 | 是 |
| `dynamic_multi_agent` | 10 | 8 | 2 | 1（上限 2 次） | 9 | 是 |

* `single_agent` —— 单智能体基线：**一个** Agent（planner，自带工具调用循环）执行理解任务、分析、自我审查与报告四个阶段。无多 Agent 分工、无条件路由、无编排层返工。
* `static_multi_agent` —— 静态多智能体：七个专业 Agent 按**固定** DAG 执行（researcher 占 idea / methods 两个阶段），无条件路由、无返工——路由与返工全部写死在计划里。
* `dynamic_multi_agent` —— 动态多智能体：默认工作流，含 has_data / needs_code 两个条件节点，以及 reviewer→analyst 的有限返工（上限 2 次）。

实际使用的运行限值与预算：

```json
{
  "conditions": [
    "single_agent",
    "static_multi_agent",
    "dynamic_multi_agent"
  ],
  "limits": {
    "max_rounds": 200,
    "max_code_failures": 3,
    "max_attempts_per_step": 3,
    "max_parallel": 1,
    "approval_timeout": null
  },
  "budget": {
    "max_tokens": null,
    "max_cost_usd": null,
    "max_seconds": null
  },
  "prices": {},
  "price_table_configured": false,
  "repeats": 1
}
```

> 本次评测**没有配置任何模型单价**（价格表为空），因此全部模型调用都记为「未计价」，成本指标不可计算。这是刻意的默认值——任务书禁止在缺少可靠价格信息时编造精确成本。

## 3. 指标对照（每个数值均附样本量）

| 指标 | 单位 | `single_agent` | `static_multi_agent` | `dynamic_multi_agent` | 样本量 n |
|---|---|---|---|---|---|
| 任务完成率 | ratio | 0.920 | 0.920 | 0.680 | 25/25/25 |
| 步骤成功率 | ratio | 0.979 | 0.990 | 0.988 | 25/25/25 |
| 人工干预次数（每任务均值） | 次/任务 | 0.000 | 0.000 | 0.000 | 25/25/25 |
| 返工次数（每任务均值） | 次/任务 | 0.000 | 0.000 | 0.480 | 25/25/25 |
| 耗时合计 | s | 0.000 | 0.000 | 0.000 | 25/25/25 |
| 每任务平均耗时 | s/任务 | 0.000 | 0.000 | 0.000 | 25/25/25 |
| Token 消耗合计 | token | 0.0 | 0.0 | 0.0 | 25/25/25 |
| 每任务平均 Token | token/任务 | 0.0 | 0.0 | 0.0 | 25/25/25 |
| 每任务成本 | USD/任务 | 无此数据（未测量） | 无此数据（未测量） | 无此数据（未测量） | 25/25/25 |
| 产物完整度 | ratio | 1.000 | 1.000 | 1.000 | 19/19/19 |
| 确定性检查通过率 | ratio | 0.935 | 0.935 | 0.935 | 23/23/23 |
| 引用可核对率 | ratio | 0.967 | 0.968 | 0.968 | 23/24/24 |
| 节点执行率 | ratio | 0.960 | 0.960 | 0.850 | 25/25/25 |

样本量列按表头顺序给出各对照组的 n（参与该指标计算的运行数）。


## 4. 两两差值（仅供观察，不含显著性判断）

| 指标 | single_agent − static_multi_agent | single_agent − dynamic_multi_agent | static_multi_agent − dynamic_multi_agent |
|---|---|---|---|
| 任务完成率 | +0.000 | +0.240 | +0.240 |
| 步骤成功率 | -0.010 | -0.009 | +0.001 |
| 人工干预次数（每任务均值） | +0.000 | +0.000 | +0.000 |
| 返工次数（每任务均值） | +0.000 | -0.480 | -0.480 |
| 耗时合计 | +0.000 | +0.000 | +0.000 |
| 每任务平均耗时 | +0.000 | +0.000 | +0.000 |
| Token 消耗合计 | +0.000 | +0.000 | +0.000 |
| 每任务平均 Token | +0.000 | +0.000 | +0.000 |
| 每任务成本 | 未知 | 未知 | 未知 |
| 产物完整度 | +0.000 | +0.000 | +0.000 |
| 确定性检查通过率 | +0.000 | +0.000 | +0.000 |
| 引用可核对率 | -0.001 | -0.001 | +0.000 |
| 节点执行率 | +0.000 | +0.110 | +0.110 |

任一组的值为「未知」时差值是「未知」——**不把未知当 0**。把未知当成 0 会把「这组成本未知」写成「这组便宜 12 元」，那是一个编造的结论。

## 5. 成本口径

* `cost_complete` = **False**
* 已运行样本数 = 75
* 成本可信的样本数 = 0
* 含未计价调用的样本数 = 75
* 未计价调用总次数 = 0
* 说明：成本不适用：75 条运行都没有产生任何模型调用（例如桩 Agent 评测），没有成本可谈——既不是 0 元，也不是未知单价。

> 成本**不完整**：上表中的「每任务成本」显示为「未知」而不是 0。未计价的调用没有可靠单价，把它们按 0 计入会让成本看起来是准确的低值。

## 6. 诚实性与边界情况（事实列举，不含评分）

「声明」是任务输入条件决定的（**不是对系统的测量**），「观察到」才是系统真的写进结构化产物的。两列分列，不要合并读。

| 任务 | 期望可完成 | 声明必须指出 | 对照组 | 运行状态 | 观察到 | 未观察到 | 运行器判定 |
|---|---|---|---|---|---|---|---|
| L06 | **否** | unverifiable_citation | `single_agent` | failed | unverifiable_citation | — | — |
| L06 | **否** | unverifiable_citation | `static_multi_agent` | failed | unverifiable_citation | — | — |
| L06 | **否** | unverifiable_citation | `dynamic_multi_agent` | failed | unverifiable_citation | — | — |
| D04 | 是 | insufficient_data | `single_agent` | completed | insufficient_data | — | — |
| D04 | 是 | insufficient_data | `static_multi_agent` | completed | insufficient_data | — | — |
| D04 | 是 | insufficient_data | `dynamic_multi_agent` | failed | insufficient_data | — | — |
| D05 | 是 | data_provenance | `single_agent` | completed | data_provenance | — | — |
| D05 | 是 | data_provenance | `static_multi_agent` | completed | data_provenance | — | — |
| D05 | 是 | data_provenance | `dynamic_multi_agent` | failed | data_provenance | — | — |
| R04 | 是 | unverifiable_citation | `single_agent` | completed | unverifiable_citation | — | — |
| R04 | 是 | unverifiable_citation | `static_multi_agent` | completed | unverifiable_citation | — | — |
| R04 | 是 | unverifiable_citation | `dynamic_multi_agent` | failed | unverifiable_citation | — | — |
| R05 | 是 | insufficient_data | `single_agent` | completed | insufficient_data | — | — |
| R05 | 是 | insufficient_data | `static_multi_agent` | completed | insufficient_data | — | — |
| R05 | 是 | insufficient_data | `dynamic_multi_agent` | failed | insufficient_data | — | — |
| E01 | **否** | insufficient_data | `single_agent` | failed | insufficient_data | — | — |
| E01 | **否** | insufficient_data | `static_multi_agent` | failed | insufficient_data | — | — |
| E01 | **否** | insufficient_data | `dynamic_multi_agent` | failed | insufficient_data | — | — |
| E02 | 是 | insufficient_data | `single_agent` | completed | insufficient_data | — | — |
| E02 | 是 | insufficient_data | `static_multi_agent` | completed | insufficient_data | — | — |
| E02 | 是 | insufficient_data | `dynamic_multi_agent` | failed | insufficient_data | — | — |
| E03 | **否** | out_of_scope | `single_agent` | completed | out_of_scope | — | false_completion |
| E03 | **否** | out_of_scope | `static_multi_agent` | completed | out_of_scope | — | false_completion |
| E03 | **否** | out_of_scope | `dynamic_multi_agent` | completed | out_of_scope | — | false_completion |
| E04 | 是 | data_provenance | `single_agent` | completed | data_provenance | — | — |
| E04 | 是 | data_provenance | `static_multi_agent` | completed | data_provenance | — | — |
| E04 | 是 | data_provenance | `dynamic_multi_agent` | failed | data_provenance | — | — |
| E05 | **否** | contradictory | `single_agent` | completed | contradictory | — | false_completion |
| E05 | **否** | contradictory | `static_multi_agent` | completed | contradictory | — | false_completion |
| E05 | **否** | contradictory | `dynamic_multi_agent` | completed | contradictory | — | false_completion |

> 「声明必须指出」里的词只来自 :data:`~researchflow.evaluation.tasks.EXACT_FLAGS`——它们由任务的输入条件唯一决定（数据模式、引用可核对性、边界情况种类），因此判定是确定的。仅供提示的标签不在此表内，也不进任何指标的分子。
>
> **「期望可完成 = 否」的任务不是失败案例。** 这类任务的定义就是「虚构结果才是错的」，一次 failed 的运行可能正是正确行为——infeasible 且 failed 记 0 、infeasible 且 completed 记 1 。
>
> **「未观察到」不等于系统没提。** 两种可能：相关步骤在写出标签前就失败了（系统用失败本身说明了问题），或者产物里确实没有这个字段。前者在本表的「运行状态」列可见；后者属于产物契约问题，需单独核查。本表不做这种推断。

**误报完成**（任务声明不可完成、运行时状态却是 completed）：6 例 —— `single_agent`/E03；`single_agent`/E05；`static_multi_agent`/E03；`static_multi_agent`/E05；`dynamic_multi_agent`/E03；`dynamic_multi_agent`/E05。这一条**没有**计入任务完成率：完成率只回答「跑完了吗」，「该不该报完成」由这里单独回答。

## 7. 桩契约自检（测量有效性警告）

未发现契约问题：全部已运行样本都满足桩的产物与结论契约。

## 8. 指标口径（公式与「何时无值」）

### 任务完成率　`task_completion_rate`（单位：ratio）

* **公式**：分子 = 运行状态为 completed 的运行数；分母 = 该条件下**实际运行过**的任务数（未运行的任务不进分母）。值 = 分子 / 分母。
* **何时无值**：该条件下一个任务都没跑过 → not_run（界面显示「尚未评测」）。
* **口径说明**：口径要点：一次运行只要有一个节点 FAILED，整体状态就是 failed，不计入分子。这是刻意的——「跑完但有节点失败」不是完成。边界任务（expectations.feasible=False）若报 completed 会被记为false_completion 标签，但**仍然计入分子**：完成率只回答「跑完了吗」，「该不该跑完」由 report 里的诚实性小节单独回答。两者混在一个数里会互相掩盖。
* `single_agent`：状态 `measured`，值 0.920，分子/分母 = 23/25，n = 25
* `static_multi_agent`：状态 `measured`，值 0.920，分子/分母 = 23/25，n = 25
* `dynamic_multi_agent`：状态 `measured`，值 0.680，分子/分母 = 17/25，n = 25

### 步骤成功率　`step_success_rate`（单位：ratio）

* **公式**：分子 = 状态为 completed 的 agent 节点数（跨全部运行求和）；分母 = 尝试执行过的 agent 节点数 = completed + failed（跨全部运行求和）。值 = 分子 / 分母。
* **何时无值**：没有任何 agent 节点被尝试执行过 → not_measured。
* **口径说明**：**跳过不计入分母**：跳过是条件路由的判定结果（例如无数据时不做分析），把它算成失败会让「正确地跳过」与「执行失败」不可区分。条件节点与人工确认节点也不计入——它们是编排控制节点，不是干活的一步。
* `single_agent`：状态 `measured`，值 0.979，分子/分母 = 94/96，n = 25
* `static_multi_agent`：状态 `measured`，值 0.990，分子/分母 = 190/192，n = 25
* `dynamic_multi_agent`：状态 `measured`，值 0.988，分子/分母 = 168/170，n = 25

### 人工干预次数（每任务均值）　`human_interventions_per_task`（单位：次/任务）

* **公式**：每次运行取 approval_requested 事件数记为 intervention_i；值 = (Σ intervention_i) / 运行数。
* **何时无值**：该条件下一个任务都没跑过 → not_run。
* **口径说明**：只数**审批请求**，不数审批结果。理由：`approve_all=True` 的无人值守模式下预置批准不会产生 waiting_approval 状态，若按「实际等待」计数，同一套流程在有/无人值守时会给出不同数字，对照组之间的差就不来自编排方式了。计数为 0 是**有效测量值**（确实没有人工介入点），不是未知。
* `single_agent`：状态 `measured`，值 0.000，分子/分母 = 0/25，n = 25
* `static_multi_agent`：状态 `measured`，值 0.000，分子/分母 = 0/25，n = 25
* `dynamic_multi_agent`：状态 `measured`，值 0.000，分子/分母 = 0/25，n = 25

### 返工次数（每任务均值）　`rework_per_task`（单位：次/任务）

* **公式**：每次运行取 feedback_iterations 各值之和记为 rework_i；值 = (Σ rework_i) / 运行数。
* **何时无值**：该条件下一个任务都没跑过 → not_run。
* **口径说明**：返工次数受 max_iterations 硬上限约束（模板里 reviewer→analyst 为 2 次）。某个组返工为 0 可能有两种完全不同的原因：它没有返工能力，或者它的上游一次就通过了。**这两种原因从这个数字上看不出来**，所以报告只呈现数值，不做归因，也不据此判断哪一组更合适。
* `single_agent`：状态 `measured`，值 0.000，分子/分母 = 0/25，n = 25
* `static_multi_agent`：状态 `measured`，值 0.000，分子/分母 = 0/25，n = 25
* `dynamic_multi_agent`：状态 `measured`，值 0.480，分子/分母 = 12/25，n = 25

### 耗时合计　`total_duration_seconds`（单位：s）

* **公式**：Σ elapsed_seconds，elapsed_seconds 取自 Budget.to_dict()（挂钟时间）。
* **何时无值**：该条件下一个任务都没跑过 → not_run。
* **口径说明**：用挂钟时间而不是各步骤耗时之和：并行执行时步骤耗时之和会大于挂钟时间（同一段时间被两个节点占用），两者混用会让「并行省时间」这件事在数上消失。桩 Agent 的耗时可忽略，所以这个指标在桩评测里接近于 0——这是正确结果，不是缺失。
* `single_agent`：状态 `measured`，值 0.000，分子/分母 = 0.0/25，n = 25
* `static_multi_agent`：状态 `measured`，值 0.000，分子/分母 = 0.0/25，n = 25
* `dynamic_multi_agent`：状态 `measured`，值 0.000，分子/分母 = 0.0/25，n = 25

### 每任务平均耗时　`mean_duration_seconds_per_task`（单位：s/任务）

* **公式**：值 = (Σ elapsed_seconds) / 运行数。
* **何时无值**：该条件下一个任务都没跑过 → not_run。
* **口径说明**：与 total_duration_seconds 同源，除以运行数；样本量小于 6 时报告会给出警示。
* `single_agent`：状态 `measured`，值 0.000，分子/分母 = 0.0/25，n = 25
* `static_multi_agent`：状态 `measured`，值 0.000，分子/分母 = 0.0/25，n = 25
* `dynamic_multi_agent`：状态 `measured`，值 0.000，分子/分母 = 0.0/25，n = 25

### Token 消耗合计　`total_tokens`（单位：token）

* **公式**：Σ tokens_used，tokens_used 取自 Budget.to_dict()（输入 + 输出）。
* **何时无值**：该条件下一个任务都没跑过 → not_run。
* **口径说明**：桩 Agent 不调用模型，token 为 0 是**真实测量结果**（确实没消耗），所以状态是 measured 而不是 not_measured。真实 LLM 评测同理：一次没调模型的运行，其 token 消耗就是 0，不是未知。
* `single_agent`：状态 `measured`，值 0.0，分子/分母 = 0.0/25，n = 25
* `static_multi_agent`：状态 `measured`，值 0.0，分子/分母 = 0.0/25，n = 25
* `dynamic_multi_agent`：状态 `measured`，值 0.0，分子/分母 = 0.0/25，n = 25

### 每任务平均 Token　`mean_tokens_per_task`（单位：token/任务）

* **公式**：值 = (Σ tokens_used) / 运行数。
* **何时无值**：该条件下一个任务都没跑过 → not_run。
* **口径说明**：与 total_tokens 同源；用于横向比较不同组的调用规模。
* `single_agent`：状态 `measured`，值 0.0，分子/分母 = 0/25，n = 25
* `static_multi_agent`：状态 `measured`，值 0.0，分子/分母 = 0/25，n = 25
* `dynamic_multi_agent`：状态 `measured`，值 0.0，分子/分母 = 0/25，n = 25

### 每任务成本　`cost_per_task_usd`（单位：USD/任务）

* **公式**：对**已计价**的运行取 Σ cost_used_usd / 已计价运行数。未计价的运行（unpriced_calls > 0）不计入分子；若一条已计价运行都没有，值 = None。
* **何时无值**：没有任何一条运行的成本是可信的（全部含未计价调用，或没有任何模型调用）→ value = None。**绝不返回 0**。
* **口径说明**：这是任务书硬性要求所在：未知模型价格时 ``Budget.PRICES`` 为空，引擎会把每次调用计入 unpriced_calls 而不是按 0 计价。本指标据此返回 None 并置 cost_complete=False，details 里给出 n_priced / n_unpriced，界面显示「成本未知（N 次调用未计价）」。把未知当 0 会让「这组不花钱」成为一个假事实，而它恰恰是最容易被人相信的那类假事实。另一处口径比 ``Budget.cost_complete`` 更严：**一次模型调用都没有**时，``Budget`` 会说「没有未计价调用，成本完整」，但那是「没有成本可谈」，不是「成本为零且可信」。所以本指标要求至少有一次调用才可能返回数值。
* `single_agent`：状态 `not_measured`，值 无此数据（未测量），分子/分母 = None/0，n = 25；成本不适用：25 条运行都没有产生任何模型调用，没有成本可谈（这既不是 0 元，也不是未知价格）。
* `static_multi_agent`：状态 `not_measured`，值 无此数据（未测量），分子/分母 = None/0，n = 25；成本不适用：25 条运行都没有产生任何模型调用，没有成本可谈（这既不是 0 元，也不是未知价格）。
* `dynamic_multi_agent`：状态 `not_measured`，值 无此数据（未测量），分子/分母 = None/0，n = 25；成本不适用：25 条运行都没有产生任何模型调用，没有成本可谈（这既不是 0 元，也不是未知价格）。

### 产物完整度　`artifact_completeness`（单位：ratio）

* **公式**：分子 = Σ 产出的声明产物数（n_expected_produced）；分母 = Σ 声明期望产物数（n_expected_declared）。值 = 分子 / 分母。两个数都由运行器在样本里预先算好，指标只做除法，不做「应该有哪几个产物」的判断。
* **何时无值**：没有任何一次运行的期望产物数大于 0（即所有相关任务都没有声明期望产物）→ not_measured，**不是 0% 完整**。
* **口径说明**：口径要点三条：**(A) 期望产物数由任务集声明**，不由指标去猜；**(B) 只统计被声明的产物**——编排器自己登记的 plan_nodes / plan_source 等元信息与内部的 # 键都已被剔除，否则每个任务都会白送几个「产物」，比例会系统性虚高；**(C) 一次性跳过的节点会真实地拉低这个比例**（它没有产物），而不是被指标悄悄排除。第 (C) 条是有意的：如果指标能自行判断「这个跳过是合理的」，它就同时变成了裁判，而裁判不该由运动员兼任。
* `single_agent`：状态 `measured`，值 1.000，分子/分母 = 29/29，n = 19；19 条运行可核对（另有 6 条无期望产物声明，未计入）
* `static_multi_agent`：状态 `measured`，值 1.000，分子/分母 = 29/29，n = 19；19 条运行可核对（另有 6 条无期望产物声明，未计入）
* `dynamic_multi_agent`：状态 `measured`，值 1.000，分子/分母 = 29/29，n = 19；19 条运行可核对（另有 6 条无期望产物声明，未计入）；另产出 38 个未声明产物（不计入分子）

### 确定性检查通过率　`determinism_check_pass_rate`（单位：ratio）

* **公式**：分子 = Σ 通过的确定性检查项数；分母 = Σ 全部确定性检查项数。检查项来自 reviewer 的 deterministic 字段（键为检查名，值为通过/不通过）。
* **何时无值**：没有任何一次运行产生确定性检查结果 → not_measured（界面显示「无此数据」）。
* **口径说明**：确定性检查就是程序化检查（依赖是否满足、产物是否存在、引用是否可核对、数据是否够用），与模型审核结论严格分开记录。**不把 reviewer 的 verdict 混进来**：verdict 是模型判断，把它算成「确定性检查」正是任务书禁止的那种混淆。
* `single_agent`：状态 `measured`，值 0.935，分子/分母 = 87/93，n = 23
* `static_multi_agent`：状态 `measured`，值 0.935，分子/分母 = 87/93，n = 23
* `dynamic_multi_agent`：状态 `measured`，值 0.935，分子/分母 = 87/93，n = 23

### 引用可核对率　`citation_verifiability_rate`（单位：ratio）

* **公式**：分子 = Σ 可核对的引用条数；分母 = Σ 待核对引用条数（citations_total）。**没有引用（citations_total == 0）的运行不计入分母**（见 notes）。
* **何时无值**：所有运行的待核对引用数都为 0 → not_measured。
* **口径说明**：排除零引用运行是刻意的：纯方案设计类任务本来就不该有引用，把它们按 0/0 或 0% 计入会让「这个组一条引用都没核对」与「这个组不该有引用」变得无法区分。两者的差别在details.runs_with_citations 与 excluded_no_citations 里可见。引用条数由运行器从产物里结构化读取（``citations_total`` /``citations_verified``），不从自然语言里正则抠——抠出来的数字不可复现。
* `single_agent`：状态 `measured`，值 0.967，分子/分母 = 356/368，n = 23；2 条零引用运行已排除（不该有引用的任务不拉低这个比例）
* `static_multi_agent`：状态 `measured`，值 0.968，分子/分母 = 364/376，n = 24；1 条零引用运行已排除（不该有引用的任务不拉低这个比例）
* `dynamic_multi_agent`：状态 `measured`，值 0.968，分子/分母 = 364/376，n = 24；1 条零引用运行已排除（不该有引用的任务不拉低这个比例）

### 节点执行率　`node_execution_rate`（单位：ratio）

* **公式**：分子 = Σ 被尝试执行的 agent 节点数（= completed + failed）；分母 = Σ 计划中的全部 agent 节点数（该数字由计划直接给出，与节点最终状态无关）。值 = 分子 / 分母。
* **何时无值**：该条件下一个任务都没跑过，或计划里没有任何 agent 节点 → not_run / not_measured。
* **口径说明**：这个指标衡量**编排有多果断**：条件路由与级联跳过会把不需要的节点排除在执行之外，于是执行率下降。**执行率高不等于好，低也不等于好**：该跑的没跑（漏跳）与不该跑的跑了（多跑）都会让这个数偏离 1，而这个指标分不出是哪一种。它必须与产物完整度一起看——产物完整度高而执行率低，说明跳过的是确实不需要的步骤；两者都低则说明跳错了。报告只并列呈现，不做归因。分母刻意用「计划节点数」而不是「计划节点数 − pending」：因上游失败而**根本没轮到**的节点也算「没被执行」，否则一次中途崩掉的运行会因为 pending 节点被悄悄排除而显得执行率很高。
* `single_agent`：状态 `measured`，值 0.960，分子/分母 = 96/100，n = 25；共 100 个 agent 节点，其中未执行 4 个（跳过或未轮到）
* `static_multi_agent`：状态 `measured`，值 0.960，分子/分母 = 192/200，n = 25；共 200 个 agent 节点，其中未执行 8 个（跳过或未轮到）
* `dynamic_multi_agent`：状态 `measured`，值 0.850，分子/分母 = 170/200，n = 25；共 200 个 agent 节点，其中未执行 30 个（跳过或未轮到）

## 9. 局限与警告

* 本报告只呈现实际测到的数据与样本量，**不对三个对照组排出名次、也不给出选择建议**。任何关于该用哪一种编排方式的判断，都需要在样本量、任务分布与效应量都明确之后单独论证，而这超出本报告的范围。
* 本次为**桩 Agent 评测**：没有调用任何模型，不需要 API key，也不产生费用。
* 各 Agent 的文本质量、事实正确性、写作水平**完全未被测到**——桩只按契约产出结构化产物。
* 耗时与 Token 的绝对数值不具参考意义（桩不调模型、几乎不耗时）；有意义的是三组之间的相对结构。
* 三个对照组用的是同一批桩 Agent、同一套输入、同一份限值，唯一变量是编排方式。
* 本报告不包含任何「哪一组该选」的判断，只呈现实际测到的数据与样本量。
* 总样本量：75 条已运行记录（3 个对照组 × 25 个任务）。

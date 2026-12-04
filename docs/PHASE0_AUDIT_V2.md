# Phase 0 仓库审计与接口核对（V2.0 升级前）

> 本文件是 **V2.0 升级的事实底稿**，不是产品文档。
> 它记录的是"改造之前仓库里真实是什么样"，以及按任务书第 10 节
> 要求逐条核对出来的结论。
>
> 全部结论来自**实跑**或**逐行读源码**，不是从旧文档 / 旧示意图抄的。
> 凡是与既有文档冲突的地方，以源码与实测为准，并在此处标明。

审计时间基准：`researchflow/` 处于活跃开发状态，本文件记录的行号与行为
对应审计当时的版本。复核命令见文末。

---

## 0. 最重要的一条：测试基线此前是**假的**

> 这一节是审计过程中最意外的发现，放在最前面。它改变了后续所有工作的
> 前提，也解释了为什么"之前一切正常"的结论不可信。

### 0.1 现象

`python tools/run_tests.py` 长期报告 **81 passed / 0 failed**。
V2.0 改造开始后，报告变成 100 passed / 2 failed，再变成 229 / 17。

数字变大不是"改坏了"，而是**运行器被发现漏跑了测试**。

### 0.2 根因

`tools/run_tests.py::collect()` 只收集名为 `test_*` 的函数：

```python
for name, obj in vars(module).items():
    if name.startswith("test_"):   # ← 只看这一个前缀
```

而本仓库有三个测试文件用的是**另一种写法**：

```python
RESULTS = []

def case(name):
    def deco(fn):
        try:
            RESULTS.append((name, True, fn() or ""))   # ← import 时就执行了
        except Exception as exc:
            RESULTS.append((name, False, ...))
        return fn
    return deco

@case("对照组：三组分别用三个不同的工作流")
def t_condition_plans():     # ← 名字是 t_，不被收集
    ...

if __name__ == "__main__":   # ← 被 import 时不触发
    raise SystemExit(main())
```

于是这些 `t_*` 用例：**函数体在 import 时已经跑过一遍**（结果写进 `RESULTS`），
但**没有任何人读 `RESULTS`**；同时它们的名字不匹配 `test_*`，
所以运行器也不会调用它们。

| 文件 | `@case` 用例数 | 此前是否被跑 |
|---|---|---|
| `tests/test_researchflow_evaluation.py` | 84 | ❌ 从未 |
| `tests/test_researchflow_orchestrator.py` | 35 | ❌ 从未 |
| `tests/test_researchflow_store.py` | 19 | ❌ 从未 |
| 合计 | **138** | —— |

### 0.3 后果：14 条真实缺陷被隐藏

把 `RESULTS` 读出来之后，评测模块立刻暴露 14 条失败，其中 11 条**不是
过时断言，而是真实缺陷**，且直接命中任务书第 10 节的红线：

```
桩：不可完成的任务不会被报成「没问题」
  L06 声明不可完成，却跑出 completed
  —— 禁止虚构结果的约束没有被测到

桩：要求数据的任务在无数据时不会被静默放过
  E01 → completed（应为 failed）

运行器：完整评测里桩契约自检没有告警
  single_agent 组 19 条任务全部「声明了 N 个期望产物，实际一个都没产出」
```

也就是说：**"禁止把失败报成成功"这条约束，在它自己的评测代码里被违反了，
而且没有任何自动化在看着。**这正是任务书第 10 节要求防的那类问题。

### 0.4 修法（两层）

**第一层：让运行器真的跑这些用例**（`tools/run_tests.py`）。

* 收集模块的 `CASES`（存了函数本体的），按函数对象 id 去重，
  避免与 `test_*` 重复执行；
* 收集模块的 `RESULTS`（只存了标题与结论的）—— 这些**不重跑**，
  因为 import 时已经跑过；重跑会让有用例执行两遍（有的会起后台线程、
  写临时目录）。用 `_RecordedCase` 把它们包装成可报告项，
  失败时带出模块记录的文本。

之所以不改成"让模块自己跑"，是因为那需要运行器理解每个模块 `main()` 的形状；
之所以不把这 138 条重写成 `test_*`，是因为 `@case` 的中文标题本身就是
缺陷说明（`why` 字段），重写会丢掉它们。

**第二层：修掉暴露出来的真实缺陷。**见 0.5。

### 0.5 顺带挖出的两个**产品级**缺陷（不止影响测试）

这两个是修测试时才浮出来的，都不是测试问题：

#### D40：`_write_atomic` 的临时文件名只带 pid

`researchflow/store/task_store.py` 原先用
`tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")`。
同一个进程里有两个写者时（API 线程写 meta、工作线程也写 meta），
两者算出**完全相同的临时路径**，互相覆盖，然后一个 `os.replace` 移走文件、
另一个 `os.replace` 找不到源 → 异常。

**产品影响**：提交任务后立刻取状态可能 404；调度器重启后扫
`.researchflow/runs/` 恢复时会遇到读不出来的运行。

修法：临时名带 `pid + thread_ident + 单调序号`。

#### D41：`os.replace` 失败后的"退化路径"会截断目标文件

原实现：

```python
try:
    os.replace(tmp, path)
except OSError:
    path.write_text(text, encoding="utf-8")   # ← 先截断，再写入
```

Windows 上 `os.replace` 走 `MoveFileEx`，当**目标文件正被另一个句柄打开**时
抛 `PermissionError(13, '拒绝访问')`。而本进程里"读 meta.json"与
"写 meta.json"确实会并发。

退化路径"先截断再写"有一个窗口期，读者会看到 **0 字节**文件。
0 字节不是"旧内容"：`json.loads` 抛 `JSONDecodeError`，
而 `TaskStore.load_meta()` 把解析失败当作"没有元信息"返回 `None`。
于是表现为**"文件存在但读出来是 None"**。

实测证据（审计期间的日志）：

```
[w] REPLACE FAILED (rf-run-ade7ea2f7833) [WinError 5] 拒绝访问。:
    '...\run-ade7ea2f7833\meta.json.84728-78016-38.tmp' -> '...\meta.json'
[trace] meta_path=...\meta.json is_file=True
[trace] -> 解析失败 JSONDecodeError: Expecting value: line 1 column 1 (char 0)，返回 None
```

修法：`_replace_with_retry()` —— 退避重试 12 次（4ms 起、上限 50ms），
重试耗尽**抛错并保留临时文件**，而不是静默写坏目标。
判据是"报错是安全的（调用方可以重试），写坏是危险的（读者把数据丢失
误判成数据不存在）"。

### 0.6 修完之后的真实基线

```powershell
python tools\run_tests.py
# 发现 246 个测试
# 通过 246 | 失败 0 | 跳过 0 | 共 246
```

**246 而不是 102**：多出来的 144 条就是此前从未被执行的
`@case` 用例（138 条）加上 V2.0 新增的 `tests/test_researchflow_v2.py`（21 条）
减去被去重的重叠项。

**这个数字以后才有意义**：在修好收集逻辑之前，任何"全绿"的结论
都只覆盖了仓库的一部分测试。

---

## 1. 现有实现的真实边界

### 1.1 代码规模（实测）

```powershell
python tools\count_code.py
```

| 模块 | 职责 | 关键文件 |
|---|---|---|
| `researchflow/agents/` | 七类 Agent 的规格与 handler | `planner.py` `literature.py` `researcher.py` `engineer.py` `analyst.py` `reviewer.py` `writer.py` `_base.py` |
| `researchflow/core/` | 协议、状态机、DAG、运行时、安全、上下文 | `types.py` `status.py` `dag.py` `runtime.py` `safety.py` `context.py` |
| `researchflow/orchestrator/` | 确定性编排引擎与工作流模板 | `engine.py`（1538 行）`workflows.py`（512 行） |
| `researchflow/store/` | 任务级持久化与断点恢复 | `task_store.py`（509 行） |
| `researchflow/web/` | 产品 API 与前端 | `api.py`（741 行）`runs.py`（328 行）`app.py`（98 行）`static/index.html`（1647 行） |
| `researchflow/evaluation/` | 三对照组评测框架 | `runner.py` `metrics.py` `report.py` `stubs.py` `tasks.py` `support.py` |
| `denario/` | 上游被复现的科研流水线（GPL-3.0） | 不改动 |

### 1.2 既有 API 清单（`/api/rf`）

实测自 `researchflow/web/api.py`：

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/info` | 能力、指纹、工作流节点数、执行策略 |
| GET | `/evaluation` | 读 `docs/05a_Evaluation_Results.md` 并解析 |
| GET | `/agents` | 七 Agent 目录（不含 system_prompt） |
| GET | `/agents/{agent_id}` | 单 Agent 详情（含 system_prompt 与统计） |
| POST | `/agents/{agent_id}/enabled` | 启停 Agent |
| GET | `/runs` | 运行列表（磁盘 + 内存合并，`project` 真过滤） |
| POST | `/runs` | 提交运行（后台线程，立即返回） |
| GET | `/runs/{run_id}` | 运行详情（plan / steps / events / budget） |
| GET | `/runs/{run_id}/events` | 增量事件流（`after_seq`） |
| GET | `/runs/{run_id}/stream` | SSE 事件流 |
| POST | `/runs/{run_id}/cancel` | 取消 |
| POST | `/runs/{run_id}/approve` | 审批某个 `human_approval` 节点 |
| DELETE | `/runs/{run_id}` | 删除（`confirm` 必须等于 run_id） |
| GET | `/runs/{run_id}/artifact` | 取单个产物全文 |
| GET | `/runs/{run_id}/resume` | 检查可续跑性并复位中断节点（**不启动**） |

**没有**：项目 CRUD、文件上传、成果下载、成果包导出、计划生成/确认、
研究项目（project）元信息、跨运行成果聚合。这些是 V2.0 必须新增的。

### 1.3 现有前端

`researchflow/web/static/index.html` 单文件 1647 行，原生 HTML/CSS/JS，
无构建、无外部依赖。现状：

* **深色主题**（`--bg:#0f1419`），与 V2.0 要求的浅色科研 SaaS 风格相反
* 导航 8 项且**用英文标签**（Overview / Workspace / Agents / Workflows /
  Runs / Artifacts / Evaluation / Settings）
* Overview 首屏就是 **Agent 工程统计**（"已注册 Agent"、"历史运行"），
  不是科研用户的工作进展
* Workspace 是"项目 + 需求 + 提交"的单页表单，**没有文件上传**
* Runs 详情默认就是节点表 + 事件流（工程视角）
* Artifacts 是"产物名 + 体积"的表格，**没有任何证据关联**

结论：前端需要按 V2.0 第 4~9 节整体重构，而不是局部调样式。

---

## 2. 任务书第 10 节逐条核对（这是本节的唯一目的）

任务书要求特别检查 5 件事。以下结论全部有实跑依据。

### 2.1 默认模板实际节点数：**10 个，不是 9 个**

`researchflow/orchestrator/workflows.py::default_research_workflow()`
返回的 `nodes` 实测为 10 条：

```
plan → check_data(condition)
plan → researcher(idea) → literature → researcher(methods) → needs_code(condition)
                                                            → engineer → analyst ─┐
              methods ───────────────────────────────────────────────────────────→ reviewer → writer
```

节点 id 依次为：
`plan` / `check_data` / `researcher` / `literature` / `methods` / `needs_code` /
`engineer` / `analyst` / `reviewer` / `writer`。

其中 `human_approval` 类型节点 **0 个**（`kind` 的合法值里有它，但默认模板不用）。
所以"10 个节点 = 9 个业务节点 + 1 个额外节点"这种拆法不成立：
真实构成是 **7 个 agent 节点（researcher 占两个）+ 2 个 condition 节点**，
另外 `plan` 本身也是 agent 节点（planner），所以 agent 节点共 8 个。

复核：

```powershell
python -c "from researchflow.orchestrator.workflows import default_research_workflow as f; p=f(); print(len(p.nodes), [n.id for n in p.nodes])"
```

`docs/02_Architecture.md` 里"9 节点"的说法**是过期的**，已在本文件更正。
（`docs/_verification_baseline.md` 第 43 行也记了"9 → 10"这次变更。）

### 2.2 `check_data` 是否真正控制下游：**否，它不控制任何节点**

两条独立的事实：

1. **没有任何节点依赖它。** `check_data` 只 `depends_on=["plan"]`；
   `engineer` 依赖的是 `needs_code`，不是 `check_data`。
   `_cascade_conditional_skips`（`engine.py:1092`）的规则是
   "一个非条件节点，若它**全部**依赖都是求值为 False 的条件节点，就跳过"。
   既然没有节点依赖 `check_data`，它求值为真或假都不产生跳过。

2. **它连"为假"都做不到。** `_cond_has_data`
   （见 `engine.py::_cond_has_data`）实现是：

   ```python
   bool(inputs) or bool(options.get("has_uploads"))
   ```

   而 `inputs` 传进来的是**整个** `ctx.artifacts`（见 `engine.py::_run_condition`）。
   `_mark_planning_done` 在**主循环开始之前**就往 `ctx.artifacts` 写入
   `plan_nodes` / `plan_rationale` / `plan_source`，所以求值那一刻
   `bool(inputs)` 恒为真，`has_uploads` 这条回退分支**永远走不到**。

   结果：`check_data` 在任何真实运行里都只会输出"数据可用性检查 = 是"，
   无论用户有没有上传数据。

**当前定性：可观测但不生效的节点。** 求值结果落在
`ctx.artifacts["__condition__check_data"]`，事件流里能看到，这是可观测性价值，
不是路由价值。

`workflows.py` 的模块 docstring 已经把这件事写清楚了，并解释了
**为什么不**贸然接线（把谓词改成只看 `has_uploads` 会让"数据由代码自己生成"
的任务被误跳；误跳的代价远高于多跑一个节点）。

### 2.3 `needs_code` 为 false 时哪些节点会被跳过：**engineer / analyst / reviewer / writer 全部跳过**

`_cond_needs_code`（`engine.py:310`）读的是
`options.allow_code_execution`（即 `ExecutionPolicy` 的开关）。

`needs_code` 为假时的级联（引擎实录）：

| 轮次 | 被跳过的节点 | 原因文本 |
|---|---|---|
| 1 | `engineer` | 上游条件 `['needs_code']` 均不成立 |
| 2 | `analyst` | 上游节点 `['engineer']` 未产生产物 |
| 3 | `reviewer` | 上游节点 `['analyst']` 未产生产物 |
| 4 | `writer` | 上游节点 `['reviewer']` 未产生产物 |

注意 `reviewer` 的 `depends_on` 是 `["analyst", "methods"]`：只要**有一个**上游
能产出东西就不跳过（刻意保守，见 `_cascade_conditional_skips` 的 docstring）。
所以 `analyst` 被跳过时，`reviewer` 确实会被级联跳过；但若 `methods` 是
唯一上游且它成功了，`reviewer` 会照常执行。

**这条级联是"条件路由有效"的唯一真实证据**，也是评测里构造
"动态组 vs 静态组"差异的正确手段（用 `needs_code`，不是用 `has_data`）。

### 2.4 Reviewer 返工的实际目标节点与重置范围

默认模板的返工规则（`workflows.py:421`）：

```python
FeedbackRule(from_node="reviewer", to_node="analyst",
             max_iterations=2, on_verdicts=["revise", "fail"])
```

引擎侧（`engine.py::_apply_review`）：

* 把 `from_node`（reviewer）**自身**也重置为 `PENDING`，否则下一轮不会重新审核；
* 重置范围由 `reset_for_rerun(plan, [rule.from_node])` 决定，即
  **reviewer 及其全部下游**（默认含 writer）被退回 PENDING；
  回环目标 `analyst` 同样退回 PENDING —— 它的旧产物被保留但会被覆盖，
  覆盖时 `TaskContext.record_output` 会发一条"产物被覆盖"的事件留痕。
* 返工次数记在 `Orchestrator._feedback_used[from_node]`，上限
  `rule.max_iterations`（模板值为 2）**硬上限**，达到后不再回环。

**Planner 生成的计划的返工规则可能不同**：`_default_feedback`
（`engine.py:1476`）会在 Planner 没写返工规则时补一条，目标是 reviewer 直接依赖里
第一个 agent 属于 `{engineer, analyst, researcher, writer}` 的节点，上限固定 2。

**超过返工上限时不会把质量失败标成成功**：达到上限后 `_apply_review` 返回 False，
主循环继续，`_finalize` 按 `dag.failed_nodes(plan)` 判定 —— 有失败节点即
`RunStatus.FAILED`。这一点由 `tests/test_researchflow_orchestrator.py` 的
返工用例守住。

### 2.5 返工规则是否独立于 `depends_on`：**是，独立**

`FeedbackRule` 与 `PlanNode.depends_on` 在数据结构上就是两个字段：
返工**不进** `depends_on`、不参与拓扑排序、不参与 `find_cycle()`。

`TaskPlan.validate()`（`core/types.py:455`）在计划生成时即校验：

* `find_cycle()` 三色 DFS 找环，有环直接抛 `SchemaError`，
  错误信息明确要求"返工回环必须用 feedback 规则表达，不能写成 depends_on"；
* 每条 `FeedbackRule` 的两个端点必须存在于计划中；
* `max_iterations` 必须 ≥ 1（否则该规则永不生效，属于静默失效）。

因此 **DAG 不可能因为返工而形成环**，这是结构性保证，不是约定。

---

## 3. 三对照组定义的核对（任务书第 11 节）

### 3.1 发现：后端 `single_agent` 的定义**不符合**任务书要求

任务书要求：

* **A. Single Agent** —— 由**单一 Agent** 控制完整研究任务，允许循环调用工具，
  但**不能**由多个专业 Agent 顺序执行来冒充单 Agent。

核对现状：

| 位置 | 现状 | 是否符合 |
|---|---|---|
| `researchflow/evaluation/runner.py::build_plan` | `single_agent` → `single_agent_baseline_workflow()`：**七个 Agent 严格线性相连** | **不符合** —— 这正是任务书禁止的"多个专业 Agent 顺序执行冒充单 Agent" |
| `researchflow/evaluation/runner.py::static_multi_agent_workflow` | 从默认模板派生，移除条件节点与返工规则，保留 fan-out/fan-in | 符合 |
| `researchflow/evaluation/runner.py::build_plan` 的 `dynamic_multi_agent` | `default_research_workflow()`：含条件路由 + 有界返工 | 符合 |
| `researchflow/web/runs.py::start` | `workflow == "single_agent"` 时用 `single_agent_baseline_workflow()`；**并且把 `static_multi_agent` 也映射到同一个模板** | **不符合**，且两者同构 |
| `researchflow/web/api.py::info` | `single_agent` 与 `static_multi_agent` 都报 `len(b.nodes)` | **不符合** —— 界面把两组说成同一件事 |

结论：**这是 V2.0 必须修正的真实缺陷**，而不是术语之争。修正方向：
`single_agent` 必须是**单一 Agent 持有完整任务并循环调用工具**的编排形态，
不能是一条多 Agent 流水线。

### 3.2 三组可对齐与不可对齐的条件

| 条件 | 能否对齐 | 说明 |
|---|---|---|
| 基础模型 | 能 | 三个条件共用同一 `LLMConfig` / 网关默认模型 |
| 工具能力 | 能 | 共用 `AgentRuntime` 的工具集 |
| 输入任务 | 能 | 共用 `tasks.py` 的同一任务集 |
| 资源预算 | 能 | `EvaluationConfig.max_tokens/max_cost_usd/max_seconds` 三组一致传入 |
| 并行度 | 能（且**应当**固定为 1） | 见 `runner.py` 模块 docstring：测的是编排**能力**，不是线程加速 |
| 评价口径 | 能 | 同一 `metrics.py` 公式 |
| **Agent 数量** | **不能** | A 组 1 个 Agent，B/C 组 7 个。这是**自变量的定义本身**，不是可消除的偏差 |
| **工具调用轮次上限** | **不能完全对齐** | A 组允许循环调用工具，轮次上限只能按"等 token 预算"约束，无法与 B/C 的节点数一一对应 |

后两项必须在评测报告里**显式记录为"无法完全对齐的条件"**，
不能因为"看起来一样"就不写。

### 3.3 评测证据的真实性口径（现状）

* `run_evaluation()` 走的是 `stubs.build_stub_agents()` —— **确定性桩 Agent**，
  不调模型、不需要 key、不产生费用。它测的是**编排机制**
  （条件路由、返工上限、诚实性探针、引用可核对），**不是文本质量**。
* `run_llm_evaluation()` 在 `evaluation/__init__.py:182` 是
  **接口占位，直接抛 `NotImplementedError`** —— 真实 LLM 评测入口尚未接通。
* 因此 `api.py::evaluation_results` 只会产出 `status="stub"`，
  **不会**出现 `measured`。这是诚实的设计，不是缺陷。
* 成本口径：`EvaluationConfig.prices` 默认为空 → 全部调用未计价 →
  `metric_cost` 返回 `None` + `cost_complete=False`，界面显示"未知"而不是 0。

---

## 4. 安全边界现状（任务书第 13 节）

| 项 | 现状 | 证据 |
|---|---|---|
| 代码执行默认策略 | **默认关闭** | `ExecutionPolicy.allow_code_execution = False`（`core/safety.py:214`） |
| 是否具备沙箱隔离 | **否** | `ExecutionPolicy.describe()["is_sandbox"] = False`；执行器是 `denario/modules/analysis.py::CodeRunner.run` 的裸 `subprocess.run`，无容器/VM/seccomp/低权限用户 |
| 网络限制 | **无** | 同上；执行代码可发起任意请求 |
| 环境变量 | **完整继承** | `env` 从 `os.environ` 复制，含密钥 |
| 静态检查 | 有（默认开） | `check_code_safety()`：拦进程/网络/删除/动态执行类模式 |
| API Key 是否暴露到前端 | **否**（待 V2.0 复核新增接口） | `/info`、`/agents` 均不返回密钥；`get_agent` 返回 `system_prompt` 但那是提示词不是密钥 |
| 路径穿越 | 已有防护 | 项目名走 `denario.web.app._safe_project`；`run_id` 走 `TaskStore.safe_run_id`（`^[A-Za-z0-9_\-]{1,64}$`） |
| 未知安全边界 | 见 `docs/10_Limitations.md` | 续跑一致性、线程残留、提示词注入等 |

**V2.0 新增接口必须继承这两套安全函数**，不得另写第二份实现。

---

## 5. V2.0 需要新增的能力（Phase 1-5 的输入）

按任务书章节逐条对照现有实现，缺口如下：

| 任务书要求 | 现状 | V2.0 动作 |
|---|---|---|
| §5 工作总览面向科研进展 | 首屏是 Agent 工程统计 | 重写 Overview |
| §6 新建研究含真实上传 | 无上传接口 | 新增上传 API + 校验 + 项目目录隔离 + 路径穿越防护 |
| §7 研究方案确认（HITL） | **无计划生成接口、无审批状态持久化** | 新增 `/plans*` 与 `waiting_plan_approval` 状态 |
| §7 计划编辑后 5 项校验 | 只有 `TaskPlan.validate()`（schema/节点/DAG） | 补 agent 权限校验与预算/执行权限校验 |
| §8 任务中心阶段时间轴 | 详情页是节点表 + 事件流 | 新增 phase 映射（后端单一事实来源）+ 前端时间轴 |
| §8 任务状态 8 态区分 | `RunStatus` 缺"已中断"独立态（靠 `orphaned` 字段） | 前端展示层补全，后端补 `interrupted` 语义 |
| §9 成果证据溯源 | **完全没有** | 新增证据链：引擎记录每节点产物 → provenance 自动关联 |
| §9 成果包导出 | 无 | 新增 zip 导出（含项目范围校验） |
| §10 工作流模板单一事实来源 | 前端仍硬编码部分模板 | 后端 `/workflows` 接口 + 前端只读 |
| §11 六维科研质量 rubric + 红线 | 评测是 12 个机制指标，无业务质量 rubric | 新增 rubric 模块与红线判定，**桩/真实严格区分** |
| §12 真实案例验证 | 有真实数据（`examples/污染物迁移演示/data/`） | 用真实 BTC 数据 + ADE 拟合做端到端验证 |

---

## 6. 真实科研案例数据核查（任务书第 12 节）

任务书建议"优先使用已有的地下水实验 BTC 数据分析及 ADE 参数拟合任务"。

**仓库里确实存在现成数据**（无需伪造）：

| 文件 | 内容 | 大小 |
|---|---|---|
| `examples/污染物迁移演示/data/breakthrough_curves.csv` | 三口井（x=10/20/30 m）保守示踪剂 BTC，逐日 200 天，含 `concentration_mg_L`（带噪声观测）、`concentration_true_mg_L`（真值）、`detection_limit_mg_L` | 50 KB |
| `examples/污染物迁移演示/data/tracer_source.csv` | 注入源强时间序列 | 8.6 KB |
| `examples/污染物迁移演示/data/water_head.csv` | 四口井水头观测 | 131 KB |
| `examples/污染物迁移演示/data/background_water_chemistry.csv` | 背景水化学 | 3.3 KB |
| `examples/污染物迁移演示/generate_data.py` | 数据生成脚本，真值参数写在文件头 | 39 KB |

数据生成真值（`generate_data.py`，**这些是参考计算结果，不是我们跑出来的**）：

```
有效孔隙度 n_e   = 0.30
孔隙流速  v      = 0.15 m/day
弥散系数  D      = 0.30 m^2/day   → 弥散度 alpha = D / v = 2.0 m
注入时长  t_inj  = 21.0 day
井距      x      = 10 / 20 / 30 m
观测噪声  σ_C    = 1.2 mg/L，检出限 0.50 mg/L
```

解析解形式：一维对流-弥散、半无限台阶输入 → **Ogata-Banks**。

> **重要限制（必须如实记录）**：`breakthrough_curves.csv` 里的
> `concentration_true_mg_L` 列是**无噪声真值**。用它做拟合会得到一组
> 与生成参数完全一致的估计值，从而**测不出**真实分析方法的能力。
> 因此 V2.0 的案例验证**使用带噪声的 `concentration_mg_L`** 做拟合，
> 并把 `concentration_true_mg_L` 只作为**参考对照**，在报告中显式说明两者区别。

`examples/groundwater_tidal/`（潮汐效应，井距 30/120 m）是另一个可选案例，
但本次 MVP 用污染物迁移 BTC 案例。

---

## 7. 审计结论

1. 现有编排内核（DAG、状态机、条件路由、有界返工、持久化、断点恢复）
   **是真实可用的**，V2.0 不重建它，只在其上补产品化能力。
2. 现有前端是"Agent 工程调试控制台"，与 V2.0 定位差距最大，需要整体重构。
3. 现有评测框架的**机制指标是真实的**，但**缺科研业务质量 rubric**，
   且 `single_agent` 对照组定义不符合任务书要求 —— 两者都要修。
4. 缺的三块硬能力：**计划确认（HITL）**、**文件上传**、**证据溯源与导出**。
5. 真实案例数据现成，无需伪造。

---

## 8. 复核命令

```powershell
# 默认模板节点数与 id
python -c "from researchflow.orchestrator.workflows import default_research_workflow as f; p=f(); print(len(p.nodes), [n.id for n in p.nodes])"

# 条件路由与返工的真实行为（含 check_data / needs_code 断言）
python tools\verify_agents.py

# 编排器与返工上限
python tools\run_tests.py researchflow_orchestrator

# 存储与断点恢复
python tools\run_tests.py researchflow_store

# 接口层回归
python tools\run_tests.py researchflow_web

# 前端运行时冒烟
python tools\check_frontend_runtime.py
```

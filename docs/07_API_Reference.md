# 07 API 参考

> **本文解决什么问题**：给出 `researchflow/` 产品层的公开接口清单——
> 谁可以被外部调用、签名是什么、参数什么含义、有哪些不变量。
> 以代码为准，本文只是索引。


<!-- BASELINE-NOTE:BEGIN -->
> **行号核对方式**：本文所有 `文件:行号` 引用都在一个明确的版本上核对过，
> 该版本的「行数 + SHA256」见 `_verification_baseline.md`（主仓库中的校验基线，不在本交付子集内）。
> 复核命令：`python tools/verify_docs_vs_code.py`。
> `researchflow/` 处于活跃开发中（编写期间 `engine.py` 从 1311 行变到 1339 行），
> 所以行号会随源码漂移——**不一致时以源码为准**。
<!-- BASELINE-NOTE:END -->

---

## 0. 怎么读这份文档

- **唯一事实来源是代码**。本文的签名由 `_dsh_workspace/dump_api.py` 内省导出，
  不是手抄的；有疑义时以 `python _dsh_workspace/dump_api.py` 的输出为准。
- 只列 `__all__` 里声明的公开名字。下划线开头的一律视为内部实现，
  不做兼容承诺。
- 每个模块给一张表：「名字 / 签名 / 一句话」。

---

## 1. 顶层 `researchflow`

```python
import researchflow
researchflow.__version__   # "0.1.0"
```

`__all__ = ["__version__"]`（`researchflow/__init__.py`）。
顶层刻意不导出任何子模块，避免 import 时把 `denario` 一起拖进来。

---

## 2. `researchflow.core.status` —— 状态机

**这是整个系统里最该被遵守的约束**：任务与步骤的状态只能沿转换表走，
别的路径一律抛异常。

| 名字 | 签名 | 说明 |
|---|---|---|
| `RunStatus` | `class RunStatus(str, Enum)` | 任务级状态：`pending/ready/running/waiting_approval/completed/failed/cancelled` |
| `StepStatus` | `class StepStatus(str, Enum)` | 步骤级状态，取值同上结构 |
| `ALLOWED_RUN_TRANSITIONS` | `dict[RunStatus, frozenset[RunStatus]]` | 任务级允许的转移 |
| `ALLOWED_STEP_TRANSITIONS` | `dict[StepStatus, frozenset[StepStatus]]` | 步骤级允许的转移 |
| `TERMINAL_RUN_STATUSES` | `frozenset` | 终止态集合 |
| `IllegalTransitionError` | `class IllegalTransitionError(ValueError)` | 构造：`(kind, old, new, allowed)`，错误信息里带完整允许集合 |
| `check_run_transition(old, new) -> RunStatus` | 函数 | 校验任务级转换，合法则返回规范化状态 |
| `check_step_transition(old, new) -> StepStatus` | 函数 | 同上，步骤级 |
| `is_terminal_run(status) -> bool` | 函数 | 是否已终止 |

**不变量**：状态值在数据结构里一律存**字符串**（枚举的 `.value`），不存枚举对象。
理由见 `researchflow/orchestrator/engine.py` 中 `_set_step()` 的 docstring：
计划要序列化成 JSON 再 `from_dict` 回来，混存会导致
`StepStatus("pending")` 之类的意外抛错，且错误现场离起因很远。

---

## 3. `researchflow.core.types` —— 数据协议

### 3.1 `AgentInput`

```python
AgentInput(run_id, step_id, agent_id, payload={}, artifacts={}, feedback="")
```

| 字段 | 含义 |
|---|---|
| `run_id` / `step_id` / `agent_id` | 定位信息，事件与记录都用它索引 |
| `payload` | **已经按 `input_schema` 裁剪过**的输入字典 |
| `artifacts` | 上游产物（只读引用，通常是路径或摘要） |
| `feedback` | 返工时的上一轮审核意见；首轮为空串 |

`to_dict()` 用于落盘与事件。

### 3.2 `AgentOutput`

```python
AgentOutput(ok, summary="", artifacts={}, usage={}, error="")
AgentOutput.failure(error, **usage) -> AgentOutput   # 类方法，快速造失败结果
```

| 字段 | 含义 |
|---|---|
| `ok` | 是否成功。**失败必须为 `False`，不允许用空产物冒充成功** |
| `summary` | 人类可读的一句话结果 |
| `artifacts` | 本步产出，键名与 `output_schema` 对应 |
| `usage` | token / 耗时等计量，交给 `Budget` 记账 |
| `error` | 失败原因原文（异常类型 + 消息） |

### 3.3 `ReviewIssue` / `ReviewVerdict`

```python
ReviewIssue(severity, description, target_agent="", evidence="")
ReviewVerdict(verdict, issues=[], suggested_actions=[], target_agent="", deterministic={})
```

- `ReviewVerdict.VALID = ("pass", "revise", "fail")`
- `ReviewVerdict.blocking` —— 属性，筛出阻断级问题
- `ReviewVerdict.reroute_targets()` —— 去重保序的返工目标列表
- `deterministic` —— **程序化检查**的结论，与模型意见分开存放（这是设计要点）

### 3.4 `PlanNode`

```python
PlanNode(id, kind, agent_id="", title="", description="", depends_on=[],
         steps=[], condition="", payload={}, skip_reason="",
         max_retries=None, timeout=None, status="pending", attempts=0)
```

- `kind ∈ {"agent", "condition", "human_approval", "tool", "review"}`（`VALID_KINDS`）
- 只有 `kind == "agent"` 的节点必须有 `agent_id`，否则 `from_dict` 抛
  `SchemaError`
- `payload` 是**节点级**参数，同一 Agent 出现两次时靠它区分
  （例如默认流程里 `researcher` 的 `payload={"stage": "idea"}` 与
  `{"stage": "methods"}`）

### 3.5 `FeedbackRule`

```python
FeedbackRule(from_node, to_node, max_iterations=2, on_verdicts=[], iterations=0)
```

**刻意与 `depends_on` 分开表达。** 返工关系不进 DAG，不参与拓扑排序，
由编排器在控制循环里按次数上限执行。这样「存在无限循环可能的关系」
不会污染 DAG 语义。

### 3.6 `TaskPlan`

```python
TaskPlan(nodes=[], feedback=[], source="template", rationale="")
```

| 方法 | 说明 |
|---|---|
| `node(node_id)` | 按 id 取节点，不存在返回 `None` |
| `edges()` | 由 `nodes[].depends_on` 派生的 `(上游, 下游)` 边列表 |
| `validate()` | 结构校验：id 唯一、依赖存在、无自依赖、**无环**、返工端点存在、`max_iterations ≥ 1` |
| `find_cycle()` | 三色标记 DFS，返回环上节点序列；无环返回 `[]` |
| `to_dict()` / `from_dict()` | 序列化往返 |

`source` 取值 `"planner"`（LLM 产出）或 `"template"`（回退到静态模板）。
**评测时必须分开统计**，因为回退是静默降级。

---

## 4. `researchflow.core.protocol` —— Agent 协议

| 名字 | 说明 |
|---|---|
| `AgentHandler` | handler 的类型别名（可调用对象） |
| `AgentSpec` | 产品级 Agent 定义，字段对应任务书第四节的 12 项要求 |
| `AgentStats` | 运行统计（次数、成功数、token、最近一次结果） |
| `ModelConfig` | 角色 → 模型名 + 温度等 |

```python
AgentSpec(agent_id, name, description, capabilities=[], system_prompt="",
          model_config=ModelConfig(), input_schema={}, output_schema={},
          allowed_tools=[], timeout=600.0, max_retries=1,
          execution_handler=None, enabled=True, executes_code=False, stats=None)
```

`AgentSpec.validate()` 的关键约束：

1. `agent_id` 非空且唯一（唯一性由 `AgentRegistry.register()` 保证）。
2. `execution_handler` 必须存在。
3. **`executes_code` 与 `code_execution` 能力必须一致**：声明了前者就必须在
   `capabilities` 里列 `code_execution`，反之亦然。这条防止
   「偷偷执行代码但不声明」。
4. `input_schema` / `output_schema` 的每个键都要有说明文字。

> ⚠️ **`allowed_tools` 是声明性的，当前没有任何强制点。**
> 它出现在 `AgentSpec` 与 `to_dict()` 里、会显示在前端，但编排器与运行时
> 都不读它来做拦截。这是一个已知缺口，见 `docs/10_Limitations.md`。

---

## 5. `researchflow.core.registry` —— 注册表

```python
class AgentRegistry:
    register(spec, *, replace=False) -> AgentSpec
    register_all(specs, *, replace=False) -> None
    unregister(agent_id) -> None
    clear() -> None
    get(agent_id, *, require_enabled=False) -> AgentSpec
    has(agent_id) -> bool
    ids() -> list[str]
    all(*, enabled_only=False) -> list[AgentSpec]
    set_enabled(agent_id, enabled) -> AgentSpec
    record_execution(agent_id, *, ok, seconds, tokens=0, retries=0, error="", at="") -> None
    catalog(*, enabled_only=True) -> list[dict[str, Any]]
    snapshot() -> list[dict[str, Any]]
    validate_agent_ids(ids) -> None
```

| 要点 | 说明 |
|---|---|
| `register()` 拒绝静默覆盖 | 默认 `replace=False`，重复 id 直接抛错 |
| `get()` 默认取「已禁用」也算存在 | `require_enabled=True` 时才因禁用而抛 `AgentDisabledError` |
| `catalog()` | 给 Planner 看的**能力目录**（不含 handler），是规划的唯一信息来源 |
| `snapshot()` | 给前端看的全量快照（含统计，同样不含 handler） |
| `validate_agent_ids()` | 校验一份 id 列表是否全部已注册，计划入队前调用 |

```python
get_registry(*, reload=False) -> AgentRegistry
```

进程级单例。**延迟构建**：`researchflow.agents` 会 import `denario` 的子模块，
如果模块级就构建，任何 `import researchflow.core.registry` 都会拖起整个
`denario`。`reload=True` 用于测试重建。

---

## 6. `researchflow.core.context` —— 任务上下文与事件流

### 6.1 `Event`

```python
Event(seq, at, kind, step_id="", agent_id="", message="", data={})
```

`seq` 是**单调递增**的发布序号，前端靠它做增量拉取。
事件在发布时被 `_deep_safe()`（`core/context.py:141`）深拷贝，
**发布后不可变**——下游拿到的是副本，改它不会影响事件流。

事件类型常量（`core/context.py:43-57`）共 **15 个**：

| 常量 | 值 | 何时发 |
|---|---|---|
| `EVENT_RUN_STARTED` | `run_started` | 主循环开始 |
| `EVENT_RUN_FINISHED` | `run_finished` | 收尾 |
| `EVENT_STATUS_CHANGED` | `status_changed` | 任何 `_set_status()` |
| `EVENT_STEP_STARTED` | `step_started` | 节点开始执行 |
| `EVENT_STEP_FINISHED` | `step_finished` | 节点执行完（含失败） |
| `EVENT_STEP_SKIPPED` | `step_skipped` | 条件为假或被级联跳过 |
| `EVENT_STEP_RETRY` | `step_retry` | 一次重试即将发生 |
| `EVENT_ROUTE_DECISION` | `route_decision` | 条件节点求值结果 |
| `EVENT_REVIEW_VERDICT` | `review_verdict` | 审核产出结论 |
| `EVENT_FEEDBACK_LOOP` | `feedback_loop` | 返工回环（含 `exhausted=True` 的耗尽） |
| `EVENT_APPROVAL_REQUESTED` | `approval_requested` | 真的开始等待人工 |
| `EVENT_APPROVAL_RESOLVED` | `approval_resolved` | 人工/预置批准结束等待 |
| `EVENT_BUDGET_EXCEEDED` | `budget_exceeded` | 预算触发终止 |
| `EVENT_TERMINATED` | `terminated` | 终止原因确定 |
| `EVENT_ERROR` | `error` | 记录一次错误 |

### 6.2 `StepRecord`

```python
StepRecord(step_id, agent_id, status="pending", attempts=0, started_at=0.0,
           finished_at=0.0, input_summary="", output_summary="", artifacts={},
           tool_calls=[], route_decision="", review={}, errors=[], skipped_reason="")
```

`seconds` 是属性。注意 `skipped_reason` ——**跳过必须带原因**，
这是「跳过是有记录的决定」这一设计的落点。

### 6.3 `TaskContext`

```python
TaskContext(run_id, requirement="")
```

| 方法 | 说明 |
|---|---|
| `emit(kind, *, step_id="", agent_id="", message="", **data) -> Event` | 发事件，返回副本 |
| `events_after(after_seq=0) -> list[Event]` | 增量取事件（前端轮询用） |
| `step(step_id, agent_id="") -> StepRecord` | 取/建步骤记录 |
| `record_output(step_id, agent_id, out)` | 记一次 Agent 产出 |
| `record_review(step_id, verdict)` | 记一次审核结论 |
| `record_llm_call(**payload)` | 记一次模型调用（用量、模型名、耗时、是否估算） |
| `record_error(where, error, *, step_id="")` | 记一条错误 |
| `payload_for(keys, *, extra=None) -> dict` | **按声明的键裁剪输入**，Agent 拿不到没申请的输入 |
| `all_artifacts() -> dict` | 汇总所有步骤的产物 |
| `to_dict(*, include_events=True)` / `from_dict(data)` | 序列化往返（断点恢复用） |

**不变量**：`payload_for()` 是输入隔离的实现点。它保证 Planner 无法读到
未来才产生的 `methods.md`，也保证每个 Agent 只看到自己 `input_schema`
里声明的键。

---

## 7. `researchflow.core.dag` —— 纯图算法

无副作用，全部是纯函数，输入输出都是 `TaskPlan` / `PlanNode`：

| 函数 | 说明 |
|---|---|
| `dependencies_satisfied(node, plan) -> bool` | 该节点的依赖是否都已成功完成 |
| `blocked_by(node, plan) -> list[str]` | 拦住它的上游节点列表 |
| `ready_nodes(plan, *, include_running=False) -> list[PlanNode]` | 当前可执行的节点 |
| `topological_layers(plan) -> list[list[str]]` | 拓扑分层，用于可视化与并行度分析 |
| `downstream_of(plan, node_id) -> list[str]` | 下游闭包（级联跳过用） |
| `reset_for_rerun(plan, node_ids) -> list[str]` | 把一批节点重置回可执行状态，返回实际被重置的 id |
| `failed_nodes(plan) -> list[PlanNode]` | 失败节点 |
| `is_finished(plan) -> bool` | 是否全部节点都已到终态 |
| `critical_path_length(plan) -> int` | 关键路径长度（层数） |

`reset_for_rerun()` 是返工回环的落点：回环时把 `to_node` 及其下游
**一并重置**，否则上游重跑不会被下游看到。

---

## 8. `researchflow.core.safety` —— 静态检查（**不是沙箱**）

| 名字 | 说明 |
|---|---|
| `DANGEROUS_PATTERNS` | 17 条正则/子串规则 |
| `KNOWN_GOOD_IMPORTS` | 常见科学计算栈的导入白名单（仅用于提示） |
| `SafetyFinding(line, pattern, reason, snippet)` | 一条命中 |
| `SafetyReport(blocked, findings=[], note="")` | 检查结果；`note` 里放 `NOT_A_SANDBOX_NOTE` |
| `check_code_safety(code) -> SafetyReport` | 文本级静态检查 |
| `check_imports(code) -> list[str]` | 返回非常见导入名列表 |
| `ExecutionPolicy(allow_code_execution=False, timeout=900.0, max_failures=3, static_check=True)` | 执行策略，**默认禁止执行** |
| `NOT_A_SANDBOX_NOTE` | 唯一被允许描述本环境性质的措辞 |

> 详细的能力边界见 `docs/06_Security.md`。**不要**把
> `check_code_safety()` 当安全边界使用。

---

## 9. `researchflow.core.runtime` —— 运行期上下文

### 9.1 `TracingBackend`

```python
TracingBackend(inner, sink)   # sink: list[dict]，每条记录一次调用
```

包装 `denario` 的 backend，把每次 `chat()` / `chat_stream()` 的
模型名、角色、token、耗时记下来。

| 成员 | 说明 |
|---|---|
| `usage`（属性） | 累计用量列表 |
| `model_roles`（属性） | 角色 → 模型名 |
| `model_for(role)` | 取某角色的模型名 |
| `chat(messages, role="default", temperature=None, max_tokens=None)` | 非流式 |
| `chat_stream(...) -> Iterator[str]` | 流式 |

> ⚠️ **流式路径的 token 数是估算值。** 逐块 usage 在很多 provider 上拿不到，
> 代码在记录里写 `"estimated": True`（`core/runtime.py:143`）。
> 统计 token 成本时必须把这个标记带出来，否则会把估算当实测。

### 9.2 `AgentRuntime`

```python
AgentRuntime(denario, project_dir, policy=ExecutionPolicy(), verbose=False, notes={})
```

| 成员 | 说明 |
|---|---|
| `denario` | `denario` 侧的模块门面（`_make_state` 等） |
| `project_dir` | 本项目目录 |
| `policy` | `ExecutionPolicy` |
| `notes` | Agent 之间传递非产物信息的字典 |
| `resolve_input_path(name) -> Path \| None` | 把输入名解析为项目内的路径，**越界返回 `None`** |

---

## 10. `researchflow.agents`

```python
from researchflow.agents import build_all
specs = build_all()          # list[AgentSpec]，7 个，已可注册
```

注册顺序由 `BUILDERS` 决定（`researchflow/agents/__init__.py:48`）：
`planner → literature → researcher → engineer → analyst → reviewer → writer`。

> ⚠️ 同文件 `:14` 附近的文档表格里 literature 排在 planner 之前，
> 与 `BUILDERS` 的实际顺序**不一致**。以 `BUILDERS` 为准。

`researchflow/agents/_base.py` 的公开工具（供新增 Agent 复用）：

| 函数 | 说明 |
|---|---|
| `make_spec(*, agent_id, name, description, capabilities, system_prompt, role, input_schema, output_schema, handler, allowed_tools=None, timeout=900.0, max_retries=1, executes_code=False) -> AgentSpec` | 集中构造，自动做协议校验 |
| `compose_agent_input(runtime, agent_id, system_prompt, *, extra="") -> Path` | 把基础描述 + 本 Agent 角色指令写进模块会读的输入文件（**替换**而非追加），返回路径 |
| `base_description_path(project_dir) -> Path` | 原始任务描述的固化位置 |
| `run_delegated(*, agent_id, runtime, inp, system_prompt, delegate, extract, extra_input="") -> AgentOutput` | 七 Agent 共用的执行基底：组输入 → 计时 → 委派 → 抽取 → 兜异常 |
| `extract_section(text, heading) -> str` | 从 Markdown 里抽某标题下的正文，找不到返回空串 |
| `read_text(path, limit=0) -> str` | 安全读文件，不存在返回空串 |

---

## 11. `researchflow.orchestrator.engine`

### 11.1 `Budget`

```python
Budget(max_tokens=None, max_cost_usd=None, max_seconds=None,
       tokens_used=0, cost_used=0.0, started_at=<now>, unpriced_calls=0, PRICES={})
```

| 成员 | 说明 |
|---|---|
| `set_price(model, input_per_mtok, output_per_mtok)` | 显式配价 |
| `is_priced(model) -> bool` | 该模型是否已配价 |
| `add_call(*, model, input_tokens, output_tokens)` | 入账；未配价时只累加 `unpriced_calls` |
| `elapsed`（属性） | 已运行秒数 |
| `exceeded() -> TerminationReason \| None` | 触发的预算类型，未超返回 `None` |
| `to_dict()` | 含 `cost_complete`（= `unpriced_calls == 0`） |

> ⚠️ **`PRICES` 默认是空字典**（`engine.py:143` 的
> `field(default_factory=dict)`），所以默认配置下 `cost_used` 恒为 0、
> `cost_complete` 恒为 `False`。这是刻意的：网关上这三个模型的公开定价
> 没有可靠来源，宁可报告"成本未知"，也不把未计价的调用按 0 元计入
> （见 `docs/10_Limitations.md`）。要启用成本统计用
> `set_price()` 显式配价。

### 11.2 `RunLimits`

```python
RunLimits(max_rounds=200, max_code_failures=3,
          max_attempts_per_step=3, max_parallel=1, approval_timeout=None)
```

| 字段 | 含义 | 备注 |
|---|---|---|
| `max_rounds` | 主循环最大轮次 | 每个批次算一轮（`engine.py:559`） |
| `max_code_failures` | 代码执行失败累计上限，达到即终止 | 只统计代码失败，不含其他错误（字段定义见 `engine.py:217`） |
| `max_attempts_per_step` | 单步最大尝试次数 | ⚠️ **定义了但主循环不读取**：`engine.py` 里只在 `:204` 出现一次，没有使用点。实际重试次数取自节点的 `max_retries` |
| `max_parallel` | 同批最多并行几个节点 | 默认 1（串行），用在 `engine.py:1177` |
| `approval_timeout` | 人工确认超时秒数，`None` 表示无限等待 | **超时被视为拒绝**，不是通过 |

### 11.3 `RunResult`

```python
RunResult(run_id, status, reason, rounds=0, n_steps_run=0, n_steps_skipped=0,
          n_steps_failed=0, code_failures=0, feedback_iterations={},
          budget={}, artifacts={}, errors=[])
```

**字段就这些**——没有 `n_reviews`、没有 `n_feedback`、没有
`n_steps_completed`。需要审核次数请数 `EVENT_REVIEW_VERDICT` 事件。

- `feedback_iterations`：`{from_node: 次数}`，只累计**未耗尽**的回环
- `n_steps_failed`：失败的步骤数（含非代码失败）
- `code_failures`：**只**统计代码执行失败

### 11.4 `Orchestrator`

```python
Orchestrator(*, registry, context, runtime, limits=None, budget=None, stream_events=True)
```

| 方法 | 说明 |
|---|---|
| `generate_plan(*, template=None) -> TaskPlan` | 调 Planner；失败/非法时回退到 `template` 或默认模板，并置 `source="template"`。**必须先于 `run()` 调用** |
| `run(plan=None, *, approve_all=True) -> RunResult` | 主循环 |
| `subscribe(sink)` | 注册事件回调 |
| `cancel(reason="用户取消")` | 只置标志，由主循环在下一个检查点响应 |
| `cancelled`（属性） | 是否已请求取消 |
| `resolve_approval(step_id, approved, comment="")` | 外部投递人工确认结果 |

**两条必须遵守的顺序约束**：

1. `generate_plan()` 之前不能 `run()`。若把一份计划直接交给 `run()` 而
   「plan」节点未标记完成，`run()` 会抛 `ValueError` 并提示调用
   `generate_plan()`。原因：直接传计划会让 Planner 被重复执行，
   导致「展示的计划」与「执行的计划」不是同一份。
   自检见 `tools/verify_agents.py` 中断言这道防线存在的那段。
2. `run()` 返回即终态；`RunResult.status` 属于
   `TERMINAL_RUN_STATUSES`，不会再变。

### 11.5 `TerminationReason` / `resolve_condition`

`TerminationReason` 是 8 类终止原因的状态常量集合（`engine.py:102`）。
`resolve_condition(name, inputs, options) -> bool` 求值条件节点；
未知条件名抛 `UnknownConditionError`。内置条件名共 5 个，
定义在 `CONDITIONS`（`engine.py:247`）。

---

## 12. `researchflow.orchestrator.workflows`

```python
default_research_workflow() -> TaskPlan
single_agent_baseline_workflow() -> TaskPlan
```

两个模板都是**纯静态、不依赖 LLM**，保证可复现。

`default_research_workflow()` 当前的真实结构（由
`python tools/verify_docs_vs_code.py --struct` 从代码跑出来）：

```
节点数 = 10；返工规则数 = 1
id            kind          agent_id     depends_on          payload
plan          agent         planner      -                   -
check_data    condition     -            plan                -
researcher    agent         researcher   plan                {'stage': 'idea'}
literature    agent         literature   researcher          -
methods       agent         researcher   literature          {'stage': 'methods'}
needs_code    condition     -            methods             -
engineer      agent         engineer     needs_code          -
analyst       agent         analyst      engineer            -
reviewer      agent         reviewer     analyst,methods     -
writer        agent         writer       reviewer            -
feedback: reviewer → analyst  max_iterations=2  on=['revise','fail']
```

`single_agent_baseline_workflow()`：**8 节点、0 条返工规则**、无条件节点、
严格线性，节点集合与默认流程一致，唯一变量是编排方式。

> `literature` 必须在 `researcher` 之后：`run_literature` 第一行就调
> `state.read_idea()`，`idea.md` 不存在会直接 `FileNotFoundError`。
> 这也是把 `researcher` 拆成 idea / methods 两个节点的原因。

---

## 13. `researchflow.store.task_store`

```python
TaskStore(project_dir, run_id)
```

| 成员 | 说明 |
|---|---|
| `init(meta)` | 建目录与 `meta.json` |
| `save_meta(meta)` / `load_meta()` | 元信息读写 |
| `save_plan(plan)` / `load_plan()` | 计划读写 |
| `save_context(ctx)` / `load_context()` | 上下文读写 |
| `save_result(result)` / `load_result()` | 结果读写 |
| `append_events(events)` | **追加**事件（不重写全量） |
| `read_events(*, after_seq=0, limit=0)` | 增量读事件 |
| `event_count()` | 事件条数（不解析内容） |
| `resume_plan() -> TaskPlan \| None` | 断点恢复：读回计划并重置未完成节点 |
| `exists`（属性） | 运行目录是否存在 |
| `delete() -> bool` | 删除运行目录 |
| `list_runs(project_dir)` | 类方法，列出某项目下的所有运行 |
| `meta_path` / `plan_path` / `context_path` / `result_path` / `events_path` | 属性，各文件路径 |

```python
safe_run_id(run_id) -> str          # 白名单校验，非法抛 InvalidRunIdError
RunMeta(run_id, project, requirement="", options={}, status="pending", reason="",
        created_at=<now>, updated_at=<now>, plan_source="", limits={},
        budget={}, schema=1)
```

**写入是原子的**：`_write_atomic()`（`store/task_store.py:136`）
先写临时文件再替换，避免半个 JSON 被读到。

> **替换失败不退化**：Windows 上 `os.replace` 在目标文件被另一个句柄打开时
> 会抛 `PermissionError`。旧实现退化成"直接写目标文件"，那是**先截断再写**，
> 读者会看到 0 字节的 `meta.json` —— 而 `load_meta()` 把解析失败当作
> "没有元信息"，于是数据丢失被误判成数据不存在。
> 现在由 `_replace_with_retry()`（`:95`）退避重试 12 次，耗尽即抛错并
> **保留临时文件**：报错是安全的（调用方可以重试），写坏是危险的。

> ⚠️ 本模块目前**在仓库内没有调用方**：`researchflow/web/runs.py` 与
> `researchflow/web/api.py` 是运行时新增的，会把 `TaskStore` 接起来；
> 编排层自身不落盘。见 `docs/10_Limitations.md`。

---

## 13b. HTTP 接口（`/api/rf/*`）

> 本节是**后补的**。这份文档最初只覆盖 Python 模块，而 `researchflow.web.*`
> 被列进了 §14「未纳入本文的模块」。对一个**有前端的工作台**来说这是明显缺口：
> 前端能用哪些接口、每个接口的字段是什么、哪些字段可能缺，文档里查不到。

模块：`researchflow/web/api.py`，挂载见 `researchflow/web/app.py`
（`include_router(router, prefix="/api/rf")`）。
交互式文档在服务跑起来后访问 **`/api/docs`**（FastAPI 自带）。

### 13b.1 路由清单

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/rf/info` | 能力与服务状态：Agent 数、条件求值器、三套工作流、执行策略、诚实口径 |
| GET | `/api/rf/evaluation` | 三组对照评测结果（读 `docs/05a_Evaluation_Results.md`） |
| GET | `/api/rf/agents` | 七个 Agent 的目录与统计 |
| GET | `/api/rf/agents/{agent_id}` | 单 Agent 详情；未知 id → 404 且提示可选值 |
| POST | `/api/rf/agents/{agent_id}/enabled` | 启用/停用 |
| GET | `/api/rf/runs` | 运行列表（`?project=` 过滤） |
| POST | `/api/rf/runs` | **提交运行**，立即返回，后台线程执行 |
| GET | `/api/rf/runs/{run_id}` | 运行详情。**须带 `?project=`**，否则 404 |
| GET | `/api/rf/runs/{run_id}/events` | 增量事件流（`?after_seq=`） |
| GET | `/api/rf/runs/{run_id}/stream` | SSE 事件流（与上面同一份数据） |
| GET | `/api/rf/runs/{run_id}/artifact` | 单个产物内容（`?name=`） |
| POST | `/api/rf/runs/{run_id}/approve` | 人工确认（HITL） |
| POST | `/api/rf/runs/{run_id}/cancel` | 取消 |
| GET | `/api/rf/runs/{run_id}/resume` | **只检查**可续跑性，不启动运行 |
| DELETE | `/api/rf/runs/{run_id}` | 删除；`confirm` 必须**等于 run_id** |

### 13b.2 三个容易用错的字段

**`alive`** —— 本次进程里是否真有线程在执行它。

**`orphaned`** —— 落盘状态说还在跑，但**当前进程里没有执行者**。
最常见成因是服务在运行期间被重启过（运行由服务进程开线程执行）。
它**不是** `failed`：这条运行可以续跑，所以 `status` 保持原值不变。
界面必须把 `orphaned` 显示出来，否则用户会一直等一个不会到来的结果。

**`status` 与 `orphaned` 要一起看**：

| alive | orphaned | status | 含义 |
|---|---|---|---|
| true | false | running | 真在跑 |
| false | true | running | **已中断**，可续跑 |
| false | false | completed/failed | 正常结束 |

**缺字段 ≠ 零**：`n_nodes` 与 `artifacts_summary` 只在真读到时才出现
（计划还没落盘就缺 `n_nodes`）。JSON 里没有这个键表示"未知"，
**不能**当成 0 显示。`/evaluation` 的未测量指标同样原样返回字符串
「无此数据（未测量）」，不转成数字。

### 13b.3 已知的接口层注意点

| 注意点 | 说明 |
|---|---|
| `/runs/{id}` 必须带 `?project=` | run_id 只在项目内唯一，服务无法从 id 反推项目。不带 → 404 且提示要传 project |
| `DELETE` 的 `confirm` 要等于 `run_id` | 比 `confirm=yes` 更强，防误删。写错 → 400 |
| `/resume` 不启动运行 | 只报告哪些节点会重跑。真跑要再调 `POST /runs`（接口 docstring 写明：续跑的限值与预算必须由用户确认） |
| `/api/rf/` 之外还有上游的 14 条路由 | 8770 那套界面用的，本次改造**没有改动它们** |

---


| 模块 | 原因 |
|---|---|
| `researchflow.evaluation.*` | **文档编写期间新增**（`tasks` 814 / `runner` 864 / `metrics` 1082 / `report` 648 / `stubs` 660 / `support` 467 / `__init__` 222，合计 4757 行），本次文档未逐行核对，只做存在性与入口确认 |
| `researchflow.web.*` | **HTTP 接口已补在 §13b**（路由、字段语义、注意点）。`api.py` 内部实现、`runs.py` 的线程与落盘细节、`static/index.html` 未逐行核对 |
| `researchflow.agents.<各 Agent>` 的内部 `_handler` / `parse_*` / `verify_*` | 属于实现细节；设计与失败模式见 `docs/03_Agent_Design.md` |

---

## 15. 核对基准

| 文件 | 行数 | SHA256 前 12 位 |
|---|---|---|
| `researchflow/__init__.py` | 35 | `17b30d484518` |
| `researchflow/core/status.py` | 197 | `e27999d5b2f6` |
| `researchflow/core/types.py` | 499 | `063c428bf53f` |
| `researchflow/core/protocol.py` | 225 | `8998e304dbeb` |
| `researchflow/core/registry.py` | 240 | `266c88e270e4` |
| `researchflow/core/context.py` | 436 | `50de35ef9de1` |
| `researchflow/core/dag.py` | 180 | `e3b2854410ee` |
| `researchflow/core/safety.py` | 255 | `fe7a5e352e93` |
| `researchflow/core/runtime.py` | 188 | `f188543ba004` |
| `researchflow/orchestrator/engine.py` | 1339 | `7a5d24351668` |
| `researchflow/orchestrator/workflows.py` | 250 | `446b492b51ae` |
| `researchflow/store/task_store.py` | 382 | `0eb33297b679` |

签名可由 `python _dsh_workspace/dump_api.py` 重新导出；
结构可由 `python tools/verify_docs_vs_code.py --struct` 重新打印。

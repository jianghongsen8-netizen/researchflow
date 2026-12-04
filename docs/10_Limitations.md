# 10 已知限制与未完成项

> **本文解决什么问题**：把「这套系统做不到什么」一次列全，避免用的人、
> 评的人、接手的人各自重新踩一遍。**本文不辩解、不打折。**


<!-- BASELINE-NOTE:BEGIN -->
> **行号核对方式**：本文所有 `文件:行号` 引用都在一个明确的版本上核对过，
> 该版本的「行数 + SHA256」见 `_verification_baseline.md`（主仓库中的校验基线，不在本交付子集内）。
> 复核命令：`python tools/verify_docs_vs_code.py`。
> `researchflow/` 处于活跃开发中（编写期间 `engine.py` 从 1311 行变到 1339 行），
> 所以行号会随源码漂移——**不一致时以源码为准**。
<!-- BASELINE-NOTE:END -->

---

## 0. 怎么用这篇文档

每条限制都给三样东西：

1. **事实**——具体到什么机制、哪一行代码。
2. **后果**——会导致什么错误结论或什么风险。
3. **状态**——`未修复` / `设计如此` / `部分实现`。

凡是标注「未验证」的，都是本次没有实测过的推断。

---

## 1. 执行安全

### 1.1 代码执行没有任何隔离

| 项 | 内容 |
|---|---|
| 事实 | 模型写的 Python 由 `denario/modules/analysis.py:208` 的裸 `subprocess.run([sys.executable, "-u", runner.name], …)` 在**本机**执行；无容器、无 jail、无权限降级、无网络限制；子进程继承完整环境变量（`env=env`），因而能读到所有 API key |
| 后果 | 模型一旦生成恶意或失误的代码，可以读写本机任意文件、外发数据、装包。静态检查（`researchflow/core/safety.py` 的 17 条正则）只做文本匹配，**不是安全边界** |
| 状态 | **未修复**（这是架构性选择，不是疏忽；本层能做的是"执行前授权闸门 + 静态提示"） |

详见 `docs/06_Security.md`。

### 1.2 超时无法真正终止执行

| 项 | 内容 |
|---|---|
| 事实 | 超时用**线程**实现（`researchflow/orchestrator/engine.py` 的 `_call_with_timeout()`）：起一个线程跑 Agent，主线程 `join(timeout)`。Python 无法强制结束线程 |
| 后果 | "超时"只意味着**我们不再等**，后台线程仍在跑、仍在调用模型、仍可能写文件。超时后的成本会计与文件状态都不可靠 |
| 状态 | **设计如此**（代码里已注明）。真正的强杀需要进程级隔离 |

### 1.3 `allowed_tools` 是声明性的，没有强制点

| 项 | 内容 |
|---|---|
| 事实 | `AgentSpec.allowed_tools` 会显示在 `catalog()` / `snapshot()` / 前端，但没有**任何**代码读它来拦截调用。`tools/verify_agents.py` 对它的断言是"只有 Engineer 有 `code_execution`"，检查的是**声明**而不是**行为** |
| 后果 | 靠 `allowed_tools` 做权限控制是无效的；它只能当文档 |
| 状态 | **未修复** |

### 1.4 人工确认的超时被当作拒绝

| 项 | 内容 |
|---|---|
| 事实 | `RunLimits.approval_timeout` 到期后，节点被跳过并标记 `timeout=True` |
| 后果 | 无人值守 + 配了超时的组合下，流程会静默地把"没人看"变成"不批准"，并继续往下走。测试 `t_hitl_timeout` 确认这个行为是有意的 |
| 状态 | **设计如此**（明确优于"超时视为通过"） |

---

## 2. 成本与计量

### 2.1 默认配置下成本永远是"未知"

| 项 | 内容 |
|---|---|
| 事实 | `Budget.PRICES` 默认是空字典（`engine.py:143` 的 `field(default_factory=dict)`）。网关上那三个模型**没有可靠的公开定价来源**，所以刻意留空。未配价时 `cost_used` 保持 0，`unpriced_calls` 累加，`cost_complete=False` |
| 后果 | 默认跑出来的 `cost_used == 0` **不代表免费**，只代表"未计价"。任何把 0 当成本用的报表都是错的 |
| 状态 | **设计如此**（宁可报未知也不伪造精确成本）。要成本就 `set_price()` 显式配价 |

### 2.2 流式调用的 token 数是估算值

| 项 | 内容 |
|---|---|
| 事实 | `TracingBackend.chat_stream()` 在拿不到逐块 usage 时按累积文本增量估算，记录里写 `"estimated": True`（`researchflow/core/runtime.py:143`） |
| 后果 | `tokens_used` 是**估算与实测的混合值**。做成本对照实验时必须把 `estimated=True` 的调用单独报出来，否则实验不可复现 |
| 状态 | **未修复**（受 provider 能力限制） |

### 2.3 `max_attempts_per_step` 定义了但没人读

| 项 | 内容 |
|---|---|
| 事实 | `RunLimits.max_attempts_per_step = 3`（`engine.py:219`）在 `engine.py` 里**只出现这一次**，主循环不读它；实际重试次数来自节点的 `max_retries` |
| 后果 | 改这个字段不会有任何效果——典型的"看着像旋钮其实没接线" |
| 状态 | **未修复**（要么接线，要么删掉） |

---

## 3. 上游（`denario/`）侧的既有问题

这些**不是**本层引入的，但会被本层继承，所以必须写明。

### 3.1 论文 III E「工程师写的代码没被执行」的根因，**未修复**

| 项 | 内容 |
|---|---|
| 事实 | `cmbagent/agents/engineer/engineer.yaml` 只有 `name` / `instructions` / `description` 三个字段，所以 `EngineerAgent.set_agent` 走的是 `set_assistant_agent`（`.venv-upstream/Lib/site-packages/cmbagent/base_agent.py:171`）——**不是** code agent。真正会执行代码的 `executor` / `executor_bash` / `researcher_executor` 走 `set_code_agent`（同文件 `:226`）。而当时那份 1 步计划把该步分给了 `engineer`，于是 `executor` 从未进入计划 |
| 后果 | 复现论文 III E 时看到的是"生成了代码但没有运行结果"，而这**不是**模型能力问题，是 agent 装配问题 |
| 状态 | **未修复**（本次只定位了根因，没有改上游） |
| 另注 | 这与本仓 `denario/modules/analysis.py` 的路径**无关**——那条路径**确实会**执行代码（见 §1.1） |

### 3.2 `Files.create()` 每次运行都删掉 `events.jsonl`

| 项 | 内容 |
|---|---|
| 事实 | `denario/core/state.py:88-97` 显式 unlink `events.jsonl` / `LLM_calls.txt` / `Error.txt`，注释说明是为了避免同一模块跑第二次时记录混在一起 |
| 后果 | 跨次运行的审计轨迹丢失；"断点恢复"拿不到历史事件。注意这是 `denario` 侧**模块级**日志，与 `researchflow` 侧 `TaskStore` 按 `run_id` 追加写入的 `events.jsonl` 是两回事 |
| 状态 | **设计如此**（上游行为）。需要完整轨迹就在每次运行后自己备份 |

### 3.3 `PlanningControl.nrounds` 只数了 5 个角色

| 项 | 内容 |
|---|---|
| 事实 | `denario/core/planning_control.py:462` 的 `_call()` 是计数点，它只包住 `plan_reviewer` / `control` / `terminator` 等 5 个编排层角色。而各 handler 内部还会直接调模型（例如 `denario/modules/analysis.py:377` 的 `call_llm_stream`），这些调用**不受 `nrounds` 约束** |
| 后果 | `nrounds` 严重低估真实调用次数。任何以 `nrounds` 为预算依据的评估都站不住 |
| 状态 | **未修复** |

### 3.4 `next_agent` 的返回值从未被使用

| 项 | 内容 |
|---|---|
| 事实 | `denario/core/planning_control.py:603` 的 `record = self.control_step(plan, index, agent.name)`——`record` 之后**再无引用**；循环靠单指针 `index` 推进（`:590-670`） |
| 后果 | "控制智能体动态决定下一个 Agent"这一能力在实现上**并不存在**：控制智能体的输出对执行顺序没有影响 |
| 状态 | **未修复**（这也正是本层另写编排引擎的理由之一） |

### 3.5 `plan.json` 只写不读

| 项 | 内容 |
|---|---|
| 事实 | `denario/core/planning_control.py:713` 是 `plan.json` 在仓库里的**唯一**出现点，是写入 |
| 后果 | 它只是给人看的快照，不承担恢复职责。别指望从它恢复状态 |
| 状态 | **设计如此** |

### 3.6 一个空测试

| 项 | 内容 |
|---|---|
| 事实 | `tests/test_offline_pipeline.py:1332` 的 `test_revtex_front_matter_goes_after_begin_document` 函数体只有一句 docstring，**没有任何断言** |
| 后果 | 它永远通过，给出了虚假的覆盖感；"RevTeX front matter 位置"这件事实际上没有被测 |
| 状态 | **未修复** |

### 3.7 一处不可达代码

| 项 | 内容 |
|---|---|
| 事实 | `denario/web/worker.py:124` 的 `print(f">>> {name.upper()} OK: …")` 位于 `return 2` 之后，永远执行不到 |
| 后果 | 该分支的"成功"日志永远不会打印，排查时会误以为没走到 |
| 状态 | **未修复** |

### 3.8 22 个模型角色里有 3 个从未被使用

| 项 | 内容 |
|---|---|
| 事实 | `denario/core/config.py:77-109` 的 `DEFAULT_MODEL_ROLES` 定义 **22** 个角色；其中 `preprocess`（`:97`）、`title`（`:99`）、`owl`（`:107`）在整个仓库里除了配置表本身**没有任何使用点** |
| 后果 | 这 3 个角色的模型名配错不会有任何症状，配对了也没有效果。数"系统用了几个模型角色"时不能按 22 算 |
| 状态 | **设计如此 / 未清理** |
| 另注 | `config.py:238` 的 `max_recent_messages: int = 16` 与 `:158` 的 `context_limit: int = 128_000` 也是定义了但全仓无使用点 |

### 3.9 既有前端的一处死代码

（与 §3.7 同类，合并在此，不重复计数。）

---

## 4. 产品层当前缺失的能力

### 4.1 `TaskStore` 与编排层的连接

| 项 | 内容 |
|---|---|
| 事实 | `researchflow/store/task_store.py` 提供原子写、事件追加、`resume_plan()`。连接它的是运行时新增的 `researchflow/web/runs.py` 与 `api.py`；**编排引擎自身不落盘** |
| 后果 | 直接用 `Orchestrator`（不经过 Web 层）跑任务，进程一挂就什么都不剩 |
| 状态 | **部分实现** |

### 4.2 断点恢复没有端到端验证

| 项 | 内容 |
|---|---|
| 事实 | `TaskStore.resume_plan()`（`store/task_store.py:332`）存在并实现了"读回计划 + 重置未完成节点"；接口 `GET /api/rf/runs/{id}/resume` 存在 |
| 后果 | "中断后能恢复"这句话目前**没有**被一次真实的"跑一半 → 杀进程 → 恢复 → 跑完"验证过 |
| 状态 | **未验证** |

### 4.3 真实 LLM 的七 Agent 端到端验证 —— **已完成两次**（本项曾列为"未做"）

| 项 | 内容 |
|---|---|
| 事实 | 曾有此项限制：编排层的验证全部基于桩 Agent，且 `tools/verify_agents_live.py` **文件不存在** |
| 现状 | **该文件已补上，并真实跑通两次**：`run-1b4c26f08919`（9 图 / 4 脚本 / 4 PDF）与 `run-4a9e193c5417`（12 图 / 5 脚本 / 4 PDF / 43 篇文献 / 1,774,149 token / 174 次调用 / 3,934.8 秒，返工 2 次后 `completed`） |
| 仍然限制 | 两次是**单次运行**，方差未知（见 §5.8）。且两次都用同一套模型配置，换模型是否仍成立**未知** |
| 状态 | **已验证（两次）；方差与模型泛化性未知** |

### 4.4 评测模块产出的数字是**桩 Agent** 的数字，不是真实 LLM 的数字

| 项 | 内容 |
|---|---|
| 事实 | 曾有此项限制：`researchflow/evaluation/` 从未产出过数字。**现已产出**：`docs/05a_Evaluation_Results.md`，3 对照组 × 25 任务 = 75 条记录、13 项指标 |
| 后果 | **这些数字来自确定性桩 Agent**，因此它检验的是**评测框架与编排机制**（路由、返工、跳过、指标口径是否按规则动），**不是**"多智能体能写出更好的论文"。文本质量、创新性、真实性**完全未被度量** |
| 特别注意 | 13 项指标里「每任务成本」三组都是「无此数据（未测量）」——这是**如实报未知**，不是 0。且桩 Agent 不调模型，成本本来就不该有数字 |
| 状态 | **已产出（桩 Agent）；真实 LLM 评测未跑** |

### 4.5 无认证、无多用户

| 项 | 内容 |
|---|---|
| 事实 | `researchflow/web/api.py` 无 token / 登录 / 权限模型，无 CSRF 防护 |
| 后果 | 只能监听本机、只服务可信用户 |
| 状态 | **未实现** |

### 4.6 一致性缺陷：`agents/__init__.py` 的文档表与 `BUILDERS` 顺序不一致

| 项 | 内容 |
|---|---|
| 事实 | `researchflow/agents/__init__.py:48` 的 `BUILDERS` 顺序是 planner→literature→researcher→…，而同文件 `:14` 附近的委派关系表把 literature 排在了 planner 之前 |
| 后果 | 读文档的人会以为注册顺序不同；影响很小但会浪费排查时间 |
| 状态 | **未修复** |

### 4.7 Reviewer 不调用 `run_review`，因此没有多模态逐页评审

| 项 | 内容 |
|---|---|
| 事实 | `researchflow/agents/__init__.py:14` 的表格写 Reviewer 委派给 `denario/modules/review.py::run_review`，但 `reviewer.py` 的 `_handler`（`:262`）**没有 import `run_review`**；实际走的是 `backend.chat(..., role="referee")`（`reviewer.py:336`）+ 本层的程序化检查 |
| 后果 | Reviewer **不做** `run_review` 那种"PDF 逐页转 PNG 的多模态评审"。把 Reviewer 说成多模态评审是错的 |
| 状态 | **未修复**（文档表与实现不符） |

### 4.8 Analyst 声明了一个从未使用的输入

| 项 | 内容 |
|---|---|
| 事实 | `analyst.py:197` 在 `input_schema` 里声明了 `methods`，但 `_handler` 从未读它 |
| 后果 | Planner 会因为看到这个键而认为 Analyst 需要 `methods`，从而多排一条依赖；实际不必要 |
| 状态 | **未修复** |

### 4.9 文档的行号引用只有"空行/越界"是自动查的，语义错位查不出来

| 项 | 内容 |
|---|---|
| 事实 | `docs/` 承诺"每个 `文件:行号` 都实际核对过"。自动检查（`tools/verify_docs_vs_code.py`）能查的是引用是否指向**空行 / 越界 / 路径解析不了**。本次把 25 处指向空行的引用全修好了（342 处里只剩 2 处，都是指向仓库外环境的正常引用）。**但它抓不住"语义错位"**：人工抽查发现 `docs/03_Agent_Design.md` 说"`analyst` 依赖 `engineer`"，指向 `workflows.py` 第 107 行，而第 107 行是空行、真正的 `depends_on=["engineer"]` 在**第 346 行**（差 239 行）。这处已人工修正 |
| 后果 | **可能还有别的语义错位引用，未被发现。** 我为此写了 `tools/verify_citation_symbols.py`，试了四轮判据，最后一轮报出的 5 条人工核对后**没有一条是真问题** —— 判据本身不成立（"这一行在讲什么"和"这一行的上下文出现了哪些词"不是一回事）。按本仓库的规矩（不可靠的检查必须标出来或删掉），它**不接入 CI**，只作参考 |
| 影响面 | 行号引用只影响"读者能否按图索骥"，**不影响程序行为**。但如果要把它作为"文档可信度"的依据，这个依据目前是不完整的 |
| 状态 | **已知不完整。** 抽查过一处真错并修好；其余未知 |

### 4.10 条件节点 `check_data` 既不控制流程、又恒为真；而三处检查都在空转

| 项 | 内容 |
|---|---|
| 事实 | 模板里的 `check_data`（条件 `has_data`）**没有任何下游节点**，且它的谓词在真实运行里**恒为真**。原因：`_cond_has_data` 读的是整个 `ctx.artifacts`，而 `plan` 节点在**主循环开始前**就写入了 `plan_nodes` 等键，于是 `bool(inputs)` 已恒为真，`has_uploads` 那个分支永远走不到。真正在控制流程的是 `needs_code`（`engineer` 依赖它） |
| 后果 | ①"用户没上传数据"这件事**不会**让流程跳过任何节点；②`docs`/注释里"数据可用性检查"这句话读起来像一道已生效的守卫，**实际不是**。这一条此前被写在 `workflows.py` 的注释里，是错的 |
| **更值得注意的** | **三处"验证"都是空转的**：`tools/verify_agents.py` 只证明了谓词能求值；`tools/verify_rf_api.py` 断言"条件节点状态必须是 completed/skipped/failed"而它恒为 `completed`（**断言恒真**）；`tools/verify_requirements.py` 只证明文件里出现过 `check_data` 这个字符串。**检查存在、常年绿、结构上不可能变红** —— 与 §4.9、D38 同一个病 |
| 为什么不修 | 把 `engineer` 接到 `check_data` 上会弄坏常见情形："数据由代码自己生成"的任务（`has_uploads=False` 但 `needs_code=True`）会被判为无数据，engineer 被**误跳**，整条流程再也产不出结果。"误跳"的代价高于"多跑一个节点" |
| 状态 | **已知缺口，刻意保留。** 已在 `workflows.py` / `engine.py` 就地写明事实；`tools/verify_agents.py` 新增一项**会红**的检查「已知路由缺口（D39）」钉住它（做过破坏性验证）。完整记录见 `IMPLEMENTATION_STATUS.md` 的 D39 |
| 对照实验的影响 | `workflows.py` 原本声称"数据缺失时基线失败而动态流程跳过"，据此可测条件路由的价值。**这个对照点不存在**：两组在数据缺失时表现相同。要构造该对照，应当用 `needs_code`（即 `enable_code_execution=False`） |

---

## 5. 方法论上的限制（会直接影响评测结论）

这一节比上面所有节都重要：**它们决定"多智能体更好"这个结论能不能成立。**

### 5.1 信息在多次委派中会丢失

每个 Agent 的输入都被 `payload_for()` 按 `input_schema` 裁剪过。
裁剪是必要的（否则上下文会爆），但**每次裁剪都是一次有损压缩**。
7 个 Agent 串起来意味着最多 7 次压缩，最终产出可能比单智能体一次看完全部
原始材料更差。评测里必须有一条"信息保真度"的观测，否则无法区分
"多智能体没用"和"信息在路上丢了"。

### 5.2 误差会累积，而且累积是非线性的

不存在"每个 Agent 95% 正确所以整体 95% 正确"这种事。
`7` 个环节各 0.95 的独立正确率，串起来是 `0.95^7 ≈ 0.70`。
更糟的是误差往往**相关**：同一个模型的同类错误会在多个 Agent 上重复出现。

### 5.3 成本是乘性增长的

Token 与时间随 Agent 数近似线性增长，而**返工**（`reviewer → analyst`，
`max_iterations=2`）会把已经花过的成本再花一遍。
在"同样预算"下比较时，多智能体可用的单步预算更低。

### 5.4 角色划分本身可能制造冲突

同一份产物被拆给两个 Agent（例如 Engineer 产结果、Analyst 解释结果），
两边对"什么算好结果"的标准可能不一致。
`docs/03_Agent_Design.md` 记录了 Engineer 与 Analyst 的划分理由，
但**划分理由成立 ≠ 划分结果更好**。

### 5.5 确定性检查会有假阳性

Reviewer 的 7 项程序化检查是文本/结构匹配。假阳性会导致**无谓返工**，
而返工可能让产出变得更差（模型为了"修"一个不存在的问题而改坏原本正确的内容）。
`M9c 模型上调率` 这个指标就是为量化这件事设计的。

### 5.6 返工可能使产出变差

上面 5.5 的一般化：返工不是单调改进。目前没有任何机制保证
"返工后的版本比返工前好"——`engine.py` 只保证回环次数有上限。

### 5.7 模板回退是静默降级

Planner 失败时回退到静态模板，只把 `TaskPlan.source` 置为 `"template"`
并发一条 `route_decision` 事件。从产物表面**看不出来**这一次是模型规划的
还是模板兜底的。评测必须把 `source` 作为分组变量，否则会把
"编排能力"与"模板能力"混在一起。

### 5.8 单次运行的方差未知

LLM 采样有随机性，同一个任务跑两次结果可能差很多。
在没有重复次数与置信区间的情况下，任何两组之间的差值都不能当结论。
`docs/05_Evaluation_Plan.md` 里的统计方法就是为此写的——**在实验之前写的**。

### 5.9 任务集的选择会决定结论

20–30 个任务如果都是"显然需要多步骤"的类型，多智能体当然占优；
如果都是"一次问答就能解决"的，多智能体必然更差（更贵更慢）。
任务集必须在看结果之前定好并公开，`docs/05_Evaluation_Plan.md` 是这样做的。

---

## 6. 工程上的粗糙处（不致命但会浪费你的时间）

| 项 | 说明 | 状态 |
|---|---|---|
| `tools/run_tests.py` 用自带 pytest stub | 支持的选择器有限，复杂 `-k` 参数可能不生效 | 设计如此 |
| 测试数量口径不一 | 实测分解：`test_offline_pipeline.py` 57 + `test_web_frontend.py` 21 + `test_researchflow_orchestrator.py` 35 + `test_researchflow_evaluation.py` 84 + `test_researchflow_store.py` 19 + `test_researchflow_web.py` 9 = **225**；其中 `tools/run_tests.py` 只收前两个文件的 78 项（它只认 `def test_*`，而 researchflow 的测试用 `@case` 装饰器）。各文档里写的 59/77/78 都只覆盖其中一部分。**以 `python tools\tasks.py check` 的输出为准** | 已订正本节，其余文档待统一 |
| `tools/check_hygiene.py` 不扫 `docs/` | `TARGETS` 里没有 `docs`（`tools/check_hygiene.py:39`），所以文档的编码/行尾问题不会被 `tasks.py check` 抓到 | 设计如此 |
| 测试在 import 时执行 | `tests/test_researchflow_orchestrator.py` 的 `@case()` 装饰器在 import 时运行测试函数，因此该文件不能当普通模块 import 进别的测试 | 设计如此 |
| `researchflow/evaluation/` 与 `researchflow/web/` 缺文档级的逐行核对 | 它们是文档编写期间新增的（`evaluation/` 4757 行 + `web/` 975 行 Python 与 1185 行 HTML） | **本次未完成** |

---

## 7. 需要立刻知道的三件事

如果只读三行：

1. **代码在本机裸跑，没有沙箱**（§1.1）——这是最需要重视的一条。
2. **默认配置下成本是"未知"而不是 0**（§2.1）——不要拿 0 做报表。
3. **"多智能体更好"仍然没有数据**（§4.4 + §5）——评测**已用确定性桩 Agent
   跑过一次**（3 对照组 × 25 任务 = 75 条记录，见
   `05a_Evaluation_Results.md`（主仓库中的评测结果记录，不在本交付子集内）），
   但桩不产出真实文本，所以它只验证了编排机制，**没有**衡量结果质量。
   要回答"哪一组更好"，必须用真实 LLM 跑同一套任务 —— **那一步尚未做**。
   另外注意：那次评测里三组在任务完成率、确定性检查、引用可核对率上
   **完全相同**，因为三组用的是同一批桩 Agent。
   **这不是"编排无关紧要"的证据**，而是"这套桩测不出编排对结果质量的影响"的证据。

---

## 8. 核对基准

| 文件 | 行数 | SHA256 前 12 位 |
|---|---|---|
| `researchflow/core/runtime.py` | 188 | `f188543ba004` |
| `researchflow/orchestrator/engine.py` | 1538 | `005479805e89` |
| `researchflow/orchestrator/workflows.py` | 512 | `f302b7b0d0c8` |
| `researchflow/agents/__init__.py` | 90 | `d2272d5b0af5` |
| `researchflow/agents/reviewer.py` | 573 | `87032211d4f3` |
| `researchflow/agents/analyst.py` | 218 | `3f88b5b8e995` |
| `researchflow/store/task_store.py` | 509 | `316fec11a381` |
| `researchflow/core/safety.py` | 255 | `fe7a5e352e93` |
| `researchflow/core/types.py` | 569 | `4c13d22f038d` |
| `denario/core/config.py` | 265 | `23e7f7956d05` |
| `denario/core/planning_control.py` | 742 | `d2368151241c` |
| `denario/core/state.py` | 403 | `a0172fcdf585` |
| `denario/modules/analysis.py` | 703 | `9008f0f66053` |
| `denario/web/worker.py` | 255 | `adc76b1dc527` |
| `tests/test_offline_pipeline.py` | 1597 | `0c3def5ed93d` |

> 上一版这张表里有 6 个哈希是**过期的**（本次复算时发现）。
> 过期的核对基准比没有基准更糟 —— 它会让人以为"对上了"。

复核命令：

```powershell
python tools\count_code.py           # 真实文件数与行数
python tools\verify_docs_vs_code.py  # 文档引用的行号是否还有效
```

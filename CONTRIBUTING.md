# 贡献指南

这份文档只写**动手前必须知道的**事，以及**这个仓库特有的坑**。
通用流程（fork、开分支、提 PR）不重复。

---

## 0. 三分钟建立心智模型

这个仓库有两层，**改动前必须知道你在改哪一层**：

| 层 | 目录 | 性质 | 能不能改 |
|---|---|---|---|
| **能力层** | `denario/` | 按论文（PRX Intelligence **1**, 021001 (2026)）复现的实现，被 78 个测试保护 | **只做加法式改动**，见 §3 |
| **产品层** | `researchflow/` | 多智能体协同平台（Agent Registry、DAG 编排、Web 工作台、评测） | 正常开发 |

`researchflow/` **只通过公开接口**调用 `denario/`，不 import 它的私有名字。
这条边界是硬要求，不是风格偏好 —— 混起来之后，"复现对不对"和"产品对不对"
就再也分不开了。

---

## 1. 快速上手

```powershell
# 1) 离线跑通整条流水线（不花 API 额度，实测 ~10 秒）
python tools\tasks.py mock

# 2) 环境自检（不发推理请求、不花钱）
python tools\tasks.py env

# 3) 提交前必须跑这个（7 个阶段）
python tools\tasks.py check
```

**`tools/tasks.py check` 是唯一的准入门槛。** 它跑 7 个阶段：

```
hygiene → api → frontend → test → researchflow → evaluation → ui
```

其中 `ui` 阶段**需要服务在 8780 上跑**（见 §2）。

### 按需单独跑的任务

| 命令 | 作用 | 要不要服务 |
|---|---|---|
| `python tools\tasks.py check` | 提交前全套 | `ui` 阶段要 |
| `python tools\tasks.py requirements` | 逐条核对产品化任务书（32 项） | **要** |
| `python tools\tasks.py test` | 只跑测试 | 不要 |
| `python tools\tasks.py researchflow` | researchflow 四套测试 | 不要 |
| `python tools\tasks.py evaluation` | 重跑评测并刷新报告（桩 Agent） | 不要 |
| `python tools\tasks.py mock` | 离线走完六阶段 | 不要 |

---

## 2. 这个仓库特有的坑（**请务必读完**）

下面每一条都是**真实踩过的**，不踩过一次很难想到。

### 2.1 改完代码必须重启服务，否则你测的是旧代码

`python tools\tasks.py check` 的 `ui` 阶段和 `requirements` 都打真实 HTTP。
服务是**独立进程**，改了代码它不会自动重载。

```powershell
# 先核对
python tools\check_server_freshness.py     # 期望输出「一致 ✓」

# 不一致就重启
Get-NetTCPConnection -LocalPort 8780 -State Listen |
  ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }
Start-Process -FilePath "python" `
  -ArgumentList "-m","researchflow.web.app","--port","8780" `
  -WorkingDirectory "$PWD" -WindowStyle Hidden
```

> **重启会杀掉正在跑的运行。** 有真跑在跑的时候别重启。

这个坑的代价：我曾因为"服务没重启"，把一个**根本不是缺陷的现象**
当成缺陷去查（接口没返回某个字段，其实是进程还跑着旧代码）。

### 2.2 两套 Python 环境，别弄混

| 环境 | 用途 |
|---|---|
| `.python312/` | 日常开发与测试（本项目自带的 3.12） |
| `.venv-upstream/` | 跑上游 `cmbagent` 那条路才需要 |

只改 `researchflow/` 和 `tools/` 的话，用哪套都能跑测试。

### 2.3 researchflow 的测试不受 `run_tests.py` 管

`tools/run_tests.py` 的收集规则是「`tests/test_*.py` 里**名字以 `test_` 开头的函数**」，
而 `researchflow` 的测试用 `@case` 装饰器（自带标题与通过/失败统计），
**函数名不叫 `test_*`**。所以：

* `python tools/run_tests.py` → **81 项**（只有上游那部分）
* `python tools/tasks.py check` → **228 项**

**一个绿着跳过 2/3 测试的 CI，比没有 CI 更危险。**
CI（`.github/workflows/ci.yml`）里这四套是**显式单列**的，别删。

### 2.4 文档里的行号会因为你的改动失效，而且不会有人告诉你

`docs/` 承诺「每个 `文件:行号` 都实际核对过」。你改了代码，后面所有行号
整体位移，**编译器、测试、门禁都不会管这件事**。

```powershell
python tools\verify_docs_vs_code.py      # 查是否指向空行 / 越界
python tools\repair_line_citations.py    # 预演修法
python tools\repair_line_citations.py --apply   # 真的改
```

> `repair_line_citations.py` **默认只预演**。它只修「指向空行」这一类 ——
> 空行不可能是作者想指的目标，所以「移到下一个有内容的行」是唯一合理的改法。
> 若报表里出现 `[不符]`，**不要**用它：那说明文档说的和代码做的不一致，
> 必须人来判断改哪边。

### 2.5 「未知」不是「零」

本仓库反复吃过这个亏，所以有硬规矩：

* 缺数据 → 渲染「未知」/「无此数据（未测量）」，**绝不渲染 `0`**
* 成本未知 → `None` + `cost_complete=False`，UI 显示「未知」
* 检查器判不了 → 标「判不了」，**不能标「通过」**

`tools/verify_requirements.py` 里 `check(..., ok=None)` 就是「判不了」，
与 `ok=True`（通过）严格区分。

### 2.6 不要为了让检查变绿而改检查

**永远不要改测试或检查脚本去迁就代码。**
如果某个检查让你觉得"它太严了"，先回答：**它抓到的是不是我确实做错了？**

新加检查时必须做**破坏性验证**（先证明它会红）：

```powershell
# 例：把某个功能临时改坏，确认检查真的报错，再恢复
```

一个从来没红过的断言不是断言。本项目为此专门写了几个
「检查检查器」的工具（`tools/verify_fingerprint_sensitivity.py`、
`tools/check_ci_tracked.py`）。

### 2.7 `_dsh_workspace/` 里的 `.py` 不被 git 跟踪

`.gitignore` 第 92 行是 `_dsh_workspace/*.py`。

**后果**：如果你在那里放脚本并在文档/CI 里引用它，
**别人 clone 下来拿不到那个文件**，而你自己机器上一切正常。

**所以**：要被引用的工具请放 `tools/`。
加完工具后跑一下：

```powershell
python tools\check_ci_tracked.py     # CI 引用的脚本是否都被 git 跟踪
```

---

## 3. 改动能力的边界

### 3.1 不要改这些文件

| 路径 | 原因 |
|---|---|
| `denario/core/{agent,planning_control,agents_util,backend,state,config}.py` | 复现的正确性依据，改了就说不清"复现对不对" |
| `denario/modules/**` | 同上 |
| `denario/web/app.py` | 既有前端，有独立测试盯着 |
| `vendor/**` | 上游原样副本，**不能改**（改了就不是"上游"了） |
| `04_上游官方代码接入/**` | 既有交付物 |

### 3.2 加法式改动是可以的

如果想给能力层加能力，**新增**文件/函数/可选参数都行，
但必须：

1. 默认行为不变（新参数默认 `None` / `False`）
2. 跑 `python tools\tasks.py test` 确认 78 项上游测试仍全绿
3. 跑 `python tools\api_snapshot.py check` 确认对外接口没意外变化

### 3.3 这些测试会因为你"重构"而变红，它们不是坏掉了

`tests/test_offline_pipeline.py` 与 `tests/test_web_frontend.py` 里有若干
**按源码文本断言**的用例（例如"`PaperResult` 的字段数必须是 12"、
"前端源码里必须出现某个字符串"）。

它们红的时候，**先假设是你改了不该改的东西**，而不是测试过时了。
确实需要改契约时，在 PR 说明里写清楚为什么。

---

## 4. 代码与文字风格

* **注释和 docstring 用中文**，解释**为什么**这么做，而不是复述代码在做什么
* 上游的提示词（`denario/resources/upstream_prompts.py`）
  **保持逐字英文原样**，不要翻译、不要"顺手改通顺"
* 提交信息写清「**什么问题** → 怎么发现的 → 怎么修的 → 怎么验证的」
* 峰值复杂度的地方宁可多写几行注释，也不要写一行需要读三遍的表达式

---

## 5. 提 PR 之前

```powershell
python tools\tasks.py check          # 必须全绿，退出码 0
python tools\tasks.py requirements   # 需要服务在 8780 上跑
```

然后在 PR 描述里写清：

1. **改了什么、为什么**
2. **怎么验证的** —— 贴真实命令与真实输出，不要写"应该没问题"
3. **没验证到什么** —— 这一条很重要。
   如果你跑了真实 LLM 相关的东西花了钱，说明花了多少。

**不要**在 PR 里声称"已测试"却没贴命令输出。
本仓库的文档（`docs/10_Limitations.md`、`IMPLEMENTATION_STATUS.md`）
贯彻同一套标准：**没验证的就写"未验证"，不写得像已经验证过。**

---

## 6. 想更深入

| 想了解 | 看 |
|---|---|
| 整体架构与设计取舍 | `docs/02_Architecture.md`、`IMPLEMENTATION_PLAN.md` |
| 七个 Agent 各自做什么 | `docs/03_Agent_Design.md` |
| 编排引擎、DAG、返工机制 | `docs/04_Orchestration.md` |
| 怎么用（含"运行被中断了怎么办"） | `docs/08_User_Guide.md` |
| 开发环境与调试 | `docs/09_Developer_Guide.md` |
| **已知的坑与未做的事** | `docs/10_Limitations.md`（建议先读这篇） |
| 哪些是本次新增、哪些不是 | `docs/11_Contribution_Report.md`、`NOTICE` |
| 36 条真实缺陷的完整台账 | `IMPLEMENTATION_STATUS.md` |

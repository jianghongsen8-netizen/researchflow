# ResearchFlow V2.0 接口清单与变更

全部接口在 `/api/rf` 前缀下。V2.0 的接口**全部是新增**，
原有 15 条保留不动（含路径与返回结构）。

---

## 1. 接口总览

| 类别 | 数量 | 说明 |
|---|---|---|
| 原有（V1，保留） | 15 | 路径与返回结构未改 |
| 新增（V2） | 28 | 本项目新增 |
| 合计 | 43 | |

**为什么全部新增而不是改旧接口**：旧接口有既有调用方（含前端页面与脚本），
改返回结构会让它们在无声中失效。新增的代价是多一些路由，
改旧结构的代价是"某处坏了但没人立刻发现"。

---

## 2. 原有接口（保留，共 15 条）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/info` | 服务信息与代码指纹 |
| GET | `/evaluation` | 三组对照实验的评测结果 |
| GET | `/agents` | Agent 列表 |
| GET | `/agents/{agent_id}` | 单个 Agent 详情 |
| POST | `/agents/{agent_id}/enabled` | 启用/停用 Agent |
| GET | `/runs` | 运行列表 |
| POST | `/runs` | 新建运行 |
| GET | `/runs/{run_id}` | 运行详情 |
| GET | `/runs/{run_id}/events` | 事件流 |
| GET | `/runs/{run_id}/stream` | 事件流（SSE） |
| POST | `/runs/{run_id}/cancel` | 取消运行 |
| POST | `/runs/{run_id}/approve` | 批准并继续 |
| DELETE | `/runs/{run_id}` | 删除运行 |
| GET | `/runs/{run_id}/artifact` | 取单个产物 |
| GET | `/runs/{run_id}/resume` | 断点续跑 |

### 2.1 对原有接口做的两处修改

这两处改动**只影响调用方式，不影响返回结构**：

**`GET /runs` 增加 `project` 过滤。** 之前只能取全部运行，
前端要自己筛。增加可选参数，不传时行为与原来一致。

**`GET /info` 的 `workflows` 字段改为给出三组可区分的签名。**
之前三种编排方式返回的签名相同，界面上无法区分它们
（用户看到三个一模一样的条目）。修正后每个模式有各自的
节点数 / 层数 / 条件数 / 反馈数签名。

---

## 3. 新增接口（28 条）

### 3.1 项目（4 条）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/projects` | 项目列表（含数据文件数、运行数、上传清单） |
| POST | `/projects` | 创建项目（名称 + 需求说明） |
| GET | `/projects/{name}` | 单个项目详情 |
| GET | `/upload/limits` | 上传限制（大小、数量、允许后缀） |

`GET /upload/limits` 单独成一个接口的理由：
限制值应该由后端告诉前端，而不是前端写一份。
前端写死会出现"界面说 10 MB，后端其实只收 5 MB"这种不一致，
用户要到上传失败时才发现。

### 3.2 数据上传（3 条）

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/projects/{name}/uploads` | 上传文件 |
| GET | `/projects/{name}/uploads` | 已上传清单 |
| GET | `/projects/{name}/preview` | 文件内容预览（参数 `rel_path`） |

**上传返回结构**：

```json
{"ok": true, "stored": [...], "n_stored": 4, "project": "..."}
```

**这里有过一个缺陷**：前端读的是 `accepted` / `rejected`，
而接口返回的是 `n_stored` / `stored`。字段名对不上，
于是**上传成功时界面显示"接受 0 个"**。
教训是：新增接口时字段名要让前端和后端**同时**确认，
而不是各自按印象写。记在 `docs/BAD_CASE_REPORT.md`。

### 3.3 方案确认（7 条）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/plans/meta` | 生成方案所需的元信息 |
| GET | `/plans` | 方案列表 |
| POST | `/plans` | 生成方案（不执行） |
| GET | `/plans/{plan_id}` | 方案详情 |
| GET | `/plans/{plan_id}/versions/{version}` | 指定版本 |
| PUT | `/plans/{plan_id}` | 修改方案（产生新版本） |
| POST | `/plans/{plan_id}/approve` | 确认并执行 |
| POST | `/plans/{plan_id}/reject` | 驳回 |
| POST | `/plans/{plan_id}/regenerate` | 重新生成 |
| POST | `/plans/{plan_id}/cancel` | 取消 |

**`POST /plans` 不执行任何 Agent 计算**，只做计划生成与校验。
执行是 `approve` 的事。这个分离是人机协同的前提——
如果生成方案时就跑起来，用户就没有审核的机会。

**`approve` 必须能在执行中再次调用（取消语义）**：
`cancel` 是独立接口，且在任何阶段可用。

### 3.4 工作流与阶段（4 条）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/workflows` | 三种编排模板的完整结构对比 |
| GET | `/phases` | 阶段定义 |
| GET | `/runs/{run_id}/phases` | 某条运行的阶段投影 |
| GET | `/evaluation/rubric` | 评分标准与质量红线 |

**`GET /workflows`** 是本轮补的。之前界面上要展示编排对比，
只能靠前端写死三组数字——那样文档改了前端不会跟着改。
现在数字全部来自后端，且每个模板带 `layers`（拓扑层）、
`feedback`（反馈规则）与节点明细。

**`GET /evaluation/rubric`** 把评分标准（6 维度 + 权重）
与质量红线（4 条）暴露出来。
理由见 `docs/EVALUATION_PROTOCOL.md`：**评测标准必须可查**，
否则"这个分数怎么来的"无法回答，用户只能选择相信或不相信。

### 3.5 产物、证据与导出（6 条）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/projects/{name}/artifacts` | 产物列表（按来源分组） |
| GET | `/runs/{run_id}/evidence` | 结论到依据的关联 |
| GET | `/projects/{name}/report` | 读报告正文（参数 `rel_path`） |
| GET | `/projects/{name}/download` | 下载单个文件 |
| POST | `/projects/{name}/export` | 导出成果包 |
| GET | `/projects/{name}/exports` | 导出记录 |
| GET | `/projects/{name}/download-export` | 下载成果包 |

**`GET /report` 的参数名是 `rel_path`，不是 `filename`。**
这里也有过一个缺陷：前端传了 `filename`，后端要 `rel_path`，
于是**每次点预览都返回 422**，界面上表现为"点了没反应"。
记在 `docs/BAD_CASE_REPORT.md`。

---

## 4. 返回结构约定

### 4.1 列表接口一律返回包装对象

```json
{"runs": [...]}
{"projects": [...]}
{"artifacts": [...], "groups": {...}, "n_artifacts": 119}
```

**不直接返回数组**，理由有两个：

1. 后面加字段（总数、是否截断）不用改结构；
2. 空结果与出错可以区分。

**代价是前端容易把包装对象当数组用。**
这个错误发生过：`S.runs` 拿到的是 `{runs: [...]}`，
直接 `.filter()` 抛 `TypeError`，整页渲染失败。

现在前端用一张显式的键名表（`LIST_KEY` / `ITEM_KEY`）
在**落状态的那一刻**统一归一化，而不是每个渲染函数各写一遍。
两张表的分工：

- `LIST_KEY`：整份响应就是列表 → 落状态时换成数组
- `ITEM_KEY`：响应是对象、数组只是其中一个字段 → 保留整对象，渲染处按需取

**放错表的后果**：放 `LIST_KEY` 会让标量字段（`total_weight`、`groups`、
`counts`）全部读不到，表现是"同一个卡片里一半正确一半是 —"。
这比整页报错更难查，所以两张表的区别写在代码注释里。

### 4.2 未知一律显式表达

| 情况 | 表示 |
|---|---|
| 数值未测量 | `"无此数据（未测量）"` + `unknown: true` |
| 成本未知 | `null` 且 `cost_complete: false` |
| 评测未跑 | `status: "not_run"` |
| 指标无数据源 | `status: "not_measured"` |

**不允许用 0 表示未知。** 0 是一个**具体的测量结果**，
与"没测"是完全不同的两件事。把未知记成 0 会让任何求和、
求平均、做对比的下游逻辑得出错误结论，而且错误不会报错。

### 4.3 每个指标带样本量

评测的每个指标都带 `n`（如 `"25/25/25"`）。
单样本的 100% 与三十样本的 100% 不是一回事，
不给样本量等于让人无法判断数字的分量。

### 4.4 错误返回

```json
{"detail": "运行 run-xxx 不在内存中；请提供 project 参数以从磁盘读取"}
```

错误信息写给**用户**看，不是写给日志看。
上面这条明确说了"缺什么参数、为什么需要它"，
而不是"404 Not Found"。

---

## 5. 服务信息与指纹

`GET /info` 返回版本与代码指纹。

**指纹有一个已知局限，必须知道**：
指纹由 `researchflow/**/*.py` 计算，**不包含前端 HTML**。
所以"指纹一致"**不能**证明"界面对应的就是当前这份前端代码"。

更重要的一个坑：`/info` 的返回值是**在请求时**算出来的，
所以 `/info` 里显示新版本**不代表**当前进程加载了新代码。

实际发生过：服务进程在 `v2_api` 存在之前就启动了，
于是新增的 28 条路由**一条都不存在**，
但 `/info` 的指纹看起来是新的。判断进程是否加载了新代码，
要看**路由表**（`/api/rf` 下有多少条路径），不是看指纹。

**改任何 `researchflow/**/*.py` 都需要重启服务。**

---

## 6. 相关文档

| 文档 | 内容 |
|---|---|
| `docs/07_API_Reference.md` | 完整接口参考 |
| `docs/02_Architecture.md` | 整体架构 |
| `docs/BAD_CASE_REPORT.md` | 接口相关的真实缺陷 |
| `docs/ACCEPTANCE_REPORT_V2.md` | 验收时的实际路由数 |

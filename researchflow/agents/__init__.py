"""七个专业 Agent 的构建入口。

## 七个 Agent 各自委派给什么

每个 Agent 都**不是**重新实现科研逻辑，而是委派给 `denario/modules/` 里
已经跑通的模块。这是任务书第二节"优先复用现有代码"的落地方式。

下表按**实际执行顺序**排列（与下面的 ``BUILDERS`` 一致）：

| 顺序 | agent_id | 委派目标 | executes_code |
|---|---|---|---|
| 1 | ``planner`` | 直接调模型（role=``planner``），沿用 `planning_control` 的规划提示词 | 否 |
| 2 | ``researcher``（stage=``idea``） | `denario/modules/idea.py::run_idea` | 否 |
| 3 | ``literature`` | `denario/modules/literature.py::run_literature` | 否 |
| 4 | ``researcher``（stage=``methods``） | `denario/modules/methods.py::run_methods` | 否 |
| 5 | ``engineer`` | `denario/modules/analysis.py::run_analysis` 的代码生成/执行部分 | **是** |
| 6 | ``analyst`` | 读 `analysis_output` 的统计与绘图产物做核对与解释 | 否 |
| 7 | ``reviewer`` | 程序化确定性检查 + 直接调模型（role=``referee``） | 否 |
| 8 | ``writer`` | `denario/modules/paper/__init__.py::run_paper` | 否 |

## 为什么 researcher（idea）必须排在 literature 之前

这不是排版偏好，见 `researchflow/orchestrator/workflows.py` 的
``ORDERING_CONSTRAINTS``：``run_literature`` 第一行就调 ``state.read_idea()``，
idea.md 不存在时直接抛 ``FileNotFoundError``。文献检索的用途是判断某个
**具体想法**的新颖性，所以想法必须先存在。

因此 Researcher 在流程里出现两次（idea 与 methods 两个阶段），
靠节点级 ``payload.stage`` 区分 —— 见 ``researcher.py`` 的模块 docstring。

## Reviewer 的实际委派目标

**它不调用 `review.py::run_review`。** 那个模块做的是"PDF 逐页转 PNG 后
多模态评审"，依赖渲染链路，与"审核产物的自洽性"不是一回事。
本层的 Reviewer 用 `backend.chat(role="referee")` 拿模型意见，
再用**程序化检查**核对事实 —— 且模型意见**不能**把未通过的检查改判为通过。

## Engineer 与 Analyst 怎么分

论文里这两件事同属 analysis 模块。任务书第 3.5/3.6 节把它们分成两个 Agent：

* **Engineer** —— 生成代码、执行、诊断异常、调试
* **Analyst** —— 读数据、质量检查、统计、指标、绘图、解释结果

现在的拆法是**按产出边界**分，不是按代码分：

* Engineer 负责**跑起来**（产出：可运行脚本、执行记录、失败诊断）
* Analyst 负责**读结论**（产出：统计量、图表清单、结果解释）

两者都读同一次 analysis 会话的产物，但对外暴露的 artifact 不同。
"""

from __future__ import annotations

from researchflow.agents.analyst import build_analyst
from researchflow.agents.engineer import build_engineer
from researchflow.agents.literature import build_literature
from researchflow.agents.planner import build_planner
from researchflow.agents.researcher import build_researcher
from researchflow.agents.reviewer import build_reviewer
from researchflow.agents.writer import build_writer
from researchflow.core.protocol import AgentSpec

#: 七个专业 Agent 的构建顺序。
#:
#: 注意：这张表是 **Agent 的登记顺序**，不是流程执行顺序 ——
#: Researcher 在流程里出现两次（idea 与 methods 两个节点），
#: 但它们对应同一个 Agent，所以这里只出现一次。
#:
#: 显式列出而不是自动扫描：这样"系统里有哪些 Agent"是**静态可知**的，
#: 文档、前端、测试都能确定，不需要运行期发现。
#: ``tools/verify_agents.py`` 会断言这张表与 ``build_all()` 的结果一致，
#: 防止"加了新 Agent 却忘了登记"。
BUILDERS = (
    ("planner", build_planner),
    ("literature", build_literature),
    ("researcher", build_researcher),
    ("engineer", build_engineer),
    ("analyst", build_analyst),
    ("reviewer", build_reviewer),
    ("writer", build_writer),
)


def build_all() -> list[AgentSpec]:
    """构建全部七个 Agent。"""
    return [builder() for _, builder in BUILDERS]


__all__ = ["BUILDERS", "build_all"]

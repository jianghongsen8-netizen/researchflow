"""Literature Agent —— 文献研究智能体。

## 职责（任务书第 3.3 节）

文献检索、相关性筛选、研究方法提取、证据整理、引用来源记录。

## 硬约束：禁止编造文献

任务书第 3.3 节：

> 必须区分真实检索到的文献与模型自身生成的内容，禁止编造 DOI、作者及文献标题。

这条约束在本层是**结构性保证**，不是靠提示词叮嘱：

`denario/modules/literature.py` 通过 `core/literature_backends.py` 的四级回退链
（Semantic Scholar → Crossref → OpenAlex → arXiv）**真实检索**，返回的
``papers`` 里每一项都带来源字段。本层做的处理是：

1. **把检索到的文献与模型生成的内容分开放进不同 artifact**：
   ``papers``（真实检索，每条带 source/db/id）与 ``report``（模型写的综述正文）。
2. **程序化校验引用键**：抽取 ``report`` 里出现的引用标记，与 ``papers``
   里的真实条目比对。对不上的**如实记为未验证引用**，不隐藏。

检索后端全部不可用时（例如网络受限），``run_literature`` 会给出
``decision`` 而不产出 papers。本层照实反映，**不让模型"凭记忆"补出文献**。
"""

from __future__ import annotations

import re
from typing import Any

from researchflow.agents._base import make_spec, read_text, run_delegated
from researchflow.core.protocol import AgentSpec
from researchflow.core.types import AgentInput, AgentOutput

SYSTEM_PROMPT = """\
你是文献研究智能体（Literature）。你的职责是检索真实存在的文献、
筛掉不相关的、提取可复用的研究方法，并整理成带来源的证据清单。

## 绝对不能做的事

1. **不得编造文献。** 不得凭记忆写出 DOI、作者、标题、年份、期刊名。
   只有检索工具真实返回的条目才能进入证据清单。

2. **不得把"我认为应该有这篇文章"写成引用。** 如果检索不到相关文献，
   就如实说"本次检索未获得相关文献"，并说明检索了什么、为什么没结果。

3. **区分证据与推断。** 综述正文里如果出现基于常识的推断，必须显式标注
   为"推断"而不是引用。

## 你要产出的东西

- 检索到的文献清单（每条含标题、来源数据库、标识符、相关性理由）
- 按主题归纳的研究方法提取（哪些方法可借鉴、各自的前提条件）
- 检索过程的局限说明（哪些库不可用、查询词是什么、覆盖到什么程度）
"""


def _handler(inp: AgentInput, runtime: Any) -> AgentOutput:
    from denario.modules.literature import run_literature

    def delegate():
        # 复用既有的 state 构造路径，与 denario 门面类保持一致
        state = runtime.denario._make_state("literature")
        return run_literature(
            state,
            backend=inp.payload.get("literature_backend", "auto"),
        )

    def extract(res):
        papers = list(getattr(res, "papers", []) or [])
        report = getattr(res, "report", "") or ""
        report_path = str(getattr(res, "path", "") or "")

        # 校验 report 里出现的引用是否来自真实检索结果
        verification = verify_citations(report, papers)

        return (
            f"检索到 {len(papers)} 篇文献；判定: {getattr(res, 'decision', '未知')}",
            {
                "papers": papers,
                "report": report,
                "report_path": report_path,
                "decision": getattr(res, "decision", ""),
                "n_papers": len(papers),
                "citation_verification": verification,
            },
        )

    return run_delegated(
        agent_id="literature",
        runtime=runtime,
        inp=inp,
        system_prompt=SYSTEM_PROMPT,
        delegate=delegate,
        extract=extract,
    )


#: 引用标记的常见写法：``[1]``、``[12, 13]``、``(Author, 2020)``。
_CITATION_MARK = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")


def verify_citations(report: str, papers: list[dict]) -> dict[str, Any]:
    """程序化校验：report 里的编号引用是否都能对上真实检索条目。

    **这是确定性检查，不是模型判断。** 任务书第 3.7 节要求
    "模型审核不能替代可通过代码完成的确定性验证"——引用编号能不能对上
    检索结果，是可以直接数出来的，不该让 LLM 去"看看像不像"。

    返回可核对的计数与明细。**不做"通过/不通过"的裁断**——那要看
    ``n_unverifiable`` 有多少，由 Reviewer 结合其他证据决定。
    """
    paper_count = len(papers)
    if not report:
        return {
            "checked": False,
            "reason": "没有综述正文可校验",
            "n_papers": paper_count,
        }

    cited: list[int] = []
    for m in _CITATION_MARK.finditer(report):
        for part in m.group(1).split(","):
            part = part.strip()
            if part.isdigit():
                cited.append(int(part))

    unique = sorted(set(cited))
    # 编号是 1-based 的，超出检索篇数的就是无法核对的
    out_of_range = [n for n in unique if n < 1 or n > paper_count]

    return {
        "checked": True,
        "n_papers": paper_count,
        "cited_numbers": unique,
        "n_citations": len(cited),
        "out_of_range": out_of_range,
        "n_unverifiable": len(out_of_range),
        # 说明校验的是"编号能否对上条目"，不是"条目是否真实存在"
        "scope": "校验引用编号与真实检索条目的对应关系；条目的真实性由检索后端保证",
    }


def build_literature() -> AgentSpec:
    return make_spec(
        agent_id="literature",
        name="Literature",
        description=(
            "通过 Semantic Scholar / Crossref / OpenAlex / arXiv 四级回退链真实检索文献，"
            "筛除不相关条目，提取可借鉴的研究方法，并用程序化检查核对引用编号。"
            "不编造 DOI、作者或标题。"
        ),
        capabilities=[
            "文献检索",
            "相关性筛选",
            "研究方法提取",
            "证据整理",
            "引用来源记录",
            "引用编号程序化校验",
        ],
        system_prompt=SYSTEM_PROMPT,
        role="novelty",
        input_schema={
            "requirement": "研究需求（用于构造检索查询）",
            "literature_backend": "检索后端：auto / semantic_scholar / crossref / openalex / arxiv / stub",
        },
        output_schema={
            "papers": "真实检索到的文献列表（每条含来源与标识符）",
            "report": "综述正文（模型生成，与 papers 分开存放）",
            "report_path": "综述落盘路径",
            "decision": "新颖性判定",
            "n_papers": "检索到的文献数",
            "citation_verification": "引用编号与检索条目的程序化核对结果",
        },
        handler=_handler,
        # 只允许检索工具，不允许代码执行
        allowed_tools=["literature_search"],
        timeout=600.0,
        max_retries=1,
        executes_code=False,
    )


__all__ = ["SYSTEM_PROMPT", "build_literature", "verify_citations"]

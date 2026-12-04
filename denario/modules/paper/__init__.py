"""Paper 模块 —— 论文第 III F 节。

论文描述的完整流程（图 7）:

1. ``preprocess`` agent 读取输入文件（"this is easy to include more files in case
   the paper writing requires more information"），并执行一些基本操作，例如
   **识别并去除重复的图**、统计图的个数、创建临时文件。这些内容一直保留在
   内存中，直到整篇论文写完。
2. 一个 agent 依据上述文本 **选择一组关键词**（III F 1: UNESCO / AAAI / AAS 三张
   词表）。本复现内嵌 AAS 词表（随上游仓库分发），并内置 UNESCO 与 AAAI 的
   精简版本。
3. 一个 agent **选择标题并撰写摘要**。
4. 若干 agent **依次撰写各章节**: Introduction -> Methods -> Results -> Conclusions。
   论文强调: "the sections are written sequentially, with each section passed to the
   next agent to improve the coherence throughout the paper. We perform
   self-reflections for some sections to improve the quality of the generated text."
5. 一个 agent 用底层 LLM 的**多模态能力**为所有图生成 caption（caption 生成时
   会参考输入文件以提升上下文与连贯性）。
6. 一个 agent 把图与 caption 插入 Results 章节，**以七张图为一批**（"as the LLM
   tends to forget inserting some figures when there are many figures in the
   prompt"）。此时生成**第 1 版** LaTeX，编译并产出 PDF。
7. 一个 agent 重写并润色 Results 章节，使其描述并引用已加入的图，产出**第 2 版**。
   论文说明这样做是因为"we have observed the module failing at this point and we
   use these versions as checkpoints in case we need to rerun the module"。
8. 若开启引用: 各章节文本经过一个 references agent 取得引用（含 arXiv ID），
   再由脚本从 arXiv 抓取 BibTeX 追加到 LaTeX，产出**第 3 版**。
9. 一个 agent 做最后一遍通读，提升清晰度并修 LaTeX 错误，产出**第 4 版**。

论文也明确指出本模块的两个已知弱点，本复现如实保留:
* "citations were appended without verifying that each cited paper actually supports
  the sentence it is attached to" —— 因此引用功能**默认关闭**；
* "mistakes can still occur ... For that reason, the paper writing module does not
  produce a single version of the paper but four different ones"。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from denario.core.agents_util import call_llm, call_llm_stream, get_block_clean
from denario.core.graph import END, START, StateGraph
from denario.core.journal import (
    DEFAULT_JOURNAL,
    Journal,
    copy_journal_assets,
    get_preset,
    render_document,
)
from denario.core.literature_backends import format_papers
from denario.core.parsing import extract_latex_block, robust_json
from denario.modules.paper.assemble import (  # noqa: F401
    _finalize_node,
    _preprocess_node,
)
from denario.modules.paper.blocks import (  # noqa: F401
    _abstract_node,
    _keywords_node,
    _make_section_node,
)
from denario.modules.paper.citations import (  # noqa: F401
    _arxiv_id_from,
    _bibtex_for_paper,
    _citation_key,
    _citation_prompt,
    _citations_node,
    _extract_paragraphs,
    _fetch_arxiv_bibtex,
)
from denario.modules.paper.latex import (  # noqa: F401
    _assemble_body,
    _compile_latex,
    _extract_latex_errors,
    _latex_available,
    _write_temp_latex,
    _write_version,
)
from denario.modules.paper.plots import (  # noqa: F401
    _caption_for_image,
    _plots_node,
    _refine_results_node,
)

# 对外接口保持不变：其余实现已按职责拆到 paper/ 包下。
# 这里全部 re-export，所以 `from denario.modules.paper import X` 仍然可用。
from denario.modules.paper.prompts import (  # noqa: F401
    AAAI_KEYWORDS,
    UNESCO_KEYWORDS,
    _load_keyword_list,
)
from denario.resources import upstream_prompts as P
from denario.resources.upstream_prompts import RESOURCES_DIR


@dataclass
class PaperResult:
    """paper 模块的返回值。"""

    title: str
    abstract: str
    keywords: str
    versions: list[dict]
    captions: dict[str, str]
    sections: dict[str, str]
    journal: str
    elapsed_seconds: float
    n_plots: int
    latex_available: bool
    tex_path: str
    pdf_path: str | None
def run_paper(
    state,
    *,
    journal: str | Journal = DEFAULT_JOURNAL,
    add_citations: bool | None = None,
    n_keywords: int | None = None,
    keyword_source: str | None = None,
) -> PaperResult:
    """运行 paper 模块（LangGraph 拓扑，与上游 ``paper_agents/agents_graph.py`` 一致）。"""
    started = time.time()
    st = state
    st.task = "paper_writing"

    preset = get_preset(journal)
    st.paper.journal = preset.article if isinstance(journal, str) else journal.value
    st.paper.add_citations = (
        st.run_config.add_citations if add_citations is None else add_citations
    )
    if n_keywords is not None:
        st.run_config.n_keywords = n_keywords
    if keyword_source is not None:
        st.run_config.keyword_source = keyword_source

    st.log_event(
        "paper_start",
        journal=st.paper.journal,
        add_citations=st.paper.add_citations,
        keyword_source=st.run_config.keyword_source,
    )

    # ---- 构建图（拓扑逐条对应上游 agents_graph.py） ----
    builder = StateGraph(dict)
    builder.add_node("preprocess_node", _preprocess_node)
    builder.add_node("keywords_node", _keywords_node)
    builder.add_node("abstract_node", _abstract_node)
    builder.add_node(
        "introduction_node",
        _make_section_node(
            "introduction", P.introduction_prompt, "Introduction",
            reflect_fn=P.introduction_reflection,
        ),
    )
    builder.add_node("methods_node", _make_section_node("methods", P.methods_prompt, "Methods"))
    builder.add_node("results_node", _make_section_node("results", P.results_prompt, "Results"))
    builder.add_node(
        "conclusions_node",
        _make_section_node("conclusions", P.conclusions_prompt, "Conclusions"),
    )
    builder.add_node("plots_node", _plots_node)
    builder.add_node("refine_results", _refine_results_node)

    def _version2_node(state_dict: dict) -> dict:
        """第 2 版: 润色后的 Results 落盘（论文的检查点）。"""
        info = _write_version(st, 2, state_dict.get("captions", {}))
        state_dict.setdefault("versions", []).append(info)
        print(f"[paper] 第 2 版已写出: {info['tex']}", flush=True)
        return {}

    def _version1_node(state_dict: dict) -> dict:
        """第 1 版: 首次生成并编译 LaTeX + PDF。"""
        info = _write_version(st, 1, state_dict.get("captions", {}))
        state_dict.setdefault("versions", []).append(info)
        print(f"[paper] 第 1 版已写出: {info['tex']}", flush=True)
        return {}

    def _citations_node_wrapper(state_dict: dict) -> dict:
        _citations_node(state_dict)
        info = _write_version(st, 3, state_dict.get("captions", {}))
        state_dict.setdefault("versions", []).append(info)
        print(f"[paper] 第 3 版已写出: {info['tex']}", flush=True)
        return {}

    def _skip_citations_node(state_dict: dict) -> dict:
        """未开启引用时的第 3 版检查点。

        论文的版本编号是固定的四个检查点 (v1 首版 -> v2 润色后 -> v3 引用后 ->
        v4 最终通读)。即使不添加引用，也保留 v3 作为检查点，使版本编号与论文
        描述一致。
        """
        st.log_event("citations_skipped")
        info = _write_version(st, 3, state_dict.get("captions", {}))
        state_dict.setdefault("versions", []).append(info)
        print(f"[paper] 第 3 版已写出（未添加引用）: {info['tex']}", flush=True)
        return {}

    def _finalize_node_wrapper(state_dict: dict) -> dict:
        _finalize_node(state_dict)
        info = _write_version(st, 4, state_dict.get("captions", {}))
        state_dict.setdefault("versions", []).append(info)
        print(f"[paper] 第 4 版已写出: {info['tex']}", flush=True)
        return {}

    builder.add_node("version1", _version1_node)
    builder.add_node("version2", _version2_node)
    builder.add_node("citations_node", _citations_node_wrapper)
    builder.add_node("skip_citations", _skip_citations_node)
    builder.add_node("finalize_node", _finalize_node_wrapper)

    def citation_router(state_dict: dict) -> str:
        """对应上游 ``routers.citation_router``。"""
        return "citations_node" if st.paper.add_citations else "skip_citations"

    builder.add_edge(START, "preprocess_node")
    builder.add_edge("preprocess_node", "keywords_node")
    builder.add_edge("keywords_node", "abstract_node")
    builder.add_edge("abstract_node", "introduction_node")
    builder.add_edge("introduction_node", "methods_node")
    builder.add_edge("methods_node", "results_node")
    builder.add_edge("results_node", "conclusions_node")
    builder.add_edge("conclusions_node", "plots_node")
    builder.add_edge("plots_node", "version1")
    builder.add_edge("version1", "refine_results")
    builder.add_edge("refine_results", "version2")
    builder.add_conditional_edges("version2", citation_router)
    builder.add_edge("citations_node", "finalize_node")
    builder.add_edge("skip_citations", "finalize_node")
    builder.add_edge("finalize_node", END)

    graph = builder.compile(recursion_limit=100)
    final_state = graph.invoke({"project": st, "plots": [], "captions": {}, "versions": []})

    versions = final_state.get("versions", [])
    tex_path = versions[-1]["tex"] if versions else ""
    pdf_path = versions[-1]["pdf"] if versions else None

    elapsed = round(time.time() - started, 1)
    st.dump_usage()
    st.log_event(
        "paper_done",
        versions=len(versions),
        elapsed=elapsed,
        compiled=sum(1 for v in versions if v.get("compiled")),
    )

    print("\n[paper] 完成:")
    for info in versions:
        flag = "LaTeX 编译成功" if info.get("compiled") else "LaTeX 未编译（见下）"
        print(f"  v{info['version']}: {info['tex']}  [{flag}]")
    if versions and not any(v.get("compiled") for v in versions):
        print(
            "  说明: 本机未安装 LaTeX，已用内置写出器生成可读 PDF。"
            "安装 TeX 后重跑即可得到正式排版。"
        )
    print(f"  用时 {elapsed}s", flush=True)

    return PaperResult(
        title=st.paper.Title,
        abstract=st.paper.Abstract,
        keywords=st.paper.Keywords,
        versions=versions,
        captions=final_state.get("captions", {}),
        sections={
            "introduction": st.paper.Introduction,
            "methods": st.paper.Methods,
            "results": st.paper.Results,
            "conclusions": st.paper.Conclusions,
        },
        journal=st.paper.journal,
        elapsed_seconds=elapsed,
        n_plots=len(final_state.get("plots", [])),
        latex_available=_latex_available() is not None,
        tex_path=tex_path,
        pdf_path=pdf_path,
    )

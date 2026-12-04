"""blocks：从 denario/modules/paper.py 拆出。

本文件由 tools/split_module.py 按 AST 范围搬迁生成，实现与拆分前逐字一致。
"""

from __future__ import annotations

import re

from denario.core.agents_util import call_llm, call_llm_stream, get_block_clean
from denario.core.parsing import extract_latex_block, robust_json
from denario.modules.paper.prompts import _load_keyword_list
from denario.resources import upstream_prompts as P


def _keywords_node(state: dict) -> dict:
    """关键词选择（III F 1）。"""
    st = state["project"]
    source = st.run_config.keyword_source
    n_keywords = st.run_config.n_keywords
    keywords_list = _load_keyword_list(source, st)
    st.paper.Keywords_list = "\n".join(keywords_list)
    print(f"[paper] keywords: 从 {source} 词表（{len(keywords_list)} 条）中挑选…", flush=True)

    ps = st.as_prompt_state()
    try:
        messages, _ = P.keyword_prompt(ps)
        text = call_llm(st, messages, role="keywords", label="keywords")
        extracted = extract_latex_block(text, "Keywords")
        keywords = extracted if extracted else text.strip()
    except Exception as exc:  # noqa: BLE001
        st.log_event("keywords_failed", error=str(exc)[:200])
        keywords = ""

    # 只保留确实出现在词表里的关键词（论文要求: "Only select keywords that appear
    # exactly as written in the provided list"）
    allowed = {kw.lower(): kw for kw in keywords_list}
    chosen: list[str] = []
    for raw in re.split(r"[,\n;]", keywords):
        candidate = raw.strip().strip(".").strip("`")
        if not candidate:
            continue
        if candidate.lower() in allowed:
            chosen.append(allowed[candidate.lower()])
    # 若模型没有严格照抄词表，退化为按词表顺序做包含匹配
    if not chosen and keywords:
        lowered = keywords.lower()
        for kw in keywords_list:
            if kw.lower() in lowered:
                chosen.append(kw)
    chosen = list(dict.fromkeys(chosen))[:n_keywords]

    st.paper.Keywords = ", ".join(chosen)
    st.log_event("keywords_selected", source=source, keywords=chosen)
    print(f"[paper] keywords: {st.paper.Keywords or '(none)'}", flush=True)
    return {}


def _abstract_node(state: dict) -> dict:
    """标题与摘要，含一次 self-reflection。"""
    st = state["project"]
    ps = st.as_prompt_state()
    print("[paper] abstract: 生成标题与摘要（attempt 1）…", flush=True)

    text = call_llm(st, P.abstract_prompt(ps, 1), role="writer", label="abstract")
    title, abstract = "", ""
    try:
        data = robust_json(text)
        title = str(data.get("Title", "")).strip()
        abstract = str(data.get("Abstract", "")).strip()
    except Exception:
        st.log_event("abstract_json_failed", raw=text[:300])
        title = st.idea_text.splitlines()[0][:120] if st.idea_text else "Study"
        abstract = text.strip()

    st.paper.Title = title or "Untitled"
    st.paper.Abstract = abstract
    st.log_event("abstract_v1", title=st.paper.Title, chars=len(abstract))

    # self-reflection
    try:
        reflection = call_llm(
            st, P.abstract_reflection(st.as_prompt_state()), role="writer",
            label="abstract_reflection",
        )
        block = extract_latex_block(reflection, "Abstract")
        if block:
            st.paper.Abstract = block.strip()
            st.log_event("abstract_reflected", chars=len(block))
    except Exception as exc:  # noqa: BLE001
        st.log_event("abstract_reflection_failed", error=str(exc)[:200])

    print(f"[paper] abstract: 标题 = {st.paper.Title!r}", flush=True)
    return {}


def _make_section_node(key: str, prompt_fn, block_name: str, role: str = "writer",
                       reflect_fn=None, reflect_block: str | None = None):
    """构造一个"写章节"节点（可选带 self-reflection）。"""

    def node(state: dict) -> dict:
        st = state["project"]
        print(f"[paper] {key}: 撰写中…", flush=True)
        ps = st.as_prompt_state()
        text = call_llm_stream(st, prompt_fn(ps), role=role, label=f"section::{key}")
        body = get_block_clean(st, text, block_name, role=role)
        setattr(st.paper, key.capitalize(), body)
        st.log_event("section_written", section=key, chars=len(body))

        if reflect_fn is not None:
            try:
                reflected = call_llm(
                    st, reflect_fn(st.as_prompt_state()), role=role,
                    label=f"section::{key}::reflection",
                )
                improved = get_block_clean(
                    st, reflected, reflect_block or block_name, role=role
                )
                if improved and len(improved) > 0.5 * len(body):
                    setattr(st.paper, key.capitalize(), improved)
                    st.log_event("section_reflected", section=key, chars=len(improved))
            except Exception as exc:  # noqa: BLE001
                st.log_event("section_reflection_failed", section=key, error=str(exc)[:200])
        print(f"[paper] {key}: {len(getattr(st.paper, key.capitalize()))} 字符", flush=True)
        return {}

    return node

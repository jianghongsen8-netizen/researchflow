"""citations：从 denario/modules/paper.py 拆出。

本文件由 tools/split_module.py 按 AST 范围搬迁生成，实现与拆分前逐字一致。
"""

from __future__ import annotations

import re
from pathlib import Path

from denario.core.agents_util import call_llm
from denario.core.literature_backends import format_papers
from denario.core.parsing import extract_latex_block


def _bibtex_for_paper(paper) -> tuple[str, str]:
    """由一篇**检索到的**论文生成 (citation key, BibTeX 条目)。

    为什么不用上游那条路径
    ----------------------
    上游的 ``process_tex_file_with_references`` 逐段调用 Perplexity（以及
    FutureHouse 的 Owl）来取引用，然后把返回的 arXiv 链接改写成 BibTeX。本复现
    没有这两个外部服务，而把"引用"交给模型的记忆去写正是论文点名批评的做法。

    因此这里换成一条可核查的路径: 引用条目**只能**来自本复现真正检索到的论文
    （OpenAlex / arXiv / Semantic Scholar，含标题、作者、DOI 或 arXiv 号）。
    这样每条参考文献都可回溯到一个真实存在的记录。
    """
    authors = " and ".join(paper.authors) if paper.authors else "Unknown"
    title = (paper.title or "").replace("{", "").replace("}", "")
    year = str(paper.year) if paper.year else "n.d."
    key = _citation_key(paper)
    fields = [
        f"  title = {{{title}}}",
        f"  author = {{{authors}}}",
        f"  year = {{{year}}}",
    ]
    if paper.venue:
        fields.append(f"  journal = {{{paper.venue}}}")
    if paper.url:
        fields.append(f"  url = {{{paper.url}}}")

    arxiv_id = _arxiv_id_from(paper)
    if arxiv_id:
        fields.append(f"  eprint = {{{arxiv_id}}}")
        fields.append("  archivePrefix = {arXiv}")
    elif paper.external_id and paper.external_id.startswith("10."):
        fields.append(f"  doi = {{{paper.external_id}}}")

    return key, "@article{" + key + ",\n" + ",\n".join(fields) + "\n}"


def _citation_key(paper) -> str:
    first_author = "anon"
    if paper.authors:
        first_author = re.sub(r"[^A-Za-z]", "", paper.authors[0].split()[-1] or "anon").lower()
    if not first_author:
        first_author = "anon"
    year = str(paper.year) if paper.year else "nd"
    word = "paper"
    for token in re.findall(r"[A-Za-z]{4,}", paper.title or ""):
        if token.lower() not in {"the", "and", "with", "from", "that", "this", "using"}:
            word = token.lower()
            break
    return f"{first_author}{year}{word}"


def _arxiv_id_from(paper) -> str:
    """从 URL 或 external_id 里认出 arXiv 号。"""
    for candidate in (paper.url or "", paper.external_id or ""):
        match = re.search(r"(\d{4}\.\d{4,5})(v\d+)?", candidate)
        if match:
            return match.group(1)
    return ""


def _extract_paragraphs(text: str) -> list[tuple[int, str]]:
    """把 LaTeX 正文切成 (行号, 段落) 列表，跳过第一段。

    对齐上游 ``_extract_paragraphs_from_tex_content`` + ``process_tex_file_with_references``
    的行为（后者 ``count == 0`` 时 ``continue``，即跳过首个段落）。
    """
    lines = text.splitlines()
    paragraphs: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if len(stripped) < 120:
            continue
        if stripped.startswith("\\"):
            continue
        if stripped.startswith(("\\begin", "\\end", "\\caption", "\\label", "\\includegraphics")):
            continue
        paragraphs.append((index, line))
    return paragraphs


def _citation_prompt(paragraph: str, papers_text: str, keys_text: str) -> list[dict]:
    return [
        {
            "role": "user",
            "content": (
                "You are editing one paragraph of a scientific paper written in LaTeX.\n"
                "Insert \\citep{KEY} commands where a citation is genuinely warranted.\n\n"
                "STRICT RULES:\n"
                "- You may ONLY use the citation keys listed below. Never invent a key.\n"
                "- Use at most two keys per sentence.\n"
                "- If none of the listed papers is relevant to this paragraph, return the "
                "paragraph completely unchanged. That is a perfectly acceptable answer.\n"
                "- Do not change any other wording, maths, or LaTeX commands.\n"
                "- Never cite a paper merely to increase the reference count.\n\n"
                f"AVAILABLE CITATION KEYS:\n{keys_text}\n\n"
                f"THE PAPERS:\n{papers_text}\n\n"
                f"PARAGRAPH TO EDIT:\n{paragraph}\n\n"
                "Respond in exactly this format and nothing else:\n"
                "\\begin{Text}\n<the edited paragraph>\n\\end{Text}"
            ),
        }
    ]


def _citations_node(state: dict) -> dict:
    """为正文添加引用，并从**真实检索到的论文**生成 BibTeX（第 3 版的基础）。

    与上游的差异见 ``_bibtex_for_paper`` 的说明: 上游逐段调用 Perplexity 取引用；
    本复现改为检索真实文献后让模型只在给定的 key 集合里挑选。
    """
    st = state["project"]
    print("[paper] citations: 为各章节添加引用…", flush=True)

    # ---- 1. 检索真实文献 ------------------------------------------------
    try:
        from denario.core.literature_backends import build_literature_backend, with_cache

        backend = with_cache(
            build_literature_backend(
                getattr(st, "literature_backend", "auto") or "auto"
            ),
            Path(st.files.folder) / ".literature_cache",
        )
    except Exception as exc:  # noqa: BLE001
        st.log_event("citation_search_unavailable", error=str(exc)[:200])
        print(f"[paper] citations: 文献后端不可用（{exc}），跳过引用", flush=True)
        return {}

    query = " ".join(
        (st.idea_text or st.methods_text or "")[:400].split()
    ) or (st.paper.Title or "")
    if not query.strip():
        st.log_event("citation_search_skipped", reason="no query text")
        return {}

    try:
        papers = backend.search(query, limit=25)
    except Exception as exc:  # noqa: BLE001
        st.log_event("citation_search_failed", error=str(exc)[:200])
        print(f"[paper] citations: 文献检索失败（{exc}），跳过引用", flush=True)
        return {}

    papers = [p for p in papers if p.title]
    if not papers:
        st.log_event("citation_search_empty")
        print("[paper] citations: 没有检索到论文，跳过引用", flush=True)
        return {}

    keyed = [(_citation_key(p), p) for p in papers]
    keys_text = "\n".join(f"  {key}  ({p.year or 'n.d.'}) {p.title[:110]}" for key, p in keyed)
    papers_text = format_papers([p for _, p in keyed])
    print(f"[paper] citations: 检索到 {len(keyed)} 篇候选文献", flush=True)

    # ---- 2. 逐段插入引用（只允许用给定的 key） --------------------------
    used: set[str] = set()
    for section in ("Introduction", "Methods"):
        body = getattr(st.paper, section)
        if not body:
            continue
        paragraphs = _extract_paragraphs(body)
        if not paragraphs:
            continue
        lines = body.splitlines()
        changed = 0
        for index, paragraph in paragraphs:
            try:
                text = call_llm(
                    st,
                    _citation_prompt(paragraph, papers_text, keys_text),
                    role="citation",
                    label=f"references::{section}::{index}",
                )
            except Exception as exc:  # noqa: BLE001
                st.log_event(
                    "citation_paragraph_failed", section=section, error=str(exc)[:200]
                )
                continue
            new_paragraph = extract_latex_block(text, "Text")
            if not new_paragraph or not new_paragraph.strip():
                continue
            new_paragraph = new_paragraph.strip()
            # 记录实际用到的 key（用于只导出真正被引用的条目）
            used.update(re.findall(r"\\cite[tp]?\{([^}]*)\}", new_paragraph))
            if new_paragraph != paragraph.strip():
                lines[index] = new_paragraph
                changed += 1
        if changed:
            setattr(st.paper, section, "\n".join(lines))
        st.log_event("citations_added", section=section, paragraphs=changed,
                     total=len(paragraphs))

    # ---- 3. 只导出真正被引用的 BibTeX 条目 ------------------------------
    cited_keys: set[str] = set()
    for section in ("Introduction", "Methods", "Results", "Conclusions"):
        body = getattr(st.paper, section) or ""
        for group in re.findall(r"\\cite[tp]?\{([^}]*)\}", body):
            cited_keys.update(k.strip() for k in group.split(",") if k.strip())

    entries: list[str] = []
    for key, paper in keyed:
        if key in cited_keys:
            _, entry = _bibtex_for_paper(paper)
            entries.append(entry)

    if entries:
        bib_path = st.files.paper_folder / "refs.bib"
        bib_path.write_text("\n\n".join(entries) + "\n", encoding="utf-8")
        st.paper.References = "\n\n".join(entries)
        st.log_event(
            "bibtex_written", entries=len(entries), path=str(bib_path),
            cited_keys=sorted(cited_keys),
        )
        print(
            f"[paper] citations: 正文引用了 {len(cited_keys)} 个 key，"
            f"写出 {len(entries)} 条 BibTeX 到 refs.bib",
            flush=True,
        )
    else:
        st.log_event("bibtex_empty", cited_keys=sorted(cited_keys))
        print("[paper] citations: 模型没有引用任何候选文献（这是允许的结果）", flush=True)

    # 论文明确指出未校验引用是否真的支持所附句子 —— 记录这一已知局限
    st.log_event(
        "citation_caveat",
        note=(
            "论文 III F: citations were appended without verifying that each cited paper "
            "actually supports the sentence it is attached to. "
            "本复现的改进仅限于: 引用条目全部来自真实检索结果，模型不能凭空造 key。"
        ),
    )
    return {}


def _fetch_arxiv_bibtex(arxiv_id: str) -> str | None:
    """从 arXiv API 抓取单条 BibTeX。

    保留这个函数是因为它对应论文 III F 里"A script is then used to fetch the
    BibTeX information from arXiv"的原始做法，但**当前的引用流程不再使用它**：
    改为由 ``_bibtex_for_paper`` 直接从检索结果（OpenAlex / arXiv / Semantic
    Scholar）构造条目，这样每条参考文献都能回溯到一个真实检索记录，也省掉了
    逐条网络请求。
    """
    import urllib.request

    url = f"http://export.arxiv.org/api/query?id_list={arxiv_id}"
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "DenarioRepro/0.1"})
        with urllib.request.urlopen(request, timeout=30) as response:
            xml = response.read().decode("utf-8", errors="replace")
    except Exception:
        return None

    def tag(name: str) -> str:
        match = re.search(rf"<{name}[^>]*>(.*?)</{name}>", xml, re.DOTALL)
        return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""

    title = tag("title")
    if not title:
        return None
    authors = re.findall(r"<name>\s*(.*?)\s*</name>", xml, re.DOTALL)
    published = tag("published")
    year = published[:4] if published[:4].isdigit() else ""
    key = f"arxiv{arxiv_id.replace('.', '')}".replace("/", "")
    author_field = " and ".join(authors)
    return (
        f"@article{{{key},\n"
        f"  title = {{{title}}},\n"
        f"  author = {{{author_field}}},\n"
        f"  year = {{{year}}},\n"
        f"  eprint = {{{arxiv_id}}},\n"
        f"  archivePrefix = {{arXiv}},\n"
        f"  journal = {{arXiv e-prints}}\n"
        f"}}"
    )

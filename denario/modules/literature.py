"""Literature 模块 —— 论文第 III C 节。

论文描述 (Semantic Scholar 实现):

    "First, the novelty agent is presented with the idea, the data description, and
     with titles and abstracts of papers already found. The goal of this agent is
     then to determine whether, with the given information, the paper is new, is not
     new, or whether it does not have enough information to reach a conclusion. ...
     If the novelty agent determines that it does not have enough information, then
     it can call the Semantic Scholar Agent, which can make a query using Semantic
     Scholar. ... This procedure is repeated several times up to a maximum number,
     where the module will determine that the idea is new as it has not found
     relevant papers after multiple iterations."

    "We note that in the current implementation, this file is not used by any other
     module. We do this intentionally so that a human evaluator decides whether the
     idea is truly new/original or not."

关键设计（必须保留）: ``literature.md`` **不会被下游任何模块读取**，新颖性判断
刻意留给人类。本实现遵守这一点，并在 API 返回值中显式标注。

产物: ``input_files/literature.md``；检索日志与抓到的论文记录在
``literature_output/``。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from denario.core.agents_util import call_llm
from denario.core.literature_backends import (
    Paper,
    build_literature_backend,
    format_papers,
    with_cache,
)
from denario.core.parsing import robust_json
from denario.resources import upstream_prompts as P


@dataclass
class LiteratureResult:
    """literature 模块的返回值。"""

    decision: str
    report: str
    path: str
    iterations: int
    n_papers: int
    papers: list[dict]
    backend: str
    elapsed_seconds: float
    #: 论文明确说明: 该产物不进入下游模块，仅由人类检查
    consumed_by_downstream: bool = False


def _parse_novelty_json(text: str) -> dict:
    """解析 novelty agent 的 JSON 回答（含常见畸形输出的兜底）。"""
    try:
        data = robust_json(text)
        if isinstance(data, dict):
            return data
    except Exception:
        # 模型输出不是 JSON 是常态（会夹解释文字），交给调用方走文本兜底
        pass
    # 兜底: 正则抓字段
    decision = re.search(r'"Decision"\s*:\s*"?([^",}\n]+)', text, re.IGNORECASE)
    query = re.search(r'"Query"\s*:\s*"([^"]+)"', text, re.IGNORECASE)
    reason = re.search(r'"Reason"\s*:\s*"([^"]+)"', text, re.IGNORECASE)
    return {
        "Decision": (decision.group(1).strip().lower() if decision else "query"),
        "Query": (query.group(1) if query else ""),
        "Reason": (reason.group(1) if reason else text[:500]),
    }


def run_literature(
    state,
    *,
    max_iterations: int | None = None,
    num_papers: int | None = None,
    backend: str = "auto",
    use_reflection: bool = True,
) -> LiteratureResult:
    """运行 literature 模块。

    Parameters
    ----------
    max_iterations:
        Semantic Scholar 检索循环的最大轮数（论文: "repeated several times up to
        a maximum number"）。
    num_papers:
        每次检索取回的论文数。
    backend:
        ``auto`` | ``semantic_scholar`` | ``openalex`` | ``arxiv`` | ``stub``。
    """
    started = time.time()
    state.read_input_description()
    state.read_idea()
    state.task = "literature"

    cfg = state.run_config
    max_iters = max_iterations or cfg.n_literature_iterations
    per_query = num_papers or cfg.literature_papers_per_query

    search = with_cache(
        build_literature_backend(backend, limit=per_query),
        Path(state.files.folder) / ".literature_cache",
    )
    state.log_event("literature_start", backend=backend, max_iterations=max_iters)

    all_papers: list[Paper] = []
    seen_titles: set[str] = set()
    messages_log: list[str] = []
    decision_log: list[str] = []      # 各轮代理表达的立场，用于如实呈现决策轨迹
    decision = "query"
    reason = ""
    query = ""

    state.literature = type(state.literature)(
        iteration=0,
        max_iterations=max_iters,
        papers="",
        messages="",
        num_papers=0,
    )

    for iteration in range(max_iters):
        state.literature.iteration = iteration
        state.literature.papers = format_papers(all_papers[-per_query:]) if all_papers else ""
        state.literature.messages = "\n\n".join(messages_log) if messages_log else "(none)"
        ps = state.as_prompt_state()

        print(
            f"\n[literature] 第 {iteration + 1}/{max_iters} 轮: novelty agent 判断中…",
            flush=True,
        )
        text = call_llm(state, P.novelty_prompt(ps), role="novelty", label=f"novelty::{iteration}")
        parsed = _parse_novelty_json(text)
        decision = str(parsed.get("Decision", "query")).strip().lower()
        reason = str(parsed.get("Reason", ""))
        query = str(parsed.get("Query", "")).strip()

        # 论文规则: "The decision in the first round must always be query."
        if iteration == 0 and decision != "query":
            state.log_event("novelty_forced_query", forced_from=decision)
            decision = "query"
        if decision not in {"novel", "not novel", "query"}:
            state.log_event("novelty_invalid_decision", raw=decision)
            decision = "query"

        messages_log.append(
            f"Round {iteration}\nDecision: {decision}\nReason: {reason}\nQuery: {query}"
        )
        state.log_event("novelty_decision", iteration=iteration, decision=decision, query=query)
        print(f"[literature]   决策: {decision}" + (f" (query: {query[:80]})" if query else ""),
              flush=True)

        # 只记录真正表达立场的判定（"query" 表示还要继续检索，不算立场）。
        # 用于在报告里如实呈现"各轮代理说了什么"。
        if decision in {"novel", "not novel"}:
            decision_log.append(decision)

        if decision in {"novel", "not novel"}:
            # 论文: 可选地做一次 reflection 复核
            if use_reflection and iteration > 0:
                previous = "\n".join(messages_log[:-1]) or "(none)"
                reflection = call_llm(
                    state,
                    P.novelty_reflection(iteration, reason, decision, previous),
                    role="novelty",
                    label=f"novelty_reflection::{iteration}",
                )
                try:
                    revised = str(robust_json(reflection).get("Decision", decision)).strip().lower()
                except Exception:
                    revised = decision
                if revised in {"novel", "not novel", "query"} and revised != decision:
                    state.log_event("novelty_reflected", before=decision, after=revised)
                    print(f"[literature]   reflection 覆盖: {decision} -> {revised}", flush=True)
                    decision = revised
                    if revised in {"novel", "not novel"}:
                        decision_log.append(revised)
            if decision in {"novel", "not novel"}:
                break

        # 需要更多文献: 用 novelty agent 给出的 query 去检索
        if not query:
            query = f"{state.idea_text[:200]} dataset analysis"
            state.log_event("novelty_query_fallback", query=query)
        # 先去掉过长的 query（论文提示词要求过长的 query 应更泛化）
        if len(query) > 400:
            query = query[:400]
            state.log_event("novelty_query_truncated")

        print(f"[literature]   检索: {query[:100]}", flush=True)
        try:
            found = search.search(query, limit=per_query)
        except Exception as exc:  # noqa: BLE001
            state.log_event("literature_search_failed", error=f"{type(exc).__name__}: {exc}")
            print(f"[literature]   检索失败: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
            found = []

        new = 0
        for paper in found:
            key = paper.title.lower()
            if key and key not in seen_titles:
                seen_titles.add(key)
                all_papers.append(paper)
                new += 1
        state.literature.num_papers = len(all_papers)
        state.log_event(
            "literature_search",
            iteration=iteration,
            backend=getattr(search, "last_backend", backend),
            query=query,
            found=len(found),
            new=new,
            total=len(all_papers),
        )
        print(f"[literature]   取得 {len(found)} 篇（新增 {new}，累计 {len(all_papers)}）", flush=True)

        # 论文: "If no relevant papers are found after a number of iterations, the
        # novelty agent will conclude that the idea is new."
        if not all_papers and iteration == max_iters - 1:
            decision = "novel"
            reason = (
                "经过最大轮数检索仍未找到相关论文，按论文 III C 的规则判定为 novel。"
            )
            messages_log.append(f"Round {iteration}\nDecision: novel\nReason: {reason}")
            decision_log.append("novel")
            break

    # 兜底: 循环结束仍未定论
    if decision not in {"novel", "not novel"}:
        decision = "novel"
        reason += (
            "\n（达到最大检索轮数仍未给出明确判定，按论文规则默认 novel。）"
        )
        decision_log.append("novel")

    # ---- summary agent 撰写报告 ----
    state.literature.decision = decision
    state.literature.messages = "\n\n".join(messages_log)
    state.literature.papers = format_papers(all_papers)
    print("\n[literature] summary agent 撰写报告…", flush=True)
    summary_text = call_llm(
        state,
        P.summary_literature_prompt(state.as_prompt_state()),
        role="summary",
        label="literature_summary",
    )
    from denario.core.parsing import clean_section, extract_latex_block

    report = extract_latex_block(summary_text, "SUMMARY")
    report = clean_section(report, "SUMMARY") if report else summary_text

    # 把每轮的判定如实记录下来。**这一点很重要**: novelty agent 的判断会被下一轮
    # reflection 覆盖（论文自己描述的机制），于是"最终决策"可能与各轮代理的
    # 实际结论相反。实跑出现过两种情形:
    #   1. 4 轮都是 "not novel"，最后被 reflection 直接改写成 "novel"；
    #   2. 3 轮都是 "not novel"，reflection 每轮都把它改成 "query"（要求继续检索），
    #      跑满轮数后兜底成 "novel"。
    # 两种情况下 summary 正文讲的都是"不新颖"，只有标签是 "novel"。
    # 只看标签会得出完全相反的结论，所以这里主动标出矛盾。
    decisions = [d for d in decision_log if d]
    warning = ""
    distinct = list(dict.fromkeys(decisions))
    if len(distinct) > 1:
        warning = f"**Decision trace**: {' → '.join(decisions)}\n\n"
    # 正文与标签唱反调时，无论轨迹如何都要提醒
    body_lower = (report or "").lower()
    body_says_not_novel = ("not novel" in body_lower) or ("is not novel" in body_lower)
    if decision == "novel" and body_says_not_novel:
        warning += (
            "> **警告: 标签与正文矛盾。** 上方 summary 正文的结论是**不新颖**，"
            "但最终标签被记成了 `novel`。原因是论文 III C 的机制——novelty agent 的"
            "判断会被 reflection 覆盖或改成 `query` 继续检索，跑满轮数后按规则兜底为 "
            "`novel`。**请以正文论证与检索到的论文为准**，不要只看这个标签。\n\n"
        )
    if warning:
        warning += (
            "> 按论文 III C，本模块的结论**不进入下游任何环节**，"
            "新颖性的最终判断由人类负责。\n\n"
        )

    header = (
        f"# Literature report\n\n"
        f"**Decision**: {decision}\n\n"
        f"**Iterations**: {state.literature.iteration + 1}/{max_iters}\n\n"
        f"**Papers found**: {len(all_papers)} (backend: {getattr(search, 'last_backend', backend)})\n\n"
        f"{warning}"
        f"**Note**: 按论文第 III C 节，本报告**不会**被任何下游模块自动读取；"
        f"研究新颖性的最终判断由人类负责。\n\n"
        f"---\n\n"
    )
    full_report = header + (report or "") + "\n\n---\n\n## Papers retrieved\n\n" + format_papers(all_papers)
    state.files.literature.write_text(full_report, encoding="utf-8")

    # 检索日志
    (state.files.module_output / "papers.json").write_text(
        json.dumps([p.to_dict() for p in all_papers], indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (state.files.module_output / "search_log.json").write_text(
        json.dumps(
            {
                "backend": getattr(search, "last_backend", backend),
                "iterations": state.literature.iteration + 1,
                "max_iterations": max_iters,
                "decision": decision,
                "rounds": messages_log,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    elapsed = round(time.time() - started, 1)
    state.dump_usage()
    state.log_event("literature_done", decision=decision, papers=len(all_papers), elapsed=elapsed)
    print(
        f"\n[literature] 完成: {decision}，{len(all_papers)} 篇论文，{elapsed}s\n"
        f"             已写入 {state.files.literature}",
        flush=True,
    )

    return LiteratureResult(
        decision=decision,
        report=full_report,
        path=str(state.files.literature),
        iterations=state.literature.iteration + 1,
        n_papers=len(all_papers),
        papers=[p.to_dict() for p in all_papers],
        backend=getattr(search, "last_backend", backend),
        elapsed_seconds=elapsed,
    )

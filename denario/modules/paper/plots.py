"""plots：从 denario/modules/paper.py 拆出。

本文件由 tools/split_module.py 按 AST 范围搬迁生成，实现与拆分前逐字一致。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from denario.core.agents_util import call_llm
from denario.core.parsing import extract_latex_block
from denario.resources import upstream_prompts as P


def _caption_for_image(st, image_b64: str, name: str) -> str:
    ps = st.as_prompt_state()
    messages = P.caption_prompt(ps, image_b64, name)
    text = call_llm(st, messages, role="caption", label=f"caption::{name}")
    block = extract_latex_block(text, "Caption")
    return (block or text).strip()


def _plots_node(state: dict) -> dict:
    """为所有图生成 caption，并在 Results 章节中以七张为一批插入图片。"""
    import base64

    st = state["project"]
    plots: list[Path] = state.get("plots", [])
    if not plots:
        print("[paper] plots: 没有图，跳过", flush=True)
        st.log_event("plots_skipped", reason="no plots")
        return {"captions": {}}

    captions: dict[str, str] = {}
    print(f"[paper] plots: 为 {len(plots)} 张图生成 caption…", flush=True)
    for plot in plots:
        try:
            b64 = base64.b64encode(plot.read_bytes()).decode("ascii")
            caption = _caption_for_image(st, b64, plot.name)
        except Exception as exc:  # noqa: BLE001
            st.log_event("caption_failed", plot=plot.name, error=str(exc)[:200])
            caption = f"Figure showing {plot.stem.replace('_', ' ')}."
        captions[plot.name] = caption
        st.log_event("caption_written", plot=plot.name, chars=len(caption))
    print(f"[paper] plots: 已生成 {len(captions)} 个 caption", flush=True)

    # 以 batches of seven 插入
    batch_size = st.run_config.figure_batch_size
    results = st.paper.Results
    names = list(captions)
    for start in range(0, len(names), batch_size):
        batch = names[start : start + batch_size]
        images_dict = {
            name: {
                "name": name,
                "caption": captions[name],
                "path": f"../input_files/plots/{name}",
            }
            for name in batch
        }
        print(
            f"[paper] plots: 插入第 {start // batch_size + 1} 批 "
            f"({len(batch)} 张, 论文的 batches of seven)…",
            flush=True,
        )
        ps = st.as_prompt_state()
        ps["paper"]["Results"] = results
        text = call_llm(
            st,
            P.plot_prompt(ps, json.dumps(images_dict, ensure_ascii=False, indent=1)),
            role="writer",
            label=f"insert_plots::{start // batch_size + 1}",
        )
        new_results = extract_latex_block(text, "Section")
        if new_results and new_results.strip():
            results = new_results.strip()
        else:
            st.log_event("plot_insertion_failed", batch=start // batch_size + 1)

    # 兜底: 若模型没有把某张图放进正文，按 {FIG:name} 占位符补上。
    # 注意判据是"正文里有没有引用到这张图"，而不是"名字有没有出现过"——后者会
    # 在图名恰好出现在文字叙述里时误判为已插入，从而静默丢掉插图。
    def _already_referenced(name: str, text: str) -> bool:
        return (
            "includegraphics" in text
            and (name in text or Path(name).stem in text)
        )

    missing = [name for name in captions if not _already_referenced(name, results)]
    if missing:
        st.log_event("plots_missing_from_text", missing=missing)
        placeholders = "\n".join(f"{{{{FIG:{name}}}}}" for name in missing)
        results = results.rstrip() + "\n\n" + placeholders + "\n"

    # 把 {FIG:name} 占位符替换成真正的 LaTeX figure 环境。
    # 这样可以完全控制 LaTeX 的正确性，避免模型生成的浮动体语法出错。
    def _replace(match: re.Match) -> str:
        name = match.group(1).strip()
        caption = captions.get(name, f"Figure {name}.")
        label = "fig:" + re.sub(r"[^A-Za-z0-9]+", "_", Path(name).stem)
        caption = re.sub(r"\s+", " ", caption).strip()
        caption = re.sub(r"[\r\n]+", " ", caption)
        return (
            "\\begin{figure}[htbp]\n"
            "  \\centering\n"
            f"  \\includegraphics[width=0.48\\textwidth]{{../input_files/plots/{name}}}\n"
            f"  \\caption{{{caption}}}\n"
            f"  \\label{{{label}}}\n"
            "\\end{figure}"
        )

    results, n_replaced = re.subn(r"\{\{FIG:([^}]+)\}\}", _replace, results)
    st.paper.Results = results

    # 最终的诚实判据: Results 正文里到底引用了多少张图。
    # （replaced 只统计"由本函数补进去的"张数，模型自己写进去的不计入，
    #   因此不能拿它当"插了几张图"来报告。）
    n_included = sum(1 for name in captions if _already_referenced(name, results))
    n_figure_envs = results.count("\\begin{figure}")
    st.log_event(
        "plots_inserted",
        replaced=n_replaced,
        n_captions=len(captions),
        n_included=n_included,
        n_figure_envs=n_figure_envs,
    )
    print(
        f"[paper] plots: Results 中引用了 {n_included}/{len(captions)} 张图"
        f"（其中 {n_replaced} 张由代码补入），共 {n_figure_envs} 个 figure 环境",
        flush=True,
    )
    if n_included < len(captions):
        missing_final = [n for n in captions if not _already_referenced(n, results)]
        st.log_event("plots_still_missing", missing=missing_final)
        print(
            f"[paper] plots: 警告: 仍有 {len(missing_final)} 张图未进入正文: {missing_final}",
            flush=True,
        )
    return {"captions": captions}


def _refine_results_node(state: dict) -> dict:
    """润色 Results 使其与图连贯 —— 产出第 2 版。"""
    st = state["project"]
    print("[paper] refine_results: 润色 Results 章节…", flush=True)
    ps = st.as_prompt_state()
    text = call_llm(st, P.refine_results_prompt(ps), role="writer", label="refine_results")
    refined = extract_latex_block(text, "Results")

    if refined and refined.strip():
        # 保住图片: 若润色后的文本丢掉了某些 figure 环境，补回来
        original_figures = re.findall(r"\\begin\{figure\}.*?\\end\{figure\}", st.paper.Results, re.DOTALL)
        kept = [f for f in original_figures if f in refined]
        lost = [f for f in original_figures if f not in refined]
        if lost:
            st.log_event("refine_lost_figures", n_lost=len(lost))
            # 论文要求: "Do not remove any figures. All figures must remain in the section"
            refined = refined.rstrip() + "\n\n" + "\n\n".join(lost) + "\n"
        st.paper.Results = refined.strip()
        st.log_event("results_refined", chars=len(refined), figures_kept=len(kept))
    else:
        st.log_event("refine_results_failed")
    return {}

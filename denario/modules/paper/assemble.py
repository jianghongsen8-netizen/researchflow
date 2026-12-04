"""assemble：从 denario/modules/paper.py 拆出。

本文件由 tools/split_module.py 按 AST 范围搬迁生成，实现与拆分前逐字一致。
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from denario.core.agents_util import call_llm
from denario.core.parsing import extract_latex_block
from denario.resources import upstream_prompts as P


def _preprocess_node(state: dict) -> dict:
    """读取输入文件、统计图数量、识别并去除重复的图。"""
    st = state["project"]
    print("[paper] preprocess: 读取输入文件…", flush=True)

    st.read_input_description()
    st.read_idea()
    st.read_methods()
    st.read_results()

    # 收集图
    plots = st.list_plots()
    duplicates: list[str] = []
    unique: list[Path] = []
    seen: dict[str, Path] = {}
    for plot in plots:
        digest = hashlib.sha1(plot.read_bytes()).hexdigest()
        if digest in seen:
            duplicates.append(f"{plot.name} == {seen[digest].name}")
            continue
        seen[digest] = plot
        unique.append(plot)

    if duplicates:
        # 去掉重复的图（论文: "identifying and removing repeating plots"）
        quarantine = st.files.module_output / "duplicate_plots"
        quarantine.mkdir(parents=True, exist_ok=True)
        moved = []
        for plot in plots:
            if plot not in unique:
                target = quarantine / plot.name
                try:
                    shutil.move(str(plot), str(target))
                    moved.append(plot.name)
                except OSError:
                    # 单张图搬不动不该让整篇论文失败；没搬成的图不在 moved 里
                    pass
        st.log_event("duplicate_plots_removed", duplicates=duplicates, moved=moved)
        print(f"[paper] preprocess: 移除 {len(moved)} 张重复的图", flush=True)

    st.log_event("paper_preprocess", n_plots=len(unique), n_duplicates=len(duplicates))
    print(f"[paper] preprocess: {len(unique)} 张唯一的图", flush=True)

    # 附带文献报告（论文: 用户可提供更多文件）
    extra_files = {}
    if st.files.literature.is_file():
        extra_files["literature"] = st.files.literature.read_text(encoding="utf-8")
    other = st.files.folder / "input_files"
    for extra in sorted(other.glob("*.md")):
        if extra.name not in {
            "data_description.md",
            "idea.md",
            "methods.md",
            "results.md",
            "literature.md",
        }:
            extra_files[extra.stem] = extra.read_text(encoding="utf-8")

    return {
        "plots": unique,
        "captions": {},
        "extra_files": extra_files,
        "versions": [],
        "preprocess_done": True,
    }


def _finalize_node(state: dict) -> dict:
    """最后一遍通读: 提升清晰度并修 LaTeX 错误。"""
    st = state["project"]
    print("[paper] finalize: 最后通读与 LaTeX 修缮…", flush=True)
    for section in ("Introduction", "Methods", "Results", "Conclusions"):
        body = getattr(st.paper, section)
        if not body:
            continue
        try:
            text = call_llm(st, P.LaTeX_prompt(body), role="writer", label=f"latex_fix::{section}")
            fixed = extract_latex_block(text, "Text")
            if fixed and fixed.strip():
                setattr(st.paper, section, fixed.strip())
                st.log_event("latex_fixed", section=section)
        except Exception as exc:  # noqa: BLE001
            st.log_event("latex_fix_failed", section=section, error=str(exc)[:200])
    return {}

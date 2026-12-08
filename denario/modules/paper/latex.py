"""latex：从 denario/modules/paper.py 拆出。

本文件由 tools/split_module.py 按 AST 范围搬迁生成，实现与拆分前逐字一致。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from denario.core.journal import (
    copy_journal_assets,
    get_preset,
    render_document,
)
from denario.core.paths import repo_path
from denario.resources.upstream_prompts import RESOURCES_DIR


def _write_temp_latex(state, body: str, preset) -> None:
    """对应上游 ``temp_file`` 的 write 分支。"""
    layout = f"[{preset.layout}]" if preset.layout else ""
    text = (
        f"\\documentclass{layout}{{{preset.article}}}\n\n"
        "\\usepackage{amsmath}\n\\usepackage{multirow}\n\\usepackage{natbib}\n"
        f"\\usepackage{{graphicx}} \n{preset.usepackage}\n\n"
        "\\begin{document}\n\n"
        f"{body}\n\n"
        "\\end{document}\n"
    )
    state.files.module_output.joinpath("temp.tex").write_text(text, encoding="utf-8")


def _assemble_body(st, captions: dict[str, str]) -> str:
    """拼出论文正文（四个章节）。

    **注意**: 这里**不**追加 ``\\bibliography{refs}``。参考文献那一行由
    ``journal.render_document`` 统一输出，因为不同期刊的写法不一样
    （revtex4-2 的标题块位置也不同）。早先这里也加了一次，导致
    ``paper_v3/v4.tex`` 里出现了**两个** ``\\bibliography{refs}``——
    对 BibTeX 来说是重复的 ``\\bibdata``，属于真实缺陷。
    """
    parts: list[str] = [
        "\\section{Introduction}",
        st.paper.Introduction,
        "\\section{Methods}",
        st.paper.Methods,
        "\\section{Results}",
        st.paper.Results,
        "\\section{Conclusions}",
        st.paper.Conclusions,
    ]
    return "\n\n".join(p for p in parts if p is not None)


def _latex_available() -> str | None:
    """找出可用的 LaTeX 引擎。

    除了 ``PATH``，还会找本仓库自带的 ``tools/bin/tectonic.exe``（见 README）。
    这样把 Tectonic 放进来就能用，不必改系统 PATH。
    """
    for candidate in ("pdflatex", "xelatex", "tectonic", "latexmk"):
        found = shutil.which(candidate)
        if found:
            return found
    # 仓库自带。用 find_repo_root() 而不是 parents[N]——本文件从
    # denario/modules/paper.py 拆出来之后深了一层，parents[2] 就指到了
    # denario/ 而不是仓库根，于是这里的查找静默失败（找不到自带引擎），
    # 而所有测试都没抓到。向上找 pyproject.toml 就不会再有这个问题。
    #
    # **只在 Windows 上认它**：这个自带的是 ``tectonic.exe``，是 Windows
    # 可执行文件。不加这道判断的话，Linux/macOS 上"系统没装引擎"会被
    # 误判成"有引擎"——返回一个执行不了的路径，随后 ``subprocess.run``
    # 抛 ``PermissionError: [Errno 13]``。那比"报告没有引擎"更糟：
    # 调用方拿不到 ``latex_unavailable`` 事件，只会拿到一个含糊的崩溃。
    # 即使补上 +x 位也没用，PE 文件在 POSIX 上本来就执行不了（需要 wine）。
    if os.name != "nt":
        return None
    bundled = repo_path("tools", "bin", "tectonic.exe")
    if bundled is not None and bundled.is_file():
        return str(bundled)
    return None


def _compile_latex(st, tex_path: Path) -> dict:
    """编译 LaTeX。返回 {ok, engine, log, pdf}。"""
    engine = _latex_available()
    if engine is None:
        st.log_event("latex_unavailable", tex=str(tex_path))
        return {"ok": False, "engine": None, "log": "本机没有 LaTeX 工具链", "pdf": None}

    is_tectonic = "tectonic" in Path(engine).name.lower()

    if is_tectonic:
        # Tectonic 有自己的参数集，**不接受** ``-interaction=nonstopmode``；
        # 它自己就是 nonstop 的，并且会自动跑够遍数（含 BibTeX）。
        # 首次运行要联网抓宏包（revtex4-2、natbib 等），所以超时给得很宽。
        args = [engine, "--keep-logs", "--print", tex_path.name]
        timeout = 1800
        # Tectonic 默认往 %LOCALAPPDATA% 写缓存，在受限沙箱里会被拒绝
        # （os error 5），于是直接 panic。指到工作区内的目录即可。
        env = dict(os.environ)
        cache_dir = repo_path(".tectonic-cache")
        if cache_dir is not None:
            env.setdefault("TECTONIC_CACHE_DIR", str(cache_dir))
    elif engine.endswith("latexmk"):
        args = [engine, "-pdf", "-interaction=nonstopmode", tex_path.name]
        timeout = 300
        env = None
    else:
        args = [engine, "-interaction=nonstopmode", "-halt-on-error", tex_path.name]
        timeout = 300
        env = None

    try:
        completed = subprocess.run(
            args,
            cwd=str(tex_path.parent),
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except subprocess.TimeoutExpired:
        st.log_event("latex_timeout", engine=engine, seconds=timeout)
        return {
            "ok": False,
            "engine": engine,
            "log": f"编译超时（{timeout}s）。若是 Tectonic 首次运行，"
                   f"多半是在联网抓宏包，重跑一次通常会快很多。",
            "pdf": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "engine": engine, "log": f"{type(exc).__name__}: {exc}", "pdf": None}

    log = (completed.stdout or "") + "\n" + (completed.stderr or "")
    st.files.module_output.joinpath("latex_log.txt").write_text(log, encoding="utf-8")
    st.files.module_output.joinpath("latex_err.txt").write_text(
        _extract_latex_errors(log), encoding="utf-8"
    )
    pdf = tex_path.with_suffix(".pdf")
    ok = completed.returncode == 0 and pdf.is_file()
    st.log_event(
        "latex_compile",
        engine=Path(engine).name,
        ok=ok,
        returncode=completed.returncode,
    )
    return {"ok": ok, "engine": engine, "log": log[-4000:], "pdf": str(pdf) if ok else None}


def _extract_latex_errors(log: str) -> str:
    lines = log.splitlines()
    errors = [line for line in lines if line.startswith("!") or "Error" in line]
    return "\n".join(errors[:80]) or "(no obvious errors)"


def _write_version(st, version: int, captions: dict[str, str]) -> dict:
    """写出第 ``version`` 版论文（.tex + .pdf）。"""
    preset = get_preset(st.paper.journal)
    paper_dir = st.files.paper_folder
    paper_dir.mkdir(parents=True, exist_ok=True)
    copied = copy_journal_assets(preset, RESOURCES_DIR, paper_dir)

    body = _assemble_body(st, captions)
    tex = render_document(
        preset,
        body,
        title=st.paper.Title,
        authors="Denario multi-agent system",
        affiliation="Generated by the Denario reproduction (PRX Intelligence 1, 021001)",
        abstract=st.paper.Abstract,
        keywords=st.paper.Keywords,
    )
    tex_path = paper_dir / f"paper_v{version}.tex"
    tex_path.write_text(tex, encoding="utf-8")
    st.log_event("paper_version_written", version=version, tex=str(tex_path), assets=copied)

    compile_result = _compile_latex(st, tex_path)

    if not compile_result["ok"]:
        # 无 LaTeX（或编译失败）: 用内置写出器产出可读 PDF，保证 review 模块可用
        from denario.core.pdf import paper_to_pdf_blocks, write_pdf

        blocks = paper_to_pdf_blocks(
            title=st.paper.Title,
            abstract=st.paper.Abstract,
            sections={
                "introduction": st.paper.Introduction,
                "methods": st.paper.Methods,
                "results": st.paper.Results,
                "conclusions": st.paper.Conclusions,
            },
            captions=captions,
            journal=st.paper.journal,
            keywords=st.paper.Keywords,
        )
        fallback = paper_dir / f"paper_v{version}.pdf"
        write_pdf(blocks, fallback, title=st.paper.Title)
        st.log_event(
            "paper_pdf_fallback",
            version=version,
            reason="latex unavailable or failed",
            pdf=str(fallback),
        )
        compile_result["pdf"] = str(fallback)
        compile_result["fallback"] = True

    return {
        "version": version,
        "tex": str(tex_path),
        "pdf": compile_result["pdf"],
        "compiled": bool(compile_result.get("ok")),
        "engine": compile_result.get("engine"),
        "assets": copied,
    }

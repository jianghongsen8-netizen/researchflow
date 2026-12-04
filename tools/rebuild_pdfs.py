"""重新编译 ``paper_v*.pdf``，不必重跑 paper 模块（那要花很多 LLM token）。

默认走**真实 LaTeX 引擎**（优先仓库自带的 Tectonic）；这也正是论文模块的做法。
只有在显式要求 ``--engine fallback``、或者确实找不到任何引擎时，才退回
``denario/core/pdf.py`` 的零依赖降级写出器。

用法::

    # 重新编译（推荐）
    python tools/rebuild_pdfs.py --project examples/demo_oscillator

    # 只想看看降级 PDF 长什么样
    python tools/rebuild_pdfs.py --project examples/demo_oscillator --engine fallback

**历史教训**: 这个脚本最初只会生成降级 PDF，而且不打印任何警示。直接跑一次就会
把 1.9 MB 的正式 revtex 排版悄悄覆盖成 27 KB 的简化版——产物看起来"还在"，
其实已经退化了。所以现在默认走真实引擎，并在降级时明确提示。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from denario.core.pdf import paper_to_pdf_blocks, write_pdf  # noqa: E402
from denario.core.journal import DEFAULT_JOURNAL  # noqa: E402


def _extract(tex: str, command: str) -> str:
    """取出 ``\\command{...}`` 的内容（支持嵌套一层花括号）。"""
    match = re.search(
        r"\\" + command + r"\*?\{((?:[^{}]|\{[^{}]*\})*)\}", tex, re.DOTALL
    )
    return match.group(1).strip() if match else ""


def _sections_from_tex(tex: str) -> dict[str, str]:
    """按 section 标题切分正文，返回 {introduction/methods/results/conclusions: 文本}。"""
    parts = re.split(r"\\section\*?\{([^{}]*)\}", tex)
    sections: dict[str, str] = {}
    # parts = [前言, 标题1, 正文1, 标题2, 正文2, ...]
    for i in range(1, len(parts) - 1, 2):
        title = parts[i].strip().lower()
        body = parts[i + 1]
        for key in ("introduction", "methods", "results", "conclusions", "discussion"):
            if title.startswith(key):
                sections["conclusions" if key == "discussion" else key] = body
    return sections


def _captions_from_tex(tex: str) -> dict[str, str]:
    """从 ``\\includegraphics{...}`` 与随后的 ``\\caption{...}`` 配对取出图注。"""
    captions: dict[str, str] = {}
    for match in re.finditer(
        r"\\includegraphics(?:\[[^\]]*\])?\{([^{}]*)\}.*?\\caption\{((?:[^{}]|\{[^{}]*\})*)\}",
        tex,
        re.DOTALL,
    ):
        name = Path(match.group(1).strip()).name
        captions[name] = match.group(2).strip()
    return captions


def _find_engine() -> str | None:
    """找 LaTeX 引擎。优先仓库自带的 Tectonic（与 paper 模块一致）。"""
    bundled = ROOT / "tools" / "bin" / "tectonic.exe"
    if bundled.is_file():
        return str(bundled)
    for candidate in ("tectonic", "pdflatex", "xelatex", "latexmk"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _compile_with_engine(engine: str, tex_path: Path, paper_dir: Path) -> bool:
    """用真实引擎编译 ``tex_path``。返回是否成功。"""
    is_tectonic = "tectonic" in Path(engine).name.lower()

    if is_tectonic:
        args = [engine, "--keep-logs", "--print", tex_path.name]
        timeout = 1800
        # Tectonic 默认往 %LOCALAPPDATA% 写缓存，在受限环境里会被拒绝（os error 5）。
        # 指到工作区内的目录，和 paper 模块保持同一份缓存。
        env = dict(os.environ)
        env.setdefault("TECTONIC_CACHE_DIR", str(ROOT / ".tectonic-cache"))
    elif Path(engine).name.lower().startswith("latexmk"):
        args = [engine, "-pdf", "-interaction=nonstopmode", tex_path.name]
        timeout = 600
        env = None
    else:
        args = [engine, "-interaction=nonstopmode", "-halt-on-error", tex_path.name]
        timeout = 600
        env = None

    try:
        result = subprocess.run(
            args,
            cwd=str(paper_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        print(f"    [失败] 编译超时（{timeout}s）")
        return False
    except OSError as exc:
        print(f"    [失败] 无法启动引擎: {exc}")
        return False

    pdf = tex_path.with_suffix(".pdf")
    if pdf.is_file() and pdf.stat().st_size > 10_000:
        return True
    tail = (result.stderr or result.stdout or "")[-400:]
    print(f"    [失败] 未产出有效 PDF。日志尾部:\n      {tail.strip()}")
    return False


def rebuild(project: Path, engine_choice: str = "auto") -> int:
    paper_dir = project / "paper"
    tex_files = sorted(paper_dir.glob("paper_v*.tex"))
    if not tex_files:
        print(f"错误: {paper_dir} 下没有 paper_v*.tex")
        return 1

    engine = None if engine_choice == "fallback" else _find_engine()
    if engine_choice == "fallback":
        print("模式: 降级写出器（--engine fallback）")
        print("  注意: 这**不是**正式排版，会覆盖已有的正式 PDF。")
    elif engine:
        print(f"模式: LaTeX 引擎 {engine}")
    else:
        print("模式: 降级写出器（找不到任何 LaTeX 引擎）")

    failures = 0
    for tex_file in tex_files:
        if engine:
            before = tex_file.with_suffix(".pdf")
            old_size = before.stat().st_size if before.is_file() else 0
            print(f"  {tex_file.name} …")
            if _compile_with_engine(engine, tex_file, paper_dir):
                new_size = before.stat().st_size if before.is_file() else 0
                print(f"    [成功] {new_size:,} 字节（原 {old_size:,}）")
                continue
            failures += 1
            print("    回退到降级写出器")
            engine_for_this = None
        else:
            engine_for_this = None

        if engine_for_this is None:
            tex = tex_file.read_text(encoding="utf-8")
            blocks = paper_to_pdf_blocks(
                title=_extract(tex, "title") or tex_file.stem,
                abstract=_extract(tex, "abstract"),
                sections=_sections_from_tex(tex),
                captions=_captions_from_tex(tex),
                journal=DEFAULT_JOURNAL.value,
                keywords=_extract(tex, "keywords"),
            )
            pdf_path = tex_file.with_suffix(".pdf")
            write_pdf(blocks, pdf_path, title=_extract(tex, "title") or tex_file.stem)
            print(f"  {pdf_path.name}: {pdf_path.stat().st_size:,} 字节（降级）, "
                  f"{len(blocks)} 个文本块")

    return 1 if failures and failures == len(tex_files) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="重新编译 paper_v*.pdf")
    parser.add_argument(
        "--project", default=str(ROOT / "examples" / "demo_oscillator")
    )
    parser.add_argument(
        "--engine",
        choices=["auto", "fallback"],
        default="auto",
        help="auto=用 LaTeX 引擎（默认）；fallback=用零依赖降级写出器",
    )
    args = parser.parse_args()
    project = Path(args.project).resolve()
    print(f"重新编译 {project / 'paper'} 下的 PDF…")
    return rebuild(project, args.engine)


if __name__ == "__main__":
    raise SystemExit(main())

"""看一眼地下水那轮跑出来的论文长什么样。

这个脚本是**诊断用**的，不进测试套件。它只读产物，不跑任何模型。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PROJ = Path(sys.argv[1] if len(sys.argv) > 1 else "web_projects/潮汐效应")


def main() -> int:
    if not PROJ.is_dir():
        print(f"找不到项目目录 {PROJ}")
        return 1

    texs = sorted((PROJ / "paper").glob("paper_v*.tex"))
    if not texs:
        print("还没有论文")
        return 1

    tex_path = texs[-1]
    tex = tex_path.read_text(encoding="utf-8")

    n_fig = len(re.findall(r"\\includegraphics", tex))
    n_cite = len(re.findall(r"\\cite", tex))
    print(f"{tex_path.name}: {len(tex):,} 字符")
    print(f"  嵌入图 {n_fig} 处")
    print(f"  引用命令 {n_cite} 处")

    bib = PROJ / "paper" / "refs.bib"
    if bib.is_file():
        n_entries = len(re.findall(r"^@", bib.read_text(encoding="utf-8"), re.M))
        print(f"  refs.bib: {bib.stat().st_size:,} bytes, {n_entries} 条文献")

    pdf = tex_path.with_suffix(".pdf")
    if pdf.is_file():
        print(f"  PDF: {pdf.stat().st_size:,} bytes")

    # 正文章节字数
    print()
    print("章节字数:")
    for m in re.finditer(r"\\section\*?\{([^}]{1,60})\}", tex):
        start = m.end()
        nxt = re.search(r"\\section\*?\{", tex[start:])
        body = tex[start: start + (nxt.start() if nxt else len(tex) - start)]
        body = re.sub(r"\\[a-zA-Z]+\*?(\[[^\]]*\])?(\{[^}]*\})?", " ", body)
        print(f"  {m.group(1)[:44]:<46} {len(body.strip()):>6} 字符")

    m = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", tex, re.S)
    if m:
        print()
        print("摘要:")
        print("  " + re.sub(r"\s+", " ", m.group(1)).strip()[:600])

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

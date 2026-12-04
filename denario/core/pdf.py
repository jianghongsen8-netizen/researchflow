"""最小纯 Python PDF 生成器。

论文的 paper 模块输出 ``.tex`` + ``.bib`` + ``.pdf``，而 review 模块需要把
PDF 逐页转成 PNG 交给多模态智能体。本机没有 LaTeX（``pdflatex``/``tectonic``
均不存在），因此这里提供两个能力:

1. 若本机有 LaTeX 工具链，正常编译 ``.tex``（见 ``denario/modules/paper.py``）；
2. 否则用一个**不依赖任何第三方库**的 PDF 写出器，把论文正文渲染成可读的
   分页 PDF，使 review 模块仍然可以工作。

该写出器使用 PDF 的 14 个标准字体（Helvetica），因此无需嵌入字体。
"""

from __future__ import annotations

import re
import textwrap
import zlib
from pathlib import Path

from denario.core.journal import DEFAULT_JOURNAL

PAGE_WIDTH = 595.28  # A4 pt
PAGE_HEIGHT = 841.89
MARGIN_X = 56.0
MARGIN_TOP = 56.0
MARGIN_BOTTOM = 56.0
FONT_SIZE = 10.0
LINE_HEIGHT = 14.0
MAX_CHARS = 95


def _escape_pdf_text(text: str) -> str:
    out = []
    for char in text:
        if char in "()\\":
            out.append("\\" + char)
        elif ord(char) < 32 or ord(char) > 126:
            out.append("?")
        else:
            out.append(char)
    return "".join(out)


def _wrap(line: str, width: int = MAX_CHARS) -> list[str]:
    if not line:
        return [""]
    if line.startswith("  "):  # 保持缩进
        indent = line[: len(line) - len(line.lstrip())]
        return [indent + part for part in textwrap.wrap(line.strip(), width - len(indent))] or [""]
    return textwrap.wrap(line, width) or [""]


class _Page:
    def __init__(self) -> None:
        self.lines: list[tuple[str, float]] = []  # (text, font_size)

    def add(self, text: str, size: float = FONT_SIZE) -> None:
        self.lines.append((text, size))


def _paginate(blocks: list[tuple[str, float]]) -> list[_Page]:
    pages: list[_Page] = []
    page = _Page()
    y = PAGE_HEIGHT - MARGIN_TOP

    for text, size in blocks:
        for line in _wrap(text, int(MAX_CHARS * (FONT_SIZE / size)) if size else MAX_CHARS):
            height = LINE_HEIGHT * (size / FONT_SIZE)
            if y - height < MARGIN_BOTTOM:
                pages.append(page)
                page = _Page()
                y = PAGE_HEIGHT - MARGIN_TOP
            page.add(line, size)
            y -= height
    pages.append(page)
    return pages


def _content_stream(page: _Page) -> bytes:
    parts = ["BT", f"/F1 {FONT_SIZE} Tf", f"{LINE_HEIGHT} TL"]
    y = PAGE_HEIGHT - MARGIN_TOP
    first = True
    for text, size in page.lines:
        if first:
            parts.append(f"1 0 0 1 {MARGIN_X:.2f} {y:.2f} Tm")
            parts.append(f"/F1 {size:.2f} Tf")
            first = False
        else:
            parts.append(f"/F1 {size:.2f} Tf")
        parts.append(f"({_escape_pdf_text(text)}) Tj")
        parts.append(f"0 -{LINE_HEIGHT * (size / FONT_SIZE):.2f} Td")
    parts.append("ET")
    return "\n".join(parts).encode("latin-1", "replace")


def write_pdf(blocks: list[tuple[str, float]], output_path: str | Path, *,
              title: str = "") -> Path:
    """把 (文本, 字号) 序列写成 PDF。"""
    pages = _paginate(blocks)
    objects: list[bytes] = []

    def add(obj: bytes) -> int:
        objects.append(obj)
        return len(objects)

    # 占位: 1=Catalogue, 2=Pages, 3=Font
    objects.append(b"")  # 1
    objects.append(b"")  # 2
    font_id = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")

    page_ids: list[int] = []
    for page in pages:
        stream = _content_stream(page)
        compressed = zlib.compress(stream)
        content_id = add(
            b"<< /Length " + str(len(compressed)).encode() + b" /Filter /FlateDecode >>\nstream\n"
            + compressed + b"\nendstream"
        )
        page_id = add(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_WIDTH:.2f} {PAGE_HEIGHT:.2f}] "
                f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>"
            ).encode()
        )
        page_ids.append(page_id)

    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[1] = f"<< /Type /Pages /Count {len(page_ids)} /Kids [{kids}] >>".encode()

    info_id = add(
        ("<< /Title (" + _escape_pdf_text(title) + ") /Producer (Denario reproduction) >>").encode(
            "latin-1", "replace"
        )
    )
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"

    # 组装
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"

    xref_offset = len(out)
    count = len(objects) + 1
    out += f"xref\n0 {count}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {count} /Root 1 0 R /Info {info_id} 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n"
    ).encode()

    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))
    return path


# --------------------------------------------------------------------------
# LaTeX -> 纯文本（供无 LaTeX 环境时生成 PDF）
# --------------------------------------------------------------------------

_SECTION_LABELS = {
    "abstract": "Abstract",
    "introduction": "1. Introduction",
    "methods": "2. Methods",
    "results": "3. Results",
    "conclusions": "4. Conclusions",
    "keywords": "Keywords",
}

_LATEX_SIMPLIFY = [
    (r"\\textbf\{([^{}]*)\}", r"\1"),
    (r"\\textit\{([^{}]*)\}", r"\1"),
    (r"\\emph\{([^{}]*)\}", r"\1"),
    (r"\\mathrm\{([^{}]*)\}", r"\1"),
    (r"\\mathbf\{([^{}]*)\}", r"\1"),
    (r"\\text\{([^{}]*)\}", r"\1"),
    (r"\\ensuremath\{\\_\}", "_"),
    (r"\\_", "_"),
    (r"\\%", "%"),
    (r"\\&", "&"),
    (r"\\#", "#"),
    (r"\\citep\{[^{}]*\}", "[ref]"),
    (r"\\citet\{[^{}]*\}", "[ref]"),
    (r"\\cite\{[^{}]*\}", "[ref]"),
    (r"\\ref\{[^{}]*\}", "Fig."),
    (r"\\eqref\{[^{}]*\}", "Eq."),
    (r"\\label\{[^{}]*\}", ""),
    (r"\\\(|\\\)", ""),
    (r"\$([^$]*)\$", r"\1"),
    (r"\\begin\{[^{}]*\}(\[[^\]]*\])?", ""),
    (r"\\end\{[^{}]*\}", ""),
    (r"\\item\s*", "  • "),
    (r"\\[a-zA-Z]+\*?(\[[^\]]*\])?(\{[^{}]*\})?", ""),
]


def latex_to_plain(text: str) -> str:
    """把一段 LaTeX 大致转成可读纯文本。

    这份转换器是**给无 LaTeX 环境下的降级 PDF 用的**，因此刻意把浮动体
    （figure/table）整体去掉，而不是把里面的命令原样留下来。原因是一份真实评审
    报告的反馈: 旧实现只剥离 ``\\begin{figure}`` 命令本身，于是
    ``\\includegraphics``、``[lcc]`` 这类列格式说明和 ``Fig.~\\ref{}`` 都留在了
    正文里，读起来像排版事故。
    """
    out = text or ""

    # 浮动体整体移除（图片与表格在降级 PDF 里另以 caption 小节呈现）
    out = re.sub(
        r"\\begin\{(figure\*?|table\*?)\}.*?\\end\{\1\}", "", out, flags=re.DOTALL
    )
    out = re.sub(r"\\includegraphics(\[[^\]]*\])?\{[^{}]*\}", "", out)

    # 表格列格式说明（例如 \begin{tabular}[lcc] 里的 [lcc] 会被剥离命令后留下）
    out = re.sub(r"\\begin\{tabular\}(\{[^{}]*\}|\[[^\]]*\])?", "", out)
    out = re.sub(r"\\end\{tabular\}", "", out)
    out = re.sub(r"^\s*\[[lcrp|@\s{}]*\]\s*$", "", out, flags=re.MULTILINE)

    # 处理分节命令，保留标题
    out = re.sub(r"\\section\*?\{([^{}]*)\}", r"\n\n\1\n", out)
    out = re.sub(r"\\subsection\*?\{([^{}]*)\}", r"\n\n\1\n", out)
    out = re.sub(r"\\subsubsection\*?\{([^{}]*)\}", r"\n\n\1\n", out)
    for pattern, replacement in _LATEX_SIMPLIFY:
        out = re.sub(pattern, replacement, out)

    # 交叉引用残留。模型常写成 "Figure~\ref{fig:x}"，\ref 被替换成 "Fig." 后
    # 会留下 "Figure Fig."。注意这一步必须放在 "~" 已经被换成空格**之后**，
    # 否则 "Figure~Fig." 匹配不上（这是第一版修复里踩过的顺序坑）。
    out_after = out.replace("~", " ")
    out_after = re.sub(r"\bFig\.\s*(?=Fig\.)", "", out_after)
    out_after = re.sub(
        r"\b(Figure|Fig\.|Table|Tab\.|Section|Eq\.)\s+(Fig\.|Eq\.|Table|Tab\.)",
        r"\1",
        out_after,
    )
    for _ in range(3):
        out_after = re.sub(
            r"\b(Figure|Fig\.|Table|Tab\.|Section|Eq\.)(\s*,?\s*\1)+", r"\1", out_after
        )
    out_after = re.sub(r"\(\s*(Fig\.|Eq\.|Table|Tab\.|Section)\s*\)", "", out_after)
    out_after = re.sub(r"\(\s*\)", "", out_after)
    out_after = re.sub(r"\s+([,.;:])", r"\1", out_after)

    out = out_after
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def paper_to_pdf_blocks(
    *,
    title: str,
    abstract: str,
    sections: dict[str, str],
    captions: dict[str, str] | None = None,
    authors: str = "Denario multi-agent system",
    journal: str = DEFAULT_JOURNAL.value,
    keywords: str = "",
) -> list[tuple[str, float]]:
    """把论文各部分组成 (文本, 字号) 序列，供 ``write_pdf`` 使用。"""
    blocks: list[tuple[str, float]] = []
    blocks.append((title, 16.0))
    blocks.append((authors, 10.0))
    blocks.append((f"Prepared for: {journal}  |  Generated by the Denario reproduction", 8.0))
    blocks.append(("", 10.0))

    if abstract:
        blocks.append(("Abstract", 12.0))
        for line in latex_to_plain(abstract).split("\n"):
            blocks.append((line, 9.5))
        blocks.append(("", 10.0))

    if keywords:
        blocks.append((f"Keywords: {latex_to_plain(keywords)}", 9.5))
        blocks.append(("", 10.0))

    for key in ("introduction", "methods", "results", "conclusions"):
        body = sections.get(key)
        if not body:
            continue
        blocks.append((_SECTION_LABELS.get(key, key.title()), 12.0))
        for line in latex_to_plain(body).split("\n"):
            blocks.append((line, 9.5))
        blocks.append(("", 10.0))

    if captions:
        blocks.append(("Figure captions", 12.0))
        for name, caption in captions.items():
            blocks.append((f"{name}:", 9.5))
            for line in latex_to_plain(caption).split("\n"):
                blocks.append((line, 9.0))
            blocks.append(("", 9.0))
    return blocks


__all__ = ["latex_to_plain", "paper_to_pdf_blocks", "write_pdf"]

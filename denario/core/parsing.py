"""文本解析工具。

复刻上游 ``denario/paper_agents/tools.py`` 中的解析函数
(``json_parser*`` / ``extract_latex_block`` / ``clean_section`` / ``LaTeX_checker``),
使产物格式与官方实现一致；同时去掉了对 LangChain 的依赖。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


# --------------------------------------------------------------------------
# LaTeX 块抽取
# --------------------------------------------------------------------------


def extract_latex_block(text: str, block: str) -> str | None:
    r"""抽取 ``\begin{block} ... \end{block}`` 之间的内容。

    与上游一致: 若匹配失败返回 None（上游此时会调用 fixer agent 修复）。
    """
    if isinstance(text, (list, tuple)):
        text = "".join(str(item) for item in text)
    if not isinstance(text, str):
        return None

    pattern = rf"\\begin\{{{re.escape(block)}\}}(.*?)\\end\{{{re.escape(block)}\}}"
    match = re.search(pattern, text, re.DOTALL | re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return None


def clean_section(text: str, section: str) -> str:
    """清理不需要的 LaTeX 包裹（逐条对应上游 ``clean_section``）。"""
    if text is None:
        return ""
    for token in (
        r"\documentclass{article}",
        r"\begin{document}",
        r"\end{document}",
        rf"\section{{{section}}}",
        rf"\section*{{{section}}}",
        rf"\begin{{{section}}}",
        rf"\end{{{section}}}",
        r"\maketitle",
        "<PARAGRAPH>",
        "</PARAGRAPH>",
        rf"</{{{section}}}>",
        rf"<{{{section}}}>",
        "```latex",
        "```",
        r"\usepackage{amsmath}",
    ):
        text = text.replace(token, "")
    return text


# --------------------------------------------------------------------------
# JSON 抽取
# --------------------------------------------------------------------------


def json_parser(text: str) -> Any:
    """复刻上游 ``json_parser``: 抽取 ```json ... ``` 并容忍转义问题。"""
    json_pattern = r"```json(.*)```"
    match = re.findall(json_pattern, text, re.DOTALL)
    if not match:
        raise ValueError("No ```json block found")
    json_string = match[0].strip()
    json_string = json_string.replace("\\", "\\\\")  # deal with unescaped backslashes
    try:
        return json.loads(json_string)
    except json.JSONDecodeError:
        try:
            return json.loads(json_string.replace("'", '"'))
        except Exception as exc:  # pragma: no cover
            raise ValueError(f"Failed to parse JSON: {exc}") from exc


def json_parser2(text: str) -> Any:
    """抽取第一个 ```json {...} ``` 块。"""
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if not m:
        m = re.search(r"```\s*(\{.*?\})\s*```", text, re.DOTALL)
    if not m:
        raise ValueError("No JSON fenced block found.")
    return json.loads(m.group(1))


def robust_json(text: str, expect: str = "object") -> Any:
    """尽力从自由文本里取出 JSON。

    依次尝试: 围栏代码块 -> 最外层花括号 -> json5（若安装）。
    ``expect="array"`` 时优先匹配方括号。
    """
    if not isinstance(text, str):
        raise ValueError("robust_json 需要字符串输入")

    candidates: list[str] = []

    if expect == "array":
        candidates += re.findall(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL | re.IGNORECASE)
    candidates += re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)

    open_ch, close_ch = ("[", "]") if expect == "array" else ("{", "}")
    depth, start = 0, None
    for i, ch in enumerate(text):
        if ch == open_ch:
            if depth == 0:
                start = i
            depth += 1
        elif ch == close_ch and depth:
            depth -= 1
            if depth == 0 and start is not None:
                candidates.append(text[start : i + 1])

    for cand in candidates:
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            try:
                import json5  # type: ignore

                return json5.loads(cand)
            except Exception:
                continue

    raise ValueError(f"无法从模型输出中解析 JSON（前 200 字符: {text[:200]!r}）")


# --------------------------------------------------------------------------
# 其他
# --------------------------------------------------------------------------


def strip_code_fences(text: str) -> str:
    """去掉 ```latex / ``` 包裹。"""
    if not isinstance(text, str):
        return ""
    text = re.sub(r"^\s*```(?:latex|tex|markdown|md)?\s*\n", "", text)
    text = re.sub(r"\n```\s*$", "", text)
    return text.strip()


def escape_latex_underscores(text: str) -> str:
    """保守地把裸下划线转义为 ``\\_``（跳过已转义与数学环境）。

    这是上游用 LLM 完成的事情（``LaTeX_prompt``）；此处作为确定性兜底，
    仅在 LaTeX 编译失败且 agent 修复也失败时使用。
    """
    out: list[str] = []
    in_math = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "$":
            in_math = not in_math
            out.append(ch)
        elif ch == "\\" and i + 1 < len(text):
            out.append(text[i : i + 2])
            i += 2
            continue
        elif ch == "_" and not in_math:
            prev = text[i - 1] if i else ""
            if prev != "\\":
                out.append(r"\_")
            else:
                out.append(ch)
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def read_text(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def write_text(path: str | Path, content: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")


def append_text(path: str | Path, content: str) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(content)


def count_words(text: str) -> int:
    return len(re.findall(r"\S+", text or ""))

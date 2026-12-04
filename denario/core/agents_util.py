"""智能体运行时辅助函数。

复刻上游 ``denario/paper_agents/tools.py`` 里的
``LLM_call`` / ``LLM_call_stream`` / ``extract_latex_block`` / ``fixer`` 行为：
带 token 统计、流式写日志、LaTeX 块抽取失败时用 fixer 智能体补救。
"""

from __future__ import annotations

import re

from denario.core.parsing import (
    clean_section,
    extract_latex_block,
    strip_code_fences,
)
from denario.resources import upstream_prompts as P


class ExtractionError(RuntimeError):
    """LaTeX 块抽取失败且 fixer 也失败。"""


def call_llm(state, messages, role: str = "default", label: str = "", temperature=None) -> str:
    """调用 LLM 并记录用量。"""
    resp = state.backend.chat(messages, role=role, temperature=temperature)
    state.log_llm_call(resp)
    if label:
        state.log_event("llm_call", label=label, role=role, model=resp.model)
    state.messages.append({"role": "assistant", "content": resp.text, "agent": label or role})
    return resp.text


def call_llm_stream(state, messages, role: str = "default", label: str = "",
                    verbose: bool = False) -> str:
    """流式调用，文本实时写入模块日志（对应上游 ``LLM_call_stream``）。

    实测发现的网关缺陷: 某些推理模型在流式模式下不输出正文（只输出推理过程），
    会得到空字符串并导致产物文件为空。因此当流式结果为空时，这里自动改用
    **非流式**再请求一次作为兜底，并把该事件写入日志。
    """
    chunks: list[str] = []
    for chunk in state.backend.chat_stream(messages, role=role):
        chunks.append(chunk)
        state.write_stream(chunk)
        if verbose:
            print(chunk, end="", flush=True)
    state.write_stream("\n\n")
    text = "".join(chunks)

    if not text.strip():
        state.log_event("llm_stream_empty_fallback", role=role, label=label or role)
        print("  [LLM] 流式返回为空，改用非流式调用兜底…", flush=True)
        resp = state.backend.chat(messages, role=role)
        text = resp.text or ""
        state.write_stream(text + "\n\n")

    usage = state.backend.usage
    state.log_event(
        "llm_stream", label=label or role, role=role, total_tokens=usage.ti + usage.to,
        chars=len(text),
    )
    state.messages.append({"role": "assistant", "content": text, "agent": label or role})
    return text


def get_block(state, text: str, block: str, role: str = "writer") -> str:
    r"""抽取 ``\begin{block}...\end{block}``；失败时请 fixer 智能体补救。

    对应上游 ``extract_latex_block`` + ``fixer`` 的组合行为。

    注意一处刻意的改进: 上游只要正则匹配成功就返回结果，因此当模型输出
    ``\begin{METHODS}\end{METHODS}``（中间为空）时会**静默产出空文件**。
    本实现在抽取结果为空时把它当作失败并交给 fixer，避免把"空内容"当成
    "成功"。
    """
    extracted = extract_latex_block(text, block)
    if extracted is not None and extracted.strip():
        return extracted

    if extracted is not None:
        state.log_event("extraction_empty", block=block)

    state.files.error.write_text(text or "", encoding="utf-8")
    state.log_event("extraction_failed", block=block)
    try:
        fixer_messages = P.fixer_prompt(text, block)
        fixed = call_llm(state, fixer_messages, role=role, label=f"fixer::{block}")
        extracted = extract_latex_block(fixed, block)
        if extracted is not None and extracted.strip():
            state.log_event("extraction_recovered", block=block)
            return extracted
    except Exception as exc:  # noqa: BLE001
        state.log_event("extraction_fixer_failed", block=block, error=str(exc))

    raise ExtractionError(
        f"无法从模型输出中抽取非空的 {block} 块（原文已写入 {state.files.error}）"
    )


def get_block_clean(state, text: str, block: str, role: str = "writer") -> str:
    """抽取并清理（对应上游 ``extract_latex_block`` 后跟 ``clean_section``）。"""
    return clean_section(get_block(state, text, block, role=role), block)


#: 匹配完整的一对围栏: 开头的 ``` 加语言标记，到下一个 ``` 结束。
#:
#: 这里刻意用非贪婪 + MULTILINE，并逐个扫描成对的围栏，而不是在整段文本上做一次
#: 贪婪匹配。实测中出现过一个真实故障: 当模型**忘记写收尾围栏**（例如输出被
#: max_tokens 截断）时，贪婪匹配会把开头的 ```` ```python ```` 本身当成正文的一
#: 部分交给执行器，于是报出 ``SyntaxError: invalid syntax`` 于第一行的反引号。
_FENCE_PAIR = re.compile(
    r"^[ \t]*```[ \t]*(?:python|py)?[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*$",
    re.DOTALL | re.MULTILINE,
)

#: 未闭合的起始围栏，用于在模型忘记收尾时把围栏行剥掉。
_OPEN_FENCE = re.compile(r"^[ \t]*```[ \t]*(?:python|py)?[ \t]*\r?\n", re.MULTILINE)


def extract_python_code(text: str) -> str:
    """从模型输出中取出 Python 代码块。

    只接受**成对围栏**里的内容，或者在完全没有围栏时、看起来确实像 Python
    源码的整段文本。原因有两个实测到的故障:

    * 编码模型偶尔会拒绝执行（回答 "I cannot access the supplied local
      paths..."），上游做法会把这段自然语言当成代码交给执行器，最终报出
      令人困惑的 ``SyntaxError``；
    * 模型忘记写收尾围栏时，贪婪匹配会把起始的 ```` ```python ```` 一起当成
      正文，导致代码第一行就是反引号。

    两种情况下这里都返回可用的结果（或空串），由调用方给出明确的错误信息。
    """
    pairs = [body for body in _FENCE_PAIR.findall(text) if body.strip()]
    if pairs:
        return max(pairs, key=len).strip()

    stripped = strip_code_fences(text)
    if "```" in stripped:
        # 存在未闭合的围栏: 剥掉围栏行后继续尝试
        stripped = _OPEN_FENCE.sub("", stripped)
        stripped = stripped.replace("```", "")

    if _looks_like_python(stripped):
        return stripped.strip()
    return ""


#: 判断一段文本是否"看起来像 Python 源码"。用于拒绝把纯自然语言当代码执行。
_CODE_HINTS = re.compile(
    r"^\s*(?:import|from|def|class|if|for|while|with|try|@|\w+\s*=\s*)",
    re.MULTILINE,
)


def _looks_like_python(text: str) -> bool:
    if not text.strip():
        return False
    matches = _CODE_HINTS.findall(text)
    # 至少要有多行代码结构，否则认为是自然语言
    return len(matches) >= 3


# 便于模块复用
__all__ = [
    "ExtractionError",
    "call_llm",
    "call_llm_stream",
    "extract_python_code",
    "get_block",
    "get_block_clean",
]

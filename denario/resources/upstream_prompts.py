"""按文件路径加载上游官方 prompts.py，并做消息对象适配。

为什么这样做
------------
提示词是与论文所述系统一致性的核心。手工转录有出错风险，因此这里直接加载
``vendor/Denario-upstream`` 中**未经修改**的官方提示词文件：

* ``denario/langgraph_agents/prompts.py``
* ``denario/paper_agents/prompts.py``

这些文件 ``from langchain_core.messages import HumanMessage, SystemMessage``。
本复现运行在 Python 3.10 且不安装 LangChain，因此这里注入一个最小的
``langchain_core`` 替身，使官方文件可以原样导入。

官方函数返回 LangChain 消息对象；适配层把它们转成 OpenAI 风格的 ``dict``
消息，正文内容不作任何改动。若本机真的装了 LangChain，则不注入替身。
"""

from __future__ import annotations

import importlib.util
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RESOURCES_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = RESOURCES_DIR.parent.parent
UPSTREAM_DIR = PROJECT_ROOT / "vendor" / "Denario-upstream" / "denario"


# --------------------------------------------------------------------------
# 最小 langchain_core 替身
# --------------------------------------------------------------------------


@dataclass
class _Message:
    """替身消息类，仅保留 content。"""

    content: Any

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        preview = str(self.content)[:60].replace("\n", " ")
        return f"{type(self).__name__}({preview!r})"


class HumanMessage(_Message):
    pass


class SystemMessage(_Message):
    pass


class AIMessage(_Message):
    pass


def _install_langchain_stub() -> bool:
    """若缺少 langchain_core，注入替身。返回是否注入了替身。"""
    if "langchain_core.messages" in sys.modules:
        return False
    try:
        import langchain_core.messages  # noqa: F401

        return False
    except ImportError:
        # 没装 langchain 就说明走不了上游那条路径，返回 False 由调用方决定
        pass

    pkg = types.ModuleType("langchain_core")
    pkg.__path__ = []  # 声明为包
    messages = types.ModuleType("langchain_core.messages")
    messages.HumanMessage = HumanMessage
    messages.SystemMessage = SystemMessage
    messages.AIMessage = AIMessage
    messages.AnyMessage = _Message
    messages.BaseMessage = _Message
    pkg.messages = messages
    sys.modules.setdefault("langchain_core", pkg)
    sys.modules["langchain_core.messages"] = messages
    return True


USING_STUB = _install_langchain_stub()


def load_module_from_path(name: str, path: Path):
    """按文件路径加载模块（不触发所在包的 __init__）。"""
    if not path.is_file():
        raise FileNotFoundError(
            f"找不到上游提示词文件: {path}\n"
            "请确认 vendor/Denario-upstream 存在（运行 tools/fetch_upstream.py 可重新下载）。"
        )
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _public_functions(module) -> dict[str, Any]:
    return {
        name: obj
        for name, obj in vars(module).items()
        if not name.startswith("_") and callable(obj) and getattr(obj, "__module__", "") == module.__name__
    }


# --------------------------------------------------------------------------
# 适配
# --------------------------------------------------------------------------


def to_openai_messages(value: Any) -> Any:
    """把 LangChain 消息（或消息列表）转成 OpenAI 风格。"""
    if isinstance(value, (HumanMessage, SystemMessage, AIMessage, _Message)):
        role = "user"
        if isinstance(value, SystemMessage):
            role = "system"
        elif isinstance(value, AIMessage):
            role = "assistant"
        return {"role": role, "content": value.content}
    if isinstance(value, list):
        return [to_openai_messages(v) for v in value]
    if isinstance(value, tuple):
        return tuple(to_openai_messages(v) for v in value)
    return value


class _PromptProxy:
    """包装上游提示词函数，调用后自动做消息适配。

    保留 ``__wrapped__`` 与 ``returns_keywords`` 元信息，便于自检。
    """

    def __init__(self, func, returns_keywords: bool = False):
        self._func = func
        self.__name__ = func.__name__
        self.__doc__ = func.__doc__
        self.returns_keywords = returns_keywords

    def __call__(self, *args, **kwargs):
        return to_openai_messages(self._func(*args, **kwargs))


def _build_langgraph_prompts() -> dict[str, Any]:
    module = load_module_from_path(
        "_denario_upstream_langgraph_prompts",
        UPSTREAM_DIR / "langgraph_agents" / "prompts.py",
    )
    out: dict[str, Any] = {}
    for name, func in _public_functions(module).items():
        out[name] = _PromptProxy(func)
    return out


def _build_paper_prompts() -> dict[str, Any]:
    module = load_module_from_path(
        "_denario_upstream_paper_prompts",
        UPSTREAM_DIR / "paper_agents" / "prompts.py",
    )
    out: dict[str, Any] = {}
    for name, func in _public_functions(module).items():
        # keyword_prompt 返回 (messages, keywords) 二元组
        out[name] = _PromptProxy(func, returns_keywords=(name == "keyword_prompt"))
    return out


_LG = _build_langgraph_prompts()
_PAPER = _build_paper_prompts()


# --- idea / methods / literature（上游 langgraph_agents/prompts.py） ---
idea_maker_prompt = _LG["idea_maker_prompt"]
idea_hater_prompt = _LG["idea_hater_prompt"]
methods_fast_prompt = _LG["methods_fast_prompt"]
novelty_prompt = _LG["novelty_prompt"]
novelty_reflection = _LG["novelty_reflection"]
summary_literature_prompt = _LG["summary_literature_prompt"]
reviewer_fast_prompt = _LG["reviewer_fast_prompt"]

# --- paper 模块（上游 paper_agents/prompts.py） ---
idea_prompt = _PAPER["idea_prompt"]
reflection_prompt = _PAPER["reflection_prompt"]
abstract_prompt = _PAPER["abstract_prompt"]
abstract_reflection = _PAPER["abstract_reflection"]
introduction_prompt = _PAPER["introduction_prompt"]
introduction_reflection = _PAPER["introduction_reflection"]
methods_prompt = _PAPER["methods_prompt"]
results_prompt = _PAPER["results_prompt"]
refine_results_prompt = _PAPER["refine_results_prompt"]
conclusions_prompt = _PAPER["conclusions_prompt"]
caption_prompt = _PAPER["caption_prompt"]
plot_prompt = _PAPER["plot_prompt"]
LaTeX_prompt = _PAPER["LaTeX_prompt"]
fixer_prompt = _PAPER["fixer_prompt"]
fix_latex_bug_prompt = _PAPER["fix_latex_bug_prompt"]
clean_section_prompt = _PAPER["clean_section_prompt"]
summary_prompt = _PAPER["summary_prompt"]
references_prompt = _PAPER["references_prompt"]
keyword_prompt = _PAPER["keyword_prompt"]
cmbagent_keywords_prompt = _PAPER["cmbagent_keywords_prompt"]


PROMPT_INVENTORY: dict[str, list[str]] = {
    "langgraph_agents": sorted(_LG),
    "paper_agents": sorted(_PAPER),
}


def upstream_prompt_source() -> dict[str, str]:
    """返回提示词来源文件信息，便于核查与致谢。"""
    return {
        "langgraph_agents/prompts.py": str(UPSTREAM_DIR / "langgraph_agents" / "prompts.py"),
        "paper_agents/prompts.py": str(UPSTREAM_DIR / "paper_agents" / "prompts.py"),
        "langchain_stub_injected": str(USING_STUB),
    }


__all__ = sorted(
    [
        "PROMPT_INVENTORY",
        "to_openai_messages",
        "upstream_prompt_source",
        *_LG.keys(),
        *_PAPER.keys(),
    ]
)

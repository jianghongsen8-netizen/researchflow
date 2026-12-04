"""Denario — 面向科学发现的多智能体系统（复现版 / 忠实移植）。

复现自论文:
    Francisco Villaescusa-Navarro et al.,
    "Denario Project: Deep Knowledge Artificial Intelligence Agents for
    Scientific Discovery", PRX Intelligence 1, 021001 (2026).
    DOI: 10.1103/kk55-gc95   (CC BY 4.0)

本包是对官方开源实现（https://github.com/Denario-AI/Denario, GPL-3.0）的
**Python 3.10 轻量移植版**：提示词与 LaTeX 模板逐字取自上游，编排逻辑按论文
第 II-III 节重新实现，LLM 后端改为任意 OpenAI 兼容网关。

模块与论文对应关系:
    Idea 模块 (III B)        -> denario.modules.idea
    Literature 模块 (III C)  -> denario.modules.literature
    Methods 模块 (III D)     -> denario.modules.methods
    Analysis 模块 (III E)    -> denario.modules.analysis
    Paper 模块 (III F)       -> denario.modules.paper
    Review 模块 (III G)      -> denario.modules.review
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["Denario", "Journal", "RunConfig", "LLMConfig", "__version__"]


def __getattr__(name: str):
    """惰性导入，避免包初始化时的循环依赖。"""
    if name in ("Denario", "Journal", "RunConfig", "LLMConfig"):
        from denario import denario as _denario

        return getattr(_denario, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

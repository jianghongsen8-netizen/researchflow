"""网关模型表。

> **本文件由 `tools/patch_upstream_gateway.py` 安装到
> `vendor/Denario-upstream/denario/gateway_models.py`。**
> 在这里改，然后重新执行补丁脚本。

## 为什么需要这个

上游 `llm.py` 硬编码了 14 个官方模型：

    gpt-4o-2024-11-20 / gpt-4.1-2025-04-14 / o3-mini-2025-01-31 /
    claude-opus-4-20250514 / gemini-2.5-pro …

而 `denario.py` 里十几处默认值都从这里取，例如：

    def get_idea(self, ..., llm: LLM | str = models["gemini-2.0-flash"], ...)
    def get_idea_cmagent(self, ..., idea_maker_model: LLM | str = models["gpt-4o"], ...)

这些默认值在**函数定义时**就求值了，所以要么改 `denario.py` 的十几处，
要么往 `models` 表里补键。这里选后者，改动面最小。

## 怎么用

`llm.py` 末尾会 `models.update(GATEWAY_MODELS)`，把这里的模型加进去。
`denario.py` 的默认值仍然引用 `models["gpt-4o"]` 这类上游名字，**不被覆盖**
——它们照旧指向官方模型对象。要用我们的模型有两种方式：

1. **推荐**：显式传参（上游的模型参数本来就是函数参数，天然支持覆盖）

       den.get_paper(llm=models["AWS-GPT-5.6-Terra"], ...)

2. 把 `denario.py` 的默认值改成我们的模型（改动面大，本补丁不做）

之所以不做第 2 种：上游在 `denario.py` 里有十几处硬编码默认值，逐个改会让
补丁体积膨胀、也容易漏。显式传参更清楚，而且能按角色分别指定——
这恰好就是论文 II A 说的"不同任务用不同模型"。
"""

from __future__ import annotations

from .llm import LLM

# 我们网关上的模型（2026-11 实测 /v1/models 返回 102 个）。
#
# max_output_tokens：取网关上限的保守值。高估它会让请求被网关拒绝。
# temperature：沿用上游同类模型的取值习惯——生成类 0.5~0.7，评审/批评类 0。
#
# 角色依据照论文 II A：
#   * 编码 / 写作 / 研究  -> GPT 系（论文用 gpt-4.1 / o3-mini）
#   * 批评 / 评审 / 规划  -> Claude 系（论文原话："For critiquing and reviewing,
#                            our default choice is Claude models"）
#   * 快速结构化小任务     -> 轻量 DeepSeek（相当于论文里 gemini-2.0-flash 的定位）
terra = LLM(name="AWS-GPT-5.6-Terra", max_output_tokens=64000, temperature=0.5)
sonnet = LLM(name="AWS-Claude-Sonnet-5.5", max_output_tokens=64000, temperature=0.0)
flash = LLM(name="DeepSeek-V4-Flash-0731", max_output_tokens=64000, temperature=0.3)

GATEWAY_MODELS: dict[str, LLM] = {
    "AWS-GPT-5.6-Terra": terra,
    "AWS-Claude-Sonnet-5.5": sonnet,
    "DeepSeek-V4-Flash-0731": flash,
}

#: 上游角色名 -> 我们建议的模型。给调用方做显式传参时参考。
#:
#: 键名对应上游 `denario.py` 里各方法的关键字参数。用不到的可以不管。
ROLE_SUGGESTIONS: dict[str, str] = {
    # 论文里 gemini-2.0-flash / gemini-2.5-flash 的位置（快速通用）
    "llm": "DeepSeek-V4-Flash-0731",
    # 论文里 gpt-4o / gpt-4.1 的位置（生成、编码）
    "idea_maker_model": "AWS-GPT-5.6-Terra",
    "method_generator_model": "AWS-GPT-5.6-Terra",
    "researcher_model": "AWS-GPT-5.6-Terra",
    "engineer_model": "AWS-GPT-5.6-Terra",
    # 论文里 o3-mini 的位置（批评、反思）
    "idea_hater_model": "AWS-Claude-Sonnet-5.5",
    "plan_reviewer_model": "AWS-Claude-Sonnet-5.5",
    "planner_model": "AWS-Claude-Sonnet-5.5",
    "orchestration_model": "AWS-GPT-5.6-Terra",
    "formatter_model": "DeepSeek-V4-Flash-0731",
}

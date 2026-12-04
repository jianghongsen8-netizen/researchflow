"""OpenAI 兼容网关的客户端构造。

> **本文件由 `tools/patch_upstream_gateway.py` 安装到
> `vendor/Denario-upstream/denario/gateway.py`。**
> 在这里改，然后重新执行补丁脚本；不要直接改 vendor 里的副本
> （vendor/ 被 gitignore，直接改会丢）。

## 上游为什么需要这个

上游 `reader.py` 用模型名分支构造三个厂商各自的客户端，且**全都不传 `base_url`**：

    if 'gemini' in model:   ChatGoogleGenerativeAI(... google_api_key=...)
    elif 'gpt' or 'o3':     ChatOpenAI(... openai_api_key=...)      # 打 api.openai.com
    elif 'claude':          ChatAnthropic(... anthropic_api_key=...)

全仓库零处 `base_url` 配置点。于是换成自建网关时：

* 我们的模型名 `AWS-GPT-5.6-Terra` 三个分支都不命中（上游用小写 `'gpt'` 匹配，
  而我们的名字里是大写 `GPT`），`state['llm']['llm']` 根本不会被赋值；
* 就算命中，也会打到 `api.openai.com`，而不是我们的网关。

## 这里怎么做

把"按模型名选厂商"收敛成一个函数：**所有模型都走 ChatOpenAI + 自定义 base_url**。

为什么统一走 ChatOpenAI：我们的网关是 OpenAI 兼容端点（`/v1/chat/completions`
与 `/v1/models` 都实测可用，102 个模型），Claude 与 GPT 系模型在网关上都是以
OpenAI 协议暴露的。厂商原生协议（Anthropic Messages API、Google generateContent）
在这个网关上并不存在。

所以这不是"降级"，而是**把上游缺失的配置点补上**——langchain-openai 本来就支持
任意兼容端点，只是上游没用到。
"""

from __future__ import annotations

import os

#: 网关默认地址。可用 DENARIO_BASE_URL / OPENAI_BASE_URL 覆盖。
DEFAULT_BASE_URL = "https://llmapi.paratera.com/v1"


def resolve_base_url() -> str:
    """网关地址。优先级：DENARIO_BASE_URL > OPENAI_BASE_URL > ASD_BASE_URL > 内置默认。"""
    for var in ("DENARIO_BASE_URL", "OPENAI_BASE_URL", "ASD_BASE_URL"):
        v = os.getenv(var)
        if v and v.strip():
            return v.strip().rstrip("/")
    return DEFAULT_BASE_URL


def resolve_api_key(explicit: str | None = None) -> str | None:
    """API key。显式传入优先，其次 DENARIO_API_KEY / ASD_API_KEY / OPENAI_API_KEY。"""
    if explicit and explicit.strip():
        return explicit.strip()
    for var in ("DENARIO_API_KEY", "ASD_API_KEY", "OPENAI_API_KEY"):
        v = os.getenv(var)
        if v and v.strip():
            return v.strip()
    return None


def build_chat_model(model: str, temperature: float | None = None,
                     api_key: str | None = None, **kwargs):
    """按模型名造一个接到本网关的 ChatOpenAI 客户端。

    这是上游 ``reader.py`` 里那个 if/elif 链的替代品。**不再按模型名分支选厂商**，
    因为网关上一切都走 OpenAI 协议。

    Parameters
    ----------
    model:
        网关上的模型名，例如 ``AWS-GPT-5.6-Terra``。
    temperature:
        为 ``None`` 时不传这个参数——上游用 ``None`` 表达"该模型不接受 temperature"
        （例如 o3-mini / gpt-5）。实测我们的网关对部分模型也会拒绝该参数，
        所以这里保持同样的语义。
    api_key:
        显式 key。留空则按 :func:`resolve_api_key` 从环境变量取。
    """
    from langchain_openai import ChatOpenAI

    key = resolve_api_key(api_key)
    if not key:
        raise RuntimeError(
            "没有可用的 API key。请设置 DENARIO_API_KEY / ASD_API_KEY / "
            "OPENAI_API_KEY 其中之一（可以写在仓库根的 .env 里）。"
        )

    kw = dict(model=model, api_key=key, base_url=resolve_base_url())
    if temperature is not None:
        kw["temperature"] = temperature
    kw.update(kwargs)
    return ChatOpenAI(**kw)

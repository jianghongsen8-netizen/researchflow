"""OpenAI 兼容网关后端。

论文列举了 OpenAI / Google / Anthropic 三类模型；本复现把"可插拔模型"这一点
落到任何 OpenAI 兼容的 ``/chat/completions`` 端点上（官方 OpenAI、DeepSeek、
Paratera、vLLM、Ollama 等），从而在不改代码的前提下替换模型供应商。

依赖: ``openai>=1.0``（本环境已具备）。
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

from denario.core.backend import BaseBackend, LLMResponse

#: 记录 "哪些 (模型, 是否流式) 组合拒绝 temperature"，避免每次都白撞一轮。
#:
#: 实跑发现（换用 Claude 后）: AWS Bedrock 上的 ``AWS-Claude-Sonnet-5.5`` 在
#: **流式**模式下会返回
#:
#:     ValidationException: `temperature` is deprecated for this model.
#:
#: 非流式却完全正常。同一个模型名在别的渠道（如 Azure）未必有这个问题，
#: 所以这里**不做模型名硬编码**，而是让第一次失败后自动降级并记住结论——
#: 这样将来再换模型也不需要改代码。
_TEMPERATURE_REJECTED: set[tuple[str, bool]] = set()


def _is_temperature_rejected(exc: Exception) -> bool:
    """判断一个异常是不是"模型不接受 temperature"。

    网关各家的措辞不统一（``deprecated`` / ``not supported`` / ``unsupported``），
    所以只要同时出现 ``temperature`` 和任一否定词就认。
    """
    text = str(exc).lower()
    if "temperature" not in text:
        return False
    return any(
        k in text
        for k in ("deprecated", "not supported", "unsupported", "not allowed",
                  "unexpected", "invalid")
    )


class OpenAIBackend(BaseBackend):
    """基于 OpenAI SDK 的通用后端。"""

    def __init__(self, config) -> None:
        super().__init__(config)
        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover
            raise ImportError(
                "需要 openai 包: pip install openai"
            ) from exc

        kwargs: dict[str, Any] = {"api_key": self.config.api_key or "EMPTY"}
        if self.config.base_url:
            kwargs["base_url"] = self.config.base_url
        if self.config.timeout:
            kwargs["timeout"] = self.config.timeout
        self._client = OpenAI(**kwargs)
        self.max_retries = 4
        self.retry_backoff = 3.0

    # -- 内部 -----------------------------------------------------------
    def _build_kwargs(
        self,
        messages: list[dict] | dict,
        role: str,
        temperature: float | None,
        max_tokens: int | None,
        stream: bool,
    ) -> dict[str, Any]:
        model = self.model_for(role)
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": self.normalize(messages),
            "stream": stream,
        }
        # 部分推理模型不接受 temperature
        temp = self.config.temperature if temperature is None else temperature
        # 已经知道这个 (模型, 流式) 组合拒绝 temperature 就别再发了，
        # 省掉一轮必然失败的请求（见 _TEMPERATURE_REJECTED 的说明）。
        if temp is not None and (model, stream) in _TEMPERATURE_REJECTED:
            temp = None
        if temp is not None:
            kwargs["temperature"] = temp
        # 未显式指定时，按角色使用预算（engineer 等长输出角色需要更大的上限）
        role_budget = getattr(self.config, "role_max_tokens", None) or {}
        kwargs["max_tokens"] = (
            max_tokens or role_budget.get(role) or self.config.max_tokens
        )
        if stream:
            # 让网关在最后一个 chunk 里带上用量
            kwargs["stream_options"] = {"include_usage": True}
        return kwargs

    @staticmethod
    def _usage_from(raw: Any) -> tuple[int, int, int]:
        usage = getattr(raw, "usage", None)
        if usage is None:
            return 0, 0, 0
        input_tokens = getattr(usage, "prompt_tokens", 0) or 0
        output_tokens = getattr(usage, "completion_tokens", 0) or 0
        details = getattr(usage, "completion_tokens_details", None)
        reasoning = getattr(details, "reasoning_tokens", 0) or 0 if details else 0
        return input_tokens, output_tokens, reasoning

    # -- 公共接口 -------------------------------------------------------
    def chat(
        self,
        messages: list[dict] | dict,
        role: str = "default",
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        kwargs = self._build_kwargs(messages, role, temperature, max_tokens, stream=False)
        last_error: Exception | None = None

        for attempt in range(self.max_retries):
            try:
                raw = self._client.chat.completions.create(**kwargs)
                message = raw.choices[0].message
                text = message.content or ""
                if not text:
                    # 推理模型有时把内容放在 reasoning_content 之外的字段
                    text = getattr(message, "reasoning_content", "") or ""
                input_tokens, output_tokens, reasoning = self._usage_from(raw)
                resp = LLMResponse(
                    text=text,
                    model=kwargs["model"],
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    reasoning_tokens=reasoning,
                    finish_reason=getattr(raw.choices[0], "finish_reason", "") or "",
                    raw=raw,
                )
                self._record(resp)
                return resp
            except Exception as exc:  # noqa: BLE001 - 网关错误类型不稳定
                last_error = exc
                # 模型不接受 temperature 时立刻去掉重试，不要浪费退避时间
                if _is_temperature_rejected(exc) and "temperature" in kwargs:
                    _TEMPERATURE_REJECTED.add((kwargs["model"], False))
                    kwargs.pop("temperature", None)
                    print(
                        f"  [LLM] {kwargs['model']} 不接受 temperature，已去掉该参数重试",
                        flush=True,
                    )
                    continue
                if attempt == self.max_retries - 1:
                    break
                sleep_for = self.retry_backoff * (2**attempt)
                print(
                    f"  [LLM 重试 {attempt + 1}/{self.max_retries - 1}] "
                    f"{type(exc).__name__}: {str(exc)[:120]} — {sleep_for:.0f}s 后重试"
                )
                time.sleep(sleep_for)

        raise RuntimeError(f"LLM 调用失败（{self.max_retries} 次尝试）: {last_error}")

    def chat_stream(
        self,
        messages: list[dict] | dict,
        role: str = "default",
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Iterator[str]:
        """流式补全。

        实测发现的网关行为: 某些推理模型（例如本环境中的
        ``DeepSeek-V4.1-Flash``）在流式模式下**只**通过 ``delta.reasoning_content``
        逐步吐出思考过程，而把最终答案留在非流式响应里；结果是流式调用累积到
        的正文长度为 0，整段输出丢失（表现为产物文件是空的）。

        因此这里同时累积 ``content`` 与 ``reasoning_content``:
        优先返回 ``content``；若整个流完全没有 ``content``，则回退到
        ``reasoning_content``，保证调用方不会拿到空字符串。若两者都为空，
        下游 ``call_llm_stream`` 会再做一次非流式调用兜底。
        """
        kwargs = self._build_kwargs(messages, role, temperature, max_tokens, stream=True)
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        input_tokens = output_tokens = reasoning_tokens = 0
        model = kwargs["model"]
        finish_reason = ""

        for attempt in range(self.max_retries):
            try:
                stream = self._client.chat.completions.create(**kwargs)
                for chunk in stream:
                    if getattr(chunk, "usage", None):
                        input_tokens, output_tokens, reasoning_tokens = self._usage_from(chunk)
                    choices = getattr(chunk, "choices", None)
                    if not choices:
                        continue
                    choice = choices[0]
                    if getattr(choice, "finish_reason", None):
                        finish_reason = choice.finish_reason
                    delta = getattr(choice, "delta", None)
                    if delta is None:
                        continue
                    text = getattr(delta, "content", None)
                    if text:
                        content_parts.append(text)
                        yield text
                    # 推理模型可能把正文放在这个字段里
                    thinking = getattr(delta, "reasoning_content", None)
                    if thinking:
                        reasoning_parts.append(thinking)
                break
            except Exception as exc:  # noqa: BLE001
                if _is_temperature_rejected(exc) and "temperature" in kwargs:
                    _TEMPERATURE_REJECTED.add((model, True))
                    kwargs.pop("temperature", None)
                    print(
                        f"  [LLM] {model} 在流式模式下不接受 temperature，已去掉该参数重试",
                        flush=True,
                    )
                    continue
                if attempt == self.max_retries - 1:
                    raise RuntimeError(f"LLM 流式调用失败: {exc}") from exc
                sleep_for = self.retry_backoff * (2**attempt)
                print(
                    f"  [LLM 流重试 {attempt + 1}/{self.max_retries - 1}] "
                    f"{type(exc).__name__}: {str(exc)[:120]} — {sleep_for:.0f}s 后重试"
                )
                time.sleep(sleep_for)

        content = "".join(content_parts)
        reasoning = "".join(reasoning_parts)

        if not content and reasoning:
            # 正文缺失，用推理文本兜底（比空输出好，且调用方会记录该事件）
            print(
                "  [LLM] 警告: 流式响应未包含正文，仅收到推理文本；"
                "已用推理文本兜底（建议对该角色改用非流式或更换模型）",
                flush=True,
            )
            yield reasoning
            content = reasoning

        self._record(
            LLMResponse(
                text=content,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens or (len(content) // 4),
                reasoning_tokens=reasoning_tokens,
                finish_reason=finish_reason,
            )
        )

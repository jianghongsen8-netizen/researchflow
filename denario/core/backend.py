"""LLM 后端抽象。

论文第 II A 节: 不同智能体可以选用不同模型（编码用强模型、批评与评审用
Claude 或推理模型）。本层用 ``role`` 表达这一映射，具体模型名由
``LLMConfig.model_for(role)`` 决定。

对外只暴露最小接口，便于替换与离线测试::

    backend.chat(messages, role=..., temperature=..., max_tokens=...) -> LLMResponse
    backend.chat_stream(messages, role=..., ...)                      -> Iterator[str]
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class LLMResponse:
    """一次补全的结果。"""

    text: str
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    finish_reason: str = ""
    raw: Any = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass
class Usage:
    """会话级 token 累计（对应上游 ``state['tokens']``）。"""

    ti: int = 0  # total input
    to: int = 0  # total output
    calls: int = 0
    per_model: dict[str, dict[str, int]] = field(default_factory=dict)

    def add(self, resp: LLMResponse) -> None:
        self.ti += resp.input_tokens
        self.to += resp.output_tokens
        self.calls += 1
        slot = self.per_model.setdefault(
            resp.model or "unknown", {"input": 0, "output": 0, "calls": 0}
        )
        slot["input"] += resp.input_tokens
        slot["output"] += resp.output_tokens
        slot["calls"] += 1

    def summary(self) -> str:
        lines = [
            f"LLM 调用次数: {self.calls}",
            f"输入 token : {self.ti}",
            f"输出 token : {self.to}",
            "按模型:",
        ]
        for model, slot in sorted(self.per_model.items()):
            lines.append(
                f"  - {model}: {slot['calls']} 次, in={slot['input']}, out={slot['output']}"
            )
        return "\n".join(lines)


class LLMBackend(Protocol):
    """后端协议。"""

    model_roles: dict[str, str]
    usage: Usage

    def model_for(self, role: str) -> str: ...

    def chat(
        self,
        messages: list[dict] | dict,
        role: str = "default",
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse: ...

    def chat_stream(
        self,
        messages: list[dict] | dict,
        role: str = "default",
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> Iterator[str]: ...


class BaseBackend:
    """后端公共部分: 消息归一化与用量统计。"""

    def __init__(self, config) -> None:
        self.config = config
        self.usage = Usage()

    # -- 消息归一化 ------------------------------------------------------
    @staticmethod
    def normalize(messages: list[dict] | dict) -> list[dict]:
        """接受 dict / list[dict] / str，统一成 list[dict]。"""
        if isinstance(messages, str):
            return [{"role": "user", "content": messages}]
        if isinstance(messages, dict):
            return [messages]
        out = []
        for msg in messages:
            if isinstance(msg, str):
                out.append({"role": "user", "content": msg})
            elif isinstance(msg, dict):
                out.append(
                    {"role": msg.get("role", "user"), "content": msg.get("content", "")}
                )
            else:  # pragma: no cover - 防御
                raise TypeError(f"不支持的消息类型: {type(msg)!r}")
        return out

    def model_for(self, role: str) -> str:
        return self.config.model_for(role)

    def _record(self, resp: LLMResponse) -> None:
        self.usage.add(resp)

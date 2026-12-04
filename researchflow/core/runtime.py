"""Agent 的运行期上下文。

## 为什么需要它

七个 Agent 都不自己实现科研逻辑，而是**委派**给 `denario/modules/` 里已有的
模块。那些模块通过 ``state.backend`` 直接调 LLM，调用点散落在模块内部，
本层拿不到。

但任务书要求：

* 第 6.4 节 Agents 页面要展示每个 Agent 的**执行次数、成功率、平均耗时**
* 第 6.6 节 Runs 页面要展示**输入输出 Token**与 **API 成本**
* 第 7.3 节评测要记录 **Token Consumption** 与 **Cost per Task**

如果拿不到按 Agent 分的 token 用量，上面三条都只能编造——而任务书第九节
第 13 条明确禁止伪造成本数据。

## 做法：代理 backend

:class:`TracingBackend` 包住真实的 backend，在 ``chat`` / ``chat_stream``
里记录每次调用的 role、模型、token 数与耗时，然后原样转发。
因为模块只看 ``state.backend.chat(...)``，换成一个同协议的代理对它们透明。

**不改 `denario/` 一行代码**——这正是分层策略的价值。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from researchflow.core.safety import ExecutionPolicy


class TracingBackend:
    """透传 backend，顺带记录每次 LLM 调用的用量。

    必须实现与 ``LLMBackend`` 协议一致的方法（``model_for`` / ``chat`` /
    ``chat_stream``）以及模块会读的 ``usage`` 与 ``model_roles``。
    """

    def __init__(self, inner: Any, sink: list[dict[str, Any]]) -> None:
        self._inner = inner
        #: 调用记录写进这个列表（由 TaskContext 提供，便于落盘）。
        self._sink = sink

    # -- 透传属性 --------------------------------------------------------

    @property
    def usage(self):
        return self._inner.usage

    @property
    def model_roles(self):
        return getattr(self._inner, "model_roles", {})

    def model_for(self, role: str) -> str:
        return self._inner.model_for(role)

    # -- 记录 ------------------------------------------------------------

    def _record(self, resp: Any, role: str, seconds: float, streamed: bool) -> None:
        self._sink.append(
            {
                "role": role,
                "model": getattr(resp, "model", "") or "",
                "input_tokens": getattr(resp, "input_tokens", 0) or 0,
                "output_tokens": getattr(resp, "output_tokens", 0) or 0,
                "seconds": round(seconds, 2),
                "streamed": streamed,
                "ok": True,
            }
        )

    def chat(self, messages, role: str = "default", temperature=None, max_tokens=None):
        t0 = time.time()
        try:
            resp = self._inner.chat(
                messages, role=role, temperature=temperature, max_tokens=max_tokens
            )
        except Exception as exc:
            self._sink.append(
                {
                    "role": role,
                    "model": "",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "seconds": round(time.time() - t0, 2),
                    "streamed": False,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            raise
        self._record(resp, role, time.time() - t0, streamed=False)
        return resp

    def chat_stream(
        self, messages, role: str = "default", temperature=None, max_tokens=None
    ) -> Iterator[str]:
        """流式调用。

        流式路径拿不到单次响应的 token 数（分块返回），所以这里记录的是
        ``usage`` 累加器的**增量**。这是近似值——真实值只能从非流式响应或
        逐块 usage 里拿。**这一点必须诚实标注**，见 :meth:`tokens_estimated`。
        """
        before_in = getattr(self._inner.usage, "ti", 0)
        before_out = getattr(self._inner.usage, "to", 0)
        t0 = time.time()
        try:
            for chunk in self._inner.chat_stream(
                messages, role=role, temperature=temperature, max_tokens=max_tokens
            ):
                yield chunk
        except Exception as exc:
            self._sink.append(
                {
                    "role": role,
                    "model": "",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "seconds": round(time.time() - t0, 2),
                    "streamed": True,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            raise
        after_in = getattr(self._inner.usage, "ti", 0)
        after_out = getattr(self._inner.usage, "to", 0)
        self._sink.append(
            {
                "role": role,
                "model": self._inner.model_for(role),
                "input_tokens": max(0, after_in - before_in),
                "output_tokens": max(0, after_out - before_out),
                "seconds": round(time.time() - t0, 2),
                "streamed": True,
                "ok": True,
                # 流式取的是累加器增量，不是单次响应字段
                "estimated": True,
            }
        )


@dataclass
class AgentRuntime:
    """一次任务运行期共享给所有 Agent 的东西。

    刻意**不包含** TaskContext——Agent 只能通过 ``AgentInput`` 拿到裁剪过的
    输入（见 `core/context.py` 的说明）。这里放的是"运行环境"级别的东西：
    后端、项目目录、策略开关。
    """

    #: denario 的 Denario 门面实例。Agent 通过它委派给既有模块。
    denario: Any
    #: 项目目录（工作区）。
    project_dir: Path
    #: 代码执行策略（默认关闭，见 core/safety.py）。
    policy: ExecutionPolicy = field(default_factory=ExecutionPolicy)
    #: 是否输出详细进度。
    verbose: bool = False
    #: 运行期累积的额外信息（各 Agent 可写入，供事件流展示）。
    notes: dict[str, Any] = field(default_factory=dict)

    def resolve_input_path(self, name: str) -> Path | None:
        """把用户上传的文件名解析成项目里的真实路径。

        **做路径越界检查**——任务书第 9.7/9.8 节要求对文件路径做安全检查。
        只允许项目目录内的文件，任何 ``..`` 或绝对路径一律拒绝。
        """
        if not name:
            return None
        candidate = Path(name)
        if candidate.is_absolute():
            return None
        base = self.project_dir.resolve()
        target = (base / candidate).resolve()
        try:
            target.relative_to(base)
        except ValueError:
            return None
        return target if target.is_file() else None


__all__ = ["AgentRuntime", "TracingBackend"]

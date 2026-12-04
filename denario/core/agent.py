"""智能体步骤的统一抽象。

## 为什么要这个文件

拆模块之前，六个阶段各写各的编排，形状一样但代码不共享。最典型的是
``modules/idea.py`` 和 ``modules/methods.py`` 里的「fast 实现」：

```python
# idea.py
def _idea_maker_node(state: dict) -> dict:
    ps = state["prompt_state"]
    st = state["project"]
    print(f"Maker (iteration {st.idea.iteration + 1})", flush=True)
    messages = P.idea_maker_prompt(ps)
    result = call_llm_stream(st, messages, role="idea_maker", label="idea_maker")
    text = get_block_clean(st, result, "IDEA", role="idea_maker")
    ...

# methods.py
def _methods_fast_node(state: dict) -> dict:
    st = state["project"]
    print("Generating methods...", end="", flush=True)
    messages = P.methods_fast_prompt(state["prompt_state"])
    result = call_llm_stream(st, messages, role="methods_fast", label="methods_fast")
    text = get_block_clean(st, result, "METHODS", role="methods_fast")
    ...
```

七个步骤逐字相同：**打印进度 → 组提示词 → 调 LLM → 抽块 → 写盘 → 记事件
→ 报用量**。差别只在参数。七个近乎相同的副本意味着：改日志格式要改七处，
加超时重试要加七处，漏掉一处就行为不一致。

``AgentStep`` 就是这个重复的抽象。它不是新功能——**它调用的还是原来那几个
函数**（``call_llm`` / ``call_llm_stream`` / ``get_block_clean`` /
``state.log_event``），所以把老节点改写成它之后行为逐字不变。

## 用法

```python
step = AgentStep(
    state,
    role="methods_fast",              # 决定用哪个模型（见 config 的角色映射）
    block="METHODS",                  # 从输出里抽 \begin{METHODS}...\end{METHODS}
    messages=P.methods_fast_prompt(ps),
    start_message="Generating methods...",
    stream=True,
    dest=state.files.methods,         # 抽出来的内容写到这里
    event="methods_written",
)
text = step.run()
```

想额外改状态（比如 idea 要累加迭代次数），用 ``on_text`` 回调：

```python
step = AgentStep(..., on_text=lambda st, text: st.idea.iteration += 1)
```
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from denario.core.agents_util import call_llm, call_llm_stream, get_block_clean

#: ``text_fn(prompt_state) -> messages``。让同一个步骤能在迭代里换提示词
#: （例如 idea 每一轮 Maker 的提示词都不同）。
MessageBuilder = Callable[[dict], list[dict]]


def emit(message: str, *, newline: bool = True, end: str | None = None) -> None:
    """统一的进度输出。

    为什么要收拢：原来各模块自己 ``print``，有的带 ``flush=True`` 有的不带，
    有的用 ``end=""`` 有的用 ``end="\\n"``。收拢后行为一致，也便于以后换成
    结构化日志。
    """
    if end is not None:
        print(message, end=end, flush=True)
    else:
        print(message, flush=True)


@dataclass
class AgentStep:
    """一次「组提示词 → 调 LLM → 抽块 → 落盘」的完整步骤。

    Attributes
    ----------
    state:
        ``ProjectState``。所有读写都经过它（``state.log_event`` /
        ``state.usage`` / ``state.files``），不直接碰文件系统。
    role:
        模型角色。决定用哪个模型，也用于日志与用量统计。
    block:
        要从输出里抽取的 LaTeX 块名（如 ``"IDEA"`` / ``"METHODS"``）。
        抽取失败会自动请 fixer 智能体补救（见 ``agents_util.get_block``）。
    messages / text_fn:
        二选一。``messages`` 是现成的消息列表；``text_fn`` 收 prompt_state
        返回消息，用于提示词每轮都要重算的场景。
    dest:
        抽出来的内容写到哪里。``None`` 表示不落盘（例如中间步骤）。
    event:
        写进事件流的事件名。``None`` 表示不记。
    on_text:
        拿到文本后的额外副作用。签名 ``(state, text) -> None``。
    """

    state: Any
    role: str
    block: str
    messages: list[dict] | None = None
    text_fn: MessageBuilder | None = None
    label: str = ""
    start_message: str = ""
    #: 进度输出是否换行。原来有的节点写 ``print(..., end="")``（不换行，
    #: 好让后面的 ``done ti=...`` 接在同一行），有的换行。保留这个差异，
    #: 否则重构就改变了输出。
    start_newline: bool = True
    stream: bool = True
    dest: Path | None = None
    event: str | None = None
    event_extra: dict = field(default_factory=dict)
    on_text: Callable[[Any, str], None] | None = None
    temperature: float | None = None

    def __post_init__(self) -> None:
        if (self.messages is None) == (self.text_fn is None):
            raise ValueError("messages 与 text_fn 必须且只能给一个")
        if not self.label:
            self.label = self.role

    # -- 执行 ---------------------------------------------------------------

    def run(self, prompt_state: dict | None = None) -> str:
        """跑完这一步，返回抽取并清理过的文本。"""
        if self.start_message:
            if self.start_newline:
                emit(self.start_message)
            else:
                emit(self.start_message, end="")

        messages = self.messages
        if messages is None:
            if prompt_state is None:
                raise ValueError("用 text_fn 时必须传入 prompt_state")
            messages = self.text_fn(prompt_state)  # type: ignore[misc]

        raw = self._call(messages)
        text = get_block_clean(self.state, raw, self.block, role=self.role)

        if self.dest is not None:
            self.dest.write_text(text, encoding="utf-8")
        if self.event:
            self.state.log_event(self.event, chars=len(text), **self.event_extra)
        if self.on_text is not None:
            self.on_text(self.state, text)

        self.report_usage()
        return text

    def _call(self, messages: list[dict]) -> str:
        """走哪条调用路径。保持与改写前完全一致。"""
        if self.stream:
            return call_llm_stream(self.state, messages, role=self.role, label=self.label)
        return call_llm(self.state, messages, role=self.role, label=self.label,
                        temperature=self.temperature)

    def report_usage(self) -> None:
        """报一次累计用量。原来每个节点结尾都有这一行，格式保持一致。"""
        usage = self.state.usage
        emit(f"done ti={usage.ti} to={usage.to}")


__all__ = ["AgentStep", "MessageBuilder", "emit"]

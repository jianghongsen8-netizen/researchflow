"""LangGraph 风格的确定性图运行时（"fast" 分支使用）。

论文第 II B 1 节描述 LangGraph 的三个要素:

1. **节点** 是可调用单元（智能体、函数、工具）；
2. **边** 决定计算流的走向，支持静态边与动态条件边；
3. **图状态** 是一个典型为 Python 类的对象，在节点之间传递，实现智能体通信、
   记忆与协调。LangGraph 同时支持静态图和动态图（例如"根据某个智能体的输出
   决定调用哪个智能体"），并允许循环与中断。

上游把 idea / methods / literature / referee 的 fast 实现和整个 paper 模块写
成了 LangGraph 图。本机没有 LangGraph（且它要求 Python >= 3.9 + 一长串依赖），
因此这里实现一个 API 兼容的最小子集，使上游的图拓扑可以**原样**表达：

    builder = StateGraph(dict)
    builder.add_node("maker", fn)
    builder.add_edge(START, "preprocess_node")
    builder.add_conditional_edges("maker", router)
    builder.add_edge("hater", "maker")            # 循环
    graph = builder.compile()
    final_state = graph.invoke(initial_state)

图拓扑（谁连到谁）与论文/上游一致，差别只在执行引擎由 LangGraph 换成本模块。
节点会在状态字典里写一个 ``__visited__`` 列表，形成可核查的执行轨迹。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

START = "__start__"
END = "__end__"


class GraphRecursionError(RuntimeError):
    """超过最大步数（对应 LangGraph 的同名异常）。"""


class CompiledGraph:
    """编译后的可执行图。"""

    def __init__(
        self,
        nodes: dict[str, Callable[[dict], dict | None]],
        edges: dict[str, str],
        conditional_edges: dict[str, Callable[[dict], str]],
        entry: str,
        recursion_limit: int = 200,
    ) -> None:
        self.nodes = nodes
        self.edges = edges
        self.conditional_edges = conditional_edges
        self.entry = entry
        self.recursion_limit = recursion_limit

    # -- 执行 ------------------------------------------------------------
    def invoke(self, state: dict, config: Any = None) -> dict:
        """从入口节点开始执行，返回最终状态。"""
        current = self.entry
        steps = 0
        trace: list[str] = state.setdefault("__visited__", [])

        while current not in (END, None):
            steps += 1
            if steps > self.recursion_limit:
                raise GraphRecursionError(
                    f"图执行超过 recursion_limit={self.recursion_limit} 步（可能存在死循环）"
                )
            if current not in self.nodes:
                raise KeyError(f"图中不存在节点: {current!r}")

            trace.append(current)
            update = self.nodes[current](state)
            if isinstance(update, dict):
                state.update(update)

            # 条件边优先
            if current in self.conditional_edges:
                nxt = self.conditional_edges[current](state)
                if nxt is None:
                    raise ValueError(f"条件边 {current!r} 返回了 None")
                current = nxt
            else:
                current = self.edges.get(current, END)

        return state

    #: 与 LangGraph 同名，便于脚本迁移
    __call__ = invoke

    # -- 可视化 ----------------------------------------------------------
    def to_mermaid(self) -> str:
        lines = ["graph TD"]
        lines.append(f"    {START} --> {self.entry}")
        for src, dst in self.edges.items():
            lines.append(f"    {src} --> {_mermaid_id(dst)}")
        for src, fn in self.conditional_edges.items():
            lines.append(f"    {src} -.->|{getattr(fn, '__name__', 'router')}| ?")
        return "\n".join(lines)


def _mermaid_id(name: str) -> str:
    return "END" if name == END else name


class StateGraph:
    """与 LangGraph ``StateGraph`` 兼容的最小子集。"""

    def __init__(self, state_schema: Any = None) -> None:
        self.state_schema = state_schema
        self._nodes: dict[str, Callable[[dict], dict | None]] = {}
        self._edges: dict[str, str] = {}
        self._conditional: dict[str, Callable[[dict], str]] = {}
        self._entry: str | None = None
        self._recursion_limit = 200

    # -- 构图 ------------------------------------------------------------
    def add_node(self, name: str, func: Callable[[dict], dict | None]) -> StateGraph:
        self._nodes[name] = func
        return self

    def add_edge(self, start: str, end: str) -> StateGraph:
        if start == START:
            self._entry = end
        else:
            self._edges[start] = end
        return self

    def add_conditional_edges(
        self, start: str, router: Callable[[dict], str], mapping: dict | None = None
    ) -> StateGraph:
        if mapping:
            raw = router

            def mapped(state: dict, _raw=raw, _mapping=mapping) -> str:
                return _mapping[_raw(state)]

            mapped.__name__ = getattr(router, "__name__", "router")
            self._conditional[start] = mapped
        else:
            self._conditional[start] = router
        return self

    def set_entry_point(self, name: str) -> StateGraph:
        self._entry = name
        return self

    # -- 编译 ------------------------------------------------------------
    def compile(self, checkpointer: Any = None, recursion_limit: int = 200) -> CompiledGraph:
        if self._entry is None:
            raise ValueError("图缺少入口节点（请添加 add_edge(START, ...)）")
        self._recursion_limit = recursion_limit
        return CompiledGraph(
            nodes=dict(self._nodes),
            edges=dict(self._edges),
            conditional_edges=dict(self._conditional),
            entry=self._entry,
            recursion_limit=recursion_limit,
        )


class Node:
    """把 ``(state, config)`` 风格函数包装成图节点。

    上游节点签名是 ``fn(state, config)``（LangGraph 约定）；本运行时调用
    ``fn(state)``，因此用 ``Node`` 做适配。
    """

    def __init__(self, func: Callable, config: Any = None) -> None:
        self.func = func
        self.config = config

    def __call__(self, state: dict) -> dict | None:
        try:
            return self.func(state, self.config)
        except TypeError:
            return self.func(state)

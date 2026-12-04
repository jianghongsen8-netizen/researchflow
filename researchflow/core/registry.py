"""统一 Agent 注册表：注册、发现、启用/禁用、统计。

## 为什么需要它

任务书第 4.1 节要求"所有 Agent 通过统一注册机制管理"，第 3.1 节要求
Orchestrator 负责"Agent 注册与发现"。

现状是：`denario` 里 agent 定义散在各阶段模块里，由模块自己把
``AgentSpec`` 列表传给 ``PlanningControl``。那种做法对单个阶段够用，
但产品层需要回答的问题它答不了：

* 系统里一共有哪些 Agent？（跨阶段的全局视图）
* 某个 Agent 现在启用吗？
* 它的执行成功率是多少？
* Planner 给出的子任务要派给 ``engineer``，这个名字存在吗？

所以需要一个**单例注册表**。它是编排器与 Agent 之间唯一的接缝。

## 设计取舍

**不做插件自动发现。** 可以用 ``importlib`` 扫描包来自动注册，
但那会让"系统里有哪些 Agent"变成一个运行期才能知道的动态事实——
文档、前端、测试都难以确定。这里坚持**显式注册**
（:func:`researchflow.agents.build_all` 里一行一个），代价是加 Agent 要改一处，
换来的是任何时刻都能静态列出全部 Agent。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from researchflow.core.protocol import AgentSpec, AgentStats
from researchflow.core.types import SchemaError


class AgentNotFoundError(KeyError):
    """请求的 agent_id 未注册。

    继承 ``KeyError`` 是为了让 ``except KeyError`` 的既有代码也能捕获，
    同时提供一个专门的类型供测试断言。
    """

    def __init__(self, agent_id: str, known: list[str]) -> None:
        super().__init__(
            f"未注册的 Agent {agent_id!r}；已注册: {', '.join(sorted(known)) or '（无）'}"
        )
        self.agent_id = agent_id


class AgentDisabledError(RuntimeError):
    """请求的 Agent 已注册但被禁用。"""

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"Agent {agent_id!r} 已被禁用，不能执行任务")
        self.agent_id = agent_id


class AgentRegistry:
    """Agent 的注册与发现。

    实例化而不是全局单例，是为了让测试能拿到干净的表；
    进程级的共享实例由 :func:`get_registry` 提供。
    """

    def __init__(self) -> None:
        self._agents: dict[str, AgentSpec] = {}
        self._order: list[str] = []

    # -- 注册 ------------------------------------------------------------

    def register(self, spec: AgentSpec, *, replace: bool = False) -> AgentSpec:
        """注册一个 Agent。

        ``replace=False`` 时重复注册直接报错——静默覆盖会让"到底哪个定义
        生效"变得不可知，这类问题在调试时极难定位。
        """
        spec.validate()
        if spec.agent_id in self._agents and not replace:
            raise SchemaError(
                f"Agent {spec.agent_id!r} 已经注册过了。"
                f"要覆盖请显式传 replace=True。"
            )
        if spec.stats is None:
            spec.stats = AgentStats()
        if spec.agent_id not in self._agents:
            self._order.append(spec.agent_id)
        self._agents[spec.agent_id] = spec
        return spec

    def register_all(self, specs: list[AgentSpec], *, replace: bool = False) -> None:
        for spec in specs:
            self.register(spec, replace=replace)

    def unregister(self, agent_id: str) -> None:
        if agent_id not in self._agents:
            raise AgentNotFoundError(agent_id, list(self._agents))
        del self._agents[agent_id]
        self._order.remove(agent_id)

    def clear(self) -> None:
        self._agents.clear()
        self._order.clear()

    # -- 发现 ------------------------------------------------------------

    def get(self, agent_id: str, *, require_enabled: bool = False) -> AgentSpec:
        """按 id 取 Agent。找不到抛 :class:`AgentNotFoundError`。"""
        try:
            spec = self._agents[agent_id]
        except KeyError:
            raise AgentNotFoundError(agent_id, list(self._agents)) from None
        if require_enabled and not spec.enabled:
            raise AgentDisabledError(agent_id)
        return spec

    def has(self, agent_id: str) -> bool:
        return agent_id in self._agents

    def ids(self) -> list[str]:
        """注册顺序的 id 列表（稳定顺序，便于前端与文档）。"""
        return list(self._order)

    def all(self, *, enabled_only: bool = False) -> list[AgentSpec]:
        return [
            self._agents[i]
            for i in self._order
            if not enabled_only or self._agents[i].enabled
        ]

    def __len__(self) -> int:
        return len(self._agents)

    def __iter__(self) -> Iterator[AgentSpec]:
        return iter(self.all())

    def __contains__(self, agent_id: object) -> bool:
        return isinstance(agent_id, str) and agent_id in self._agents

    # -- 启用 / 禁用 -----------------------------------------------------

    def set_enabled(self, agent_id: str, enabled: bool) -> AgentSpec:
        """启用或禁用一个 Agent（任务书第 4.5 节）。"""
        spec = self.get(agent_id)
        spec.enabled = bool(enabled)
        return spec

    # -- 统计 ------------------------------------------------------------

    def record_execution(
        self,
        agent_id: str,
        *,
        ok: bool,
        seconds: float,
        tokens: int = 0,
        retries: int = 0,
        error: str = "",
        at: str = "",
    ) -> None:
        """记一次执行。编排器在每次 Agent 跑完后调用。

        统计落在 ``AgentSpec.stats`` 上而不是注册表自己的字典里，
        这样 ``GET /agents/{id}`` 返回的 spec 自带统计，不需要二次查询。
        """
        spec = self.get(agent_id)
        if spec.stats is None:
            spec.stats = AgentStats()
        spec.stats.record(
            ok=ok, seconds=seconds, tokens=tokens, retries=retries, error=error, at=at
        )

    # -- 供 Planner 使用 -------------------------------------------------

    def catalog(self, *, enabled_only: bool = True) -> list[dict[str, Any]]:
        """给 Planner 看的 Agent 目录。

        **只给描述性字段，不给 handler、不给 prompt 全文**——
        Planner 只需要知道"有哪些可用的 Agent、各自擅长什么"。
        把 prompt 全文塞给规划模型既浪费 token，也会让它试图模仿内容
        而不是做规划。
        """
        return [
            {
                "agent_id": s.agent_id,
                "name": s.name,
                "description": s.description,
                "capabilities": list(s.capabilities),
                "executes_code": s.executes_code,
            }
            for s in self.all(enabled_only=enabled_only)
        ]

    def snapshot(self) -> list[dict[str, Any]]:
        """完整快照，供前端 Agents 页面使用。"""
        return [s.to_dict() for s in self.all()]

    # -- 校验 Helper -----------------------------------------------------

    def validate_agent_ids(self, ids: list[str]) -> None:
        """校验一组 agent_id 是否都已注册且启用。

        在计划生成后立刻调用，能在花任何 token 之前发现"计划指向了
        不存在的 Agent"。
        """
        unknown = [i for i in ids if not self.has(i)]
        if unknown:
            raise AgentNotFoundError(unknown[0], list(self._agents))
        disabled = [i for i in ids if not self.get(i).enabled]
        if disabled:
            raise AgentDisabledError(disabled[0])


#: 进程级默认注册表。
_DEFAULT: AgentRegistry | None = None


def get_registry(*, reload: bool = False) -> AgentRegistry:
    """取进程级注册表，按需构建。

    延迟构建的原因：``researchflow.agents`` 会 import ``denario`` 的子模块，
    而导入 ``denario`` 有一定开销。让 core 层保持轻量，只有在真的要用
    Agent 时才付这个代价。
    """
    global _DEFAULT
    if _DEFAULT is None or reload:
        from researchflow.agents import build_all

        reg = AgentRegistry()
        reg.register_all(build_all())
        _DEFAULT = reg
    return _DEFAULT


__all__ = [
    "AgentDisabledError",
    "AgentNotFoundError",
    "AgentRegistry",
    "get_registry",
]

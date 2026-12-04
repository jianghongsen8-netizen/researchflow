"""专业分析工具的注册与发现。

## 与 ``core/registry.py``（Agent 注册表）的关系

结构上刻意与它对称，取舍也一致：

* **显式注册**，不做插件自动扫描。理由同 Agent 注册表：自动发现会让
  "系统里有哪些工具"变成只有运行期才知道的事实，文档、前端、测试都无法
  静态确定。
* **实例化而非全局单例**，进程级共享实例由 :func:`get_tool_registry` 提供，
  这样测试能拿到干净的表。
* **只给描述性字段。** 给 Planner 看的目录 (:meth:`ToolRegistry.catalog`)
  不含 ``runner``，只含 id/描述/参数/单位。把实现塞给规划模型既浪费
  token，也会诱导它去"模仿"实现细节而不是做规划。

## ``ToolSpec`` 里的 ``owner_agents``

``AgentSpec.allowed_tools`` 是"这个 Agent 被允许用哪些工具"，
``ToolSpec.owner_agents`` 是"这个工具允许被哪些 Agent 调用"。两者是
**同一条约束的两个视角**，必须一致；:func:`validate_against_agents`
负责核对，避免出现"Agent 声明能用某个工具，但那个工具不认它"的半连通状态。
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from researchflow.core.types import SchemaError

#: 工具执行器签名：收一份已校验的输入 dict，返回 :class:`ToolResult`。
ToolRunner = Callable[[dict[str, Any]], "ToolResult"]

#: **内置能力标签**：出现在 ``AgentSpec.allowed_tools`` 里，但系统里并**没有**
#: 对应的可调用工具对象。
#:
#: 这是改造前就存在的事实，不是新增设计。审计结论：
#:
#: * ``code_execution`` —— Engineer 的实际动作是把整段分析委派给
#:   ``denario.modules.analysis.run_analysis``，并没有一个叫这个名字的函数。
#: * ``literature_search`` —— Literature 的实际动作是委派
#:   ``denario.modules.literature.run_literature``。
#:
#: 保留这些标签是**诚实的**（它们描述能力归属），但必须在代码里写清楚它们
#: 不是工具，否则"注册表里查不到"会被误读成"注册表漏注册了"。
#: 真正的工具（例如 ``btc_fit``）必须注册并出现在这里之外。
BUILTIN_CAPABILITIES = frozenset({"code_execution", "literature_search"})


@dataclass
class ToolParam:
    """工具的一个输入参数。用来生成给 Planner/前端看的契约。"""

    name: str
    #: 类型描述，例如 ``"str"`` / ``"number"`` / ``"list[number]"``。
    type: str
    description: str
    required: bool = False
    #: 默认值（``None`` 表示无默认；必填项必须显式给出）。
    default: Any = None
    unit: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "description": self.description,
            "required": self.required,
            "default": self.default,
            "unit": self.unit,
        }


@dataclass
class ToolResult:
    """一次工具调用的结果。

    ``ok=False`` 时 ``error`` 必须非空，且 :attr:`artifacts` 里**不能**
    塞入看起来像结果的数据 —— 失败就是失败（``AgentOutput`` 同款约定）。
    """

    ok: bool
    #: 简短结论，给事件流与摘要用。
    summary: str = ""
    #: 结构化输出（下游 Agent 直接读这个，不解析 summary）。
    outputs: dict[str, Any] = field(default_factory=dict)
    #: 产出的文件（项目内相对路径 → 说明）。
    artifacts: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    #: 退出码（子进程执行时有意义；纯 in-process 调用为 0）。
    returncode: int = 0
    seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "summary": self.summary,
            "outputs": self.outputs,
            "artifacts": self.artifacts,
            "error": self.error,
            "returncode": self.returncode,
            "seconds": self.seconds,
        }


@dataclass
class ToolSpec:
    """一个专业分析工具的定义。"""

    tool_id: str
    name: str
    description: str
    #: 输入参数契约。
    params: list[ToolParam] = field(default_factory=list)
    #: 输出字段 → 单位/说明。前端与 Writer 据此渲染参数结果表。
    outputs: dict[str, str] = field(default_factory=dict)
    #: 允许调用本工具的 Agent。
    owner_agents: list[str] = field(default_factory=list)
    #: 该工具声明会执行代码（跑脚本/子进程），必须诚实标注。
    executes_code: bool = True
    #: 是否需要显式授权（``ExecutionPolicy.allow_code_execution``）。
    requires_authorization: bool = True
    #: 典型耗时（秒），用于预算提示，不是硬限制。
    typical_seconds: float = 5.0
    #: 关键词。仅在 Planner **没有**指定工具时用于确定性兜底推断，
    #: 不是"自动选择工具"的常规路径（见 :func:`select_tools`）。
    keywords: list[str] = field(default_factory=list)
    runner: ToolRunner | None = None

    def to_dict(self, *, include_runner: bool = False) -> dict[str, Any]:
        out = {
            "tool_id": self.tool_id,
            "name": self.name,
            "description": self.description,
            "params": [p.to_dict() for p in self.params],
            "outputs": dict(self.outputs),
            "owner_agents": list(self.owner_agents),
            "executes_code": self.executes_code,
            "requires_authorization": self.requires_authorization,
            "typical_seconds": self.typical_seconds,
            "keywords": list(self.keywords),
            "has_runner": self.runner is not None,
        }
        if include_runner:
            out["runner"] = repr(self.runner)
        return out

    def validate(self) -> None:
        where = f"工具 {self.tool_id!r}"
        if not self.tool_id or not self.tool_id.replace("_", "").isalnum():
            raise SchemaError(f"{where}: tool_id 必须是非空字母数字下划线组合")
        if not self.description:
            raise SchemaError(f"{where}: description 不能为空——Planner 靠它判断该不该用")
        if self.runner is None or not callable(self.runner):
            raise SchemaError(f"{where}: 没有可调用的 runner，工具无法真正执行")
        if not self.owner_agents:
            raise SchemaError(
                f"{where}: owner_agents 不能为空——没有任何 Agent 能调用它，"
                f"这个工具就是死代码"
            )
        names = [p.name for p in self.params]
        if len(names) != len(set(names)):
            raise SchemaError(f"{where}: params 里有重名参数")


class ToolRegistry:
    """工具的注册与发现。"""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._order: list[str] = []

    # -- 注册 ------------------------------------------------------------

    def register(self, spec: ToolSpec, *, replace: bool = False) -> ToolSpec:
        spec.validate()
        if spec.tool_id in self._tools and not replace:
            raise SchemaError(
                f"工具 {spec.tool_id!r} 已经注册过了。要覆盖请显式传 replace=True。"
            )
        if spec.tool_id not in self._tools:
            self._order.append(spec.tool_id)
        self._tools[spec.tool_id] = spec
        return spec

    def register_all(self, specs: list[ToolSpec], *, replace: bool = False) -> None:
        for spec in specs:
            self.register(spec, replace=replace)

    def clear(self) -> None:
        self._tools.clear()
        self._order.clear()

    # -- 发现 ------------------------------------------------------------

    def get(self, tool_id: str, *, require_enabled: bool = True) -> ToolSpec:
        try:
            spec = self._tools[tool_id]
        except KeyError:
            known = ", ".join(sorted(self._tools)) or "（无）"
            raise KeyError(f"未注册的工具 {tool_id!r}；已注册: {known}") from None
        return spec

    def has(self, tool_id: str) -> bool:
        return tool_id in self._tools

    def ids(self) -> list[str]:
        return list(self._order)

    def all(self) -> list[ToolSpec]:
        return [self._tools[i] for i in self._order]

    def for_agent(self, agent_id: str) -> list[ToolSpec]:
        """这个 Agent 被允许调用的工具。"""
        return [t for t in self.all() if agent_id in t.owner_agents]

    def resolve_for_agent(self, agent_id: str, tool_id: str) -> ToolSpec | None:
        """取工具，但**校验它是否属于这个 Agent**。

        返回 ``None`` 表示"这个名字的工具存在/不存在，或者不归你"——
        调用方据此决定是报错还是回退，而不是拿到一个越权的工具。
        """
        spec = self._tools.get(tool_id)
        if spec is None or agent_id not in spec.owner_agents:
            return None
        return spec

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, tool_id: object) -> bool:
        return isinstance(tool_id, str) and tool_id in self._tools

    def __iter__(self) -> Iterator[ToolSpec]:
        return iter(self.all())

    # -- 供 Planner / 前端使用 -------------------------------------------

    def catalog(self) -> list[dict[str, Any]]:
        """给 Planner 看的工具目录：**只有描述，没有实现**。"""
        return [
            {
                "tool_id": t.tool_id,
                "name": t.name,
                "description": t.description,
                "owner_agents": list(t.owner_agents),
                "params": [
                    {"name": p.name, "type": p.type, "description": p.description}
                    for p in t.params
                ],
                "outputs": dict(t.outputs),
            }
            for t in self.all()
        ]

    def snapshot(self) -> list[dict[str, Any]]:
        """完整快照，供前端"工具"展示区使用。"""
        return [t.to_dict() for t in self.all()]

    def validate_against_agents(self, agent_specs: list[Any]) -> list[str]:
        """核对 Agent 声明的 ``allowed_tools`` 与工具声明的 ``owner_agents``。

        返回不一致的描述列表（空 = 一致）。**只报告，不自动修**：
        自动补权限会把"某处写错了"这件事掩盖掉，而这类错误的表现是
        "工具明明注册了却调不动"，很难查。

        ## ``BUILTIN_CAPABILITIES`` 为什么必须存在

        改造前，``literature`` 声明 ``literature_search``、``engineer`` 声明
        ``code_execution``，而这两个名字在系统里**没有任何可调用对象**
        （审计结论：全仓库只有声明、展示与测试断言，没有使用点）。
        它们描述的是"这个 Agent 具备这类能力"，不是"有一张可执行表"。

        把这个事实显式写出来（而不是删掉声明、也不是假装它们是工具），
        本函数才能对**真正的工具**保持严格：一个注册过的工具若没被任何
        Agent 声明，或者某个 Agent 声明了一个既非内置能力、又不在注册表
        里的名字，都会被报出来。
        """
        problems: list[str] = []
        by_agent = {getattr(s, "agent_id", ""): s for s in agent_specs}
        for t in self.all():
            for agent_id in t.owner_agents:
                spec = by_agent.get(agent_id)
                if spec is None:
                    problems.append(
                        f"工具 {t.tool_id!r} 声明归 {agent_id!r} 使用，但没有这个 Agent"
                    )
                elif t.tool_id not in (spec.allowed_tools or []):
                    problems.append(
                        f"工具 {t.tool_id!r} 声明归 {agent_id!r} 使用，"
                        f"但 {agent_id!r} 的 allowed_tools 里没有它"
                    )
        for spec in agent_specs:
            for name in spec.allowed_tools or []:
                if not self.has(name):
                    if name not in BUILTIN_CAPABILITIES:
                        problems.append(
                            f"Agent {spec.agent_id!r} 声明了工具 {name!r}："
                            f"它既不在工具注册表里，也不是已知的内置能力标签"
                            f"（{sorted(BUILTIN_CAPABILITIES)}）"
                        )
                    continue
                tool = self.get(name)
                if spec.agent_id not in tool.owner_agents:
                    problems.append(
                        f"Agent {spec.agent_id!r} 声明了工具 {name!r}，"
                        f"但该工具的 owner_agents={tool.owner_agents} 不含它"
                    )
        return problems


#: 进程级默认注册表。
_DEFAULT: ToolRegistry | None = None


def get_tool_registry(*, reload: bool = False) -> ToolRegistry:
    """取进程级工具注册表，按需构建。"""
    global _DEFAULT
    if _DEFAULT is None or reload:
        from researchflow.tools.btc_fit import build_btc_fit_tool

        reg = ToolRegistry()
        reg.register_all([build_btc_fit_tool()])
        _DEFAULT = reg
    return _DEFAULT


def select_tools(
    registry: ToolRegistry,
    *,
    agent_id: str,
    requested: list[str] | None = None,
    text: str = "",
) -> tuple[list[str], str]:
    """决定一次 Agent 执行要用哪些工具，返回 ``(tool_ids, 依据说明)``。

    ## 两条路径，优先级严格

    1. **显式指定**（Planner 在节点 ``payload.tools`` 里写了工具名，或编排
       选项里给了 ``tools``）。这是正常路径 —— 用什么工具是**计划**的一
       部分，应当由规划产生并且在前端"研究方案确认"里可见可审。
    2. **确定性兜底**：显式没有指定时，按关键词在需求原文里匹配，且
       **只在唯一命中**时才采用。命中 0 个或多个都返回空列表，
       交给 Engineer 走通用的代码执行路径。

    ## 为什么兜底只做"唯一命中"

    "自动挑工具"是很容易写出静默错误的地方：一旦关键词表与需求措辞不
    吻合，挑错了工具，表现是"结果算出来了但算的是别的东西"。
    所以这里宁可**不挑**（回退到通用路径，Engineer 会如实报告它没找到
    可用的专业工具），也不做模糊匹配。

    不在这里调用 LLM：选择工具属于规划决策，模型参与的唯一正当位置是
    第 1 条（Planner 产出计划时），而不是在执行期悄悄再问一次。
    """
    by_agent = {t.tool_id: t for t in registry.for_agent(agent_id)}

    explicit = [t for t in (requested or []) if t]
    if explicit:
        unknown = [t for t in explicit if t not in by_agent and t != "code_execution"]
        if unknown:
            return [], (
                f"计划指定的工具 {unknown} 不存在或不归 {agent_id!r} 调用；"
                f"该 Agent 可用: {sorted(by_agent)}"
            )
        usable = [t for t in explicit if t in by_agent]
        if usable:
            return usable, "由计划显式指定"

    if not text:
        return [], "计划未指定工具，且没有可用于推断的文本"

    hits = [
        t.tool_id
        for t in by_agent.values()
        if any(k and k in text for k in t.keywords)
    ]
    if len(hits) == 1:
        return hits, f"计划未指定工具；需求文本唯一命中 {hits[0]!r} 的关键词，按兜底规则采用"
    if len(hits) > 1:
        return [], (
            f"计划未指定工具；需求文本同时命中 {hits}，模糊匹配不可靠，"
            f"回退到通用代码执行路径"
        )
    return [], "计划未指定工具，需求文本也没有命中任何专业工具"


__all__ = [
    "BUILTIN_CAPABILITIES",
    "ToolParam",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "get_tool_registry",
    "select_tools",
]

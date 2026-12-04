"""统一 Agent 注册与执行协议。

## 这份协议要解决的具体问题

现有代码里描述一个 agent 的是 ``AgentSpec``（`denario/core/planning_control.py:48`），
它只有四个字段：``name`` / ``instructions`` / ``handler`` / ``description``。
那四个字段足够驱动 Planning & Control 循环，但**不足以做产品**：

* 没有 ``input_schema`` / ``output_schema`` → 前端无法渲染协议，也无法校验
* 没有 ``allowed_tools`` → 无法回答"这个 agent 能干什么"
* 没有 ``timeout`` / ``max_retries`` → 重试与超时只能写死在调用点
* 没有统计 → Agents 页面上的执行次数/成功率/平均耗时无数据来源

所以这里定义 ``AgentSpec``（产品级），字段对应任务书第四节列出的 12 项。
**它与 denario 的 ``AgentSpec`` 同名但不同物**，这是刻意的：两者职责不同，
不该强行合并——合并会让 `denario/` 的既有行为和 78 个测试暴露在风险下。

想知道某个 Agent 实际调用了什么，看它的 ``execution_handler``；
想知道它声明了什么能力，看 ``capabilities``。**两者必须一致**——
测试会检查这种一致性（见 `tests/test_researchflow_registry.py`）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from researchflow.core.types import AgentInput, AgentOutput, SchemaError

#: 执行处理器签名。
#:
#: 收 ``AgentInput`` + 运行期上下文，返回 ``AgentOutput``。
#: 用 ``Any`` 标注上下文是为了避免 core 层反向依赖 orchestrator。
AgentHandler = Callable[[AgentInput, Any], AgentOutput]


@dataclass
class ModelConfig:
    """一个 Agent 的模型配置。

    ``role`` 是**关键**：它不是模型名，而是 `denario/core/config.py` 里
    ``DEFAULT_MODEL_ROLES`` 的键。这样做的原因：

    * 模型名会在 Settings 里被用户改，而角色名是稳定的
    * `denario` 的调用链本来就按角色取模型（``backend.chat(role=...)``），
      沿用同一套键就不需要任何适配层
    * 任务书第 4.4 节要求"支持不同 Agent 使用相同或不同的底层 LLM"——
      多个 Agent 指向同一 role 即"相同"，指向不同 role 即"不同"
    """

    role: str
    #: 可选的显式覆盖。为空时由 denario 的角色映射决定。
    model_override: str = ""
    temperature: float | None = None
    max_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "model_override": self.model_override,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }


@dataclass
class AgentSpec:
    """产品级 Agent 定义。字段对应任务书第四节的 12 项要求。

    刻意**不做成继承体系**。任务书第 4.8 节：

    > 不要为了形式上的独立性重复创建大量高度相似的 Agent 类。

    七个 Agent 的差异全部落在**数据**上（instructions、capabilities、
    allowed_tools、handler），而不是类结构上。所以只有一个 ``AgentSpec``
    数据类 + 七个**工厂函数**。
    """

    #: 稳定标识符，用于计划、事件、持久化。改它等于破坏历史数据兼容。
    agent_id: str
    name: str
    description: str
    #: 声明的能力列表。会展示在前端，也用于 Planner 决定派活。
    capabilities: list[str] = field(default_factory=list)
    #: 系统提示词。**真实生效**的那个——handler 必须真的把它用上，
    #: 否则前端展示的 prompt 与实跑不一致，这正是任务书禁止的。
    system_prompt: str = ""
    model_config: ModelConfig = field(default_factory=lambda: ModelConfig(role="default"))
    #: 输入字段名 → 说明。空 dict 表示接受任意输入。
    input_schema: dict[str, str] = field(default_factory=dict)
    #: 输出 artifact 键 → 说明。
    output_schema: dict[str, str] = field(default_factory=dict)
    #: 允许使用的工具名。空列表 = 不允许任何工具。
    allowed_tools: list[str] = field(default_factory=list)
    timeout: float = 600.0
    max_retries: int = 1
    execution_handler: AgentHandler | None = None
    #: 是否启用。禁用后编排器不会把任务派给它。
    enabled: bool = True
    #: 该 Agent 是否会执行代码。**必须诚实标注**——见 core/safety 相关说明。
    executes_code: bool = False
    #: 运行期统计。
    stats: AgentStats | None = None

    def to_dict(self, *, include_handler: bool = False) -> dict[str, Any]:
        out = {
            "agent_id": self.agent_id,
            "name": self.name,
            "description": self.description,
            "capabilities": list(self.capabilities),
            "system_prompt": self.system_prompt,
            "model_config": self.model_config.to_dict(),
            "input_schema": dict(self.input_schema),
            "output_schema": dict(self.output_schema),
            "allowed_tools": list(self.allowed_tools),
            "timeout": self.timeout,
            "max_retries": self.max_retries,
            "enabled": self.enabled,
            "executes_code": self.executes_code,
            "has_handler": self.execution_handler is not None,
            "stats": (self.stats or AgentStats()).to_dict(),
        }
        if include_handler:
            out["execution_handler"] = repr(self.execution_handler)
        return out

    def validate(self) -> None:
        """注册前校验。宁可注册时报错，也不要跑到一半才发现字段没填。"""
        where = f"Agent {self.agent_id!r}"
        if not self.agent_id or not self.agent_id.replace("_", "").isalnum():
            raise SchemaError(
                f"{where}: agent_id 必须是非空的字母数字下划线组合，实际 {self.agent_id!r}"
            )
        if not self.name:
            raise SchemaError(f"{where}: name 不能为空")
        if not self.description:
            raise SchemaError(
                f"{where}: description 不能为空——它是 Planner 决定派活的依据"
            )
        if not self.capabilities:
            raise SchemaError(f"{where}: capabilities 不能为空")
        if self.execution_handler is None:
            raise SchemaError(
                f"{where}: 没有 execution_handler。任务书第 4 节要求每个 Agent "
                f"必须有实际执行职责，不能只在前端展示名称"
            )
        if not callable(self.execution_handler):
            raise SchemaError(f"{where}: execution_handler 不可调用")
        if self.timeout <= 0:
            raise SchemaError(f"{where}: timeout 必须为正数，实际 {self.timeout}")
        if self.max_retries < 0:
            raise SchemaError(f"{where}: max_retries 不能为负，实际 {self.max_retries}")
        if self.executes_code and "code_execution" not in self.allowed_tools:
            raise SchemaError(
                f"{where}: 声明了 executes_code=True，但 allowed_tools 里没有 "
                f"'code_execution'。这两处必须一致，否则权限声明是假的"
            )


@dataclass
class AgentStats:
    """一个 Agent 的累计执行统计。

    任务书第 6.4 节要求 Agents 页面展示执行次数/成功率/平均耗时。
    **没有真实记录时必须是 0 而不是编造值**，所以这里从全 0 开始累加。
    """

    executions: int = 0
    successes: int = 0
    failures: int = 0
    total_seconds: float = 0.0
    total_tokens: int = 0
    total_retries: int = 0
    last_run_at: str = ""
    last_error: str = ""

    def record(self, *, ok: bool, seconds: float, tokens: int = 0,
               retries: int = 0, error: str = "", at: str = "") -> None:
        self.executions += 1
        if ok:
            self.successes += 1
        else:
            self.failures += 1
            self.last_error = error
        self.total_seconds += max(0.0, seconds)
        self.total_tokens += max(0, tokens)
        self.total_retries += max(0, retries)
        if at:
            self.last_run_at = at

    @property
    def success_rate(self) -> float | None:
        """成功率。**没有执行过时返回 None 而不是 0**——
        "0% 成功率"和"还没跑过"是完全不同的两件事，前者会误导。
        """
        if self.executions == 0:
            return None
        return self.successes / self.executions

    @property
    def avg_seconds(self) -> float | None:
        if self.executions == 0:
            return None
        return self.total_seconds / self.executions

    def to_dict(self) -> dict[str, Any]:
        rate = self.success_rate
        avg = self.avg_seconds
        return {
            "executions": self.executions,
            "successes": self.successes,
            "failures": self.failures,
            "total_seconds": round(self.total_seconds, 2),
            "total_tokens": self.total_tokens,
            "total_retries": self.total_retries,
            "last_run_at": self.last_run_at,
            "last_error": self.last_error,
            # None 会序列化成 JSON null，前端据此显示"暂无数据"
            "success_rate": None if rate is None else round(rate, 4),
            "avg_seconds": None if avg is None else round(avg, 2),
        }


__all__ = ["AgentHandler", "AgentSpec", "AgentStats", "ModelConfig"]

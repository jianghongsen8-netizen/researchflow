"""ResearchFlow 专业分析工具的注册表与内置工具。

## 为什么需要这一层（审计结论）

审计现有仓库得到的**事实**（不是推断）：

* ``AgentSpec.allowed_tools`` 只是一个**声明字段**。``core/protocol.py`` 里
  它唯一的强制性约束是"``executes_code=True`` 的 Agent 必须声明
  ``code_execution``"。
* 全仓库检索 ``allowed_tools`` / ``code_execution`` 的**使用点**只有：
  前端展示（``web/api.py:328``）、测试断言（``tools/verify_agents.py``）、
  以及上面那条校验。**没有任何地方存在一张"工具表"**，
  也没有任何 handler 按名字去取一个工具来执行。

也就是说：改造之前，``allowed_tools=["code_execution"]`` 描述的是
"这个 Agent 可以执行代码"，但系统里**并不存在一个叫 ``code_execution``
的可调用对象**。Engineer 实际干的事是把整段分析委派给
``denario.modules.analysis.run_analysis``。

## 本层的定位

在**最小改动**的前提下补上这套机制：

* :mod:`researchflow.tools.registry` —— 工具注册表（显式注册，与 Agent
  注册表同一套设计取舍：不自动发现，随时可静态列出）。
* :mod:`researchflow.tools.btc_fit` —— 一维对流弥散（ADE）突破曲线参数
  拟合工具。**可复用、路径可传、产物归属 Project/Run。**

## 刻意不做的事

* **不给任何新 Agent。** 七个 Agent 不变，工具由 Engineer 调用。
* **不是把独立脚本包一层。** ``rf_case/run_case.py`` 把工作距离、初值、
  边界、随机种子、输出名全部写死，且只从 ``__file__`` 的父目录读数据；
  本层是重写的可复用实现（见 ``btc_fit`` 模块文档里的逐条对照）。
* **不读预生成结果。** 工具每次调用都必须重新读输入 CSV 并重新求解，
  绝不读取 ``rf_case/fit_metrics.csv`` 作为新结果。
"""

from researchflow.tools.registry import (
    BUILTIN_CAPABILITIES,
    ToolParam,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    get_tool_registry,
    select_tools,
)

__all__ = [
    "BUILTIN_CAPABILITIES",
    "ToolParam",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "get_tool_registry",
    "select_tools",
]

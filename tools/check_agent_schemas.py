"""核对每个 Agent 的 input_schema 与实际用到的 payload 键是否一致。

## 为什么值得单独查

``input_schema`` 不只是文档 —— 编排器按它裁剪交给 Agent 的载荷
（``TaskContext.payload_for(keys)``）。所以：

* **声明了但没用** → 白白把上游产物塞进来，浪费上下文，
  也让人误以为该 Agent 会考虑那个输入。
* **用了但没声明** → 编排器不会传，handler 永远拿到 ``None``，
  而且**不报错**，表现为"这个能力好像没生效"。

第二种是静默故障，最难查。本脚本把两种都列出来。
"""

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

from researchflow.agents import build_all  # noqa: E402

#: 由编排器直接注入、不经过 Artifact 解析的键，声明与否都合理。
INJECTED = {
    "requirement",   # 编排器始终提供
    "options",       # 编排器始终提供
    "available_agents",  # 只给 Planner，编排器直接注入
    "uploads",           # 只给 Planner，编排器直接注入
}

problems: list[str] = []
warnings: list[str] = []
for spec in build_all():
    handler = spec.execution_handler
    if handler is None:
        problems.append(f"{spec.agent_id}: 没有 handler")
        continue

    # handler 可能是个闭包；把**整个模块**的源码都算上，因为键经常通过
    # 局部变量间接取用（例如 `XC = payload.get("x")` 之后再 `XC["key"]`），
    # 或者被传进 helper 函数。只扫 handler 本体会产生大量假阳性。
    mod = sys.modules.get(handler.__module__)
    src = Path(mod.__file__).read_text(encoding="utf-8") if mod else ""

    # 直接取键。
    #
    # 必须用 (?<!\.) 排除 `n.payload.get(...)` —— 那是**计划节点**的 payload
    # （PlanNode.payload），跟这里要查的 AgentInput.payload 是两个不同的对象。
    # 不排除会产生假阳性：planner 模块里 `n.payload.get("stage")` 被误报成
    # "AgentInput 用了未声明的 stage"。（第一版就是这么误报的。）
    direct = r'(?<!\.)payload\.get\(\s*["\'](\w+)["\']'
    direct_item = r'(?<!\.)payload\[\s*["\'](\w+)["\']'
    used = set(re.findall(direct, src))
    used |= set(re.findall(direct_item, src))
    # 间接取键：把 payload 的片段赋给局部变量后再取（如 XC = payload.get("x") 之后 XC["k"]）。
    # 这类只在**同一个模块**内成立，所以扫全模块是合理的。
    used |= set(re.findall(r'\b\w+\.get\(\s*["\'](\w+)["\']', src))
    used |= set(re.findall(r'\b\w+\[\s*["\'](\w+)["\']\s*\]', src))
    used |= set(re.findall(r'\b\w+\[\s*["\'](\w+)["\']\s*\]', src))

    declared = set(spec.input_schema)
    unused = sorted(declared - used - INJECTED)
    undeclared = sorted(set(re.findall(direct, src)) - declared - INJECTED)

    print(f"{spec.agent_id}")
    print(f"  声明 {len(declared)} 个: {sorted(declared)}")
    if undeclared:
        print(f"  ✗ 使用了但没声明（编排器不会传 → 永远拿到 None）: {undeclared}")
        problems.append(f"{spec.agent_id}: 未声明 {undeclared}")
    if unused:
        print(f"  ⚠ 声明了但全模块内找不到使用点: {unused}")
        warnings.append(f"{spec.agent_id}: {unused}")
    if not unused and not undeclared:
        print("  ✓ 一致")
    print()

print("=" * 66)
if problems:
    print(f"发现 {len(problems)} 个真问题（未声明 → 静默拿到 None）：")
    for p in problems:
        print(f"  - {p}")
if warnings:
    print(f"发现 {len(warnings)} 个待确认项（声明但未见使用）：")
    for w in warnings:
        print(f"  - {w}")
    print()
    print("说明：'声明了但没用'不会导致故障，但会白送上下文并误导读者。")
    print("      需要人工确认后决定是删声明还是接上用法。")
if not problems and not warnings:
    print("全部一致")
# 有"未声明"才算硬失败；"声明但没用"是待确认项，不算失败
raise SystemExit(1 if problems else 0)

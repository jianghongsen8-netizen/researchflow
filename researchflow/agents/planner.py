"""Planner Agent —— 任务规划智能体。

## 职责（任务书第 3.2 节）

需求理解、任务拆解、任务依赖关系构建、执行顺序设计、Agent 分配。
输出**结构化任务计划**，而不是仅有自然语言描述。

## 它怎么工作

1. 拿用户需求 + 可用 Agent 目录（来自注册表，不是硬编码列表）
2. 调 LLM 产出规划
3. **解析成结构化 TaskPlan**，解析失败则回退到安全模板并如实记录

## 两个刻意的设计

**第一，Planner 不能凭空发明 agent_id。**
它只看到注册表给它的目录，产出的每个 ``sub_task_agent`` 都会被
`registry.validate_agent_ids` 校验。指向不存在的 Agent 会被拒绝并记录，
而不是让任务跑到中途才发现。

**第二，失败时不硬撑。**
如果 LLM 输出无法解析成合法计划，回退到「默认科研工作流」模板
（`orchestrator.workflows`），并在 ``rationale`` 里写明发生了回退。
**不假装 LLM 规划成功了**——那会让评测结果失真。
"""

from __future__ import annotations

import json
import re
from typing import Any

from denario.core.parsing import robust_json
from researchflow.agents._base import make_spec, run_delegated
from researchflow.core.protocol import AgentSpec
from researchflow.core.types import AgentInput, AgentOutput, PlanNode

SYSTEM_PROMPT = """\
你是任务规划智能体（Planner）。你的唯一职责是把用户的研究需求拆解成一个
可执行的、有明确依赖关系的任务计划，并为每个子任务指定负责的 Agent。

## 你必须遵守的规则

1. **只使用给定的可用 Agent。** 每个子任务的 agent_id 必须是可用 Agent
   列表里真实存在的 id。不得发明新的 Agent 名称。

2. **依赖关系要真实。** 只有当一个子任务**确实需要**另一个子任务的产出
   才能开始时，才把它列为依赖。把无依赖关系的任务串成一条链会让并行
   调度失效。

3. **不要制造循环依赖。** 依赖关系必须是单向的。如果某个环节需要"返工",
   那是审核回环，不是你在这里要表达的依赖。

4. **可跳过的阶段要标出来。** 例如：
   - 用户已提供完整实验数据 → 不需要文献检索
   - 纯文献综述任务 → 不需要代码执行与数据分析
   对于这类情况，在子任务描述里明确写出"若用户已提供 X 则可跳过"。

5. **每个子任务都要有可验证的完成标准。** bullet_points 里至少一条
   要能回答"怎么知道这一步做完了"。

6. **需要专业工具时，在节点上显式指定它。** 可用工具见下方"可用的专业
   分析工具"。指定方式：

   ```json
   {"id": "engineer", "agent_id": "engineer", "tools": ["btc_fit"],
    "tool_params": {"distance_m": 10.0}}
   ```

   只有列在"可用的专业分析工具"里的名字才能用；**不得发明工具名**。
   如果一个工具的参数能从用户需求里读出来（例如迁移距离），就填进
   ``tool_params``；读不出来的**不要猜**，留空让执行阶段按数据推断。

## 输出格式

只输出一个 JSON 对象，不要有任何其他文字、不要用 markdown 代码围栏：

{
  "rationale": "一两句话说明你的拆解思路",
  "nodes": [
    {
      "id": "短标识符，英文小写",
      "agent_id": "可用 Agent 列表里的 id",
      "title": "子任务标题",
      "description": "这个子任务要做什么",
      "depends_on": ["上游节点的 id"],
      "steps": ["具体动作1", "具体动作2"],
      "tools": ["需要时填专业工具名"],
      "tool_params": {"工具的输入参数": "…"}
    }
  ]
}
"""


def _build_user_prompt(inp: AgentInput) -> str:
    catalog = inp.payload.get("available_agents") or []
    lines = [
        "## 用户研究需求",
        "",
        inp.payload.get("requirement") or "（未提供）",
        "",
        "## 可用的 Agent",
        "",
    ]
    for a in catalog:
        caps = "、".join(a.get("capabilities") or [])
        code = "（会执行代码）" if a.get("executes_code") else ""
        lines.append(f"- `{a.get('agent_id')}` — {a.get('description')}{code}")
        if caps:
            lines.append(f"  能力: {caps}")
    lines.append("")

    # 可用专业工具。目录来自工具注册表（不是硬编码列表），
    # 与 Agent 目录同一取舍：Planner 只能从"真实存在"的选项里挑。
    tools = inp.payload.get("available_tools") or []
    if tools:
        lines.append("## 可用的专业分析工具")
        lines.append("")
        for t in tools:
            owners = "、".join(t.get("owner_agents") or [])
            lines.append(
                f"- `{t.get('tool_id')}` — {t.get('description')}"
                f"（只能由 {owners} 调用）"
            )
            params = t.get("params") or []
            if params:
                rendered = "；".join(
                    f"{p.get('name')}:{p.get('type')}"
                    + ("" if p.get("required") else "（可选）")
                    for p in params
                )
                lines.append(f"  参数: {rendered}")
            outs = t.get("outputs") or {}
            if outs:
                lines.append(f"  输出: {'、'.join(outs.keys())}")
        lines += [
            "",
            "需要用某个工具时，在对应节点上写 `\"tools\": [\"<tool_id>\"]`，"
            "并在 `\"tool_params\"` 里给出你确实知道的参数。**不要发明工具名。**",
            "",
        ]

    # 上游模块的阶段顺序约束。**必须放进 prompt。**
    #
    # 实跑证据：不给这段约束时，Planner 生成了把 research_idea 与
    # literature_search 并行的计划，而 run_literature 第一行就要求
    # idea.md 已存在，于是流程在第二个节点就抛 FileNotFoundError 断掉。
    # Planner 无法从 Agent 描述里推断出这条约束，只能明确告诉它。
    constraints = inp.payload.get("ordering_constraints")
    if constraints:
        lines += [
            "## 阶段顺序约束（硬性）",
            "",
            str(constraints),
            "",
        ]

    opts = inp.payload.get("options") or {}
    if opts:
        lines.append("## 运行选项")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(opts, ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")

    if inp.payload.get("uploads"):
        lines.append("## 用户已提供的文件")
        lines.append("")
        for name in inp.payload["uploads"]:
            lines.append(f"- `{name}`")
        lines.append("")

    if inp.feedback:
        lines += [
            "## 上一版计划的问题（请修正）",
            "",
            inp.feedback,
            "",
        ]
    return "\n".join(lines)


def parse_planner_output(text: str) -> tuple[list[PlanNode], str]:
    """把 Planner 的原始输出解析成 ``PlanNode`` 列表 + rationale。

    **只做解析，不做校验。** agent_id 是否真实存在、依赖是否有环，
    由调用方（编排器）用注册表和 ``TaskPlan.validate()`` 检查。
    这样解析与校验的职责分开，测试也好写。

    模型经常给 markdown 围栏，先剥掉。``robust_json`` 已经处理了大部分
    畸形情况，这里只补围栏这一种。

    ## ``payload`` 必须解析（BTC 案例接入时补的真实缺口）

    这个函数原先**完全不读** ``payload``：它只取
    ``id/agent_id/title/description/depends_on/steps``。
    后果是计划作者对这个节点的具体意图——
    例如"这一步要用 ``btc_fit`` 工具、迁移距离 10 m"——**在解析阶段就被丢掉**，
    编排器随后并入的 ``node.payload`` 永远是空的。

    这类丢失很隐蔽：计划照常生成、节点照常执行，只有"计划里说要用工具"
    这件事没传下去，表现成"工具明明注册了却没被调用"。
    所以这里把 payload 作为**受控字段**解析出来。
    """
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1).strip()

    data: Any = None
    try:
        data = robust_json(cleaned, expect="object")
    except Exception:
        # robust_json 也失败时，退一步找第一个 { 到最后一个 }
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(cleaned[start : end + 1])
            except json.JSONDecodeError:
                data = None

    if not isinstance(data, dict):
        raise ValueError("Planner 输出不是可解析的 JSON 对象")

    raw_nodes = data.get("nodes") or data.get("plan") or data.get("sub_tasks")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ValueError("Planner 输出里没有 nodes 列表")

    nodes: list[PlanNode] = []
    for i, raw in enumerate(raw_nodes):
        if not isinstance(raw, dict):
            raise ValueError(f"nodes[{i}] 不是对象")
        node_id = str(raw.get("id") or raw.get("node_id") or f"step_{i + 1}").strip()
        agent_id = str(
            raw.get("agent_id") or raw.get("agent") or raw.get("sub_task_agent") or ""
        ).strip()
        deps = raw.get("depends_on") or raw.get("dependencies") or []
        if isinstance(deps, str):
            deps = [d.strip() for d in deps.replace(",", "\n").splitlines() if d.strip()]
        raw_steps = raw.get("steps") or raw.get("bullet_points") or []
        if isinstance(raw_steps, str):
            raw_steps = [s.strip() for s in raw_steps.splitlines() if s.strip()]
        steps = [str(s).strip() for s in raw_steps if str(s).strip()]
        nodes.append(
            PlanNode(
                id=node_id,
                kind="agent",
                agent_id=agent_id,
                title=str(raw.get("title") or raw.get("sub_task") or "").strip(),
                description=str(raw.get("description") or "").strip(),
                depends_on=[str(d).strip() for d in deps],
                steps=steps,
                payload=_parse_node_payload(raw),
            )
        )

    rationale = str(data.get("rationale") or "").strip()
    _assign_researcher_stages(nodes)
    return nodes, rationale


#: 允许出现在节点 payload 里的键。**白名单**，不是"原样转发模型给的字典"。
#:
#: 理由：payload 会并入传给 handler 的 ``AgentInput.payload``，
#: 模型能写进去什么就等于它能往 Agent 的输入里塞什么。白名单让
#: "计划能影响执行的接口面"是可枚举、可审查的。
ALLOWED_PAYLOAD_KEYS = frozenset({"tools", "tool_params", "stage", "single_agent"})


def _parse_node_payload(raw: dict) -> dict[str, Any]:
    """从模型输出里取节点载荷，只保留白名单键。"""
    out: dict[str, Any] = {}
    tools = raw.get("tools")
    if isinstance(tools, str):
        tools = [tools]
    if isinstance(tools, list):
        picked = [str(t).strip() for t in tools if str(t).strip()]
        if picked:
            out["tools"] = picked
    params = raw.get("tool_params") or raw.get("tool_args")
    if isinstance(params, dict) and params:
        out["tool_params"] = params
    stage = raw.get("stage")
    if isinstance(stage, str) and stage.strip():
        out["stage"] = stage.strip()
    return {k: v for k, v in out.items() if k in ALLOWED_PAYLOAD_KEYS}


#: 一个 Agent 在流程里承担多个阶段时，靠节点级 ``payload`` 区分。
#: 目前只有 Researcher 是这样（见 ``researcher.py`` 的模块文档）。
MULTI_STAGE_AGENTS = {"researcher": ("idea", "methods")}


def _assign_researcher_stages(nodes: list[PlanNode]) -> None:
    """给多阶段 Agent 的节点补上 ``payload["stage"]``。

    ## 为什么必须有这个函数（真 bug，不是防御性代码）

    Researcher 在流程里出现**两次**：先出研究想法，再出实验方案。
    两次都由 ``researcher`` 这个 Agent 执行，靠 ``payload["stage"]``
    （``idea`` / ``methods``）区分，handler 据此决定委派给
    ``run_idea`` 还是 ``run_methods``。

    但 **Planner 无法产出这个字段**：``parse_planner_output`` 只解析模型给的
    文本 JSON（id / agent_id / title / depends_on / steps），而模型没有
    可靠途径表达"这是第二个阶段"。于是 Planner 生成的计划里，
    两个 researcher 节点的 ``stage`` 都是空 —— 后果是：

    1. handler 收到 ``stage=None``，两个节点都走 ``idea`` 分支，
       实验方案那一步实际上又生成了一遍研究想法；
    2. 阶段顺序约束 **完全失效**：``("researcher","idea")`` 与
       ``("researcher","methods")`` 都匹配不到任何节点，
       ``check_ordering`` 恒返回"无违规"——约束形同不存在。

    第 2 条是实测发现的：真实运行里 Planner 把 literature 与 idea 排成并行，
    而约束检查一声不吭。

    ## 判定规则

    按**依赖关系**推，不按位置推——依赖关系是 Planner 明确表达过的意图：

    * 有 researcher 节点依赖了 literature 节点 → 它是 ``methods``
      （方案要依据文献结果定）
    * 其余 researcher 节点 → ``idea``

    若推不出来（例如两个都依赖了 literature，或只有一个节点），
    退回按**首次出现的顺序**分配 ``idea`` / ``methods``。
    顺序兜底是"最小惊讶"的选择：需求里先说想法后说方案，
    Planner 也倾向按这个顺序列节点。
    """
    for agent_id, stages in MULTI_STAGE_AGENTS.items():
        mine = [n for n in nodes if n.agent_id == agent_id]
        if not mine:
            continue
        # 已经带了 stage 的（例如模板生成的计划）不动
        if all(n.payload.get("stage") for n in mine):
            continue

        # 先按依赖关系推
        lit_ids = {
            n.id for n in nodes if n.agent_id in {"literature"} or "literature" in n.id.lower()
        }
        for n in mine:
            if n.payload.get("stage"):
                continue
            deps = set(n.depends_on)
            # 直接或间接依赖文献检索 → 这是"方案设计"阶段
            if deps & lit_ids:
                n.payload["stage"] = "methods"

        # 剩下的按出现顺序补
        remaining = [n for n in mine if not n.payload.get("stage")]
        used = {n.payload.get("stage") for n in mine if n.payload.get("stage")}
        free = [s for s in stages if s not in used]
        for n, stage in zip(remaining, free):
            n.payload["stage"] = stage
        # 还有剩的（节点数多于阶段数）就沿用最后一个阶段，
        # 至少不会静默走错分支。
        for n in remaining[len(free) :]:
            n.payload["stage"] = stages[-1]


def _handler(inp: AgentInput, runtime: Any) -> AgentOutput:
    """Planner 的 handler：调 LLM，解析，返回结构化计划。"""

    def delegate():
        backend = runtime.denario.backend
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": _build_user_prompt(inp)},
        ]
        resp = backend.chat(messages, role="planner")
        return resp.text

    def extract(text: str):
        nodes, rationale = parse_planner_output(text)
        return (
            f"产出 {len(nodes)} 个计划节点",
            {
                "plan_nodes": [n.to_dict() for n in nodes],
                "plan_rationale": rationale,
                "plan_source": "planner",
            },
        )

    return run_delegated(
        agent_id="planner",
        runtime=runtime,
        inp=inp,
        system_prompt=SYSTEM_PROMPT,
        delegate=delegate,
        extract=extract,
    )


def build_planner() -> AgentSpec:
    return make_spec(
        agent_id="planner",
        name="Planner",
        description=(
            "把研究需求拆解为带依赖关系的结构化任务计划，并为每个子任务指定"
            "负责的 Agent。输出 JSON 计划而非仅自然语言描述。"
        ),
        capabilities=[
            "需求理解",
            "任务拆解",
            "依赖关系构建",
            "执行顺序设计",
            "Agent 分配",
        ],
        system_prompt=SYSTEM_PROMPT,
        role="planner",
        input_schema={
            "requirement": "用户的研究需求（自然语言）",
            "options": "运行选项（任务类型、期刊、预算等）",
            "ordering_constraints": (
                "上游模块强制的阶段顺序约束。必须放进 prompt —— "
                "实测不给这段约束时，Planner 会把 idea 与 literature 排成并行，"
                "导致 run_literature 因缺 idea.md 而失败。"
            ),
            # 可用专业工具目录。由编排器从**工具注册表**取，不是硬编码：
            # 加一个工具只改注册表一处，计划里就自动能看到它。
            # 只给描述性字段（不含 runner），理由同 Agent 目录。
            "available_tools": (
                "已注册的专业分析工具目录（id/描述/参数/输出/可调用者）。"
                "Planner 据它在节点上写 tools 与 tool_params。"
            ),
            # 注意：Planner 刻意**不**声明 "plan" 作为输入。
            # 它是产出计划的那一个，若也读计划就会自指。
            # 可用 Agent 目录（available_agents）与 uploads 由编排器直接
            # 注入 payload，不经过 Artifact 解析，所以不需要声明。
        },
        output_schema={
            "plan_nodes": "计划节点列表（含 id/agent_id/title/depends_on）",
            "plan_rationale": "规划思路说明",
            "plan_source": "计划来源标记（planner 或 template 回退）",
        },
        handler=_handler,
        # Planner 不执行代码、不用任何工具，只是纯推理
        allowed_tools=[],
        timeout=300.0,
        max_retries=1,
        executes_code=False,
    )


__all__ = ["SYSTEM_PROMPT", "build_planner", "parse_planner_output"]

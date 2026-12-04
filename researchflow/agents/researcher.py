"""Researcher Agent —— 科研方案智能体。

## 职责（任务书第 3.4 节）

研究假设、实验方案、方法选择、变量定义、评价指标设计。
支持根据文献研究结果调整实验方案。

## 它为什么有两个阶段，而不是一个节点

本 Agent 委派给两个既有模块：

| 阶段 | 委派目标 | 产出 |
|---|---|---|
| ``stage="idea"`` | `denario/modules/idea.py::run_idea` | 研究想法 + 批判意见 |
| ``stage="methods"`` | `denario/modules/methods.py::run_methods` | 方法文档（含变量与指标） |

**这两个阶段之间必须插入文献检索**，理由不是设计偏好，而是上游的硬性耦合：

* `run_literature` 第一行就调 ``state.read_idea()``（`literature.py:96`）
  —— 文献检索的用途是拿检索结果去**对照某个具体想法**判断新颖性，
  所以在它之前必须已经存在 idea.md，否则直接 ``FileNotFoundError``。
* `run_methods` 同样调 ``state.read_idea()``（`methods.py:118`）。

因此真实可行的顺序只有一个：**idea → literature → methods**。
这与论文的 III B（构思）→ III C（文献）→ III D（方案）完全一致。

早期版本把 idea 与 methods 合在一个节点里，导致 literature 只能排在
整个节点之前或之后 —— 排在之前就会因为 idea.md 不存在而必然失败。
那个失败在实跑里出现过，事件流里的
``FileNotFoundError: 找不到 input_files/idea.md`` 就是它。
"""

from __future__ import annotations

from typing import Any

from researchflow.agents._base import make_spec, module_state, run_delegated
from researchflow.core.protocol import AgentSpec
from researchflow.core.types import AgentInput, AgentOutput

SYSTEM_PROMPT = """\
你是科研方案智能体（Researcher）。你的职责是把一个研究方向变成**可执行、
可证伪、可度量**的研究方案。

## 你要产出的东西

1. **研究假设** — 明确、可证伪。写出"什么结果会推翻它"。
2. **实验方案** — 用什么数据、怎么处理、对照组是什么。
3. **方法选择** — 为什么选这个方法而不是别的。写出该方法的**前提假设**，
   以及这些假设在当前数据上是否成立、怎么检验。
4. **变量定义** — 自变量、因变量、控制变量，各自的测量方式与单位。
5. **评价指标** — 至少一个主指标和若干辅助指标，写出计算口径。

## 必须遵守的规则

- **不要编造数据。** 你是在设计方案，不是在报告结果。需要数据的地方
  写清楚"需要什么数据、从哪来、拿不到时怎么办"。
- **不确定就说不确定。** 如果方法的前提假设无法从给定信息判断是否成立，
  明确写出"需要先检验 X"。
- **方案要可执行。** 每一步都要能被某个具体工具或代码完成。

## 文献的作用

如果提供了已有的文献检索结果，它们应当**改变**你的方案：
- 已被别人做过的事，不要当成新贡献
- 别人验证过的前提，可以直接采用并注明
- 别人报告过的失败，要避开同样的路径
如果没有提供文献，就基于给定信息设计，**不要凭记忆补文献依据**。
"""


def _literature_context(inp: AgentInput) -> str:
    """把上游 Literature 的产出拼成任务描述的补充段。

    上游没跑时返回空串。**不补默认文献**——那会变成编造依据。
    """
    papers = inp.payload.get("papers")
    report = inp.payload.get("literature_report")

    if not papers and not report:
        return ""

    lines = ["", "## 已有的文献检索结果（用于调整方案）", ""]
    if papers:
        lines.append(f"检索到 {len(papers)} 篇相关文献：")
        lines.append("")
        for i, p in enumerate(papers[:20], 1):
            title = p.get("title") or p.get("name") or "（无标题）"
            year = p.get("year") or ""
            src = p.get("source") or p.get("db") or p.get("backend") or ""
            lines.append(f"{i}. {title} {f'({year})' if year else ''} — 来源: {src}")
        if len(papers) > 20:
            lines.append(f"…（另有 {len(papers) - 20} 篇）")
        lines.append("")
    if report:
        lines += [
            "综述正文摘要：",
            "",
            report[:4000],
            "",
        ]
    lines += [
        "请在方案中体现这些文献带来的影响：哪些方法可以借鉴、"
        "哪些前提在已有工作里被验证过或未被验证过。",
    ]
    return "\n".join(lines)


def _handler(inp: AgentInput, runtime: Any) -> AgentOutput:
    from denario.modules.idea import run_idea
    from denario.modules.methods import run_methods

    stage = str(inp.payload.get("stage") or "idea")
    # 模块接受的 mode 取值是 "fast" / "cmbagent"；
    # 前端与任务选项里用 "pc" 表示 Planning & Control，这里做一次映射。
    raw_mode = str(inp.payload.get("mode") or "fast")
    idea_mode = "cmbagent" if raw_mode == "pc" else "fast"
    lit_ctx = _literature_context(inp)

    if stage == "idea":

        def delegate():
            # 模块名必须是 MODULE_OUTPUT_DIRS 的键（idea_generation，不是 idea）。
            # module_state() 会校验并给出合法值提示。
            state = module_state(runtime, "idea_generation", "researcher")
            return run_idea(state, mode=idea_mode)

        def extract(res):
            idea_text = getattr(res, "idea", "") or ""
            criticism = getattr(res, "criticism", "") or ""
            return (
                f"研究想法 {len(idea_text)} 字符",
                {
                    "idea": idea_text,
                    "idea_criticism": criticism,
                    "idea_path": str(getattr(res, "path", "") or ""),
                    "n_idea_iterations": getattr(res, "n_iterations", 0),
                },
            )

    elif stage == "methods":

        def delegate():
            # 模块名是 methods_generation，不是 methods
            state = module_state(runtime, "methods_generation", "researcher")
            return run_methods(state, mode=idea_mode)

        def extract(res):
            methods_text = getattr(res, "methods", "") or ""
            return (
                f"方法文档 {len(methods_text)} 字符",
                {
                    "methods": methods_text,
                    "methods_path": str(getattr(res, "path", "") or ""),
                },
            )

    else:
        return AgentOutput(
            ok=False,
            summary=f"未知 stage: {stage}",
            error=(
                f"Researcher 的 stage 只能是 'idea' 或 'methods'，收到 {stage!r}。"
                "（分开是因为上游 requirement：literature 与 methods 都需要 "
                "idea.md 已存在，所以 idea 必须单独成为一个节点。）"
            ),
        )

    return run_delegated(
        agent_id="researcher",
        runtime=runtime,
        inp=inp,
        system_prompt=SYSTEM_PROMPT,
        delegate=delegate,
        extract=extract,
        extra_input=lit_ctx,
    )


def build_researcher() -> AgentSpec:
    return make_spec(
        agent_id="researcher",
        name="Researcher",
        description=(
            "两个阶段：stage=idea 提出可证伪的研究假设（委派 run_idea），"
            "stage=methods 设计实验方案、选择方法、定义变量与评价指标"
            "（委派 run_methods）。可依据上游文献检索结果调整方案。"
            "分开是因为上游的 literature 与 methods 都要求 idea.md 已存在。"
        ),
        capabilities=[
            "研究假设提出",
            "实验方案设计",
            "方法选择与前提分析",
            "变量定义",
            "评价指标设计",
            "依据文献调整方案",
        ],
        system_prompt=SYSTEM_PROMPT,
        role="idea_maker",
        input_schema={
            "stage": "阶段：idea 或 methods",
            "requirement": "研究需求",
            "papers": "（可选）上游 Literature 检索到的文献列表",
            "literature_report": "（可选）上游 Literature 的综述正文",
            "mode": "执行模式：fast 或 pc",
        },
        output_schema={
            "idea": "研究想法正文（stage=idea）",
            "idea_criticism": "对想法的批判意见（stage=idea）",
            "methods": "方法文档（stage=methods）",
            "idea_path": "想法落盘路径",
            "methods_path": "方法落盘路径",
        },
        handler=_handler,
        allowed_tools=[],
        timeout=1800.0,
        max_retries=1,
        executes_code=False,
    )


__all__ = ["SYSTEM_PROMPT", "build_researcher"]

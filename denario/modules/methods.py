"""Methods 模块 —— 论文第 III D 节。

论文描述:

    **Fast methods**: "a simple implementation that takes the input text and the
    idea.md file and generates a methodology. It is implemented in LangGraph and
    designed to be run with fast models ... The prompt used in this case is as
    follows: [Fast Methods Prompt]"

    **Planning & Control methods**: "uses the Planning & Control strategy of
    Cmbagent, with the researcher agent in charge of the subtasks. ... The final
    step of the plan must be entirely dedicated to writing the full methodology
    description. The only agent involved in this workflow is the researcher.
    ... We further constrain nsteps = 4 (maximum four steps in the plan)."

产物: ``input_files/methods.md``。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from denario.core.agent import AgentStep
from denario.core.agents_util import call_llm_stream
from denario.core.graph import END, START, StateGraph
from denario.core.planning_control import AgentSpec, PlanningControl
from denario.resources import prompt_files as PROMPT
from denario.resources import upstream_prompts as P


@dataclass
class MethodsResult:
    """methods 模块的返回值。"""

    methods: str
    mode: str
    path: str
    elapsed_seconds: float


# --------------------------------------------------------------------------
# fast 实现
# --------------------------------------------------------------------------


def _methods_fast_node(state: dict) -> dict:
    st = state["project"]

    AgentStep(
        st,
        role="methods_fast",
        block="METHODS",
        text_fn=lambda ps: P.methods_fast_prompt(ps),
        start_message="Generating methods...",
        start_newline=False,          # 原来是 end=""，让 done ti=... 接在同一行
        dest=st.files.methods,
        event="methods_written",
        event_extra={"mode": "fast"},
    ).run(state["prompt_state"])

    return {}


def _build_fast_graph():
    builder = StateGraph(dict)
    builder.add_node("methods", _methods_fast_node)
    builder.add_edge(START, "methods")
    builder.add_edge("methods", END)
    return builder.compile()


# --------------------------------------------------------------------------
# Planning & Control 实现
# --------------------------------------------------------------------------

METHODS_PLANNING_INSTRUCTIONS = PROMPT.text("methods/planning")

RESEARCHER_APPENDED_INSTRUCTIONS = PROMPT.text("methods/researcher")


def _researcher_methods_handler(task: str, prompt_state: dict) -> str:
    st = prompt_state["__project__"]
    context = (
        f"{RESEARCHER_APPENDED_INSTRUCTIONS}\n\n"
        f"--- Your current sub-task ---\n{task}\n\n"
        f"--- Data description ---\n{prompt_state['data_description']}\n\n"
        f"--- Project idea ---\n{prompt_state['idea']['Idea']}\n\n"
        f"--- Reasoning produced so far ---\n{prompt_state['idea']['Methods'] or '(none yet)'}\n"
    )
    text = call_llm_stream(
        st, [{"role": "user", "content": context}], role="researcher", label="researcher::methods"
    )
    # 累积到 methods.md（论文: 最后一步完全用于写出完整方法论）
    st.methods_text = (st.methods_text + "\n\n" + text).strip()
    st.files.methods.write_text(st.methods_text, encoding="utf-8")
    st.log_event("methods_progress", chars=len(st.methods_text))
    return text


# --------------------------------------------------------------------------
# 对外入口
# --------------------------------------------------------------------------


def run_methods(
    state,
    *,
    mode: str = "fast",
    nsteps: int | None = None,
) -> MethodsResult:
    """运行 methods 模块。

    Parameters
    ----------
    mode:
        ``"fast"``（LangGraph 实现，默认）或 ``"cmbagent"``（Planning & Control）。
    nsteps:
        P&C 模式下计划的最大步数；论文对该模块显式约束 ``nsteps = 4``。
    """
    started = time.time()
    state.read_input_description()
    state.read_idea()
    state.task = "methods_generation"
    state.methods_text = ""
    state.log_event("methods_start", mode=mode)

    if mode == "fast":
        _build_fast_graph().invoke({"project": state, "prompt_state": state.as_prompt_state()})
    elif mode == "cmbagent":
        # 论文: "We further constrain nsteps = 4 (maximum four steps in the plan)."
        steps = nsteps if nsteps is not None else 4
        agents = [
            AgentSpec(
                name="researcher",
                instructions=RESEARCHER_APPENDED_INSTRUCTIONS,
                handler=_researcher_methods_handler,
                description=(
                    "Designs the methodology: clarifies hypotheses and assumptions, then "
                    "writes the full methodology description."
                ),
            )
        ]
        prompt_state = state.as_prompt_state()  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用
        pc = PlanningControl(
            state,
            run_instructions=(
                f"{METHODS_PLANNING_INSTRUCTIONS}\n\nData description:\n{state.data_description}"
                f"\n\nProject idea:\n{state.idea_text}"
            ),
            agents=agents,
            nsteps=steps,
            nreviews=state.run_config.nreviews,
            nfails=state.run_config.nfails,
            nrounds=state.run_config.nrounds,
            extra_prompt_state={"__project__": state},
        )
        result = pc.run()
        if result.status != "completed":
            print(f"[methods] 警告: P&C 会话以 {result.status} 结束: {result.reason}")
    else:
        raise ValueError(f"未知 mode: {mode!r}（可用: 'fast' | 'cmbagent'）")

    if not state.files.methods.is_file():
        state.files.methods.write_text(state.methods_text, encoding="utf-8")
        state.log_event("methods_fallback_write")

    methods_text = state.files.methods.read_text(encoding="utf-8")
    elapsed = round(time.time() - started, 1)
    state.dump_usage()
    state.log_event("methods_done", elapsed=elapsed, chars=len(methods_text))
    print(f"\n[methods] 已写入 {state.files.methods}  ({len(methods_text)} 字符, {elapsed}s)")

    return MethodsResult(
        methods=methods_text,
        mode=mode,
        path=str(state.files.methods),
        elapsed_seconds=elapsed,
    )

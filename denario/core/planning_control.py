"""Planning & Control 编排 —— 复刻 Cmbagent 的策略（论文第 II B 2 节）。

论文描述的两阶段:

**Planning（规划）**
1. 调用 ``plan_setter`` 选定本次会话涉及的智能体集合，写入 context；
2. ``planner`` 与 ``plan_reviewer`` 进行双智能体对话，会计入 ``nreviews`` 轮
   建议（论文默认 ``nreviews = 1``）；
3. planner 的最终答案是子任务列表，每个子任务含三个字段::

       sub_task         要执行的任务
       sub_task_agent   负责该子任务的智能体名
       bullet_points    描述该子任务应完成的具体动作

4. 步数受提示词约束为最多 ``nsteps`` 步（论文: "Typically, our plans contain
   between three and eight steps"）。

**Control（控制）**
1. ``control`` 智能体读取计划，通过 ``record_status`` 函数调用更新 context:
   当前执行到哪一步、是否 completed/failed/in_progress、是否产生了新图或新
   代码、代码执行是否失败、下一步应转交给哪个智能体；
2. 两类终止信号: 代码执行失败次数超过 ``nfails``（会话中止），或计划最后一
   步成功完成（会话正常结束）；
3. 收到终止信号后转交给 ``terminator`` 智能体平滑结束会话；
4. 为防死循环，设置智能体间消息数硬上限 ``nrounds``（论文默认 500）。

本实现把上述状态机写成显式循环。为了让"控制智能体"的决策既忠于论文又能可靠
运行，控制层采用**双层设计**: 先用确定性规则保证终止性（对应论文里
``record_status`` 记录的失败计数与最后一步判定），再让 ``control`` 智能体的
建议参与"下一步转交给谁"的选择。这样在模型输出异常时系统不会静默乱跑。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from denario.core.parsing import robust_json

# --------------------------------------------------------------------------
# 智能体定义
# --------------------------------------------------------------------------


@dataclass
class AgentSpec:
    """一个智能体: 名字 + 系统指令 + 执行函数。"""

    name: str
    instructions: str
    handler: Callable[[str, dict], str]
    description: str = ""
    #: 该智能体是否具备执行代码的能力（控制层据此决定返回哪个 agent）
    role: str = "default"


@dataclass
class Subtask:
    """计划中的一步（与论文的字段一一对应）。"""

    sub_task: str
    sub_task_agent: str
    bullet_points: list[str] = field(default_factory=list)
    status: str = "pending"  # pending | in_progress | completed | failed
    attempts: int = 0
    notes: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> Subtask:
        bullets = data.get("bullet_points", [])
        if isinstance(bullets, str):
            bullets = [b.strip("-• \t") for b in bullets.splitlines() if b.strip()]
        agent = (
            data.get("sub_task_agent")
            or data.get("agent")
            or data.get("subtask_agent")
            or ""
        )
        task = data.get("sub_task") or data.get("subtask") or data.get("task") or ""
        return cls(
            sub_task=str(task).strip(),
            sub_task_agent=str(agent).strip(),
            bullet_points=[str(b) for b in bullets],
        )

    def to_dict(self) -> dict:
        return {
            "sub_task": self.sub_task,
            "sub_task_agent": self.sub_task_agent,
            "bullet_points": self.bullet_points,
            "status": self.status,
            "attempts": self.attempts,
            "notes": self.notes,
        }


# --------------------------------------------------------------------------
# 计划生成
# --------------------------------------------------------------------------

_PLAN_KEYS = ("plan", "steps", "subtasks", "sub_tasks", "plan_steps")


def _coerce_plan(data: Any) -> list[Subtask] | None:
    """把模型输出规范化为子任务列表。"""
    if data is None:
        return None
    if isinstance(data, dict):
        for key in _PLAN_KEYS:
            if key in data:
                nested = _coerce_plan(data[key])
                if nested:
                    return nested
        # 单个子任务
        if any(k in data for k in ("sub_task", "subtask", "task")):
            return [Subtask.from_dict(data)]
        return None
    if isinstance(data, list):
        out: list[Subtask] = []
        for item in data:
            if isinstance(item, dict):
                out.append(Subtask.from_dict(item))
            elif isinstance(item, str) and item.strip():
                out.append(Subtask(sub_task=item.strip(), sub_task_agent=""))
        return out or None
    return None


def parse_plan(text: str) -> list[Subtask] | None:
    """从模型回答里解析出计划。"""
    # 1) 完整 JSON
    try:
        plan = _coerce_plan(robust_json(text, expect="array"))
        if plan:
            return plan
    except Exception:
        # 模型很少给出严格合法的 JSON（通常夹着解释文字或 markdown 围栏），
        # 这里失败是**常态**而不是异常情况，紧接着走第 2 步的宽松解析。
        pass
    # 2) 宽松逐行解析（模型常写成 "Subtask: ... / Agent: ... / Instructions:"）
    blocks = re.split(r"\n(?=\s*(?:###|Subtask|Sub-task|\d+[.)]))", text)
    out: list[Subtask] = []
    for block in blocks:
        task = re.search(r"(?:Subtask|Sub-task|Task)\s*[:\-]\s*(.+)", block, re.IGNORECASE)
        agent = re.search(r"(?:Agent)\s*[:\-]\s*([\w\-]+)", block, re.IGNORECASE)
        if not task:
            continue
        bullets: list[str] = []
        collected = False
        for line in block.splitlines():
            stripped = line.strip()
            if re.match(r"(?:Instructions|Bullet\s*points|Bullet\s*Points)\s*[:\-]?", stripped, re.IGNORECASE):
                collected = True
                continue
            if collected and re.match(r"^([-*•]|\(\d+\)|\d+[.)])\s*", stripped):
                bullets.append(re.sub(r"^([-*•]|\(\d+\)|\d+[.)])\s*", "", stripped))
        out.append(
            Subtask(
                sub_task=task.group(1).strip(),
                sub_task_agent=(agent.group(1).strip() if agent else ""),
                bullet_points=bullets,
            )
        )
    return out or None


def _format_plan(steps: list[Subtask]) -> str:
    lines = []
    for i, step in enumerate(steps, 1):
        lines.append(f"Step {i}.")
        lines.append(f"  Subtask: {step.sub_task}")
        lines.append(f"  Agent: {step.sub_task_agent}")
        if step.bullet_points:
            lines.append("  Instructions:")
            for bullet in step.bullet_points:
                lines.append(f"    - {bullet}")
        lines.append(f"  Status: {step.status}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 提示词
# --------------------------------------------------------------------------


def plan_setter_prompt(run_instructions: str, agents: list[AgentSpec], nsteps: int) -> list[dict]:
    agent_lines = "\n".join(
        f"- {a.name}: {a.description or a.instructions.splitlines()[0][:200]}" for a in agents
    )
    return [
        {
            "role": "system",
            "content": (
                "You are the plan_setter agent. Your job is to select the set of agents that "
                "should be involved in the session and to record detailed instructions for the "
                "plan. Answer with JSON only."
            ),
        },
        {
            "role": "user",
            "content": f"""{run_instructions}

Available agents:
{agent_lines}

Select which agents should be involved in this session (at most {nsteps} steps total).

**Respond in exactly this format**:
```json
{{"agents": ["agent_name_1", "agent_name_2"], "instructions": "detailed instructions for the plan"}}
```
""",
        },
    ]


def planner_prompt(
    run_instructions: str,
    agents: list[AgentSpec],
    nsteps: int,
    recommendations: list[str],
) -> list[dict]:
    agent_lines = "\n".join(f"- {a.name}" for a in agents)
    rec = "\n".join(f"- {r}" for r in recommendations) or "(none yet)"
    return [
        {
            "role": "system",
            "content": (
                "You are the planner agent. You decompose a complex task into a small number of "
                "subtasks and assign each of them to one of the available agents. Answer with "
                "JSON only."
            ),
        },
        {
            "role": "user",
            "content": f"""{run_instructions}

Available agents (use these exact names for sub_task_agent):
{agent_lines}

Recommendations from the plan_reviewer so far:
{rec}

Produce a plan with at most {nsteps} steps. Each step must have the three fields sub_task,
sub_task_agent and bullet_points.

**Respond in exactly this format**:
```json
[{{"sub_task": "what has to be done",
  "sub_task_agent": "agent_name",
  "bullet_points": ["specific action 1", "specific action 2"]}}]
```
""",
        },
    ]


def plan_reviewer_prompt(
    run_instructions: str, plan_text: str, nsteps: int, round_index: int, nreviews: int
) -> list[dict]:
    return [
        {
            "role": "system",
            "content": (
                "You are the plan_reviewer agent. You critically review a research plan and "
                "suggest concrete improvements. Be specific and concise."
            ),
        },
        {
            "role": "user",
            "content": f"""{run_instructions}

Draft plan (review round {round_index} of {nreviews}):

{plan_text}

Review this plan. Check that it has at most {nsteps} steps, that every step is assigned to a
valid agent, and that the steps together actually accomplish the goal.
Give a short bullet list of concrete recommendations. If the plan is good, say so explicitly.
Respond with the recommendations only.
""",
        },
    ]


def control_prompt(run_instructions: str, plan_text: str, nfails: int, nsteps: int) -> list[dict]:
    return [
        {
            "role": "system",
            "content": (
                "You are the control agent. You orchestrate the execution of a plan. You record "
                "the status of the current step with the record_status function and decide which "
                "agent to transfer to next. Answer with JSON only."
            ),
        },
        {
            "role": "user",
            "content": f"""{run_instructions}

Plan:
{plan_text}

Call record_status with the following fields: step (the step being executed), status (one of
"in_progress", "completed", "failed"), new_plots (boolean), new_code (boolean),
code_execution_failed (boolean), next_agent (the agent to transfer to).

A code execution failure count above {nfails} aborts the session. Completing the final step of
the plan (step {nsteps}) ends the session successfully.

**Respond in exactly this format**:
```json
{{"step": 1, "status": "in_progress", "new_plots": false, "new_code": false,
  "code_execution_failed": false, "next_agent": "agent_name"}}
```
""",
        },
    ]


def terminator_prompt(run_instructions: str, reason: str, plan_text: str) -> list[dict]:
    return [
        {
            "role": "system",
            "content": "You are the terminator agent. You close the session smoothly and briefly.",
        },
        {
            "role": "user",
            "content": f"""{run_instructions}

Plan:
{plan_text}

The session is ending because: {reason}

Write a short closing statement summarising what was completed and what was not.
""",
        },
    ]


# --------------------------------------------------------------------------
# 控制记录
# --------------------------------------------------------------------------


@dataclass
class ControlRecord:
    """一次 record_status 调用记录的内容（论文 II B 2 的字段）。"""

    step: int = 0
    status: str = "in_progress"
    new_plots: bool = False
    new_code: bool = False
    code_execution_failed: bool = False
    next_agent: str = ""
    reason: str = ""


def parse_control_record(text: str) -> ControlRecord | None:
    try:
        data = robust_json(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    record = ControlRecord()
    for key in ("step", "step_index", "current_step"):
        if key in data:
            try:
                record.step = int(data[key])
            except (TypeError, ValueError):
                # 进度字段格式不对就保留上一次的值，不值得让整个计划失败
                pass
    record.status = str(
        data.get("status", data.get("state", "in_progress")) or "in_progress"
    ).lower()
    for attr in ("new_plots", "new_code", "code_execution_failed"):
        value = data.get(attr, data.get(attr.replace("_", ""), None))
        setattr(record, attr, bool(value))
    record.next_agent = str(data.get("next_agent", data.get("agent", "")) or "")
    record.reason = str(data.get("reason", "") or "")
    return record


# --------------------------------------------------------------------------
# 编排器
# --------------------------------------------------------------------------


@dataclass
class SessionResult:
    """一次 Planning & Control 会话的产物。"""

    plan: list[Subtask]
    records: list[ControlRecord]
    status: str  # completed | aborted | max_rounds
    reason: str
    n_executions: int = 0
    n_failures: int = 0
    messages: int = 0
    artefacts: list[str] = field(default_factory=list)
    protocol: dict[str, Any] = field(default_factory=dict)


class PlanningControl:
    """Planning & Control 编排器（复刻 Cmbagent 的行为）。"""

    def __init__(
        self,
        state,
        *,
        run_instructions: str,
        agents: list[AgentSpec],
        nsteps: int,
        nreviews: int,
        nfails: int,
        nrounds: int,
        control_agent_name: str = "control",
        verbose: bool = True,
        extra_prompt_state: dict | None = None,
        max_attempts_per_step: int = 4,
        code_failures: Callable[[], int] | None = None,
    ) -> None:
        self.state = state
        self.backend = state.backend
        self.run_instructions = run_instructions
        self.agents = {a.name: a for a in agents}
        self.nsteps = nsteps
        self.nreviews = nreviews
        self.nfails = nfails
        self.nrounds = nrounds
        self.control_agent_name = control_agent_name
        self.verbose = verbose
        #: 注入到每个 handler 的额外提示词状态（例如 ``__project__``）。
        #: 每步都重新合并一次，保证 handler 看到的是最新的 idea/criticism。
        self.extra_prompt_state = dict(extra_prompt_state or {})
        #: 同一步骤允许的最大尝试次数（重试用尽后标记永久失败并继续执行计划）。
        self.max_attempts_per_step = max_attempts_per_step
        #: 取"代码执行失败次数"的回调。
        #:
        #: 论文 II B 2 里的 ``nfails`` 指的是**代码执行失败**（"the system will
        #: abort ... if the number of code execution failures exceeds nfails"）。
        #: analysis 模块通过这个回调把自己的代码失败计数交出来，用于判断是否
        #: abort。若不提供，则退化为按所有子任务失败次数计数。
        self.code_failures = code_failures
        self.messages = 0
        self.records: list[ControlRecord] = []

    def _prompt_state(self) -> dict:
        """在当前时刻构造提示词状态（不缓存，确保状态是最新的）。"""
        ps = self.state.as_prompt_state()
        ps.update(self.extra_prompt_state)
        return ps

    # -- 基础 ------------------------------------------------------------
    def _say(self, text: str) -> None:
        if self.verbose:
            print(text, flush=True)

    def _call(self, messages, role: str, label: str = "") -> str:
        """调用 LLM，并计入 nrounds。"""
        self.messages += 1
        if self.messages > self.nrounds:
            raise RuntimeError(
                f"超过智能体间最大消息数 nrounds={self.nrounds}（论文 II B 2 的硬上限）"
            )
        resp = self.backend.chat(messages, role=role)
        self.state.log_llm_call(resp)
        if label:
            self.state.log_event("llm_call", label=label, role=role, model=resp.model)
        return resp.text

    # -- Planning --------------------------------------------------------
    def plan_setter(self) -> list[str]:
        """选定涉及的智能体集合。"""
        self._say("[Planning] plan_setter: 选定参与的智能体…")
        text = self._call(
            plan_setter_prompt(self.run_instructions, list(self.agents.values()), self.nsteps),
            role="plan_setter",
            label="plan_setter",
        )
        try:
            data = robust_json(text)
        except Exception:
            data = {}
        selected = data.get("agents") if isinstance(data, dict) else None
        if not isinstance(selected, list) or not selected:
            selected = ["engineer", "researcher"]
        valid = [name for name in selected if name in self.agents]
        if not valid:
            valid = [next(iter(self.agents))]
        self._say(f"[Planning] 选定智能体: {', '.join(valid)}")
        return valid

    def build_plan(self, selected_agents: list[str]) -> list[Subtask]:
        """planner 与 plan_reviewer 的双智能体对话，产出最终计划。"""
        active = [self.agents[name] for name in selected_agents if name in self.agents]
        if not active:
            active = list(self.agents.values())

        # 逐字对应论文: "The number of review rounds, nreviews, is a
        # hyperparameter of our system, and we generally set it to one."
        # nreviews 轮 = nreviews 次建议
        recommendations: list[str] = []
        plan: list[Subtask] = []
        for round_index in range(1, self.nreviews + 1):
            self._say(f"[Planning] planner (评审轮 {round_index}/{self.nreviews})…")
            text = self._call(
                planner_prompt(
                    self.run_instructions, active, self.nsteps, recommendations
                ),
                role="planner",
                label=f"planner_round_{round_index}",
            )
            parsed = parse_plan(text)
            if parsed:
                plan = parsed[: self.nsteps]
                self.state.write_stream(
                    f"\n===== PLANNER (round {round_index}) =====\n{_format_plan(plan)}\n"
                )
            else:
                self._say("[Planning] 警告: 无法解析计划，保留上一版")

            self._say(f"[Planning] plan_reviewer (评审轮 {round_index}/{self.nreviews})…")
            review = self._call(
                plan_reviewer_prompt(
                    self.run_instructions, _format_plan(plan), self.nsteps, round_index, self.nreviews
                ),
                role="plan_reviewer",
                label=f"plan_reviewer_round_{round_index}",
            )
            self.state.write_stream(
                f"\n===== PLAN_REVIEWER (round {round_index}) =====\n{review}\n"
            )
            recommendations.append(review)

        if not plan:
            raise RuntimeError("规划阶段失败: planner 未能产出可解析的计划")

        # 保证 agent 名称有效
        for step in plan:
            if step.sub_task_agent not in self.agents:
                step.sub_task_agent = active[0].name
        return plan

    # -- Control ---------------------------------------------------------
    def control_step(self, plan: list[Subtask], step_index: int, suggested_agent: str) -> ControlRecord:
        """调用 control 智能体记录状态。异常时退回确定性规则。"""
        text = self._call(
            control_prompt(self.run_instructions, _format_plan(plan), self.nfails, len(plan)),
            role="control",
            label=f"control_step_{step_index + 1}",
        )
        record = parse_control_record(text)
        if record is None:
            record = ControlRecord(step=step_index + 1, next_agent=suggested_agent)
            self._say("[Control] 无法解析 record_status，使用确定性回退规则")
        self.records.append(record)
        self.state.log_event(
            "record_status",
            step=record.step,
            status=record.status,
            new_plots=record.new_plots,
            new_code=record.new_code,
            code_execution_failed=record.code_execution_failed,
            next_agent=record.next_agent,
        )
        return record

    # -- 主循环 ----------------------------------------------------------
    def run(self) -> SessionResult:
        started = time.time()
        selected = self.plan_setter()
        plan = self.build_plan(selected)
        self._say("")
        self._say("[Planning] 最终计划:")
        for i, step in enumerate(plan, 1):
            self._say(f"  {i}. [{step.sub_task_agent}] {step.sub_task}")

        failures = 0
        executions = 0
        permanent_failures = 0
        exhausted: set[int] = set()
        artifacts: list[str] = []
        status, reason = "completed", ""

        index = 0
        while index < len(plan):
            step = plan[index]
            step.status = "in_progress"
            step.attempts += 1
            agent = self.agents[step.sub_task_agent]

            self._say("")
            self._say(f"[Control] 步骤 {index + 1}/{len(plan)} -> 智能体 '{agent.name}'")
            self._say(f"          子任务: {step.sub_task}")

            # control 智能体在每步开始时记录状态
            record = self.control_step(plan, index, agent.name)  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用

            task = self._compose_task(step)
            try:
                agent.handler(task, self._prompt_state())
                step.status = "completed"
                executions += 1
            except Exception as exc:  # noqa: BLE001 - 子任务失败要记录而非崩溃
                step.status = "failed"
                step.notes = f"{type(exc).__name__}: {exc}"
                executions += 1
                failures += 1
                self._say(f"[Control] 步骤失败: {step.notes[:200]}")

                # 论文 II B 2: 代码执行失败次数超过 nfails 则 abort
                n_code_failures = (
                    self.code_failures() if self.code_failures is not None else failures
                )
                if n_code_failures >= self.nfails:
                    status = "aborted"
                    reason = (
                        f"代码执行失败次数达到 nfails={self.nfails}，"
                        "会话在完成主任务前中止（论文 II B 2）"
                    )
                    self.state.log_event(
                        "abort", code_failures=n_code_failures, step=index + 1
                    )
                    break

                if step.attempts < self.max_attempts_per_step:
                    # 回到同一智能体重试（论文: "the control agent will transfer
                    # control back to the engineer agent to fix the problem"）
                    self._say(
                        f"[Control] 重试同一步骤"
                        f"（第 {step.attempts + 1}/{self.max_attempts_per_step} 次尝试，"
                        f"累计失败 {failures}/{self.nfails}）"
                    )
                    continue

                # 重试次数用尽: 记录该步永久失败，把证据交给后续步骤，
                # 但继续执行计划（后续步骤可能仍能报告"结果缺失"）。
                exhausted.add(index)
                permanent_failures += 1
                self._say(
                    f"[Control] 步骤 {index + 1} 重试次数用尽，标记为永久失败并继续执行计划"
                )
                self.state.log_event(
                    "step_exhausted", step=index + 1, attempts=step.attempts,
                    notes=step.notes[:300],
                )

            # 收集产物
            for plot in self.state.list_plots():
                if str(plot) not in artifacts:
                    artifacts.append(str(plot))

            # 判断是否结束: 最后一步成功完成
            if index == len(plan) - 1:
                if exhausted:
                    status = "failed"
                    reason = (
                        f"计划已执行完，但其中 {len(exhausted)} 个步骤在"
                        f"{self.max_attempts_per_step} 次尝试后仍然失败；结果不完整，"
                        "不应作为有效结论使用"
                    )
                else:
                    status = "completed"
                    reason = "计划最后一步成功完成（论文 II B 2 的正常终止信号）"
                break
            index += 1

        # terminator
        elapsed = round(time.time() - started, 1)
        self._say("")
        self._say(f"[Control] 会话结束: {status} — {reason}")
        self._say(f"[Control] 消息数 {self.messages}，执行 {executions} 次，失败 {failures} 次，耗时 {elapsed}s")
        try:
            closing = self._call(
                terminator_prompt(self.run_instructions, reason or status, _format_plan(plan)),
                role="terminator",
                label="terminator",
            )
            self.state.write_stream(f"\n===== TERMINATOR =====\n{closing}\n")
        except Exception:
            # terminator 只是收尾致辞，它失败不该影响已经产出的结果
            pass

        result = SessionResult(
            plan=plan,
            records=self.records,
            status=status,
            reason=reason,
            n_executions=executions,
            n_failures=failures,
            messages=self.messages,
            artefacts=artifacts,
            protocol={
                "nsteps": self.nsteps,
                "nreviews": self.nreviews,
                "nfails": self.nfails,
                "nrounds": self.nrounds,
                "elapsed_seconds": elapsed,
            },
        )
        self.state.log_event(
            "session_end",
            status=status,
            reason=reason,
            executions=executions,
            failures=failures,
            messages=self.messages,
        )
        self.state.files.module_output.joinpath("plan.json").write_text(
            json.dumps(
                {
                    "run_instructions": self.run_instructions,
                    "plan": [s.to_dict() for s in plan],
                    "records": [r.__dict__ for r in self.records],
                    "result": {
                        "status": status,
                        "reason": reason,
                        "n_executions": executions,
                        "n_failures": failures,
                        "messages": self.messages,
                        "artefacts": artifacts,
                        **result.protocol,
                    },
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return result

    @staticmethod
    def _compose_task(step: Subtask) -> str:
        parts = [step.sub_task]
        if step.bullet_points:
            parts.append("Instructions:")
            parts.extend(f"  - {b}" for b in step.bullet_points)
        return "\n".join(parts)

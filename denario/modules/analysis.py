"""Analysis 模块 —— 论文第 III E 节（Cmbagent 的 "deep research" 编排）。

论文要点:

* 输入: 输入描述 + ``idea.md`` + ``methods.md``；输出: ``results.md`` 与 ``Plots/`` 目录。
* 默认涉及 ``engineer`` 与 ``researcher`` 两个智能体。
* engineer 负责编写 Python 分析代码；其调用触发一次嵌套对话（类似 self-debug），
  只保留输出，"这允许长时间会话而不触碰 LLM 供应商的 API token 上限"。
* 关键约束: **researcher 看不到保存的数据文件**，因此 engineer 必须把
  researcher 需要的所有定量信息**完整打印到 console**（不截断）。
* 代码执行失败的处理: 失败次数低于 ``nfails`` 时回到 engineer 重试；若是缺少
  Python 包，则转给 ``installer`` 智能体执行 ``pip install`` 后再试；失败次数
  达到 ``nfails`` 则转给 ``terminator`` 结束会话。
* 计划最后一步由 researcher 写出完整的 Results 报告（论文示例约 2000 字），
  该报告是唯一传给 paper writer 的内容（"everything else will be discarded"）。
* 论文同时指出该模块的局限: "The 'researcher' has no automated means to verify
  what the 'engineer' has done ... this step is not self-validating"，因此要求
  人类专家核查生成的代码与中间结果。

本复现额外实现了论文第 VI A 节所呼吁但**尚未实现**的守卫:
输入数据不可读时**停止并报错**，而不是静默生成合成数据。
"""

from __future__ import annotations

import glob
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field

from denario.core.agents_util import call_llm, call_llm_stream, extract_python_code
from denario.core.behavior import (
    AuditReport,
    ExecutionRecord,
    UnreadableInputError,
    audit_code,
    guard_input_data,
    record_code,
    summarise_evidence,
)
from denario.core.planning_control import AgentSpec, PlanningControl
from denario.resources import prompt_files as PROMPT

# --------------------------------------------------------------------------
# 论文 III E 的提示词（逐字复刻）
# --------------------------------------------------------------------------

ANALYSIS_PLANNING_INSTRUCTIONS = PROMPT.text("analysis/planning")

ENGINEER_APPENDED_INSTRUCTIONS = PROMPT.text("analysis/engineer")

RESEARCHER_APPENDED_INSTRUCTIONS = PROMPT.text("analysis/researcher")

INSTALLER_INSTRUCTIONS = PROMPT.text("analysis/installer")

CONTROL_INSTRUCTIONS = "You are the control agent. You orchestrate the execution of the research plan and record the current step status."
TERMINATOR_INSTRUCTIONS = "You are the terminator agent. You end the session smoothly."


#: 追加在 engineer 提示词前面的执行环境说明。
#:
#: 论文第 III E 节的原始提示词面向 Cmbagent 的执行环境。直接移植到本复现时
#: 观察到一个真实故障: 编码模型有时会回答 "I cannot access the supplied local
#: paths in this execution environment" 并只输出一段说明文字，而不是可运行的
#: 代码。原因是没有告诉它"你写出的代码会被立刻在本地真正执行"。
#: 下面这段说明解决该问题，同时把论文 III E 的硬约束（必须完整打印 researcher
#: 所需的全部定量信息）再强调一次。
EXECUTION_ENVIRONMENT_NOTE = PROMPT.text("analysis/execution_environment")


def engineer_prompt(research_idea: str, methodology: str) -> str:
    """拼接 engineer 的完整指令（论文 III E 原文 + 执行环境说明）。"""
    return (
        EXECUTION_ENVIRONMENT_NOTE
        + "\n\n"
        + ENGINEER_APPENDED_INSTRUCTIONS.format(
            research_idea=research_idea, methodology=methodology
        )
    )


# --------------------------------------------------------------------------
# 代码执行
# --------------------------------------------------------------------------


@dataclass
class CodeRun:
    """一次代码执行的结果。"""

    returncode: int
    stdout: str
    stderr: str
    produced_plots: list[str] = field(default_factory=list)
    missing_packages: list[str] = field(default_factory=list)
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


_MISSING_PACKAGE_PATTERNS = [
    r"ModuleNotFoundError:\s*No module named '([^']+)'",
    r"ImportError:\s*No module named '([^']+)'",
    r"ModuleNotFoundError:\s*No module named \"([^\"]+)\"",
]


def detect_missing_packages(stderr: str) -> list[str]:
    """从 stderr 中识别缺失的 Python 包（论文 III E 的 installer 触发条件）。"""
    names: list[str] = []
    for pattern in _MISSING_PACKAGE_PATTERNS:
        for match in re.findall(pattern, stderr):
            top = match.split(".")[0].strip()
            if top and top not in names:
                names.append(top)
    return [n for n in names if n not in sys.builtin_module_names]


class CodeRunner:
    """在项目目录里执行 Python 代码并回收产物。"""

    def __init__(self, state, *, timeout: float = 900.0, verbose: bool = True) -> None:
        self.state = state
        self.timeout = timeout
        self.verbose = verbose
        self.counter = 0

    def _recover_stray_plots(self) -> list[str]:
        """把模型写在非标准目录里的图收进 ``state.files.plots``。

        返回新收进来的图的绝对路径（字符串）。

        为什么需要这个：论文的 paper 模块只会嵌入 ``input_files/plots/`` 下的
        图（``\\includegraphics{../input_files/plots/<name>}``）。模型即使被
        明确要求存到 ``DENARIO_PLOTS_DIR``，也可能自作主张建一个目录
        （实测：``tidal_diagnostics/``，一次 18 张图）。那些图如果不回收，
        最终 PDF 里一张图都没有，而且**不会报任何错**。
        """
        plots_dir = self.state.files.plots
        recovered: list[str] = []

        # 不收的位置：
        #   * 正式图目录本身（已经在 list_plots 里算过了）
        #   * paper/ —— 论文自己的产物，不是分析图
        #   * 各阶段的 *_output/ —— 里面是日志和代码
        #   * 隐藏目录（.git / .tectonic-cache 等）
        skip_dirs = {plots_dir.resolve()}
        for name in ("paper", "input_files"):
            p = (self.state.files.folder / name).resolve()
            skip_dirs.add(p)

        exts = {".png", ".jpg", ".jpeg", ".svg", ".pdf"}
        for found in sorted(self.state.files.folder.rglob("*")):
            if not found.is_file() or found.suffix.lower() not in exts:
                continue
            try:
                resolved = found.resolve()
            except OSError:
                continue
            parents = set(resolved.parents)
            if resolved.parent in skip_dirs or (parents & skip_dirs):
                continue
            # 跳过 *_output/ 与隐藏目录里的东西
            if any(
                part.endswith("_output") or part.startswith(".")
                for part in resolved.relative_to(self.state.files.folder).parts[:-1]
            ):
                continue

            dest = plots_dir / found.name
            if dest.exists():
                continue
            try:
                plots_dir.mkdir(parents=True, exist_ok=True)
                found.replace(dest)
            except OSError:
                continue
            recovered.append(str(dest))
        return recovered

    def run(self, code: str, *, subtask: str = "") -> CodeRun:
        self.counter += 1
        folder = self.state.files.folder
        code_dir = self.state.files.module_output / "code"
        code_dir.mkdir(parents=True, exist_ok=True)
        script = code_dir / f"analysis_{self.counter:03d}.py"
        script.write_text(code, encoding="utf-8")

        # 代码写到项目根目录下执行（相对路径 "input_files/plots" 才成立），
        # 因此这里把它放到项目根的临时脚本里。
        runner = folder / f"_denario_analysis_{self.counter:03d}.py"
        runner.write_text(code, encoding="utf-8")

        env = dict(os.environ)
        env["DENARIO_PLOTS_DIR"] = str(self.state.files.plots)
        env["DENARIO_PROJECT_DIR"] = str(folder)
        env["DENARIO_MOCK_DATA_GLOB"] = str(folder / "**" / "*.csv")
        env.setdefault("MPLBACKEND", "Agg")

        before = {str(p) for p in self.state.list_plots()}
        started = time.time()
        try:
            completed = subprocess.run(
                [sys.executable, "-u", runner.name],
                cwd=str(folder),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
            )
            returncode, stdout, stderr, timed_out = (
                completed.returncode,
                completed.stdout or "",
                completed.stderr or "",
                False,
            )
        except subprocess.TimeoutExpired as exc:
            returncode = -1
            stdout = (exc.stdout or b"").decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = f"TimeoutExpired: 执行超过 {self.timeout}s"
            timed_out = True
        finally:
            try:
                runner.unlink()
            except OSError:
                # 临时运行器删不掉就留着，操作系统最终会清掉临时目录
                pass

        elapsed = round(time.time() - started, 1)
        after = {str(p) for p in self.state.list_plots()}
        new_plots = sorted(after - before)

        # 回收代码写在别处的图。
        #
        # 实跑踩到的坑：明确要求模型把图存进 ``DENARIO_PLOTS_DIR`` 之后，
        # 模型仍可能自己造一个目录（实测出现 ``tidal_diagnostics/``），
        # 一次扔进去十几张图。原来这里只 glob 三个浅层位置，全都收不到，
        # 结果 analysis 明明成功、`new_plots` 却是 0，论文里一张图都没有
        # ——而且**没有任何报错**，是最难查的那种静默失败。
        # 所以这里改成递归扫描整个项目，再排除不该收的位置。
        new_plots.extend(self._recover_stray_plots())

        audit: AuditReport = audit_code(code)
        self.state.log_event(
            "code_run",
            index=self.counter,
            returncode=returncode,
            elapsed=elapsed,
            new_plots=len(new_plots),
            missing_packages=detect_missing_packages(stderr),
        )

        if self.verbose:
            print(
                f"  [engineer] 执行 {script.name}: returncode={returncode}, "
                f"{elapsed}s, 新图 {len(new_plots)}",
                flush=True,
            )
            if audit.findings:
                for finding in audit.findings:
                    flag = "✗" if finding.severity == "critical" else "!"
                    print(f"  [audit] {flag} {finding.message}", flush=True)

        record_code(
            self.state,
            ExecutionRecord(
                index=self.counter,
                path=str(script),
                returncode=returncode,
                stdout_chars=len(stdout),
                produced_plots=new_plots,
                audit=audit.to_dict(),
                subtask=subtask,
                stderr_tail=stderr[-2000:],
            ),
        )

        return CodeRun(
            returncode=returncode,
            stdout=stdout,
            stderr=stderr,
            produced_plots=new_plots,
            missing_packages=detect_missing_packages(stderr),
            timed_out=timed_out,
        )


# --------------------------------------------------------------------------
# 会话内的共享"控制台输出"缓冲
# --------------------------------------------------------------------------


class ConsoleBuffer:
    """累积 engineer 打印的定量信息（researcher 的唯一信息来源）。"""

    def __init__(self, max_chars: int = 120_000) -> None:
        self.chunks: list[str] = []
        self.max_chars = max_chars

    def add(self, text: str, label: str = "") -> None:
        if not text:
            return
        header = f"\n===== console output: {label} =====\n" if label else "\n"
        self.chunks.append(header + text)

    def render(self, tail: int | None = None) -> str:
        joined = "".join(self.chunks)
        if tail and len(joined) > tail:
            return "…（前文略）…\n" + joined[-tail:]
        if len(joined) > self.max_chars:
            return "…（前文略）…\n" + joined[-self.max_chars :]
        return joined

    @property
    def empty(self) -> bool:
        return not any(c.strip() for c in self.chunks)


# --------------------------------------------------------------------------
# 智能体处理器
# --------------------------------------------------------------------------


class AnalysisSession:
    """封装一次 analysis 会话的可变状态。"""

    def __init__(self, state, *, verbose: bool = True) -> None:
        self.state = state
        self.verbose = verbose
        self.console = ConsoleBuffer()
        self.runner = CodeRunner(state, timeout=state.run_config.code_timeout, verbose=verbose)
        self.attempts: dict[str, int] = {}
        self.last_error: dict[str, str] = {}
        self.refusals: dict[str, int] = {}
        self.installed: list[str] = []
        self.failures = 0
        self.code_written = 0

    # -- engineer --------------------------------------------------------
    def engineer(self, task: str, prompt_state: dict) -> str:
        st = self.state
        attempt = self.attempts.get(task, 0) + 1
        self.attempts[task] = attempt

        code_so_far = self._collect_code_history()
        context = (
            f"{prompt_state['__engineer_instructions__']}\n\n"
            f"--- Your current sub-task ---\n{task}\n\n"
            f"--- Data description ---\n{prompt_state['data_description']}\n\n"
            f"--- Plots available so far ---\n"
            f"{self._plot_listing()}\n\n"
            f"--- Code written so far in this session ---\n{code_so_far or '(none yet)'}\n\n"
            f"--- Console output so far ---\n{self.console.render(tail=6000) or '(none yet)'}\n"
        )
        if self.installed:
            context += f"\n--- Packages installed during this session ---\n{', '.join(self.installed)}\n"
        if attempt > 1 and task in self.last_error:
            # 论文 III E 的重试是"回到 engineer 智能体"；这里额外把上一次的具体
            # 报错回传给它，否则模型会重复犯同一个错误。
            context += (
                "\n--- YOUR PREVIOUS ATTEMPT FAILED. READ THIS CAREFULLY. ---\n"
                f"{self.last_error[task]}\n"
                "Fix the cause of that failure and return the corrected, complete program.\n"
            )
        elif attempt > 1:
            context += (
                "\n--- IMPORTANT: the previous attempt failed. Fix the problem. ---\n"
            )

        raw = call_llm_stream(
            st,
            [{"role": "user", "content": context}],
            role="engineer",
            label=f"engineer::attempt{attempt}",
        )
        code = extract_python_code(raw)
        if not code.strip():
            self.refusals[task] = self.refusals.get(task, 0) + 1
            st.log_event("engineer_returned_no_code", attempt=attempt, head=raw[:300])
            print(
                "  [engineer] 没有产出可执行代码（模型拒绝或只给了说明文字），将重试",
                flush=True,
            )
            raise RuntimeError(
                "你上一次的回答里没有任何可运行的 Python 代码。"
                "必须只返回一个 ```python 代码块，代码会在本地真正执行。"
                f"你上次输出的开头是: {raw[:200]!r}"
            )

        run = self.runner.run(code, subtask=task)
        self.console.add(run.stdout, label=f"step {self.runner.counter}")

        if run.ok:
            self.code_written += 1
            return f"Code executed successfully.\n\nStdout:\n{run.stdout}"

        self.failures += 1

        # 论文: "If the failure is caused by a missing Python package, the system
        # will send a request to an installer agent, which runs a bash pip install
        # command before attempting the code execution again."
        if run.missing_packages:
            installed = self._install(run.missing_packages)
            if installed:
                self.console.add(
                    f"Installed packages: {', '.join(installed)}", label="installer"
                )
                # 装完后立刻重试一次
                rerun = self.runner.run(code, subtask=task)
                self.console.add(rerun.stdout, label=f"step {self.runner.counter} (retry)")
                if rerun.ok:
                    self.failures -= 1
                    self.code_written += 1
                    return f"Code executed successfully after installing packages.\n\nStdout:\n{rerun.stdout}"

        raise RuntimeError(
            f"代码执行失败 (returncode={run.returncode}).\n"
            f"stderr 末尾:\n{run.stderr[-1500:]}"
        )

    def remember_error(self, task: str, message: str) -> None:
        """记录某一步骤的失败原因，供下一次重试回传给 engineer。"""
        self.last_error[task] = message[:3000]

    def _install(self, packages: list[str]) -> list[str]:
        """installer 智能体: 分析错误并执行 pip install。"""
        st = self.state
        messages = [
            {"role": "system", "content": INSTALLER_INSTRUCTIONS},
            {
                "role": "user",
                "content": (
                    f"The following Python packages are missing: {', '.join(packages)}\n\n"
                    "Respond with a single line containing the pip install command, e.g.\n"
                    f"pip install {packages[0]}"
                ),
            },
        ]
        try:
            answer = call_llm(st, messages, role="installer", label="installer")
        except Exception:
            answer = f"pip install {packages[0]}"

        match = re.search(r"pip\s+install\s+(.+)", answer)
        targets = (
            re.split(r"[\s]+", match.group(1).strip())
            if match
            else packages
        )
        targets = [
            t.strip().strip("'\"`")
            for t in targets
            if t.strip() and not t.startswith("-")
        ][:5]
        if not targets:
            return []

        cmd = [sys.executable, "-m", "pip", "install", "--quiet", *targets]
        st.log_event("installer_invoked", packages=targets, command=" ".join(cmd))
        if self.verbose:
            print(f"  [installer] {' '.join(cmd)}", flush=True)
        try:
            completed = subprocess.run(
                cmd, capture_output=True, text=True, timeout=600, encoding="utf-8", errors="replace"
            )
        except Exception as exc:  # noqa: BLE001
            st.log_event("installer_failed", error=str(exc)[:300])
            return []
        if completed.returncode == 0:
            self.installed.extend(targets)
            st.log_event("installer_succeeded", packages=targets)
            return targets
        st.log_event("installer_failed", packages=targets, stderr=completed.stderr[-500:])
        if self.verbose:
            print(f"  [installer] pip 失败: {completed.stderr[-300:]}", flush=True)
        return []

    # -- researcher（最后一步） -------------------------------------------
    def researcher(self, task: str, prompt_state: dict) -> str:
        st = self.state
        info = summarise_evidence(st)
        context = (
            f"{prompt_state['__researcher_instructions__']}\n\n"
            f"--- Your current sub-task ---\n{task}\n\n"
            f"--- Data description ---\n{prompt_state['data_description']}\n\n"
            f"--- Project idea ---\n{prompt_state['idea']['Idea']}\n\n"
            f"--- Methodology ---\n{prompt_state['idea']['Methods']}\n\n"
            f"--- Plots generated in this session ---\n{self._plot_listing()}\n\n"
            f"--- Evidence summary ---\n"
            f"code executions: {info['n_executions']}, successful: {info['n_successful']}, "
            f"plots produced: {info['n_plots']}\n\n"
            f"--- ALL CONSOLE OUTPUT FROM THE ENGINEER (your only source of quantitative "
            f"information; the saved data files are NOT available to you) ---\n"
            f"{self.console.render()}\n"
        )
        text = call_llm_stream(
            st, [{"role": "user", "content": context}], role="researcher", label="researcher::final"
        )
        st.results_text = text.strip()
        st.files.results.write_text(st.results_text, encoding="utf-8")
        st.log_event("results_written", chars=len(st.results_text))
        return text

    # -- 辅助 ------------------------------------------------------------
    def _plot_listing(self) -> str:
        plots = self.state.list_plots()
        if not plots:
            return "(no plots yet)"
        return "\n".join(
            f"- {p.relative_to(self.state.files.folder).as_posix()}" for p in plots
        )

    def _collect_code_history(self) -> str:
        parts: list[str] = []
        for script in sorted((self.state.files.module_output / "code").glob("analysis_*.py")):
            body = script.read_text(encoding="utf-8")
            parts.append(f"# ---- {script.name} ----\n{body[:4000]}")
        return "\n\n".join(parts[-3:])


# --------------------------------------------------------------------------
# 对外入口
# --------------------------------------------------------------------------


@dataclass
class AnalysisResult:
    """analysis 模块的返回值。"""

    results: str
    path: str
    plots: list[str]
    elapsed_seconds: float
    status: str
    plan: list[dict]
    evidence: dict
    input_guard: dict
    token_usage: dict


def _empty_guard() -> dict:
    return {"referenced_paths": [], "readable_paths": [], "missing_paths": [], "skipped": True}


def _remembering_handler(session: "AnalysisSession", handler):
    """包装 handler，把失败原因记下来供下一次重试回传（论文 III E 的重试语义）。"""

    def wrapped(task: str, prompt_state: dict) -> str:
        try:
            return handler(task, prompt_state)
        except Exception as exc:  # noqa: BLE001
            session.remember_error(task, f"{type(exc).__name__}: {exc}")
            raise

    return wrapped


def run_analysis(state, *, nsteps: int | None = None, verbose: bool = True) -> AnalysisResult:
    """运行 analysis 模块（Cmbagent Planning & Control）。"""
    started = time.time()
    state.read_input_description()
    state.read_idea()
    state.read_methods()
    state.task = "analysis"

    cfg = state.run_config

    # ---- 论文 VI A 的守卫（本复现的增强）----
    guard: dict
    if cfg.guard_input_data:
        try:
            guard = guard_input_data(state)
            print(
                f"[analysis] 输入数据守卫: 引用 {len(guard['referenced_paths'])} 个路径, "
                f"其中可读 {len(guard['readable_paths'])} 个",
                flush=True,
            )
        except UnreadableInputError as exc:
            state.log_event("input_guard_blocked", message=str(exc))
            raise
    else:
        guard = _empty_guard()
        state.log_event("input_guard_skipped")

    session = AnalysisSession(state, verbose=verbose)
    prompt_state = state.as_prompt_state()
    prompt_state["__engineer_instructions__"] = engineer_prompt(
        state.idea_text, state.methods_text
    )
    prompt_state["__researcher_instructions__"] = RESEARCHER_APPENDED_INSTRUCTIONS.format(
        research_idea=state.idea_text, methodology=state.methods_text
    )

    agents = [
        AgentSpec(
            name="engineer",
            instructions=prompt_state["__engineer_instructions__"],
            handler=_remembering_handler(session, session.engineer),
            description=(
                "Writes Python code analysis pipelines, executes them, makes plots, and prints "
                "ALL quantitative information to the console for the researcher."
            ),
        ),
        AgentSpec(
            name="researcher",
            instructions=prompt_state["__researcher_instructions__"],
            handler=session.researcher,
            description=(
                "At the end of the session, writes the full Results report (around 2000 words) "
                "interpreting the plots and statistics."
            ),
        ),
    ]

    run_instructions = ANALYSIS_PLANNING_INSTRUCTIONS.format(
        research_idea=state.idea_text,
        methodology=state.methods_text,
        involved_agents_str="engineer and researcher",
    )

    pc = PlanningControl(
        state,
        run_instructions=run_instructions,
        agents=agents,
        nsteps=nsteps or cfg.nsteps,
        nreviews=cfg.nreviews,
        nfails=cfg.nfails,
        nrounds=cfg.nrounds,
        verbose=verbose,
        extra_prompt_state={
            "__project__": state,
            "__engineer_instructions__": prompt_state["__engineer_instructions__"],
            "__researcher_instructions__": prompt_state["__researcher_instructions__"],
        },
        # 论文 II B 2 的 nfails 针对"代码执行失败"次数
        code_failures=lambda: session.failures,
    )
    result = pc.run()

    if not state.files.results.is_file():
        state.log_event("results_missing_after_session", status=result.status)
        # 论文 VI A 的教训: 不要假装成功。这里如实写入并明确标注。
        state.files.results.write_text(
            "Results were not produced: the analysis session ended with status "
            f"'{result.status}' ({result.reason}). No quantitative result is available, so no "
            "scientific claim should be made from this run.\n",
            encoding="utf-8",
        )

    plots = [str(p.relative_to(state.files.folder).as_posix()) for p in state.list_plots()]
    evidence = summarise_evidence(state)
    elapsed = round(time.time() - started, 1)
    state.dump_usage()

    status_line = (
        f"\n[analysis] 完成: status={result.status}, 执行 {result.n_executions} 次, "
        f"失败 {result.n_failures} 次, 图 {len(plots)} 张, {elapsed}s\n"
        f"           已写入 {state.files.results}"
    )
    print(status_line, flush=True)
    if result.status != "completed":
        print(
            f"[analysis] 注意: 会话未正常完成（{result.reason}）。按论文 VI A 的要求，"
            "此时不应把结果当作有效结论。",
            flush=True,
        )
    if evidence["critical_findings"]:
        print(
            f"[analysis] ⚠ 审计发现 {evidence['critical_findings']} 处可能的合成数据写法"
            "（论文 VI A 的关键失效模式），详情见 execution_log.jsonl。",
            flush=True,
        )

    state.log_event(
        "analysis_done",
        status=result.status,
        plots=len(plots),
        elapsed=elapsed,
        evidence=evidence,
    )

    return AnalysisResult(
        results=state.files.results.read_text(encoding="utf-8"),
        path=str(state.files.results),
        plots=plots,
        elapsed_seconds=elapsed,
        status=result.status,
        plan=[s.to_dict() for s in result.plan],
        evidence=evidence,
        input_guard=guard,
        token_usage={
            "calls": state.usage.calls,
            "input": state.usage.ti,
            "output": state.usage.to,
        },
    )

"""后台任务运行与内存注册表。

## 为什么要单独一层

`researchflow/web/api.py` 里的路由要能"提交任务后立刻返回"，而不是把 HTTP
请求挂住几分钟。所以运行放在后台线程里，路由只负责登记与查询。

## 与 `denario/web/app.py` 的差别

现有的 `_jobs` 是内存字典（`app.py:118-120`，源码注释也明说了单机单用户假设），
进程重启即丢。本层做两件它没做的事：

1. **每个运行都落盘**（:class:`researchflow.store.task_store.TaskStore`），
   进程重启后仍能列出、查看、**从检查点续跑**。
2. **事件流增量落盘**（JSONL 追加），因此支持按 ``after_seq`` 断点续读 —— 
   这是 SSE 断线重连的基础。

内存注册表仍保留，因为"某个 run 当前是否活着、能不能取消"是进程内状态，
不该靠轮询磁盘判断。
"""

from __future__ import annotations

import json
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from researchflow.core.context import TaskContext
from researchflow.core.registry import AgentRegistry, get_registry
from researchflow.core.runtime import AgentRuntime, TracingBackend
from researchflow.core.safety import ExecutionPolicy
from researchflow.core.types import TaskPlan
from researchflow.orchestrator.engine import (
    Budget,
    Orchestrator,
    PlanApprovalRequired,
    RunLimits,
    RunResult,
)
from researchflow.orchestrator.workflows import (
    default_research_workflow,
    single_agent_baseline_workflow,
)
from researchflow.agents import build_all
from researchflow.store.task_store import RunMeta, TaskStore


# --------------------------------------------------------------------------
# 方案与运行的关联回填
# --------------------------------------------------------------------------


def _record_plan_outcome(
    project_dir: Path,
    plan_id: str,
    run_id: str,
    result: RunResult | None,
    *,
    error: str = "",
) -> None:
    """把执行结果回填到研究方案的审批记录上。

    任务书第 7 节要求审批持久化时记录"执行结果"，而不是只记"批准了"。
    没有这一步，"我批准的那一版方案最后跑成什么样"就无从回答 ——
    而这恰恰是审计一个 AI 研究助手时最该能回答的问题。

    失败一律**吞掉**（只留痕在日志里由调用方处理）：回填失败不该让
    一个已经跑完的任务被标成失败。它是一个附加记录，不是主流程。
    """
    try:
        from researchflow.product.plan_store import PlanStore

        store = PlanStore(project_dir, plan_id)
        rec = store.load_meta()
        if rec is None:
            return
        decision = rec.latest_decision("approve")
        if decision is None:
            return
        decision.run_id = run_id
        if result is not None:
            decision.outcome = result.status
            decision.outcome_reason = result.reason
        else:
            decision.outcome = "failed"
            decision.outcome_reason = error or "执行过程中抛出异常"
        decision.outcome_at = time.time()
        # 方案状态也跟着走：批准之后进入 executing / executed / failed
        from researchflow.product.plan_store import PlanStatus, check_plan_transition

        target = {
            "completed": PlanStatus.EXECUTED,
            "failed": PlanStatus.FAILED,
            "cancelled": PlanStatus.CANCELLED,
        }.get(decision.outcome)
        if target:
            try:
                rec.status = check_plan_transition(rec.status, target)
            except Exception:  # noqa: BLE001
                rec.status = target
        if run_id and not rec.run_id:
            rec.run_id = run_id
        store.save_meta(rec)
    except Exception:  # noqa: BLE001
        return


# --------------------------------------------------------------------------
# 注册表
# --------------------------------------------------------------------------


def _build_dataclass(cls, raw: dict | None, *, field_label: str):
    """按字段名构造一个 dataclass，**未知字段报清楚的话**。

    ## 为什么不能直接 ``cls(**raw)``

    ``Budget(**{"max_usd": 3.0})`` 抛 ``TypeError: unexpected keyword
    argument 'max_usd'``。这个异常从 FastAPI 端点冒出去就是
    **HTTP 500 Internal Server Error** —— 用户看到的是"服务器坏了"，
    而真实原因是把字段名写错了（正确名是 ``max_cost_usd``）。

    实测踩到：端到端脚本传 ``budget={"max_tokens": ..., "max_usd": ...}``，
    ``POST /plans`` 直接 500，响应体里只有 "Internal Server Error"，
    排查靠的是把端点里的调用搬到进程内重跑一遍才看到那条 TypeError。

    **参数写错不该表现成服务故障**，更不该要求用户去读源码才知道字段名。
    所以这里显式校验：未知字段 → ``ValueError``（端点转 400，并列出
    合法字段名）；类型不对也报清楚。
    """
    import dataclasses

    data = dict(raw or {})
    if not data:
        return cls()
    fields = dataclasses.fields(cls)
    valid = {f.name for f in fields}
    # "可配置字段"取类上声明的 ``CONFIG_FIELDS``（如果没有就退回全部字段）。
    #
    # 为什么不按"有没有默认值"判断：``Budget`` 的每个字段都有默认值
    # （``tokens_used=0`` 是运行期计数器，也有默认值），按默认值筛等于没筛。
    # 报错里列出 ``tokens_used`` / ``unpriced_calls`` 这种运行期状态，
    # 只会让用户在一个不含他想要的名字的列表里找字段名。
    configurable = list(getattr(cls, "CONFIG_FIELDS", ()) or sorted(valid))
    unknown = sorted(set(data) - valid)
    if unknown:
        raise ValueError(
            f"{field_label} 里有未知字段 {unknown}；可配置字段是 {configurable}"
        )
    try:
        return cls(**data)
    except TypeError as exc:
        raise ValueError(
            f"{field_label} 参数类型不对：{exc}；可配置字段是 {configurable}"
        ) from None


@dataclass
class LiveRun:
    """一个在跑的运行。"""

    run_id: str
    project: str
    store: TaskStore
    orchestrator: Orchestrator
    context: TaskContext
    thread: threading.Thread
    started_at: float = field(default_factory=time.time)
    finished: bool = False
    result: RunResult | None = None
    error: str = ""
    #: 已落盘的事件数，用于增量追加。
    persisted_events: int = 0
    #: V2.0：这个运行是不是"计划已生成、正等用户确认"。
    #: 与 ``finished`` 一起用 —— 闸门停下时 ``finished=True``（线程真的结束了），
    #: 但它**不是**终态，用户可以确认后继续。
    awaiting_plan_approval: bool = False
    #: 这个运行对应哪份研究方案（``plans/<plan_id>``）。空串表示没有方案记录。
    plan_id: str = ""

    @property
    def alive(self) -> bool:
        return self.thread.is_alive() and not self.finished

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "project": self.project,
            "alive": self.alive,
            "finished": self.finished,
            "status": self.orchestrator.status.value,
            "reason": self.orchestrator.reason,
            "started_at": self.started_at,
            "elapsed_seconds": round(time.time() - self.started_at, 1),
            "error": self.error,
            "n_events": len(self.context.events),
            "awaiting_plan_approval": self.awaiting_plan_approval,
            "plan_id": self.plan_id,
        }


class RunManager:
    """进程内的运行注册表。

    用锁保护：路由在工作线程（FastAPI 的线程池）里跑，
    后台任务在另一个线程里改状态，没有锁会出现"读到一个半更新的
    LiveRun"。Python 的 GIL 不保证复合操作的原子性。
    """

    def __init__(self) -> None:
        self._runs: dict[str, LiveRun] = {}
        self._lock = threading.RLock()
        self._registry_lock = threading.Lock()

    # -- 注册表初始化 ----------------------------------------------------

    def ensure_agents(self) -> AgentRegistry:
        """确保七个 Agent 已登记。第一次调用时构建，之后复用。"""
        reg = get_registry()
        if len(reg) < 7:
            with self._registry_lock:
                # 双检：两个请求同时到达时只构建一次
                if len(reg) < 7:
                    reg.register_all(build_all(), replace=True)
        return reg

    # -- 查询 ------------------------------------------------------------

    def get(self, run_id: str) -> LiveRun | None:
        with self._lock:
            return self._runs.get(run_id)

    def list_live(self, project: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            runs = list(self._runs.values())
        if project:
            runs = [r for r in runs if r.project == project]
        return [r.to_dict() for r in runs]

    # -- 启动 ------------------------------------------------------------

    def start(
        self,
        *,
        project_dir: Path,
        project_name: str,
        requirement: str,
        options: dict[str, Any] | None = None,
        uploads: dict[str, Any] | None = None,
        workflow: str = "dynamic_multi_agent",
        limits: dict[str, Any] | None = None,
        budget: dict[str, Any] | None = None,
        template_only: bool = False,
        plan_id: str = "",
        poll: bool = False,
        timeout: float | None = None,
    ) -> LiveRun:
        """提交一个后台运行并立即返回。

        ## 三种启动方式

        ==========================  ===============================================
        调用方式                     行为
        ==========================  ===============================================
        默认（``poll=False``）       后台线程里出计划 → 直接执行（无人值守路径）
        ``poll=True``               后台线程里**只**出计划，然后停在
                                    ``waiting_plan_approval`` 等人确认
        用 ``plan_id`` 继续          计划已由 ``/plans`` 接口生成并审批过，
                                    这里只负责执行
        ==========================  ===============================================

        ``template_only=True`` 时**不调 Planner 的 LLM**，直接用静态模板。
        用途：离线/无 API key 时也能完整验证编排链路，
        以及评测里需要可复现的固定计划。它会如实记录 ``plan_source``。

        ``poll`` 这个名字指的是"**poll（询问）用户**"，不是"轮询"。
        之所以不用 ``require_approval``：那个名字会被读成"要求某个节点被批准"，
        而这里要求的是"整个任务在开始前被批准"。
        """
        reg = self.ensure_agents()
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        store = TaskStore(project_dir, run_id)

        ctx = TaskContext(run_id=run_id, requirement=requirement)
        ctx.options.update(options or {})
        ctx.uploads.update(uploads or {})

        lim = _build_dataclass(RunLimits, limits, field_label="limits")
        # 交互式（poll）运行时，计划里若还有 human_approval 节点，
        # 要真的等用户 —— 不再无条件 approve_all（见 approve_all_for_loop）。
        lim.require_plan_approval = bool(poll)
        bud = _build_dataclass(Budget, budget, field_label="budget")

        # 执行策略：默认**不允许**代码执行。要开必须显式传
        # options.allow_code_execution=True —— 见 core/safety.py 的说明。
        policy = ExecutionPolicy(
            allow_code_execution=bool((options or {}).get("allow_code_execution", False)),
        )

        rt = AgentRuntime(
            denario=None,  # 下面替换为真实的 Denario 实例
            project_dir=project_dir,
            policy=policy,
            notes={},
        )
        rt.denario = _make_denario(project_dir, ctx)

        orch = Orchestrator(
            registry=reg,
            context=ctx,
            runtime=rt,
            limits=lim,
            budget=bud,
        )

        # 事件一产生就落盘：这样即使进程被强杀，也能从磁盘看到跑到哪了。
        # 用"按已落盘条数追加"而不是"每次全量重写"，见 task_store 的说明。
        def persist_new_events() -> None:
            events = ctx.events[live.persisted_events :]
            if events:
                store.append_events(events)
                live.persisted_events = len(ctx.events)

        live = LiveRun(
            run_id=run_id,
            project=project_name,
            store=store,
            orchestrator=orch,
            context=ctx,
            thread=None,  # type: ignore[arg-type]  # 下面赋值
            plan_id=plan_id,
        )

        meta = RunMeta(
            run_id=run_id,
            project=project_name,
            requirement=requirement,
            # ``workflow`` 必须写进 options。
            #
            # 它本来只被上面 worker() 用来决定"出模板计划还是让 Planner 计划"，
            # **没有落盘**。后果是任何"想按原样重跑"的调用方都拿不到它 ——
            # 前端「从断点续跑」读的是 ``meta.workflow``（不存在的字段），
            # 于是永远回落到默认值。用 static_multi_agent 或 single_agent
            # 跑过的运行，续跑时会被**静默换成 dynamic_multi_agent**。
            #
            # 这与 D19/D21/D33 是同一类缺陷：字段不存在被当成"没设置"，
            # 然后安静地用默认值代替。所以宁可多存一个字段。
            options={**dict(options or {}), "workflow": workflow},
            status="pending",
            plan_source="",
            limits=lim.__dict__.copy(),
            budget=bud.to_dict(),
        )
        if plan_id:
            meta.options["plan_id"] = plan_id
        # **必须在起线程之前同步落盘。**
        #
        # ``meta.json`` 是"这次运行存在"的唯一凭据：前端拿到 run_id 后
        # 立刻 GET /runs/{run_id}，调度器重启后靠扫盘恢复，测试也直接
        # 读盘校验。把它挪进 worker 会制造一个真实的竞态 ——
        # 接口已经返回 200，但调用方按 run_id 去读盘却什么都读不到，
        # 于是"刚提交的运行不存在"。这个竞态是我在 V2.0 重构 worker 时
        # 引入的（把 init 放进了 try 里），测试抓到了。
        store.init(meta)

        def _template_for(name: str) -> TaskPlan:
            """按名字取模板计划。

            **三个名字必须映射到三份不同的计划**：早先这里把
            ``single_agent`` 与 ``static_multi_agent`` 都映射到同一个
            基线模板，于是界面把两个对照组显示成同一件事，
            而"单 Agent vs 多 Agent"的对照根本不存在。
            见 ``workflows.single_agent_baseline_workflow`` 的 docstring。
            """
            if name == "single_agent":
                return single_agent_baseline_workflow()
            if name == "static_multi_agent":
                from researchflow.evaluation.runner import static_multi_agent_workflow

                return static_multi_agent_workflow()
            return default_research_workflow()

        def worker() -> None:
            try:
                # 1) 出计划
                #
                # 已经审批过计划（plan_id）的运行不走这一步：它的计划由
                # ``/plans`` 接口生成并落盘，用户批准的就是那一份。
                # 在这里再生成一次会让"批准的计划"与"执行的计划"变成两份。
                if plan_id:
                    plan = store.load_plan()
                    if plan is None:
                        # 从方案存储里取（审批过的那一份）
                        from researchflow.product.plan_store import PlanStore

                        pstore = PlanStore(project_dir, plan_id)
                        plan = pstore.load_plan()
                    if plan is None:
                        raise RuntimeError(
                            f"方案 {plan_id} 没有可执行的计划快照；"
                            "请先在方案确认页生成计划。"
                        )
                    orch.plan = plan
                    ctx.plan = plan.to_dict()
                    orch._mark_planning_done(plan)  # noqa: SLF001 - 见方法说明
                    orch._annotate_phases(plan)  # noqa: SLF001
                elif template_only or workflow in (
                    "single_agent",
                    "static_multi_agent",
                ):
                    plan = orch.generate_plan(template=_template_for(workflow))
                else:
                    plan = orch.generate_plan()

                store.save_plan(plan)
                meta.plan_source = plan.source
                meta.status = "running"
                meta.limits = lim.__dict__.copy()
                store.save_meta(meta)
                persist_new_events()

                # 2) 跑
                result = orch.run(approve_all=orch.approve_all_for_loop())

                # 3) 收尾落盘
                persist_new_events()
                store.save_plan(orch.plan)  # type: ignore[arg-type]
                store.save_context(ctx)
                store.save_result(result.to_dict())
                meta.status = result.status
                meta.reason = result.reason
                meta.budget = result.budget
                store.save_meta(meta)

                live.result = result
                if plan_id:
                    _record_plan_outcome(project_dir, plan_id, run_id, result)
            except PlanApprovalRequired as gate:
                # **不是错误，是控制流**：计划好了，但用户还没确认。
                # 落盘并停下，一个业务 Agent 都还没被调用。
                try:
                    store.save_plan(gate.plan)
                    meta.plan_source = gate.plan.source
                    meta.status = "waiting_plan_approval"
                    meta.reason = "研究方案已生成，等待用户确认后再执行"
                    store.save_meta(meta)
                    persist_new_events()
                except Exception:  # noqa: BLE001
                    pass
                live.awaiting_plan_approval = True
            except Exception as exc:  # noqa: BLE001 - 如实上报，不静默
                live.error = f"{type(exc).__name__}: {exc}"
                try:
                    persist_new_events()
                    store.save_context(ctx)
                    store.save_result(
                        {"status": "failed", "reason": live.error, "traceback": traceback.format_exc()}
                    )
                    meta.status = "failed"
                    meta.reason = live.error
                    store.save_meta(meta)
                    if plan_id:
                        _record_plan_outcome(
                            project_dir, plan_id, run_id, None, error=live.error
                        )
                except Exception:  # noqa: BLE001
                    pass
            finally:
                live.finished = True

        th = threading.Thread(target=worker, name=f"rf-{run_id}", daemon=True)
        live.thread = th
        with self._lock:
            self._runs[run_id] = live
        th.start()

        if poll or timeout is not None:
            # 需要"计划就绪"这个时刻的调用方（``/plans`` 的生成接口）必须等
            # 到 worker 走到闸门或直接失败，否则它会返回一个还没有计划的
            # waiting 状态，用户点开确认页看到空白。
            th.join(timeout=timeout)
        return live

    def resume_plan_run(
        self,
        run_id: str,
        *,
        project_dir: Path,
        plan: TaskPlan | None = None,
        plan_id: str = "",
    ) -> LiveRun:
        """用户确认方案后继续执行已被闸门停在 ``waiting_plan_approval`` 的运行。

        ## 为什么必须复用同一个 ``Orchestrator`` 实例

        计划里各节点的状态、预算已用量、审核结论、返工计数全都在
        ``Orchestrator`` 与它的 ``TaskContext`` 上。
        新建一个 Orchestrator 会让这些全部归零 ——
        表现是"确认之后任务从头又跑了一遍"，而用户以为它在继续。
        """
        live = self.get(run_id)
        if live is None:
            raise KeyError(f"找不到运行 {run_id}（可能服务已重启，见 /resume 接口）")

        def cont() -> None:
            try:
                result = live.orchestrator.resume_after_plan_approval(plan)
                live.store.save_plan(live.orchestrator.plan)  # type: ignore[arg-type]
                live.store.save_context(live.context)
                live.store.save_result(result.to_dict())
                meta = live.store.load_meta() or RunMeta(
                    run_id=run_id, project=live.project
                )
                meta.status = result.status
                meta.reason = result.reason
                meta.budget = result.budget
                live.store.save_meta(meta)
                live.result = result
                live.awaiting_plan_approval = False
                if plan_id:
                    _record_plan_outcome(project_dir, plan_id, run_id, result)
            except Exception as exc:  # noqa: BLE001
                live.error = f"{type(exc).__name__}: {exc}"
                try:
                    meta = live.store.load_meta() or RunMeta(
                        run_id=run_id, project=live.project
                    )
                    meta.status = "failed"
                    meta.reason = live.error
                    live.store.save_meta(meta)
                    live.store.save_result({"status": "failed", "reason": live.error})
                except Exception:  # noqa: BLE001
                    pass
            finally:
                live.finished = True

        live.finished = False
        th = threading.Thread(target=cont, name=f"rf-cont-{run_id}", daemon=True)
        live.thread = th
        th.start()
        return live

    # -- 取消 ------------------------------------------------------------

    def cancel(self, run_id: str, reason: str = "用户取消") -> bool:
        live = self.get(run_id)
        if live is None or live.finished:
            return False
        live.orchestrator.cancel(reason)
        return True

    def resolve_approval(
        self, run_id: str, step_id: str, approved: bool, comment: str = ""
    ) -> bool:
        live = self.get(run_id)
        if live is None:
            return False
        live.orchestrator.resolve_approval(step_id, approved, comment)
        return True


def _make_denario(project_dir: Path, ctx: TaskContext) -> Any:
    """构造一个 Denario 门面，并把 backend 换成记账代理。

    ## 为什么要替换 backend

    `denario` 各模块通过 ``state.backend`` 直接调 LLM，调用点在模块内部
    （例如 `analysis.py:377`），本层够不到。``TracingBackend`` 用同协议的
    代理包住真实 backend，对模块完全透明，从而拿到按 role/模型分的
    token 用量。没有它，"每个 Agent 用了多少 token"只能编造。

    替换方式：Denario 的 ``_make_state`` 每次都新建 state 并挂上
    ``self.backend``，所以在这里换一次就覆盖所有模块。
    """
    from denario import Denario

    den = Denario(str(project_dir), verbose=False)
    # ``Denario.backend`` 是只读 property（惰性 build_backend），
    # 不能直接赋值。后盾字段是 ``_backend``，属性只在它为 None 时才构建，
    # 所以预先填上代理就能覆盖全部模块的调用。
    inner = den.backend  # 触发一次真实构建
    if inner is None:
        return den
    den._backend = TracingBackend(inner, ctx.llm_calls)
    return den


#: 进程级单例。Web 层直接引用它。
RUNS = RunManager()


__all__ = ["LiveRun", "RunManager", "RUNS"]

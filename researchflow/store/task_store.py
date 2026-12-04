"""任务级持久化与断点续跑。

## 为什么必须新写，不能复用现有机制

对 `denario` 的逐行审查确认它**有持久化、没有恢复**，证据三条：

1. ``plan.json`` 全仓**只有写入、没有读取**（`planning_control.py:713`
   是唯一命中）→ 无法从上次计划恢复。
2. ``denario/web/worker.py`` 每次按 ``--stages`` **全量顺序重跑**
   （`:53, 126-245`），不读 ``run_summary.json`` 判断哪一步已完成。
3. ``Files.create`` 每次运行开始**删除** ``events.jsonl``
   （`state.py:88-97`）→ 上一轮事件轨迹不保留，无法据其恢复。

所以本模块提供的是**任务级**（而不是"项目 + 阶段列表"级）的状态：
每个节点一个检查点，重启后能从第一个未完成的节点继续。

## 落盘布局

```
<project>/.researchflow/runs/<run_id>/
    meta.json          运行元信息（需求、选项、状态、限值、预算）
    plan.json          计划快照（含每个节点的状态与尝试次数）
    events.jsonl       事件流，一行一个 JSON（追加写）
    context.json       上下文快照（artifacts / reviews / errors）
    result.json        终局结果（运行结束后才有）
```

**为什么事件流单独用 JSONL 追加写**：事件是唯一需要"高频写、按序读、
可断点续读"的数据。每次 emit 都重写整个 context.json 会让长任务
（几百个事件）变成 O(n²) 的磁盘写入。JSONL 追加是 O(1)，
而且进程被强杀时已写下的行仍然完好——这正是事件流最需要保证的。

## 崩溃安全

写入一律"写临时文件 → 原子替换"，避免写一半进程被杀留下半个 JSON
（下次读取时会解析失败，进而误判为"没有检查点"，从头重跑）。
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from researchflow.core.context import Event, TaskContext
from researchflow.core.types import TaskPlan

#: run_id 允许的字符。**刻意收窄**：run_id 会拼进文件路径，
#: 放任 ``../`` 之类就能越出项目目录写文件。
_SAFE_RUN_ID = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")

#: 还没走到终点的状态。用来判断"落盘说还在跑，但可能已经没人执行它了"。
#:
#: 与状态机里的终态互为补集：终态是 completed / failed / skipped / cancelled。
#: 这里**手写**而不是从状态机 import，是为了让持久化层不依赖编排层的内部枚举 ——
#: 一个存盘模块不该因为编排器加了个状态就崩。
_NON_TERMINAL_STATUSES = frozenset(
    {"pending", "ready", "running", "waiting_approval", "retrying"}
)


class InvalidRunIdError(ValueError):
    """run_id 含非法字符——拒绝而不是清洗，清洗会掩盖调用方的 bug。"""


def safe_run_id(run_id: str) -> str:
    if not _SAFE_RUN_ID.match(run_id or ""):
        raise InvalidRunIdError(
            f"非法 run_id: {run_id!r}。只允许字母、数字、下划线与连字符，长度 1-64。"
        )
    return run_id


#: 原子写的临时文件序号。见 :func:`_write_atomic` 的说明。
_TMP_SEQ = itertools.count()

#: ``os.replace`` 的重试次数与间隔。
#:
#: Windows 上 ``os.replace`` 走 ``MoveFileEx``，当**目标文件正被另一个
#: 句柄打开**时会抛 ``PermissionError(13, '拒绝访问')`` —— 即使那个句柄
#: 只是读。而本进程里"读 meta.json"与"写 meta.json"会真的并发：
#: API 线程读状态、工作线程写检查点。所以这个失败是**预期内的暂时冲突**，
#: 重试即可，不需要放飞自我去写非原子路径。
_REPLACE_RETRIES = 12
_REPLACE_BACKOFF_S = 0.004


def _replace_with_retry(tmp: Path, path: Path) -> None:
    """把 ``tmp`` 原子替换到 ``path``，对 Windows 的暂时占用做退避重试。

    ## 为什么必须重试，而不是"失败就退化为直接写"

    直接写是"先截断、再写入"，这个窗口里任何读者都会看到 **0 字节**的文件。
    0 字节不是"旧内容"，它会让 ``json.loads`` 抛 ``JSONDecodeError``，
    而 :meth:`TaskStore.load_meta` 把解析失败当作"没有元信息"返回 ``None``。

    这个组合是我在 V2.0 审计里实测到的真实缺陷，不是推理：

    * 症状：``POST /api/rf/runs`` 返回 200，紧接着
      ``TaskStore(project_dir, run_id).load_meta()`` 返回 ``None``；
    * 直接原因：``os.replace`` 抛 ``WinError 5`` → 退化路径截断了目标文件；
    * 影响面**不止测试**：前端提交任务后立刻取运行状态会拿到 404，
      调度器重启后扫 ``.researchflow/runs/`` 恢复时会遇到"没有 meta 的运行"。

    所以这里选"重试到成功"，重试耗尽才抛错 —— 抛错是安全的（调用方看到
    失败可以重试），静默写坏文件是不安全的。

    另外：第一次尝试前**不 sleep**，因为绝大多数情况一次就成功，
    加固定延迟会让每个检查点写都慢 ``_REPLACE_BACKOFF_S``。
    """
    last: OSError | None = None
    delay = _REPLACE_BACKOFF_S
    for attempt in range(_REPLACE_RETRIES):
        try:
            os.replace(tmp, path)
            return
        except OSError as exc:
            last = exc
            if attempt == _REPLACE_RETRIES - 1:
                break
            time.sleep(delay)
            delay = min(delay * 1.6, 0.05)
    raise OSError(
        f"原子写失败：无法把 {tmp.name} 替换到 {path}（已重试 {_REPLACE_RETRIES} 次）。"
        f"临时文件被保留以便人工排查。最后一次错误：{last}"
    ) from last


def _write_atomic(path: Path, text: str) -> None:
    """原子写：先写临时文件再替换。

    直接 ``write_text`` 在"写了一半进程被杀"时会留下截断的 JSON，
    下次读取解析失败 → 被当成"没有检查点" → 任务从头重跑，
    而用户看到的是"任务莫名其妙重新开始了"。原子替换消除这种可能。

    ## 临时文件名必须**每次唯一**，不能只带 pid

    原先用 ``f".tmp{os.getpid()}"``。同一个进程里有两个写者时
    （运行开始后，主线程写 meta、工作线程也写 meta）两个写者会算出
    **完全相同的临时路径**：

    1. 线程 A 写入 meta.tmp1234（内容 A）
    2. 线程 B 写入 meta.tmp1234（内容 B，覆盖 A 的写了一半的文件）
    3. 线程 A ``os.replace`` → meta.json 是内容 B（或 B 写了一半的截断内容）
    4. 线程 B ``os.replace`` 时临时文件已被移走 → ``FileNotFoundError``

    这不是理论风险，是**已被测试抓到**的真实缺陷：``TaskStore.load_meta()``
    因此返回 ``None``，表现为"刚提交的运行查不到元信息"。
    更糟的是它发生在**产品路径**上：用户点「开始分析」后前端立刻取运行状态，
    有概率报 404；而调度器重启后扫描 ``.researchflow/runs/`` 恢复更是必然
    撞上"没有 meta 的运行"。

    所以临时名带上 pid + 线程 id + 单调序号，三者合起来唯一。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    unique = f"{os.getpid()}-{threading.get_ident()}-{next(_TMP_SEQ)}"
    tmp = path.with_suffix(path.suffix + f".{unique}.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        _replace_with_retry(tmp, path)
    except OSError:
        # 重试耗尽：保留临时文件供排查（**不删**），并把失败如实抛出去。
        # 吞掉它会让调用方以为写成功了 —— 那比报错危险得多。
        raise
    # 成功路径：临时文件已被 os.replace 移走，exists() 为 False；
    # 万一某些文件系统留着残留，这里清掉，避免"扫描 runs 目录"时
    # 把 *.tmp 当成半个运行读进去。
    if tmp.exists():
        try:
            tmp.unlink()
        except OSError:
            pass


@dataclass
class RunMeta:
    """一次运行的元信息。"""

    run_id: str
    project: str
    requirement: str = ""
    options: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    reason: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    plan_source: str = ""
    limits: dict[str, Any] = field(default_factory=dict)
    budget: dict[str, Any] = field(default_factory=dict)
    schema: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "project": self.project,
            "requirement": self.requirement,
            "options": self.options,
            "status": self.status,
            "reason": self.reason,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "plan_source": self.plan_source,
            "limits": self.limits,
            "budget": self.budget,
            "schema": self.schema,
        }


class TaskStore:
    """一次运行（run）的磁盘存储。

    刻意不是全局单例：每个运行有自己的目录，多个运行可以并存，
    也便于测试里用临时目录隔离。
    """

    def __init__(self, project_dir: str | Path, run_id: str) -> None:
        self.project_dir = Path(project_dir)
        self.run_id = safe_run_id(run_id)
        self.root = self.project_dir / ".researchflow" / "runs" / self.run_id

    # -- 路径 ------------------------------------------------------------

    @property
    def meta_path(self) -> Path:
        return self.root / "meta.json"

    @property
    def plan_path(self) -> Path:
        return self.root / "plan.json"

    @property
    def events_path(self) -> Path:
        return self.root / "events.jsonl"

    @property
    def context_path(self) -> Path:
        return self.root / "context.json"

    @property
    def result_path(self) -> Path:
        return self.root / "result.json"

    @property
    def exists(self) -> bool:
        return self.meta_path.is_file()

    # -- 写 --------------------------------------------------------------

    def init(self, meta: RunMeta) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.save_meta(meta)

    def save_meta(self, meta: RunMeta) -> None:
        meta.updated_at = time.time()
        _write_atomic(self.meta_path, json.dumps(meta.to_dict(), ensure_ascii=False, indent=2))

    def load_meta(self) -> RunMeta | None:
        if not self.meta_path.is_file():
            return None
        try:
            data = json.loads(self.meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        known = {f for f in RunMeta.__dataclass_fields__}
        return RunMeta(**{k: v for k, v in data.items() if k in known})

    def save_plan(self, plan: TaskPlan) -> None:
        _write_atomic(
            self.plan_path,
            json.dumps(plan.to_dict(), ensure_ascii=False, indent=2),
        )

    def load_plan(self) -> TaskPlan | None:
        if not self.plan_path.is_file():
            return None
        try:
            data = json.loads(self.plan_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        try:
            return TaskPlan.from_dict(data)
        except Exception:  # noqa: BLE001 - 损坏的计划不该让整个服务崩
            return None

    def save_context(self, ctx: TaskContext) -> None:
        """保存上下文快照（不含事件——事件在 events.jsonl 里）。"""
        data = ctx.to_dict(include_events=False)
        _write_atomic(
            self.context_path, json.dumps(data, ensure_ascii=False, indent=2, default=str)
        )

    def load_context(self) -> TaskContext | None:
        if not self.context_path.is_file():
            return None
        try:
            data = json.loads(self.context_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        try:
            return TaskContext.from_dict(data)
        except Exception:  # noqa: BLE001
            return None

    def save_result(self, result: dict[str, Any]) -> None:
        _write_atomic(
            self.result_path, json.dumps(result, ensure_ascii=False, indent=2, default=str)
        )

    def load_result(self) -> dict[str, Any] | None:
        if not self.result_path.is_file():
            return None
        try:
            return json.loads(self.result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    # -- 事件 ------------------------------------------------------------

    def append_events(self, events: list[Event]) -> None:
        """追加事件。**只追加，不重写**——见模块 docstring 的说明。

        ## 序号由本方法在写入时分配，不由调用方决定

        事件流的契约是"``seq`` 严格单调递增，据此可增量拉取"。但有两类
        写入方：引擎（``TaskContext.emit`` 已经赋了 seq）和本类内部
        （``resume_plan`` 造的那条 ``resume_reset``）。

        早期版本信任调用方给的 seq，``resume_plan`` 传了 ``seq=0``。
        后果很具体：``read_events`` 的过滤条件是 ``seq > after_seq``，
        而 ``after_seq`` 默认 0，于是 **``seq=0`` 的事件永远读不出来** ——
        "哪些节点因为在运行中被中断而被重跑过"这条关键记录等于没写。
        （由 ``tests/test_researchflow_store.py`` 的事件用例抓出。）

        所以这里改成：**写入时统一重新编号**，值取"磁盘上现有最大值 + 1"。
        调用方给什么 seq 都不影响正确性，也不必知道当前进度。
        就地改 ``dict`` 里的 ``seq``——那些字典是本次写入临时构造的，
        外部不持有引用（``Event.to_dict()`` 每次返回新字典）。
        """
        if not events:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        next_seq = self._next_seq()
        lines_buf: list[str] = []
        for e in events:
            d = e.to_dict()
            d["seq"] = next_seq
            e.seq = next_seq
            next_seq += 1
            lines_buf.append(json.dumps(d, ensure_ascii=False, default=str) + "\n")
        with self.events_path.open("a", encoding="utf-8") as fh:
            fh.write("".join(lines_buf))
            fh.flush()
            # fsync 让"进程被杀"也不会丢已确认的事件。
            # 长任务里事件是唯一的进度证据，丢了就无法解释任务做了什么。
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

    def _next_seq(self) -> int:
        """磁盘上现有最大 ``seq`` + 1；没有事件时返回 1。

        读到坏行就跳过——与 ``read_events`` 的策略一致，
        不能因为最后一行是半截 JSON 就把整体序号算错。
        """
        if not self.events_path.is_file():
            return 1
        last = 0
        with self.events_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                try:
                    last = max(last, int(obj.get("seq", 0)))
                except (TypeError, ValueError):
                    continue
        return last + 1

    def read_events(self, *, after_seq: int = 0, limit: int = 0) -> list[dict[str, Any]]:
        """按序读取事件。

        逐行解析并**跳过损坏的行**：进程被强杀时最后一行可能是半截 JSON。
        跳过它比抛异常好——否则整个事件流都读不出来，
        而"最后一条事件不完整"本身不损失已确认的历史。
        """
        if not self.events_path.is_file():
            return []
        out: list[dict[str, Any]] = []
        with self.events_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if int(obj.get("seq", 0)) > after_seq:
                    out.append(obj)
                    if limit and len(out) >= limit:
                        break
        return out

    def event_count(self) -> int:
        if not self.events_path.is_file():
            return 0
        n = 0
        with self.events_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.strip():
                    try:
                        json.loads(line)
                        n += 1
                    except json.JSONDecodeError:
                        pass
        return n

    # -- 列举与删除 ------------------------------------------------------

    @classmethod
    def list_runs(
        cls,
        project_dir: str | Path,
        *,
        enrich: bool = False,
        live_run_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """列出某个项目下的所有运行，按更新时间倒序。

        读不出 meta 的目录会被**跳过但不删**——它可能正在被另一个进程写。

        ## ``enrich``：什么时候该开

        默认 **关**。加上 ``enrich=True`` 会为每条运行额外汇总两个字段：

        * ``n_nodes`` —— 计划快照里的节点数
        * ``artifacts_summary`` —— 产物名 → 体积/类型

        这两个字段要多读 ``plan.json`` 与 ``context.json`` 各一次。
        单条运行是毫秒级、无所谓；但"列出全部项目下的全部运行"时，
        运行数一多就是 N 次额外的文件读 + JSON 解析，
        而这个接口会被前端每几秒轮询一次。所以**默认路径保持轻**，
        由调用方明确要求时才付这份成本。

        另外要说清楚：这两个字段在运行**结束前**可能是不全的
        （计划还没落盘 / 产物还在写）。缺字段不等于"没有节点/没有产物"，
        界面必须把"未知"与"零"分开显示 —— 这是本项目反复踩到的同一类问题。

        ## ``live_run_ids``：判断"有没有人真的在执行它"

        传进来的是**当前进程里活着**的 run_id 集合，用来产出 ``orphaned``
        字段（落盘说在跑、但本次进程里没有执行者）。不传时全部标
        ``orphaned=False`` —— 宁可不说，也不要冤枉一条正在跑的运行。
        """
        root = Path(project_dir) / ".researchflow" / "runs"
        if not root.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            store = cls(Path(project_dir), child.name)
            meta = store.load_meta()
            if meta is None:
                continue
            d = meta.to_dict()
            d["n_events"] = store.event_count()
            d["has_result"] = store.result_path.is_file()
            # 是否有可恢复的检查点（有计划且未终结）
            d["resumable"] = bool(
                store.plan_path.is_file()
                and meta.status in ("running", "ready", "pending", "failed", "cancelled")
            )
            # 落盘状态还是"在跑"，但**本次进程里没有任何东西在执行它**。
            #
            # ## 为什么需要这个字段
            #
            # 服务是长驻进程，运行由它开线程执行（``POST /api/rf/runs``）。
            # 进程一重启，线程随之消失，**但 meta.json 里的 status 不会
            # 自己变成 failed** —— 没人再去更新它了。
            #
            # 于是界面会把一条已经死掉的运行**永远显示成「运行中」**，
            # 用户等一个不会到来的结果。这不是假设：验证过程中我自己
            # 重启服务打断过一次真实运行，`alive=False`、`live=None`，
            # 而 `status` 停在 `running`。
            #
            # ## 为什么不直接把 status 改成 failed
            #
            # 不诚实也不可逆：这条运行**可以续跑**（``/runs/{id}/resume``
            # 会报 `resumable=true`），说它 failed 会让人以为要重跑。
            # 所以这里只**补充**一个事实字段，status 保持落盘原值 ——
            # 界面把两者一起显示成"已中断（可续跑）"。
            #
            # ## 判据为什么要传进来
            #
            # "有没有活体在执行它"是**进程内注册表**的信息，store（只管磁盘）
            # 看不到。所以由调用方传入活体 run_id 集合；不传时保守地全部标
            # ``orphaned=False``（宁可不说，也不要冤枉一条正在跑的运行）。
            d["orphaned"] = bool(
                live_run_ids is not None
                and child.name not in live_run_ids
                and meta.status in _NON_TERMINAL_STATUSES
            )
            if enrich:
                # 缺字段时**不写** n_nodes/artifacts_summary，而不是写 0。
                # 写 0 会让"计划还没落盘"看起来像"这个计划有 0 个节点"。
                plan = store.load_plan()
                if plan is not None:
                    d["n_nodes"] = len(plan.nodes)
                ctx = store.load_context()
                if ctx is not None:
                    d["artifacts_summary"] = {
                        k: (len(v) if isinstance(v, str) else f"<{type(v).__name__}>")
                        for k, v in ctx.artifacts.items()
                    }
            out.append(d)
        out.sort(key=lambda d: d.get("updated_at", 0), reverse=True)
        return out

    def delete(self) -> bool:
        if not self.root.is_dir():
            return False
        shutil.rmtree(self.root, ignore_errors=True)
        return True

    # -- 恢复 ------------------------------------------------------------

    def resume_plan(self) -> TaskPlan | None:
        """为断点续跑准备计划：把 ``RUNNING`` 的节点退回 ``READY``。

        ## 为什么这一步不能省

        进程被杀时，正在执行的节点状态是 ``RUNNING``，而 ``RUNNING``
        没有到 ``COMPLETED`` 之外的"重新开始"路径。如果原样加载，
        这些节点既不会被 ``ready_nodes`` 选中（它不是 PENDING/READY），
        也不会被判为终结态，于是主循环会看到"没有就绪节点但也没结束"
        ——正是 ``UNRECOVERABLE`` 分支，任务报"依赖被阻断"，
        而真实原因是**上次被中断**。

        所以恢复时必须显式把它们退回 ``READY``，并在事件流里记一笔，
        让"这个节点被重跑过"有据可查。
        """
        plan = self.load_plan()
        if plan is None:
            return None
        changed: list[str] = []
        for node in plan.nodes:
            if node.status == "running":
                node.status = "ready"
                changed.append(node.id)
            elif node.status == "retrying":
                node.status = "ready"
                changed.append(node.id)
        if changed:
            self.append_events(
                [
                    Event(
                        seq=0,
                        at=time.time(),
                        kind="resume_reset",
                        message=(
                            f"断点续跑：{len(changed)} 个中断节点退回 ready 并重新执行: "
                            f"{changed}"
                        ),
                        data={"nodes": changed, "reason": "上次运行被中断"},
                    )
                ]
            )
            self.save_plan(plan)
        return plan


__all__ = [
    "InvalidRunIdError",
    "RunMeta",
    "TaskStore",
    "safe_run_id",
]

"""任务级持久化层。

只做一件事：把一次运行的状态可靠地落到磁盘，并能从检查点恢复。
不做业务逻辑、不做调度——那是 :mod:`researchflow.orchestrator` 的职责。
"""

from __future__ import annotations

from researchflow.store.task_store import (
    InvalidRunIdError,
    RunMeta,
    TaskStore,
    safe_run_id,
)

__all__ = ["InvalidRunIdError", "RunMeta", "TaskStore", "safe_run_id"]

"""跑一轮完整评测并把结果写成 markdown 报告。

## 说明

评测用的是**确定性桩 Agent**（`researchflow/evaluation/stubs.py`），
不是真实 LLM —— 所以它**不花钱、可重复、毫秒级**。

这带来一个必须讲清楚的边界：

* 它衡量的是**编排层的机制**——路由是否正确、条件是否生效、
  返工是否受上限约束、诚实性探针是否被触发、引用是否可核对；
* 它**不能**衡量"三个对照组里哪一组写出的论文更好"。
  那需要真实模型，见 `docs/05_Evaluation_Plan.md` 里"需要真实 LLM 的指标"一节。

报告里由 `STUB_LIMITATIONS` 显式标注这一点，避免数字被读成
"ResearchFlow 比单智能体强 N%"。

## 用法

    python tools/run_evaluation.py
    python tools/run_evaluation.py --out docs/05a_Evaluation_Results.md
    python tools/run_evaluation.py --conditions single_agent,dynamic_multi_agent
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

from researchflow.evaluation import report as report_mod  # noqa: E402
from researchflow.evaluation import runner as runner_mod  # noqa: E402
from researchflow.evaluation import tasks as tasks_mod  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--out",
        default="docs/05a_Evaluation_Results.md",
        help="报告输出路径（相对仓库根）",
    )
    ap.add_argument(
        "--conditions",
        default="",
        help="逗号分隔的对照组；默认用全部三组",
    )
    ap.add_argument("--quiet", action="store_true", help="不打印进度")
    args = ap.parse_args()

    conditions = (
        tuple(c.strip() for c in args.conditions.split(",") if c.strip())
        if args.conditions
        else None
    )

    print("=" * 74)
    print("ResearchFlow 评测（确定性桩 Agent，不调真实模型）")
    print("=" * 74)
    print(f"  任务数    : {len(tasks_mod.ALL_TASKS)}")
    print(f"  对照组    : {list(conditions or runner_mod.DEFAULT_CONDITIONS)}")
    print()

    n_total = len(conditions or runner_mod.DEFAULT_CONDITIONS) * len(tasks_mod.ALL_TASKS)
    state = {"last": 0}

    def progress(condition: str, task_id: str, index: int, total: int) -> None:
        if args.quiet:
            return
        # 每 10% 打一次，避免 75 行刷屏
        pct = index * 100 // max(1, total)
        if pct >= state["last"] + 10 or index == total:
            state["last"] = pct
            print(f"  [{pct:>3}%] {index}/{total}  {condition} / {task_id}", flush=True)

    t0 = time.time()
    summary = runner_mod.run_evaluation(
        conditions=conditions, progress=None if args.quiet else progress
    )
    elapsed = time.time() - t0

    out = REPO / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    text = report_mod.render_markdown(summary)
    out.write_text(text, encoding="utf-8")

    print()
    print("=" * 74)
    print(f"完成：{n_total} 次运行，用时 {elapsed:.1f}s")
    print(f"报告已写入 {out}")
    print(f"  行数 {len(text.splitlines())}，字节 {len(text.encode('utf-8'))}")
    print("=" * 74)

    # 把关键数字直接打出来，方便肉眼核对报告与事实是否一致。
    #
    # ``Summary.metrics`` 是一个**列表**（每项含 key/title/unit/per_condition），
    # 不是 {key: {...}} 字典 —— 一开始按字典写，`metrics.get` 直接抛
    # AttributeError: 'list' object has no attribute 'get'。
    # 先建索引再取，别猜结构。
    print()
    print("各对照组关键指标：")
    by_key = {m["key"]: m for m in (getattr(summary, "metrics", None) or [])}
    key_metrics = [
        "task_completion_rate",
        "step_success_rate",
        "rework_per_task",
        "node_execution_rate",
        "artifact_completeness",
        "citation_verifiability_rate",
        "cost_per_task_usd",
    ]
    for key in key_metrics:
        m = by_key.get(key)
        if m is None:
            continue
        parts = []
        for c in summary.conditions:
            pc = (m.get("per_condition") or {}).get(c) or {}
            val = pc.get("value")
            status = pc.get("status") or ""
            shown = "无此数据" if val is None else val
            parts.append(f"{c}={shown}({status})")
        print(f"  {m['title']:<22} " + "  ".join(parts))

    cc = getattr(summary, "cost_completeness", None) or {}
    print()
    print(f"成本口径: cost_complete={cc.get('cost_complete')} "
          f"已运行={cc.get('n_runs')} 可信={cc.get('n_priced')} 未计价={cc.get('n_unpriced')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

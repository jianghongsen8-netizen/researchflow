"""验证 cmbagent 的 planning & control 全链路能走通（受控预算）。

## 为什么要单独测这一条

`probe_cmbagent_gateway.py` 验证的是 `get_keywords` 那条链（one_shot 模式）。
但上游 III E 深度分析走的是**另一条**：
`planning_and_control_context_carryover()`，它涉及 planner、plan_reviewer、
engineer、researcher、executor 五类 agent，还有 `LocalCommandLineCodeExecutor`
在本地真的执行生成的代码。

这两条链的差别不小——后者要建虚拟环境、要跑代码、要读回执行结果。所以
"get_keywords 通了"**不能**推出"planning & control 也通"。

## 为什么用受控预算

上游 `experiment.py` 传的是 `max_rounds_control=500` 加它自己的
`max_n_steps`。真跑一轮要几小时、消耗大量额度。这里把三个上限压到最小：

    max_rounds_planning = 2
    max_rounds_control  = 3
    max_plan_steps      = 1
    n_plan_reviews      = 1

目的**不是**拿到好的科研结论，而是证明这条链在本机能跑起来：
规划能产出、计划评审能过、工程师能写代码、执行器能真的跑、研究员能读回结果。
任何一环接不上都会在这里炸出来，而这正是我们要知道的。

## 判据

`planning_and_control_context_carryover` 返回含 `chat_history` 与
`final_context` 的字典。只要拿到非空 `chat_history` 且没有异常，就算这条链通了。
`final_context` 里有没有 `displayed_images` 说明执行器有没有真的产出图。
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TASK = """Compute the mean and standard deviation of the numbers 1 through 10.

Write a short Python script that computes them, run it, and write the answer to a
file called answer.md. Do not fit any models. Do not download any data.
"""


def main() -> int:
    base = os.environ.get("DENARIO_LLM_BASE_URL", "").strip()
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    model = (sys.argv[1] if len(sys.argv) > 1 else "DeepSeek-V4-Flash-0731")

    print("cmbagent planning & control 全链路验证（受控预算）")
    print("=" * 70)
    print(f"  网关 : {base or '(未设)'}")
    print(f"  密钥 : {'已设' if key else '(未设)'}")
    print(f"  模型 : {model}")
    if not base or not key:
        print("  缺环境变量")
        return 1

    import cmbagent
    from cmbagent.utils import get_model_config

    keys = {"OPENAI": key, "GEMINI": None, "ANTHROPIC": None}
    cfg = get_model_config(model, keys)
    print(f"  base_url 注入: {cfg.get('base_url')}")
    if cfg.get("base_url") != base:
        print("  ** 补丁没生效，先跑 patch_cmbagent_gateway.py --apply")
        return 1

    work = ROOT / ".tmp" / "cmbagent_pc_probe"
    work.mkdir(parents=True, exist_ok=True)

    print(f"\n  工作目录: {work}")
    # 预算说明（第一轮我设成 planning=2 / control=3，结果 planning 阶段在
    # planner 拿到控制权之前就结束了，留下一条只会误导人的 TypeError：
    #   "final_plan" must be a PlannerResponse...
    # 实际原因只是轮数不够，不是格式问题。规划阶段光是走完
    #   plan_setter -> record_plan_constraints -> planner -> record_plan
    #   -> plan_reviewer -> record_review
    # 这条链就要好几轮，所以 planning 给 10 轮是让它有走完的余地，
    # control 仍然压小，因为那才是真正贵的部分。
    print("  预算上限: max_rounds_planning=10  max_rounds_control=4  "
          "max_plan_steps=3  n_plan_reviews=1")
    print("  开始（这条链会真的建 venv 并执行生成的代码，慢是正常的）…\n")

    t0 = time.time()
    try:
        results = cmbagent.planning_and_control_context_carryover(
            TASK,
            max_rounds_planning=10,
            max_rounds_control=4,
            max_plan_steps=3,
            n_plan_reviews=1,
            planner_model=model,
            plan_reviewer_model=model,
            engineer_model=model,
            researcher_model=model,
            idea_maker_model=model,
            idea_hater_model=model,
            camb_context_model=model,
            plot_judge_model=model,
            default_llm_model=model,
            default_formatter_model=model,
            work_dir=str(work),
            api_keys=keys,
            clear_work_dir=False,
        )
    except Exception as exc:  # noqa: BLE001
        import traceback

        dt = time.time() - t0
        print(f"\n  ** 失败（{dt:.0f}s）：{type(exc).__name__}: {str(exc)[:400]}")
        print("  堆栈末尾：")
        for line in traceback.format_exc().splitlines()[-8:]:
            print(f"    {line}")
        return 1

    dt = time.time() - t0
    print(f"\n  返回（{dt:.0f}s，{dt / 60:.1f} 分钟）")
    print(f"  类型: {type(results).__name__}")

    if not isinstance(results, dict):
        print("  ** 返回的不是字典")
        return 1

    print(f"  键: {sorted(results)}")
    hist = results.get("chat_history") or []
    ctx = results.get("final_context") or {}
    print(f"  chat_history 条数: {len(hist)}")
    print(f"  final_context 键: {sorted(ctx) if isinstance(ctx, dict) else type(ctx)}")
    if isinstance(ctx, dict):
        imgs = ctx.get("displayed_images")
        print(f"  displayed_images: {imgs if imgs is not None else '(无)'}")

    # 执行器真的跑过代码没有？工作目录里应该有它写出来的文件
    produced = sorted(
        p.name for p in work.rglob("*")
        if p.is_file() and not any(s in p.parts for s in (".venv", "__pycache__"))
    )
    print(f"  工作目录产出（前 25 个）:")
    for n in produced[:25]:
        print(f"    {n}")
    print(f"    共 {len(produced)} 个文件")

    ok = bool(hist)
    print()
    print("  " + ("PASS：planning & control 全链路跑通 ✓" if ok
                  else "FAIL：chat_history 为空，链路没真正走起来"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

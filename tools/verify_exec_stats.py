"""核对 Engineer 新增的脚本级执行统计（用真实运行留下的日志）。

不调模型：直接对 ``run-4a9e193c5417`` 那次运行真实产生的
``execution_log.jsonl`` 跑一遍解析，看结果与手工核对是否一致。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, ".")
sys.stdout.reconfigure(encoding="utf-8")

from researchflow.agents.engineer import _read_exec_summary  # noqa: E402

PROJ = Path("web_projects/污染物迁移_E2E")


def manual() -> dict:
    """手工按同样口径数一遍，用来交叉核对。"""
    log = PROJ / "analysis_output" / "execution_log.jsonl"
    total = failed = plots = 0
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        total += 1
        if rec.get("returncode") not in (0, None):
            failed += 1
        if rec.get("produced_plots"):
            plots += 1
    return {"n_scripts_run": total, "n_scripts_failed": failed, "n_scripts_with_plots": plots}


def main() -> int:
    got = _read_exec_summary(PROJ)
    want = manual()

    print("=" * 76)
    print("Engineer 脚本级执行统计核对（真实日志）")
    print("=" * 76)
    print(f"  函数返回 : {json.dumps({k: v for k, v in got.items() if k != 'code_failure_samples'}, ensure_ascii=False)}")
    print(f"  手工核对 : {json.dumps(want, ensure_ascii=False)}")

    bad = 0
    for k, v in want.items():
        if got.get(k) != v:
            print(f"  ✗ {k}: 函数 {got.get(k)!r} ≠ 手工 {v!r}")
            bad += 1
        else:
            print(f"  ✓ {k} = {v}")

    samples = got.get("code_failure_samples") or []
    print(f"\n  失败样本 {len(samples)} 条（去重后，最多 5 条）：")
    for s in samples:
        print(f"    · {s[:104]}")

    # 关键一条：失败样本必须真的反映了"生成代码主动抛错"，而不是我们编的解释
    proactive = [s for s in samples if "RuntimeError" in s or "FileNotFoundError" in s]
    print(f"\n  其中主动抛错（RuntimeError/FileNotFoundError）{len(proactive)} 条")

    # 读不到日志时必须返回空 dict，而不是 0 —— 这条要现场验
    empty = _read_exec_summary(Path("web_projects"))
    print(f"\n  不存在的项目 → {empty!r}  （必须是 {{}}，不能是 n_scripts_failed=0）")
    if empty != {}:
        print("  ✗ 「没有日志」被报成了 0")
        bad += 1
    else:
        print("  ✓ 「没有日志」与「0 个失败」被区分开了")

    print()
    if bad:
        print(f"✗ {bad} 项不一致")
        return 1
    print("✓ 统计口径与手工核对一致，且「未知」未被写 0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

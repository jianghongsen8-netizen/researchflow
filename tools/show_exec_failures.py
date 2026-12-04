"""打印执行日志里每条记录的 stderr 尾部，看清代码为什么失败。

用法：
    python tools/show_exec_failures.py <project_dir> [--tail 30]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    proj = Path(sys.argv[1])
    n = 30
    if "--tail" in sys.argv:
        n = int(sys.argv[sys.argv.index("--tail") + 1])

    log = proj / "analysis_output" / "execution_log.jsonl"
    if not log.is_file():
        print(f"没有 {log}")
        return 1

    recs = []
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            recs.append(json.loads(line))
        except Exception:
            continue

    print("=" * 90)
    print(f"{log}  共 {len(recs)} 条记录")
    print("=" * 90)

    # 按 returncode 汇总：先看整体情况，避免只看最后一条就下结论
    by_rc: dict[int, int] = {}
    for r in recs:
        by_rc[r.get("returncode")] = by_rc.get(r.get("returncode"), 0) + 1
    print("\nreturncode 分布：")
    for rc, c in sorted(by_rc.items()):
        print(f"  returncode={rc}: {c} 个脚本")

    n_fail = sum(c for rc, c in by_rc.items() if rc != 0)
    print(f"\n非零退出：{n_fail} / {len(recs)}")
    print(f"产出图表的脚本：{sum(1 for r in recs if r.get('produced_plots'))} / {len(recs)}")

    # 最后一条失败的脚本，看它的 stderr
    failed = [r for r in recs if r.get("returncode") not in (0, None)]
    if failed:
        last = failed[-1]
        print("\n" + "=" * 90)
        print(f"最后一个失败脚本：{last.get('path')}")
        print(f"  subtask: {last.get('subtask')}")
        print("=" * 90)
        err = last.get("stderr_tail") or "(无 stderr)"
        for line in str(err).splitlines()[-n:]:
            print("  " + line[:150])

    # 每个失败脚本的异常类型汇总 —— 同一类错误重复出现才是系统性问题
    print("\n" + "=" * 90)
    print("各脚本的异常类型（取 stderr 最后一行）")
    print("=" * 90)
    for r in failed:
        err = str(r.get("stderr_tail") or "").strip()
        lastline = err.splitlines()[-1][:110] if err else "(空)"
        print(f"  #{r.get('index')}: {lastline}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

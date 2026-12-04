"""从 analysis_output/execution_log.jsonl 里摘出代码执行的失败原因。

## 为什么单独写一个

代码执行的失败信息埋在 JSONL 里，而且字段名会随上游实现变。
手写一次性 `python -c` 每次都要重新猜结构，且 PowerShell 里
嵌套引号几乎必然出错（已踩多次）。固化成一个脚本，以后直接跑。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

proj = sys.argv[1] if len(sys.argv) > 1 else "污染物迁移_E2E"
log = Path("web_projects") / proj / "analysis_output" / "execution_log.jsonl"
if not log.is_file():
    print(f"没有 {log}")
    raise SystemExit(1)

records = []
for line in log.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line:
        continue
    try:
        records.append(json.loads(line))
    except json.JSONDecodeError:
        continue

print(f"{log}")
print(f"共 {len(records)} 条执行记录")
print("=" * 72)

# 先看一条完整记录的字段名，避免猜错
if records:
    print("字段名:", sorted(records[0]))
    print()

n_fail = 0
for i, d in enumerate(records, 1):
    # 上游用不同的键名表达成败与输出，这里都试一遍。
    # 实测 execution_log.jsonl 的字段是：
    #   audit / index / path / produced_plots / returncode / stderr_tail
    #   / stdout_chars / subtask
    # 所以判据是 returncode，失败详情在 stderr_tail。
    rc = d.get("returncode")
    ok = d.get("ok")
    if ok is None:
        ok = d.get("success")
    if ok is None:
        ok = rc == 0
    status = "OK  " if ok else "FAIL"
    if not ok:
        n_fail += 1
    info = {k: v for k, v in d.items() if k in ("index", "returncode", "produced_plots", "stdout_chars")}
    print(f"[{i}] {status} {info}")
    print(f"     subtask: {str(d.get('subtask'))[:140]}")
    print(f"     path   : {d.get('path')}")
    if not ok:
        for key in ("stderr_tail", "error", "traceback", "audit"):
            v = d.get(key)
            if v:
                print(f"    --- {key} ---")
                for line in str(v).splitlines()[:22]:
                    print(f"    {line[:165]}")
                print()

print("=" * 72)
print(f"失败 {n_fail} / {len(records)} 条")

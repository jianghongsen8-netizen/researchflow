"""检查最近一次真实运行的事件流、计划与产物。

比手写 python -c 可靠：这里用 UTF-8 显式输出，并且挑真正跑过的 run
（有 events.jsonl 且有 result.json 的、mtime 最新的那个）。
"""

import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

proj = sys.argv[1] if len(sys.argv) > 1 else "污染物迁移_E2E"
root = Path("web_projects") / proj / ".researchflow" / "runs"
if not root.is_dir():
    print(f"没有目录 {root}")
    raise SystemExit(1)

cands = [p for p in root.iterdir() if (p / "events.jsonl").is_file()]
if not cands:
    print("没有跑过的 run")
    raise SystemExit(1)
run = max(cands, key=lambda p: (p / "events.jsonl").stat().st_mtime)
print(f"run: {run.name}")
print()

print("=== 事件流 ===")
for line in (run / "events.jsonl").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line:
        continue
    d = json.loads(line)
    msg = (d.get("message") or "").split("\n")[0][:120]
    print(f"  [{d['seq']:3d}] {d['kind']:22s} {msg}")

pj = run / "plan.json"
if pj.is_file():
    plan = json.loads(pj.read_text(encoding="utf-8"))
    print()
    print(f"=== plan.json（source={plan.get('source')}）===")
    for n in plan["nodes"]:
        print(
            f"  {n['id']:16s} {n['kind']:12s} agent={n.get('agent_id') or '-':12s} "
            f"status={n['status']:11s} attempts={n['attempts']} deps={n.get('depends_on')}"
        )

rj = run / "result.json"
if rj.is_file():
    res = json.loads(rj.read_text(encoding="utf-8"))
    print()
    print("=== result.json ===")
    print(json.dumps({k: v for k, v in res.items() if k != "errors"}, ensure_ascii=False, indent=2))
    errs = res.get("errors") or []
    if errs:
        print(f"  错误 {len(errs)} 条：")
        for e in errs:
            first = (e.get("error") or "").split("\n")[0][:200]
            print(f"    [{e.get('where')}] {first}")

cj = run / "context.json"
if cj.is_file():
    ctx = json.loads(cj.read_text(encoding="utf-8"))
    arts = ctx.get("artifacts") or {}
    print()
    print(f"=== context.json 产物 {len(arts)} 项 ===")
    for k in sorted(arts):
        v = arts[k]
        desc = f"{len(v)} 字符" if isinstance(v, str) else ("list" if isinstance(v, list) else type(v).__name__)
        print(f"  {k:30s} {desc}")
    print(f"  llm_calls: {len(ctx.get('llm_calls') or [])}")

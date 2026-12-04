"""打印一个运行的事件流与节点状态（调试用，读 HTTP 接口）。

用法：
    python tools/show_run.py run-4a9e193c5417 污染物迁移_E2E
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8780/api/rf"


def get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: python tools/show_run.py <run_id> [project]")
        runs = get("/runs").get("runs") or []
        for r in runs[:10]:
            print(f"  {r['run_id']:<22} {r['status']:<10} alive={r.get('alive')} "
                  f"orphaned={r.get('orphaned')} events={r.get('n_events')}")
        return 0

    run_id = sys.argv[1]
    project = sys.argv[2] if len(sys.argv) > 2 else ""

    # 不带 project 找不到时，自动从列表里反查项目名 —— run_id 只在项目内唯一
    if not project:
        for r in get("/runs").get("runs") or []:
            if r["run_id"] == run_id:
                project = r.get("project") or ""
                break

    q = ("?" + urllib.parse.urlencode({"project": project})) if project else ""
    d = get(f"/runs/{run_id}{q}")

    print("=" * 92)
    print(f"运行 {d.get('run_id')}  项目 {project}")
    print("=" * 92)
    print(f"  status   : {d.get('status')}")
    print(f"  alive    : {d.get('alive')}")
    print(f"  orphaned : {d.get('orphaned')}")
    print(f"  events   : {d.get('n_events')}")
    print(f"  模型调用 : {d.get('n_llm_calls')}")
    arts = d.get("artifacts_summary") or {}
    print(f"  产物     : {len(arts)} 个 {list(arts)[:8]}")

    plan = d.get("plan") or {}
    nodes = plan.get("nodes") or []
    if nodes:
        print()
        print("节点状态：")
        for n in nodes:
            print(f"  {n.get('id'):<26} {str(n.get('status')):<10} "
                  f"attempts={n.get('attempts')}  {n.get('agent_id')}")

    events = d.get("events") or []
    if events:
        print()
        print("事件流：")
        for e in events:
            sid = str(e.get("step_id") or "")[:18]
            msg = (e.get("message") or "")[:88]
            print(f"  [{e.get('seq'):>4}] {e.get('kind'):<20} {sid:<18} {msg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

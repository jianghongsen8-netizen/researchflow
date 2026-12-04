"""读一次运行的产物内容（调试用）。

用法：
    python tools/show_artifact.py <run_id> <artifact_name> [project] [--json]
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8780/api/rf"


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 1
    run_id, name = sys.argv[1], sys.argv[2]
    rest = [a for a in sys.argv[3:] if not a.startswith("--")]
    as_json = "--json" in sys.argv
    project = rest[0] if rest else ""

    if not project:
        with urllib.request.urlopen(BASE + "/runs", timeout=30) as r:
            for x in json.loads(r.read().decode("utf-8")).get("runs") or []:
                if x["run_id"] == run_id:
                    project = x.get("project") or ""
                    break

    q = urllib.parse.urlencode({"name": name, "project": project})
    with urllib.request.urlopen(f"{BASE}/runs/{run_id}/artifact?{q}", timeout=60) as r:
        raw = r.read().decode("utf-8", "replace")

    if as_json:
        print(raw)
        return 0

    try:
        data = json.loads(raw)
    except Exception:
        print(raw[:6000])
        return 0

    # 产物可能被包在 {"content": ...} 里
    if isinstance(data, dict) and "content" in data and len(data) <= 4:
        data = data["content"]

    print(f"=== {name} （{type(data).__name__}） ===")
    print(json.dumps(data, ensure_ascii=False, indent=2)[:8000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

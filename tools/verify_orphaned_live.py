"""核对线上服务返回的 orphaned 与 resumable（走真实 HTTP）。

对 `污染物迁移_E2E` 项目：一条是已完成的正常运行，一条是服务重启时
被打断的运行（status 仍是 running 但没人执行它）。
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8780/api/rf"
PROJ = "污染物迁移_E2E"

fails: list[str] = []


def ok(label: str, cond: bool, detail: str = "") -> None:
    print(f"  {'✓' if cond else '✗'} {label}" + (f"   {detail}" if detail else ""))
    if not cond:
        fails.append(label)


def main() -> int:
    q = urllib.parse.urlencode({"project": PROJ})
    with urllib.request.urlopen(f"{BASE}/runs?{q}", timeout=30) as r:
        runs = json.loads(r.read().decode("utf-8"))["runs"]

    print("=" * 78)
    print("线上 orphaned / resumable 核对（真实 HTTP）")
    print("=" * 78)
    print()
    by_id = {}
    for x in runs:
        by_id[x["run_id"]] = x
        print(f"  {x['run_id']}  status={x['status']:<10} "
              f"orphaned={x.get('orphaned')}  resumable={x.get('resumable')}")

    print()
    done = by_id.get("run-4a9e193c5417")
    broke = by_id.get("run-d4915f537905")

    if done:
        ok("已完成的运行 orphaned=False（不误报）", done.get("orphaned") is False)
    if broke:
        ok("被打断的运行 orphaned=True", broke.get("orphaned") is True)
        # 关键的一条：status 必须保持 running，不能被改写成 failed ——
        # 它还能续跑，说它 failed 会让人白扔掉已完成的产物
        ok("被打断运行的 status 保持 running（未被改写）",
           broke.get("status") == "running", f"status={broke.get('status')}")
        ok("被打断的运行报告可续跑", broke.get("resumable") is True)

    print("\n详情接口：")
    for rid in ("run-d4915f537905", "run-4a9e193c5417"):
        with urllib.request.urlopen(f"{BASE}/runs/{rid}?{q}", timeout=30) as r:
            x = json.loads(r.read().decode("utf-8"))
        print(f"  {rid}: status={x.get('status')} alive={x.get('alive')} "
              f"orphaned={x.get('orphaned')}")
        if rid == "run-d4915f537905":
            ok("详情接口的 orphaned 也是 True", x.get("orphaned") is True)
            ok("详情接口的 alive 是 False（确实没人在跑）", x.get("alive") is False)

    print("\n" + "=" * 78)
    if fails:
        print(f"✗ {len(fails)} 项未通过：")
        for f in fails:
            print(f"    - {f}")
        return 1
    print("✓ 列表与详情接口的 orphaned/resumable 一致，且 status 未被改写")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""核对 8780 端口上的服务是否跑着当前磁盘上的代码。

## 用法

    python tools/check_server_freshness.py

退出码 0 = 一致（或服务未运行，仅提示）；1 = 不一致（服务是旧的）。

## 为什么单独做成一个工具

`tools/run_e2e.py` 与 `tools/verify_rf_api.py` 各自会做这个检查，
但在"刚改完代码、准备提交"的时候，往往只想快速确认一次服务是否需要重启，
不想跑整套端到端。这个脚本就是给那种时刻用的。

## 两项核对，缺一不可

1. **源码指纹**：磁盘上的 ``researchflow/**.py`` 内容哈希。
2. **路由指纹**：当前代码会注册出哪些路由。

只做第 1 项会给出**假的肯定答复** —— 服务端算的源码指纹是现读磁盘的，
所以"磁盘 vs 磁盘"永远相等。实测：新增 ``/api/rf/tools`` 与
``/api/rf/cases/btc`` 后忘记重启，打过去是 404，而这个脚本报"一致 ✓"。
第 2 项才回答"新接口到底生效了没有"。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

from researchflow.web.fingerprint import (  # noqa: E402
    code_fingerprint,
    describe,
    route_fingerprint,
)

BASE = "http://127.0.0.1:8780"


def local_routes() -> list[tuple[str, str]]:
    """按当前磁盘上的代码装配一次 app，读出路由表。"""
    from researchflow.web.app import build_app

    app = build_app()
    out: list[tuple[str, str]] = []
    for r in getattr(app, "routes", []):
        path = getattr(r, "path", "")
        if not path:
            continue
        for m in getattr(r, "methods", None) or {"GET"}:
            out.append((str(m), path))
    return out


def main() -> int:
    disk = code_fingerprint()
    info = describe()
    routes = local_routes()
    disk_routes = route_fingerprint(routes)

    print("服务代码新鲜度核对")
    print("=" * 66)
    print(f"  磁盘指纹     : {disk}")
    print(f"  参与计算的源文件: {info['n_source_files']} 个")
    print(f"  磁盘路由指纹 : {disk_routes}（{len(set(routes))} 条路由）")

    try:
        with urllib.request.urlopen(BASE + "/api/rf/info", timeout=30) as resp:
            d = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        print(f"  服务未运行（{exc.reason}）")
        print()
        print("  这不一定是问题：只有需要走 HTTP 的验证才要求服务在跑。")
        print("  要启动：python -m researchflow.web.app --port 8780")
        return 0

    srv = d.get("code_fingerprint")
    srv_routes = d.get("route_fingerprint")
    print(f"  服务指纹     : {srv or '（服务未提供该字段 —— 说明它比这个功能还旧）'}")
    print(f"  服务路由指纹 : {srv_routes or '（同上：服务比这个功能旧）'}")
    print()

    stale = False
    if srv != disk:
        stale = True
        print("  源码指纹不一致 ✗")
    if srv_routes is None:
        # 服务比"路由指纹"这个功能还旧 —— 这本身就是"必须重启"的铁证
        stale = True
        print("  服务没有报路由指纹 ✗ —— 它比当前代码旧，必须重启")
    elif srv_routes != disk_routes:
        stale = True
        print("  路由指纹不一致 ✗ —— 有路由没生效（新加的接口打过去会 404）")
        srv_n = d.get("n_routes")
        print(f"    服务 {srv_n} 条 / 磁盘 {len(set(routes))} 条"
              f"（数量不同通常就是加了新接口没重启）")

    if not stale:
        print("  一致 ✓ 服务跑的就是当前代码，路由也是当前这套")
        return 0

    print()
    print("  服务是长驻进程：改了 researchflow/ 之后必须重启它，")
    print("  否则走 HTTP 的验证会静默跑到旧代码上，结果无法解释。")
    print()
    print("  重启命令：")
    print("    Get-NetTCPConnection -LocalPort 8780 -State Listen |")
    print("      ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }")
    print("    Start-Process python -ArgumentList '-m','researchflow.web.app','--port','8780' \\")
    print("      -WorkingDirectory '<仓库根>' -WindowStyle Hidden")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

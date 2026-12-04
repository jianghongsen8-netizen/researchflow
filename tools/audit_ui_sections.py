"""审计前端 8 个导航区与后端接口的对应关系。

任务书要求 Web 工作台含 8 个区：
    Overview / Workspace / Agents / Workflows / Runs / Artifacts / Evaluation / Settings

## 为什么要专门写一个审计脚本

"页面存在"有三种互不相同的失败方式，只看其中一种会漏掉另外两种：

1. **导航项在，但没有对应的视图函数** → 点了白屏
2. **视图函数在，但没有渲染分支**（`switch` 里漏了 case）→ 点了落到 default
3. **页面在，但接口没数据** → 页面显示"加载中…"或者空

所以这个脚本从**四个方向**交叉核对：
    导航表 NAV  →  视图函数  →  render 的 case  →  后端接口

四个方向都对齐才算这个区真的可用。

## 服务没起时怎么办

第 4 个方向（接口）需要服务在 8780 上。但"服务没起"与"产品坏了"是两件事，
不能都报成失败 —— 否则门禁会因为"你忘了起服务"而变红，
久而久之大家就学会忽略这个检查。

所以分两段：静态三项（导航 / 视图函数 / 渲染分支）**总能查**，
接口那一项查不了就明确标"跳过"，并在结尾说清楚跳过了什么。

用法：
    python tools/audit_ui_sections.py          # 有服务就四向对齐，没有就三项
    python tools/audit_ui_sections.py --require-server   # 服务没起直接失败（CI 用）
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, ".")
sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8780"
INDEX = Path("researchflow/web/static/index.html")

#: 任务书要求的分区 → 期望的视图函数名 → 期望有数据的接口（要写全前缀）
EXPECTED = [
    ("Overview",   "vOverview",  ["/api/rf/info", "/api/rf/runs"]),
    ("Workspace",  "vWorkspace", ["/api/rf/runs"]),   # 项目/数据走既有 /api/projects
    ("Agents",     "vAgents",    ["/api/rf/agents"]),
    ("Workflows",  "vWorkflows", ["/api/rf/info"]),
    ("Runs",       "vTasks",     ["/api/rf/runs"]),
    ("Artifacts",  "vArtifacts", ["/api/rf/runs"]),
    ("Evaluation", "vEval",      ["/api/rf/info"]),
    ("Settings",   "vSettings",  ["/api/rf/info"]),
]


def fetch(path: str) -> str:
    with urllib.request.urlopen(BASE + path, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def server_alive() -> bool:
    try:
        fetch("/api/rf/info")
        return True
    except Exception:  # noqa: BLE001
        return False


def parse_frontend(src: str) -> dict:
    """从 index.html 里抽出导航表、视图函数、render 的 case、LEGACY 映射。"""
    m = re.search(r"const NAV = \[(.*?)\n\];", src, re.S)
    nav_ids = re.findall(r'id:"([^"]+)"', m.group(1)) if m else []

    view_fns = set(re.findall(r"function (v[A-Z]\w*)\(", src))

    # 正则必须允许 `case "x":` 与 `case "x":  ...`（引号后有空格）两种写法。
    # 第一版写成 `case "([a-z_]+):` —— 要求冒号紧跟引号，于是**一个都没匹配到**，
    # 8 个区全被误报成"缺渲染分支"。是审计脚本自己的 bug，不是产品缺陷。
    cases = set(re.findall(r'case\s+"([a-z_]+)"\s*:', src))

    lm = re.search(r"const LEGACY = \{(.*?)\n\};", src, re.S)
    legacy = dict(re.findall(r'"([a-z_]+)":"([a-z_]+)"', lm.group(1))) if lm else {}

    return {"nav": nav_ids, "fns": view_fns, "cases": cases, "legacy": legacy}


def routes() -> set[str]:
    """后端路由。

    router 上的 path 是**相对前缀**的（``/info``、``/runs``），因为 app.py 用
    ``include_router(router, prefix="/api/rf")`` 挂上去。所以比对时要把前缀补上，
    否则 ``/api/rf/info`` 永远匹配不到 ``/info``。
    """
    from researchflow.web import api as rf_api

    return {"/api/rf" + getattr(r, "path", "") for r in rf_api.router.routes}


def main() -> int:
    require_server = "--require-server" in sys.argv
    src = INDEX.read_text(encoding="utf-8")
    fe = parse_frontend(src)
    live = server_alive()

    print("=" * 76)
    print("前端 8 个导航区审计" + ("" if live else "（服务未运行，接口那一向跳过）"))
    print("=" * 76)
    print(f"\nNAV 里的 {len(fe['nav'])} 个区：{fe['nav']}")
    print(f"视图函数 {len(fe['fns'])} 个")
    print(f"render 的 case {len(fe['cases'])} 个")

    if live:
        all_routes = routes()
    else:
        print(f"\n  ⚠ 服务 {BASE} 不可达 —— 接口那一向标为「跳过」")
        print("    要完整核对：python -m researchflow.web.app --port 8780")
        all_routes = None

    problems: list[str] = []
    skipped: list[str] = []

    print("\n" + "=" * 76)
    print(f"{'区':<12}{'导航':<6}{'视图函数':<26}{'渲染分支':<12}{'接口'}")
    print("-" * 76)
    for section, fn, apis in EXPECTED:
        key = section.lower()
        in_nav = key in fe["nav"]
        has_fn = fn in fe["fns"]
        has_case = key in fe["cases"]
        if all_routes is None:
            api_txt = "跳过"
            api_ok = None
            skipped.append(f"{section}: 接口未核对（服务未运行）")
        else:
            api_ok = all(a in all_routes for a in apis)
            api_txt = "✓" if api_ok else "✗"
        print(f"{section:<12}{'✓' if in_nav else '✗':<6}"
              f"{fn + (' ✓' if has_fn else ' ✗'):<26}"
              f"{'✓' if has_case else '✗':<12}{api_txt}  {apis if api_ok is False else ''}")
        if not in_nav:
            problems.append(f"{section}: 不在 NAV 里 —— 用户点不到")
        if not has_fn:
            problems.append(f"{section}: 缺视图函数 {fn}()")
        if not has_case:
            problems.append(f"{section}: render() 的 switch 里没有 case \"{key}\"")
        if api_ok is False:
            problems.append(f"{section}: 接口缺失 {apis}")

    if len(fe["nav"]) != 8:
        problems.append(f"NAV 有 {len(fe['nav'])} 项，任务书要求 8 项")

    # --- 旧 hash 必须仍能落地 ---
    print("\n" + "=" * 76)
    print("旧 hash 兼容性（LEGACY 映射）")
    print("=" * 76)
    print(f"  LEGACY: {fe['legacy']}")
    for old, new in fe["legacy"].items():
        ok = new in fe["nav"]
        print(f"    #{old:<10} → {new:<12} {'✓' if ok else '✗ 目标不在 NAV 里'}")
        if not ok:
            problems.append(f"旧 hash #{old} 映射到 {new}，但 {new} 不在 NAV 里")

    # --- 接口实测 + Workflows 区数据 ---
    if live:
        print("\n" + "=" * 76)
        print("关键接口实测（页面能否真的有内容）")
        print("=" * 76)
        for path in ("/api/rf/info", "/api/rf/agents", "/api/rf/runs"):
            try:
                body = json.loads(fetch(path))
                summary = str(list(body)[:5]) if isinstance(body, dict) else f"list[{len(body)}]"
                print(f"  [OK]   {path:<24} → {summary}")
            except Exception as exc:  # noqa: BLE001
                print(f"  [FAIL] {path:<24} → {type(exc).__name__}: {exc}")
                problems.append(f"{path}: {exc}")
        try:
            info = json.loads(fetch("/api/rf/info"))
            wf = info.get("workflows") or {}
            print(f"\n  Workflows 区数据：{len(wf)} 个工作流 {list(wf)}")
            if len(wf) < 3:
                problems.append(f"Workflows 区只有 {len(wf)} 个工作流，评测需要 3 个对照组")
            conds = info.get("conditions") or []
            print(f"  条件求值器：{len(conds)} 个 {conds}")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"读 /info 失败: {exc}")

    print("\n" + "=" * 76)
    if problems:
        print(f"✗ 需要处理 {len(problems)} 项：")
        for p in problems:
            print(f"  - {p}")
        return 1
    if skipped:
        print(f"✓ 静态三项（导航 / 视图函数 / 渲染分支）8 个区全部对齐")
        print(f"  跳过 {len(skipped)} 项接口核对 —— 服务未运行")
        return 1 if require_server else 0
    print("✓ 8 个导航区：导航 / 视图函数 / 渲染分支 / 后端接口 四向对齐")
    print("=" * 76)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

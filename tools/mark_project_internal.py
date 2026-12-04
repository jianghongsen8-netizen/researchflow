"""把一个已存在的项目标记为内部项目（界面隐藏，数据不动）。

## 为什么不直接删

``RF演示_污染物迁移`` 是 ``tools/verify_rf_api.py`` 造出来的（建项目时
说明写的是 ``"测试用"``），10 条运行全是接口校验残留。但它里面有
**10 条真实失败记录**（4 条「依赖被失败节点阻断」、4 条「有节点失败」、
2 条中断），每条的产物 226–311 KB。

那批数据是 ``docs/BAD_CASE_REPORT.md`` 与 ``docs/ACCEPTANCE_REPORT_V2.md``
里"失败不会被篡改成完成"这句话的引用来源。**把真实失败擦掉和虚构成功
是同一种失真**，所以这里只加标记、不删一个字节。

用法：
    python tools/mark_project_internal.py                 # 看当前状态
    python tools/mark_project_internal.py <项目名> [理由]   # 标记
    python tools/mark_project_internal.py --unmark <项目名>  # 取消标记
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from researchflow.product.projects import (  # noqa: E402
    INTERNAL_MARKER,
    is_internal_dir,
    mark_internal,
    projects_root,
    unmark_internal,
)


def show() -> int:
    root = projects_root()
    if not root.is_dir():
        print(f"项目根不存在: {root}")
        return 1
    print(f"项目根: {root}")
    print()
    print("  状态      项目                          原因 / 标记")
    print("  " + "-" * 74)
    for p in sorted(root.iterdir()):
        if not p.is_dir() or p.name.startswith("."):
            continue
        hidden, why = is_internal_dir(p)
        if p.name.startswith("_"):
            state = "内部(前缀)"
        elif hidden:
            state = "内部(标记)"
        else:
            state = "显示"
        note = why if hidden else ""
        runs = 0
        rdir = p / ".researchflow" / "runs"
        if rdir.is_dir():
            runs = sum(1 for d in rdir.iterdir() if d.is_dir())
        print(f"  {state:10s} {p.name:28s} {note}  运行 {runs}")
    print()
    print(f"  标记文件: <项目>/{INTERNAL_MARKER}")
    print("  标记只影响界面列出，**不删除、不改名、不移动任何数据**。")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        return show()

    if argv[0] == "--unmark":
        if len(argv) < 2:
            print("用法: --unmark <项目名>")
            return 2
        d = projects_root() / argv[1]
        if not d.is_dir():
            print(f"✗ 项目不存在: {d}")
            return 1
        if unmark_internal(d):
            print(f"✓ 已取消内部标记: {argv[1]} —— 它会重新出现在界面上")
            return 0
        print(f"✗ {argv[1]} 没有标记文件（下划线前缀的项目无法用这个方法取消）")
        return 1

    name = argv[0]
    reason = argv[1] if len(argv) > 1 else ""
    d = projects_root() / name
    if not d.is_dir():
        print(f"✗ 项目不存在: {d}")
        return 1
    if name.startswith("_"):
        print(f"✓ {name} 已因下划线前缀自动隐藏，无需标记")
        return 0
    marker = mark_internal(d, reason)
    print(f"✓ 已标记为内部项目: {name}")
    print(f"  标记文件: {marker}")
    print("  数据未改动。界面上它会从项目列表与任务中心消失。")
    print(f"  恢复: python tools/mark_project_internal.py --unmark {name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

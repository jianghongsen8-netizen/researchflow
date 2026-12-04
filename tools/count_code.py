"""统计各模块的文件数与行数，供文档引用（不凭印象写数字）。

用法：
    python tools/count_code.py
    python tools/count_code.py --md       # 输出 Markdown 表格行
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, ".")
sys.stdout.reconfigure(encoding="utf-8")

REPO = Path(__file__).resolve().parents[1]

#: (标签, 相对路径, 是否递归)
TARGETS: list[tuple[str, str, bool]] = [
    ("researchflow/core/", "researchflow/core", True),
    ("researchflow/agents/", "researchflow/agents", True),
    ("researchflow/orchestrator/", "researchflow/orchestrator", True),
    ("researchflow/store/", "researchflow/store", True),
    ("researchflow/web/", "researchflow/web", True),
    ("researchflow/evaluation/", "researchflow/evaluation", True),
    ("researchflow/ (合计)", "researchflow", True),
    ("denario/ (上游能力层)", "denario", True),
    ("tests/ (全部)", "tests", True),
    ("tools/ (全部)", "tools", True),
    ("docs/ (Markdown)", "docs", False),
    ("examples/", "examples", True),
]

#: 只数源码，不数缓存与生成物
SKIP_PARTS = {"__pycache__", "node_modules", ".git", ".venv", ".python312", ".python312full"}

#: 不数**外来**脚本 —— 统计的是"本仓写了多少代码"，
#: 把下载来的 get-pip.py（2.3 MB 压缩后也有上千行）算进来
#: 会让这个数字失去意义。第一版没排除它，tools/ 报出 41,705 行，
#: 而真实值不到一半。
SKIP_FILES = {"get-pip.py"}


def count_files(d: Path, recursive: bool, suffixes: tuple[str, ...]) -> tuple[int, int]:
    if not d.is_dir():
        return 0, 0
    it = d.rglob("*") if recursive else d.glob("*")
    files = [
        p for p in it
        if p.is_file()
        and p.suffix in suffixes
        and p.name not in SKIP_FILES
        and not any(s in p.parts for s in SKIP_PARTS)
    ]
    lines = 0
    for p in files:
        try:
            lines += sum(1 for _ in p.open("r", encoding="utf-8", errors="replace"))
        except OSError:
            # 读不了就跳过：统计口径要的是"大致规模"，
            # 为了一个读不了的文件让整个统计失败没有意义。
            pass
    return len(files), lines


def main() -> int:
    as_md = "--md" in sys.argv
    print("=" * 78)
    print("代码/文档规模统计（实测）")
    print("=" * 78)

    if as_md:
        print("| 模块 | 文件数 | 行数 |")
        print("|---|---|---|")

    rows = []
    for label, rel, recursive in TARGETS:
        d = REPO / rel
        if label.startswith("docs/"):
            n, ln = count_files(d, False, (".md",))
        elif label.startswith("researchflow/") and label.endswith(".py") is False:
            n, ln = count_files(d, recursive, (".py",))
        else:
            n, ln = count_files(d, recursive, (".py",))
        rows.append((label, n, ln))
        if as_md:
            print(f"| `{label}` | {n} | {ln:,} |")
        else:
            print(f"  {label:<30} {n:>4} 个文件  {ln:>8,} 行")

    # 前端是单文件，单独数
    fe = REPO / "researchflow" / "web" / "static" / "index.html"
    if fe.is_file():
        n = sum(1 for _ in fe.open("r", encoding="utf-8", errors="replace"))
        print(f"  {'researchflow/web/static/index.html':<30} {'':>4}           {n:>8,} 行")
        if as_md:
            print(f"| `researchflow/web/static/index.html` | 1 | {n:,} |")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

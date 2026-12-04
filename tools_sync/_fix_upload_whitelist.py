"""把 github_upload 副本的 verify_docs_vs_code.py 白名单调整成"产品子集"版本。

## 为什么需要这个脚本

完整仓库的白名单里有一条指向 ``tools/_dbg_researcher.py``，
它的说明提到两份历史记录文档（``11_Contribution_Report.md``、
``_verification_baseline.md``）—— 那两份**不在产品子集里**。
于是白名单条目在上传目录里变成"已失效"，门禁会失败。

而白名单失效**必须报出来**是那个机制的设计意图（防止白名单长成垃圾桶），
所以正确做法不是改判据，而是在这份子集里删掉用不上的条目。

每次从主仓库同步 ``tools/`` 之后都要跑一次这个脚本 ——
否则同步会把这条修正覆盖掉，而门禁会在上传目录里失败。

用法：python tools_sync/_fix_upload_whitelist.py
"""

from __future__ import annotations

import pathlib
import sys

TARGET = pathlib.Path(__file__).resolve().parent.parent / "tools" / "verify_docs_vs_code.py"

OLD = '''    "tools/_dbg_researcher.py": (
        "该文件**不存在，也从未存在于 git** —— 它出现在历史记录"
        "（docs/11_Contribution_Report.md 与 docs/_verification_baseline.md）"
        "里描述的是当时那次 hygiene 报告的原文，不是一条活的引用。"
    ),
}'''

NEW = '''    # 说明：完整仓库的白名单里还有一条 ``tools/_dbg_researcher.py``，
    # 它指向 docs/11_Contribution_Report.md 与 docs/_verification_baseline.md。
    # 本目录是**产品交付子集**，未包含这两份历史记录文档，
    # 因此那条白名单在这里会报「已失效」。
    #
    # 删掉而不是保留：白名单条目失效就必须报出来，
    # 否则它会慢慢长成垃圾桶 —— 这是这个机制的设计意图。
}'''


def main() -> int:
    if not TARGET.is_file():
        print(f"✗ 找不到 {TARGET}")
        return 1
    src = TARGET.read_text(encoding="utf-8")
    if NEW in src:
        print("✓ 已经是产品子集版本，无需改动")
        return 0
    if OLD not in src:
        print("✗ 锚点没找到 —— 主仓库的这段代码改过了，请同步更新本脚本")
        return 1
    TARGET.write_text(src.replace(OLD, NEW, 1), encoding="utf-8")
    print("✓ 已移除产品子集里用不上的白名单条目")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

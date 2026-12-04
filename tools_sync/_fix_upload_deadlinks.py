"""把 github_upload 副本里指向"产品子集外文档"的 Markdown 链接改成纯文本。

## 为什么需要这个脚本

``docs/`` 是**整目录同步**的，但同步收尾会把非产品子集的历史记录文档删掉
（见 ``sync_upload.py`` 的 ``KEEP_DOCS``）。于是那些被删掉文档的正文链接
在上传目录里变成死链 —— 本地一切正常（文件在磁盘上），上传后别人一点 404。

实测 4 处：

* ``06_Security.md`` / ``07_API_Reference.md`` / ``10_Limitations.md``
  的 ``[_verification_baseline.md](_verification_baseline.md)``
* ``10_Limitations.md`` 的 ``[05a_Evaluation_Results.md](05a_Evaluation_Results.md)``

## 为什么改链接而不是把文档放回来

那两份文档**有意**不进产品子集：``05a_Evaluation_Results.md`` 是评测结果记录，
``_verification_baseline.md`` 是校验基线 —— 都属于"当时为了核对某件事"的
历史记录，留在交付版里会让人以为它们是产品的一部分。

所以正确做法是改措辞：文件名保留（读者知道去哪找），但不再是可点的死链。

## 为什么写成脚本而不是手工改一次

``docs/`` 每次同步都会被 robocopy 覆盖，手工改的会在下次同步消失 ——
这与 ``_fix_upload_whitelist.py`` 是同一个问题、同一种解法。

每次从主仓库同步 ``docs/`` 之后都要跑一次（``sync_upload.py`` 会自动调用）。

用法：python tools_sync/_fix_upload_deadlinks.py
"""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

#: (文件, 原文, 替换)。原文里含 Markdown 链接语法，替换后降级为纯文本引用。
FIXES: list[tuple[str, str, str]] = [
    (
        "06_Security.md",
        "[`_verification_baseline.md`](_verification_baseline.md)",
        "`_verification_baseline.md`（主仓库中的校验基线，不在本交付子集内）",
    ),
    (
        "07_API_Reference.md",
        "[`_verification_baseline.md`](_verification_baseline.md)",
        "`_verification_baseline.md`（主仓库中的校验基线，不在本交付子集内）",
    ),
    (
        "10_Limitations.md",
        "[`_verification_baseline.md`](_verification_baseline.md)",
        "`_verification_baseline.md`（主仓库中的校验基线，不在本交付子集内）",
    ),
    (
        "10_Limitations.md",
        "[`05a_Evaluation_Results.md`](05a_Evaluation_Results.md)",
        "`05a_Evaluation_Results.md`（主仓库中的评测结果记录，不在本交付子集内）",
    ),
]


def main() -> int:
    if not DOCS.is_dir():
        print(f"✗ 找不到 {DOCS}")
        return 1

    changed = 0
    for name, old, new in FIXES:
        path = DOCS / name
        if not path.is_file():
            print(f"  跳过（本子集没有 {name}）")
            continue
        src = path.read_text(encoding="utf-8")
        if new in src:
            continue
        if old not in src:
            # 主仓库的措辞改过了。**必须报出来**，否则这个修正会静默失效，
            # 而死链又会回到交付版 —— 这正是白名单机制的设计意图。
            print(f"  ✗ {name}: 锚点没找到（主仓库这段改过了，请同步更新本脚本）")
            print(f"      期望出现：{old}")
            return 1
        path.write_text(src.replace(old, new), encoding="utf-8")
        changed += 1
        print(f"  ✓ {name}: 死链已降级为纯文本引用")

    if not changed:
        print("  ✓ 无需改动（已是修正后的措辞）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

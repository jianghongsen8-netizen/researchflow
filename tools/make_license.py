"""从 vendored 上游许可证生成仓库根 LICENSE 与第三方署名文件。

## 为什么要用脚本而不是手写

GPL-3.0 全文是 35,253 字节的法律文本。**手写或改写它有实际风险**：
漏一句、改一个词，都会让许可证不再是 GPL-3.0 原文，在法律意义上就成了
另一个许可证。所以这里从 `vendor/LICENSE-GPL3.0.txt`（上游原始文件）
**逐字节复制**，只在前面加一段署名说明。

## 为什么需要它

`pyproject.toml` 早已声明 `license = { text = "GPL-3.0-only" }`，但仓库根
一直没有 `LICENSE` 文件。本项目：

* 复现了 GPL-3.0 的 Denario 项目的方法与结构；
* 在运行时按路径加载上游**未修改**的提示词文件
  （`denario/resources/upstream_prompts.py`）；
* vendor 了上游完整源码。

这三点都要求保留许可证与署名。缺 LICENSE 文件是真实缺陷，不是形式问题。

## 用法

    python tools/make_license.py           # 生成（已存在则不覆盖，除非 --force）
    python tools/make_license.py --check   # 只校验，不写
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR_LICENSE = ROOT / "vendor" / "LICENSE-GPL3.0.txt"
UPSTREAM_COMMIT = ROOT / "vendor" / "UPSTREAM_COMMIT.json"
LICENSE_OUT = ROOT / "LICENSE"
NOTICE_OUT = ROOT / "NOTICE"

#: 署名头。放在 GPL-3.0 全文之前，说明本仓库与上游的关系。
_HEADER = """\
Denario 复现 + ResearchFlow AI 产品化改造
Copyright (C) 2026  ResearchFlow AI contributors

本仓库包含对 Denario 项目的复现与产品化改造。

  Denario 上游项目 : https://github.com/Denario-AI/Denario
  上游许可证       : GNU General Public License v3.0（全文见下）
  上游 commit      : {sha}
  上游 commit 日期  : {date}

本仓库依据 GPL-3.0 分发。下列 GPL-3.0 全文来自
vendor/LICENSE-GPL3.0.txt，为上游原始文件，未作任何修改。

---

"""


def _load_commit() -> dict:
    if not UPSTREAM_COMMIT.is_file():
        return {"sha": "(未记录)", "date": "(未记录)", "repo": "(未记录)"}
    try:
        return json.loads(UPSTREAM_COMMIT.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"sha": "(读取失败)", "date": "(读取失败)", "repo": "(读取失败)"}


def build_license_text() -> str:
    """拼出根 LICENSE：署名头 + 上游 GPL-3.0 原文（逐字节）。"""
    if not VENDOR_LICENSE.is_file():
        raise FileNotFoundError(
            f"找不到上游许可证 {VENDOR_LICENSE}。"
            f"它是 vendor/ 下被跟踪的文件之一，请先确认仓库完整。"
        )
    body = VENDOR_LICENSE.read_text(encoding="utf-8")
    info = _load_commit()
    header = _HEADER.format(sha=info.get("sha", "?"), date=info.get("date", "?"))
    return header + body


def build_notice_text() -> str:
    """第三方组件与复用说明。"""
    info = _load_commit()
    return f"""\
ResearchFlow AI — 第三方组件与开源复用说明
==========================================

本文件记录本仓库使用的第三方开源组件，以及它们与本仓库自有代码的边界。
作品集与对外说明必须以此为准，不得把上游或既有工作表述为本次原创。


一、Denario（上游原项目）
------------------------

  仓库    : {info.get("repo", "?")}
  commit  : {info.get("sha", "?")}
  日期    : {info.get("date", "?")}
  许可证  : GNU General Public License v3.0

  本仓库与它的关系：

  1. vendor/Denario-upstream/ 收录了上游完整源码（被 .gitignore 排除，
     由 tools/ 下的脚本按 commit 重新获取）。
  2. denario/resources/upstream_prompts.py 在**运行时按路径加载**上游
     未经修改的提示词文件，正文逐字一致。
  3. 本仓库的 denario/ 包是按论文（PRX Intelligence 1, 021001 (2026)）
     重新实现的，不是上游代码的复制或改名。


二、Python 依赖
---------------

运行时依赖及其许可证见 pyproject.toml 与各自的发行包。
本仓库不修改任何第三方依赖的源码。


三、边界声明（重要）
--------------------

  上游 Denario 已有能力          —— 不属于本次贡献
  本仓库此前的复现工作（denario/）—— 不属于 ResearchFlow AI 产品化改造
  researchflow/ 包               —— 本次产品化改造的新增部分
  对既有代码的重构               —— 在 docs/11_Contribution_Report.md 逐项列出

详见 docs/11_Contribution_Report.md。
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 LICENSE 与 NOTICE")
    ap.add_argument("--check", action="store_true", help="只校验，不写文件")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的文件")
    args = ap.parse_args()

    want = {LICENSE_OUT: build_license_text(), NOTICE_OUT: build_notice_text()}

    if args.check:
        bad = 0
        for path, text in want.items():
            if not path.is_file():
                print(f"  [缺] {path.name}")
                bad += 1
            elif path.read_text(encoding="utf-8") != text:
                print(f"  [过期] {path.name}（与上游许可证或 commit 记录不一致）")
                bad += 1
            else:
                print(f"  [OK] {path.name}（{len(text)} 字符）")
        return 1 if bad else 0

    for path, text in want.items():
        if path.exists() and not args.force:
            print(f"  跳过 {path.name}（已存在，用 --force 覆盖）")
            continue
        path.write_text(text, encoding="utf-8")
        print(f"  写入 {path.name}（{len(text)} 字符）")

    # 自检：根 LICENSE 必须逐字节包含上游许可证全文
    lic = LICENSE_OUT.read_text(encoding="utf-8")
    body = VENDOR_LICENSE.read_text(encoding="utf-8")
    if body not in lic:
        print("  ** 自检失败: 根 LICENSE 未逐字节包含上游 GPL-3.0 全文")
        return 1
    print("  自检通过: 根 LICENSE 逐字节包含上游 GPL-3.0 全文 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

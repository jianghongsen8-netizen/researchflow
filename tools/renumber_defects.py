"""把 IMPLEMENTATION_STATUS.md 里 `### D<n>.` 的缺陷编号按**文档顺序**重编号。

## 为什么需要

缺陷日志是分三批追加的，每批各自从 D1 开始，于是重号：
第一批 D1–D10 + D4a，第二批 D11/D12（撞号），第三批 D18–D22
（中间的 D13–D17 也是第一批用过的）。重号让"见 D12"这类交叉引用失去意义。

## 为什么这个脚本第一版是错的（留着当教训）

第一版用 `text.replace("### D3.", "### D10.")` 逐条替换，**并且**在标题替换
之后又用正则去改正文引用。两个问题：

1. **二次替换**：把 `D10`→`D17` 的规则作用到了**刚刚生成**的 `### D10.` 上。
2. **标题重建时重复拼接**：`plan` 里存的是"`D3. 标题正文`"这种**整条标题**，
   代码却写成 `f"### {plan[idx][1]}"` 之外又保留原 token 的尾部 ——
   结果标题变成 `` ### D3. 标题标题 ``。

教训：这种"编号重排 + 引用同步"的文本变换**必须单遍完成**，
每一处按位置决定写什么，绝不回头再匹配已经改过的内容。

## 本版做法

按行处理：遇到标题行就换编号；遇到正文行就按"旧编号 → 新编号"的映射
替换其中的 `D<n>`。映射表由**全部标题**一次算出，与出现位置无关。
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

DOC = Path(__file__).resolve().parents[1] / "IMPLEMENTATION_STATUS.md"

HEADING = re.compile(r"^### (D[0-9]+[a-z]?)\.[ \t]*(.*)$")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="写入文件（默认只预览）")
    args = ap.parse_args()

    lines = DOC.read_text(encoding="utf-8").splitlines(keepends=True)

    # 第一遍：按出现顺序给标题分配新编号
    old_to_new: dict[str, str] = {}
    per_line: dict[int, tuple[str, str]] = {}  # 行号 → (旧编号, 新编号)
    n = 0
    for i, line in enumerate(lines):
        m = HEADING.match(line.rstrip("\r\n"))
        if not m:
            continue
        old_id, title = m.group(1), m.group(2)
        suffix = "a" if old_id.endswith("a") else ""
        if not suffix:
            n += 1
        new_id = f"D{n}{suffix}"
        per_line[i] = (old_id, new_id)
        old_to_new.setdefault(old_id, new_id)

    if not per_line:
        print("没有找到缺陷标题")
        return 1

    print(f"共 {len(per_line)} 个缺陷条目")
    print("=" * 78)
    for i in sorted(per_line):
        old_id, new_id = per_line[i]
        title = HEADING.match(lines[i].rstrip("\r\n")).group(2)
        mark = "  " if old_id == new_id else "→ "
        print(f"  {mark}{old_id:>4} → {new_id:<4}  {title[:52]}")

    if not args.apply:
        print()
        print("（预览模式，未写盘。加 --apply 写入。）")
        return 0

    # 第二遍：逐行改写。标题行整体替换；正文行只改引用。
    ref_re = re.compile(r"\bD[0-9]+[a-z]?\b")
    changed_refs = 0
    for i, line in enumerate(lines):
        if i in per_line:
            old_id, new_id = per_line[i]
            title = HEADING.match(line.rstrip("\r\n")).group(2)
            lines[i] = f"### {new_id}. {title}\n"
            continue

        def sub_ref(m: re.Match[str]) -> str:
            nonlocal changed_refs
            tok = m.group(0)
            new = old_to_new.get(tok, tok)
            if new != tok:
                changed_refs += 1
            return new

        lines[i] = ref_re.sub(sub_ref, line)

    DOC.write_text("".join(lines), encoding="utf-8")
    print()
    print(f"已写入 {DOC}")
    print(f"标题改写 {len(per_line)} 处，正文引用改写 {changed_refs} 处")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

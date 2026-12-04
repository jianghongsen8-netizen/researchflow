"""逐条核对"指向空行"的引用：移一格到底对不对？

## 为什么需要这个

`repair_line_citations.py` 的规则是"指向空行 → 移到下一个有内容的行"。
这条规则只在**原引用本来就指着正确的符号、只是行号差了一格**时成立。

它不成立的情况是：**原引用本来就指错了**。此时"移到下一个非空行"
只是把一条错误引用换成另一条错误引用 —— 而且还是**静默**的，
比留着不动更糟（因为看起来像修好了）。

## 本脚本怎么判断

对每一条待修引用，打印：

* 文档里那句话（引用方说了什么）
* 旧行号处的代码（它原本指着什么）
* 新行号处的代码（工具建议移到哪）
* 该文件里**函数/类的定义行**（正确答案在哪）

然后由人来判断。**不做自动决定** —— 这个判断需要读文档的语义，
正是前面四次尝试自动化都失败的那件事（见 verify_citation_symbols.py）。
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

CITE = re.compile(
    r"([A-Za-z0-9_.\u4e00-\u9fff]+(?:[/\\][A-Za-z0-9_.\u4e00-\u9fff]+)*\.py):(\d+)"
)
SEARCH_ROOTS = ("researchflow", "denario", "tests", "tools")


def resolve(rel: str) -> Path | None:
    """把文档里写的路径解析成真实文件。

    三种写法都要支持（文档里三种都出现过）：
      * ``engine.py``                              —— 只有文件名
      * ``orchestrator/engine.py``                 —— 部分路径
      * ``researchflow/orchestrator/engine.py``     —— 完整路径

    所以先试精确路径，再在各个搜索根下**递归**按文件名找。
    """
    p = ROOT / rel
    if p.is_file():
        return p
    name = Path(rel).name
    for r in SEARCH_ROOTS:
        base = ROOT / r
        if not base.is_dir():
            continue
        hits = sorted(base.rglob(name))
        if hits:
            # 多个同名文件时优先选路径后缀最匹配的那个
            tail = Path(rel).parent.as_posix()
            if tail and tail != ".":
                for h in hits:
                    if h.parent.as_posix().endswith(tail):
                        return h
            return hits[0]
    return None


def defs_of(path: Path) -> dict[int, str]:
    """文件里所有 def / class 的行号 → 名字。"""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    out: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out[node.lineno] = node.name
    return out


def line_at(path: Path, n: int) -> str:
    lines = path.read_text(encoding="utf-8").splitlines()
    if 1 <= n <= len(lines):
        return lines[n - 1].strip()[:88]
    return "<越界>"


def main() -> int:
    # 可以显式传入要核对的引用，格式：文件.py:行号
    # 例如  python tools/check_citation_shifts.py engine.py:1164 workflows.py:132
    explicit = [a for a in sys.argv[1:] if not a.startswith("-")]
    if explicit:
        print("=" * 78)
        print("逐条核对指定的引用")
        print("=" * 78)
        for spec in explicit:
            rel, _, num = spec.rpartition(":")
            p = resolve(rel)
            if p is None:
                print(f"  {spec}: 解析不到文件")
                continue
            n = int(num)
            dmap = defs_of(p)
            print(f"\n--- {rel}:{n}")
            print(f"    该行内容  : {line_at(p, n) or '<空行>'}")
            prev = [(ln, nm) for ln, nm in dmap.items() if ln <= n]
            if prev:
                ln, nm = max(prev)
                print(f"    上方最近定义: {nm}()  第 {ln} 行（差 {n - ln} 行）")
            after = [(ln, nm) for ln, nm in sorted(dmap.items()) if ln > n]
            if after:
                ln, nm = after[0]
                print(f"    下方最近定义: {nm}()  第 {ln} 行（差 {ln - n} 行）")
        print()
        return 0

    # 收集当前所有"指向空行"的引用
    broken: list[tuple[str, int, str, int]] = []
    for doc in sorted((ROOT / "docs").glob("*.md")):
        for i, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for m in CITE.finditer(line):
                rel, n = m.group(1), int(m.group(2))
                p = resolve(rel)
                if p is None:
                    continue
                lines = p.read_text(encoding="utf-8").splitlines()
                if 1 <= n <= len(lines) and not lines[n - 1].strip():
                    broken.append((doc.name, i, rel, n))

    # 去重
    seen = set()
    uniq = []
    for d, i, rel, n in broken:
        k = (d, i, rel, n)
        if k not in seen:
            seen.add(k)
            uniq.append((d, i, rel, n))

    print("=" * 78)
    print("逐条核对：把 '指向空行' 的引用移一格，到底对不对")
    print("=" * 78)
    print(f"  共 {len(uniq)} 条待核对\n")

    verdicts = {"ok": 0, "wrong": 0, "wrong_before": 0}  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用

    for docname, docline, rel, n in uniq:
        p = resolve(rel)
        assert p is not None
        print(f"--- {docname}:{docline}  →  {rel}:{n}")
        doc_text = (ROOT / "docs" / docname).read_text(encoding="utf-8").splitlines()
        print(f"    文档说    : {doc_text[docline-1].strip()[:96]}")
        print(f"    旧行 {n:<5}: {line_at(p, n)}   ← 空行")
        # 往前找最近的定义，判断"原引用意图"可能是哪个符号
        dmap = defs_of(p)
        prev_defs = [(ln, nm) for ln, nm in dmap.items() if ln <= n]
        if prev_defs:
            ln, nm = max(prev_defs)
            gap = n - ln
            print(f"    上方最近定义: {nm}()  在第 {ln} 行（差 {gap} 行）")
        # 找下一个非空行
        lines = p.read_text(encoding="utf-8").splitlines()
        nxt = n + 1
        while nxt <= len(lines) and not lines[nxt - 1].strip():
            nxt += 1
        print(f"    工具建议到: {rel}:{nxt}")
        print(f"    该行内容  : {line_at(p, nxt)}")
        # 判断：新行是不是一个定义行？
        is_def = nxt in dmap
        print(f"    是定义行吗: {'是 → ' + dmap[nxt] + '()' if is_def else '否（是语句/注释/文档）'}")
        # 该文件里与文档描述可能对应的符号
        cand = [f"{ln}:{nm}" for ln, nm in sorted(dmap.items())]
        print(f"    文件里的符号行: {', '.join(cand[:14])}")
        print()

    print("=" * 78)
    print("  由人判断。规则：")
    print("   * 若'旧行'原本指向正确符号、只是差一格 → 移到下一个非空行是对的")
    print("   * 若'旧行'本来就指错（比如指着同名常量、或差值很大）")
    print("     → **不要**移一格。应当直接改成该符号的真实定义行。")
    print("   * 移一格会把引用指到代码示例/注释里 —— 那是把错误藏起来。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

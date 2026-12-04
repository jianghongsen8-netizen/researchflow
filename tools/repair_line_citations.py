"""修复 `docs/` 里指向**空行**的行号引用。

> ## ⚠ 已降级为实验性工具 —— 它的规则被实测证伪了
>
> 下面的"为什么只修空行这一类是安全的"曾经这么论证：
> **空行不可能是作者想指的目标，所以移到下一个有内容的行是唯一合理的修法。**
>
> 这个论证**是错的**。反例（本轮实测找到的）：
>
> * `01_PRD.md` 引用 `workflows.py:35`，说的是 `default_research_workflow()`。
>   而 `:35` 在改动前就是 `ORDERING_CONSTRAINTS` 的注释 ——
>   **那条引用本来就指错了**，不是"行号位移导致落到空行"。
>   本脚本会把它移到 `:36`，那是**另一处注释**，于是错误被藏起来，
>   看起来还像修好了。
> * 同类还有 `engine.py:504-515`（说是 `_await_approval`，真实定义在 505）
>   与 `engine.py:277-308`（说是 `RunResult`，真实定义在 301）——
>   原文的行号范围整体错位，不是差一格。
>
> 结论：**"指向空行"有两种成因** ——
> (a) 单纯位移，符号没变；(b) 引用本来就指错。
> 本脚本无法区分二者，而把 (b) 当 (a) 处理会**静默掩盖**真实错误。
>
> **正确做法**：用 `tools/check_citation_shifts.py` 逐条核对
> （它会打印"旧行内容 / 上方最近定义 / 工具建议行 / 该行是不是定义行"），
> 由人判断，再把结论硬编码进 `tools/fix_known_citations.py` 显式修。
>
> 保留本脚本，是因为它对成因 (a) 仍然有效，而且它记录了
> "自动化启发式在这一类问题上不可靠"这个教训。

## 为什么要修

`docs/` 承诺过「每个 `文件:行号` 都实际核对过」。
但产品代码在文档写完之后仍在改，于是引用可能落到空行上。

`tools/verify_docs_vs_code.py` 把这类问题报成 `[空行]`。

## 为什么只修"空行"这一类

报表里 `[不符]`（指向了别的代码）与 `[越界]` 都是 0 时，
问题看起来只有"引到了空行"。**但如上所述，这不等于符号本身没错。**

如果出现 `[不符]`，**不要**用本脚本修：那说明文档说的和代码做的不一致，
必须人来判断是文档错了还是代码错了。

## 用法

    python _dsh_workspace/repair_line_citations.py            # 只看打算改什么（不写盘）
    python _dsh_workspace/repair_line_citations.py --apply    # 真的改
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
sys.stdout.reconfigure(encoding="utf-8")

#: 与 `verify_docs_vs_code.py` **同一个正则**。
#:
#: 第一版这里自己写了更严的一条（要求被反引号包住、路径必须带目录），
#: 结果只找到 4 处，而验证工具报了 25 处 —— 两个工具对"什么算引用"
#: 的理解不一致，修完还剩一堆。**修引用的工具必须和查引用的工具用同一口径**，
#: 否则它就是个自我安慰的检查。
CITE = re.compile(
    r"([A-Za-z0-9_.\u4e00-\u9fff]+(?:[/\\][A-Za-z0-9_.\u4e00-\u9fff]+)*\.py):(\d+)"
)

SEARCH_ROOTS = ("researchflow", "denario", "tests", "tools")


def resolve(raw: str) -> Path | None:
    """按验证工具的同一套规则解析路径。"""
    cand = raw.replace("\\", "/")
    for prefix in ("", "researchflow/", "denario/", "tests/", "tools/"):
        p = ROOT / (prefix + cand)
        if p.is_file():
            return p
    if "/" not in cand:
        for base in SEARCH_ROOTS:
            d = ROOT / base
            if d.is_dir():
                for p in d.rglob(cand):
                    if "__pycache__" not in p.parts:
                        return p
    return None

#: "有内容的行"：非空、非纯注释分隔线、非纯装饰线
_DECOR = re.compile(r"^[\s#=\-*~/]+$")


def meaningful(lines: list[str], start: int, limit: int = 12) -> int | None:
    """从 ``start``（0 基）向后找第一个有内容的行，返回新的 1 基行号。"""
    for i in range(start, min(start + limit, len(lines))):
        s = lines[i].strip()
        if not s:
            continue
        if _DECOR.match(s):
            continue
        # 纯注释行：说明性注释也是"内容"，但若紧跟着 def/class，取那个更好
        if s.startswith("#") and i + 1 < len(lines):
            nxt = lines[i + 1].strip()
            if nxt.startswith(("def ", "class ", "@")):
                continue
        return i + 1
    return None


def main() -> int:
    apply = "--apply" in sys.argv
    files = sorted(DOCS.glob("*.md"))
    changes: list[tuple[Path, int, int, int, str]] = []

    for doc in files:
        lines = doc.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            for m in CITE.finditer(line):
                src = resolve(m.group(1))
                if src is None:
                    continue
                n = int(m.group(2))
                sl = src.read_text(encoding="utf-8", errors="replace").splitlines()
                if n < 1 or n > len(sl):
                    continue
                if sl[n - 1].strip():
                    continue  # 不是空行，不归本脚本管
                new = meaningful(sl, n - 1)
                if new is None or new == n:
                    continue
                rel = src.relative_to(ROOT).as_posix()
                changes.append((doc, i + 1, n, new, f"{rel}:{n} → {rel}:{new}"))

    print("=" * 78)
    print("修复指向空行的引用" + ("" if apply else "（**预演**，不写盘）"))
    print("=" * 78)

    if not changes:
        print("  没有需要修的空行引用 ✓")
        return 0

    for doc, dline, _n, _new, desc in changes:
        print(f"  {doc.name}:{dline}  {desc}")
    print(f"\n  共 {len(changes)} 处")

    if not apply:
        print("\n  这是预演。确认无误后加 --apply 真的修改。")
        return 0

    by_doc: dict[Path, list[tuple[int, int, int]]] = {}
    for doc, dline, n, new, _desc in changes:
        by_doc.setdefault(doc, []).append((dline, n, new))

    n_written = 0
    for doc, items in by_doc.items():
        lines = doc.read_text(encoding="utf-8").splitlines()
        for dline, n, new in items:
            # 从右往左替换，避免同一行多个引用时位置错乱
            line = lines[dline - 1]
            target = f":{n}"  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用
            # 找到该行里 "…:{n}" 且前面是 .py 的那个位置
            for m in reversed(list(CITE.finditer(line))):
                if int(m.group(2)) != n:
                    continue
                end = m.end(2)
                lines[dline - 1] = line[:end - len(str(n))] + str(new) + line[end:]
                n_written += 1
                break
        doc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"\n  已修复 {n_written} 处。请重跑 verify_docs_vs_code.py 核对。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

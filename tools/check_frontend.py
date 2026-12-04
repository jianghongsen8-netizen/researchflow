"""检查前端 JS 的括号是否平衡、HTML 标签是否配对。

为什么要单独写一个：最初用一个"粗略跳过字符串"的检查器，结果被
``el("span", { html: "...style=\\"font-weight:500\\"..." })`` 这类
**字符串里嵌套转义引号**骗了，报了假错。这个版本按字符状态机严格处理
字符串、模板串、行注释、块注释与正则字面量。

跑法::

    python tools/check_frontend.py

## 曾经漏掉一整个页面（已修）

本脚本原本只查 ``PAGE`` 一个路径，而那个路径指向的是**上游的**
``denario/web/static/index.html``。产品前端
``researchflow/web/static/index.html``（本次改造新增、真正在被用的那个）
**从来没有被括号 / 标签 / id / 事件函数这四项检查覆盖过**。

而且 ``check_frontend_syntax.py`` 当时也只查同一个路径 —— 两个工具一起漏，
门禁里却显示"全部通过"。现在两处都改成页面列表，并各自带防回归断言。
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 要检查的页面。**加页面就往这里加**，不要改成单个路径。
PAGES = [
    ROOT / "denario" / "web" / "static" / "index.html",        # 上游 8770 界面
    ROOT / "researchflow" / "web" / "static" / "index.html",   # 产品 8780 界面
]

OPEN = {"{": "}", "(": ")", "[": "]"}
CLOSE = {v: k for k, v in OPEN.items()}
#: 正则字面量可能出现的前一个非空白字符
REGEX_PREV = set("=(,:[!&|?{;>+*%~^") | {"return", "typeof", "case"}


def check_js(js: str) -> list[str]:
    """返回问题列表（空表示没问题）。

    用显式状态机代替正则：``string`` / ``template`` / ``line-comment`` /
    ``block-comment`` / ``regex`` / ``code``。
    """
    problems: list[str] = []
    stack: list[tuple[str, int]] = []
    i, n, line = 0, len(js), 1
    state = "code"

    while i < n:
        c = js[i]

        if c == "\n":
            line += 1
            if state == "line-comment":
                state = "code"
            i += 1
            continue

        if state == "line-comment":
            i += 1
            continue

        if state == "block-comment":
            if js.startswith("*/", i):
                state = "code"
                i += 2
            else:
                i += 1
            continue

        # 字符串与模板串都在 code 分支里一次性扫完，这里不需要独立状态
        if js.startswith("//", i):
            state = "line-comment"
            i += 2
            continue
        if js.startswith("/*", i):
            state = "block-comment"
            i += 2
            continue
        if c in "\"'":
            quote = c
            i += 1
            while i < n:
                if js[i] == "\\":
                    i += 2
                    continue
                if js[i] == quote:
                    i += 1
                    break
                if js[i] == "\n":
                    problems.append(f"第 {line} 行：字符串跨行未闭合")
                    break
                i += 1
            continue
        if c == "`":
            i += 1
            while i < n:
                if js[i] == "\\":
                    i += 2
                    continue
                if js[i] == "`":
                    i += 1
                    break
                if js[i] == "\n":
                    line += 1
                i += 1
            continue
        if c == "/":
            # 判断是不是正则字面量的起点。
            #
            # 关键：只在**同一行**内回看前一个非空白字符，且不跨过引号。
            # 之前写成"跨行跳过空白回看"，于是字符串里的 ``"CSV / TSV"``
            # 那个斜杠会回看到上一行末尾的 ``{``（属于 ``=> {``），被误判成正则起点，
            # 接着把后面一大段代码吞掉，最后报出假的括号不匹配。
            j = i - 1
            while j >= 0 and js[j] in " \t" and js[j] != "\n":
                j -= 1
            prev = js[j] if j >= 0 else ""
            if prev == "\n" or j < 0:
                prev = ""      # 行首的斜杠：按除法处理（本文件里没有行首正则）
            is_regex = prev in REGEX_PREV
            if not is_regex and (prev.isalpha() or prev == "_"):
                k = j
                while k >= 0 and (js[k].isalnum() or js[k] == "_"):
                    k -= 1
                is_regex = js[k + 1: j + 1] in ("return", "typeof", "case", "in", "of")
            if is_regex:
                i += 1
                while i < n:
                    if js[i] == "\\":
                        i += 2
                        continue
                    if js[i] == "/":
                        i += 1
                        break
                    if js[i] == "\n":
                        problems.append(f"第 {line} 行：正则未闭合")
                        break
                    i += 1
                while i < n and js[i].isalpha():
                    i += 1
                continue
            i += 1
            continue
        if c in OPEN:
            stack.append((c, line))
            i += 1
            continue
        if c in CLOSE:
            if not stack:
                problems.append(f"第 {line} 行：多余的 {c}")
            else:
                op, oline = stack.pop()
                if op != CLOSE[c]:
                    problems.append(
                        f"第 {line} 行：{c} 与第 {oline} 行的 {op} 不匹配"
                    )
            i += 1
            continue
        i += 1

    if stack:
        problems.append("未闭合的括号：" + ", ".join(f"{opener}(第 {ln} 行)" for opener, ln in stack[-8:]))
    return problems


class _HTMLCheck(HTMLParser):
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[tuple[str, int]] = []
        self.problems: list[str] = []
        self.ids: list[str] = []
        self.funcs: list[str] = []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if "id" in d:
            self.ids.append(d["id"])
        for k, v in d.items():
            if k.startswith("on") and v:
                self.funcs += re.findall(r"(\w+)\s*\(", v)
        if tag not in self.VOID:
            self.stack.append((tag, self.getpos()[0]))

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if not self.stack:
            self.problems.append(f"第 {self.getpos()[0]} 行：多余的 </{tag}>")
            return
        top, ln = self.stack.pop()
        if top != tag:
            self.problems.append(
                f"第 {self.getpos()[0]} 行：</{tag}> 与第 {ln} 行 <{top}> 不匹配"
            )


def main() -> int:
    # 防回归：曾经只查一个页面，于是产品前端从未被检查过。
    if len(PAGES) < 2:
        print(f"✗ 只配了 {len(PAGES)} 个页面 —— 产品前端会漏检，检查本身失效了")
        return 1

    all_failed = False
    for page in PAGES:
        if not page.is_file():
            print(f"✗ 找不到 {page} —— 路径写错了，等于没检查")
            all_failed = True
            continue
        if _check_page(page):
            all_failed = True

    print()
    if all_failed:
        print(f"结果：有问题（共检查 {len(PAGES)} 个页面）")
        return 1
    print(f"结果：{len(PAGES)} 个页面全部通过 ✓")
    return 0


def _check_page(PAGE: Path) -> bool:
    """检查一个页面。返回 True 表示有问题。"""
    print(f"\n{'=' * 60}")
    print(f"{PAGE.relative_to(ROOT)}")
    print("=" * 60)
    html = PAGE.read_text(encoding="utf-8")

    m = re.search(r"<script>(.*?)</script>", html, re.S)
    if not m:
        print("  ✗ 页面里没有 <script> 块")
        return True
    js = m.group(1)

    failed = False

    print("=== JS 括号 ===")
    probs = check_js(js)
    if probs:
        failed = True
        for p in probs[:12]:
            print("  " + p)
    else:
        print("  平衡 ✓")

    print("=== HTML 结构 ===")
    hc = _HTMLCheck()
    hc.feed(html)
    if hc.problems or hc.stack:
        failed = True
        for p in hc.problems[:8]:
            print("  " + p)
        if hc.stack:
            print("  未闭合标签: " + ", ".join(f"<{tag}>(第 {ln} 行)" for tag, ln in hc.stack))
    else:
        print("  标签配对 ✓")

    dupes = sorted({x for x in hc.ids if hc.ids.count(x) > 1})
    print("=== id 唯一性 ===")
    print("  重复 id: " + (", ".join(dupes) if dupes else "无 ✓"))
    if dupes:
        failed = True

    # onclick 里引用的函数是否都定义了
    print("=== inline 事件处理函数 ===")
    defined = set(re.findall(r"function\s+(\w+)", js))
    defined |= set(re.findall(r"(?:const|let|var)\s+(\w+)\s*=", js))
    missing = sorted({f for f in hc.funcs if f not in defined and f not in
                      {"return", "if", "confirm", "alert"}})
    if missing:
        failed = True
        print("  未定义: " + ", ".join(missing))
    else:
        print(f"  全部已定义 ✓（引用 {len(set(hc.funcs))} 个）")

    print()
    print(f"页面大小 {len(html):,} 字符，JS {len(js):,} 字符")
    return failed


if __name__ == "__main__":
    raise SystemExit(main())

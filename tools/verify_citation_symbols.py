"""引用的符号级核对 —— **实验性，已知会误报，不要当成门禁**。

## 结论先说：这个判据不成立（本工具是失败的）

我写它的动机是真的：`verify_docs_vs_code.py` 只查"指向空行 / 越界"，
抓不住**语义错位**的引用。最典型的例子（人工核对发现的）：

    文档：`analyst` 依赖 `engineer`（`workflows.py:107`）
    实际：第 107 行是空行；真正的 `depends_on=["engineer"]` 在**第 346 行**

差 239 行。这类引用通过所有现有检查，却把读者引到完全无关的地方。

## 为什么这个判据不成立

想用"引用上下文里的符号有没有出现在被引用的文件里"来判，试了三轮：

| 版本 | 判据 | 报出 | 实际 |
|---|---|---|---|
| v1 | 符号出现在指向那一行 | 145 条 | 绝大多数是"指向函数内部的某行"，误报 |
| v2 | 符号出现在 ±3 行窗口 | 143 条 | 同上，收窄窗口没用 |
| v3 | 符号在**整个文件**里都不存在 | 12 条 | 拆限定名后降到 12 |
| v4 | v3 + 跳过范围引用 / 外部路径 | 5 条 | 人工核对**这 5 条里有 2 条是误报** |

v4 剩下的 5 条里，人工核对的结果：

* `02_Architecture.md:40` → `planning_control.py:713` —— **对**。
  文档说"`plan.json` 全仓只有写入没有读取"，713 行正是那句写 `plan.json`。
  我的工具把"`Files.create` 每次运行删除 `events.jsonl`"也算进了这一行的符号，
  而那句话其实归**下一行**的 `state.py:88-97` 管。
* `02_Architecture.md:231` → `state.py:294` —— **对**。294 行正是
  "缺失时回退 `input.md`"。
* `02_Architecture.md:151` → `planner.py:191` —— **对**（那是 Mermaid 图里
  指向 Planner 实现的链接）。
* `tools/verify_agents.py:6` —— 路径解析错了（同时存在 `tools/verify_agents.py`
  与 `researchflow/agents/__init__.py` 里的 `BUILDERS`）。
* `runtime.py:143` —— 指向 `"estimated": True,`，而文档 M5b 指标说的就是它。**对**。

也就是说**没有一条是真问题**。误报的根因是"这一行在讲什么"和"这一行的
上下文里出现了哪些词"根本不是一回事 —— 后者是前者的噪声。

## 所以怎么处理

按本仓库自己的规矩：**一个不可靠的检查必须被标出来，或者删掉。**
留着它并写进 CI，只会训练人忽略它的输出（这正是 D29 的教训）。

因此：

* 本文件**保留**，作为"这条路走不通"的证据，不接入 `tools/tasks.py`。
* 真正可用的行号检查是 `verify_docs_vs_code.py`（查空行/越界，已修到只剩
  2 处无法解析的外部路径），加上 `anchors.py`（符号级锚点自校验）。
* 语义错位的引用**只能人工抽查**。本次抽到的 `workflows.py:107` 已经人工修了；
  有没有别的，**未知**（如实记在 `IMPLEMENTATION_STATUS.md`）。

## 用法（建议只看 --verbose 的输出，别当判据）

    python _dsh_workspace/verify_citation_symbols.py --verbose
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
sys.stdout.reconfigure(encoding="utf-8")

CITE = re.compile(
    r"([A-Za-z0-9_.\u4e00-\u9fff]+(?:[/\\][A-Za-z0-9_.\u4e00-\u9fff]+)*\.py):(\d+)"
)
SEARCH_ROOTS = ("researchflow", "denario", "tests", "tools")

#: 这些路径指向**仓库之外**的东西（虚拟环境、被 gitignore 的调试脚本），
#: 本工具解析不了，跳过而不是报成问题。
#:
#: `10_Limitations.md` 引用 `.venv-upstream/Lib/site-packages/cmbagent/base_agent.py`
#: 是**故意**的 —— 那条限制说的就是"上游 cmbagent 在另一个环境里"。
#: 把它报成"路径解析不了"是工具的无知，不是文档的错。
EXTERNAL_MARKERS = (
    ".venv-upstream", "site-packages", "_dbg_", "vendor/",
)

BACKTICK = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]{2,})`")
CALLNAME = re.compile(r"`?([A-Za-z_][A-Za-z0-9_]{2,})\(")
DOTTED = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*)`")

#: 太通用的词命中与否说明不了什么
STOPWORDS = {
    "self", "cls", "dict", "list", "str", "int", "float", "bool", "none", "true",
    "false", "json", "path", "text", "value", "line", "node", "plan", "step",
    "name", "kind", "type", "data", "keys", "items", "args", "kwargs", "file",
    "input", "output", "status", "error", "result", "context", "store", "note",
    "md", "py", "html", "the", "and", "for", "with", "value".replace("value", "run"),
}


def resolve(raw: str) -> Path | None:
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


def symbols_in(text: str) -> set[str]:
    """抽出上下文里的"可核对符号"。

    ## 为什么要拆限定名

    文档写的是 ``RunLimits.max_code_failures``，而代码里是
    ``max_code_failures: int = 3`` —— 把整串拿去做子串匹配必然找不到，
    于是报出一堆误报。第一版就是这么错的。

    所以 ``A.B`` 拆成 ``A`` 与 ``B``，**任一部分命中就算命中**。
    代价是判据变松（``Budget.PRICES`` 只要文件里有 ``PRICES`` 就通过），
    但这是宁可漏报的选择：**误报会让人不再看这份报告**。
    """
    raw: set[str] = set()
    for pat in (BACKTICK, DOTTED, CALLNAME):
        for m in pat.finditer(text):
            raw.add(m.group(1))
    out: set[str] = set()
    for s in raw:
        for part in s.split("."):
            part = part.strip()
            if len(part) >= 4 and part.lower() not in STOPWORDS:
                out.add(part)
    return out


def main() -> int:
    verbose = "--verbose" in sys.argv
    bad: list[tuple[str, int, str, int, list[str]]] = []
    n_checked = 0

    for doc in sorted(DOCS.glob("*.md")):
        lines = doc.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            for m in CITE.finditer(line):
                raw_path = m.group(1)
                if any(k in raw_path for k in EXTERNAL_MARKERS):
                    continue
                src = resolve(raw_path)
                if src is None:
                    continue
                n = int(m.group(2))
                # 范围引用的**起点**：作者的意思是"从这一行开始看"，
                # 起点常常是空行或注释行，属于写法差异不是错误 → 跳过
                if line[m.end(2):m.end(2) + 1] == "-":
                    continue
                sl = src.read_text(encoding="utf-8", errors="replace").splitlines()
                if n < 1 or n > len(sl):
                    continue
                # 上下文 = 本行 + 上一行非空行（作者常先说结论再给引用）
                ctx = line
                if i > 0 and lines[i - 1].strip():
                    ctx = lines[i - 1] + " " + ctx
                syms = symbols_in(ctx)
                if not syms:
                    continue
                n_checked += 1
                body = "\n".join(sl)
                absent = sorted(s for s in syms if s not in body)
                # 只报"**所有**提到的符号都不在这个文件里"——
                # 只要有一个在，就说明引用大体上是对的，不报
                if len(absent) == len(syms):
                    bad.append(
                        (doc.name, i + 1, src.relative_to(ROOT).as_posix(), n, sorted(syms))
                    )

    print("=" * 78)
    print("引用的符号级核对（实验性 —— 已知会误报，别当判据）")
    print("=" * 78)
    print(f"  可核对的单行引用：{n_checked} 条")

    if not bad:
        print("  ✓ 每条引用提到的符号，都至少有一个出现在被引用的文件里")
        return 0

    print(f"  ? {len(bad)} 条：上下文提到的符号在被引用的文件里一个都没找到")
    print("    —— 人工核对过 5 条，**没有一条是真问题**。默认当噪声看。\n")
    for docname, dline, rel, n, syms in bad:
        print(f"  {docname}:{dline}  →  {rel}:{n}")
        print(f"      提到的符号（文件里都没有）: {', '.join(syms[:8])}")
        if verbose:
            sl = (ROOT / rel).read_text(encoding="utf-8", errors="replace").splitlines()
            print(f"      第 {n} 行实际内容: {sl[n - 1].strip()[:88]!r}")

    print("\n  判据的毛病：'这一行在讲什么'与'这一行的上下文里出现了哪些词'")
    print("  不是一回事，后者是前者的噪声。所以本工具不接入 CI，只作参考。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""核对 `docs/` 里的 `文件:行号` 引用是否还有效。

## 为什么需要它

`researchflow/` 在文档编写期间被并行改写（`engine.py` 1311 → 1329 → 1339 → 1538 行，
`core/types.py` 472 → 499 → 569 行，`orchestrator/workflows.py` 198 → 250 → 512 行，
默认工作流把 Researcher 拆成 idea / methods 两个节点）。
**任何写死在文档里的行号都会过期，而且过期不会以任何方式通知任何人** ——
代码照跑、测试照过。

## 它做什么

逐条检查 `docs/*.md` 里的 `文件:行号`，报出三类：

* `[空行]` —— 引用的那一行是空的
* `[越界]` —— 行号超出文件长度
* `[路径解析不了]` —— 指到了仓库外，或文件名根本不存在

**有真问题就以退出码 1 结束**（空行 / 越界的数量 > 0）。

## 它查不到什么（重要）

**语义错位它查不出来。** 比如文档说"`analyst` 依赖 `engineer`"，
却指向 `methods` 的定义行 —— 那一行既有内容又不越界，检查看不出问题。
要判"行号指向的符号是不是文档说的那个"，需要理解自然语言；
试过四轮自动判据都不成立（见 `tools/verify_citation_symbols.py` 的文件头）。
所以行号引用的完整性**只是部分受检**。

## 有意保留的"解析不了"

有少数引用指向仓库外的文件或历史记录里的文件名，属于正常。
它们列在 `UNRESOLVABLE_OK` 里，**并且写明原因** ——
这样"为什么这个可以不修"是可审阅的，而不是一句"已知问题"。

用法::

    python tools/verify_docs_vs_code.py            # 检查引用
    python tools/verify_docs_vs_code.py --struct   # 只看工作流结构
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DOCS = ROOT / "docs"
CITE = re.compile(
    r"([A-Za-z0-9_.\u4e00-\u9fff]+(?:[/\\][A-Za-z0-9_.\u4e00-\u9fff]+)*\.py):(\d+)"
)

#: 允许"路径解析不了"的引用。每条都要写明为什么不必修。
#:
#: **不要往这里加"反正也没人看"的东西** —— 这个白名单是"哪些异常是预期的"
#: 的唯一记录点，一旦变成垃圾桶，整项检查就失去意义。
UNRESOLVABLE_OK: dict[str, str] = {
    # 注意：键必须与文档里**字面写出来的**路径完全一致。
    # 第一版写成 "cmbagent/base_agent.py"，而文档里写的是
    # "packages/cmbagent/base_agent.py" —— 对不上，于是白名单
    # 被当成"失效条目"报了出来。这个对账机制起了作用。
    "packages/cmbagent/base_agent.py": (
        ".venv-upstream/ 下第三方依赖（cmbagent）的内部路径，不在本仓源码树内。"
        "行号已人工核对：set_assistant_agent 在 :171。"
    ),
    # 说明：完整仓库的白名单里还有一条 ``tools/_dbg_researcher.py``，
    # 它指向 docs/11_Contribution_Report.md 与 docs/_verification_baseline.md。
    # 本目录是**产品交付子集**，未包含这两份历史记录文档，
    # 因此那条白名单在这里会报「已失效」。
    #
    # 删掉而不是保留：白名单条目失效就必须报出来，
    # 否则它会慢慢长成垃圾桶 —— 这是这个机制的设计意图。
}

SEARCH_ROOTS = ("researchflow", "denario", "tests", "tools")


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


def show_structure() -> None:
    print("=" * 92)
    print("  默认工作流 default_research_workflow() 的真实节点")
    print("=" * 92)
    try:
        from researchflow.orchestrator.workflows import (
            default_research_workflow,
            single_agent_baseline_workflow,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"  导入失败: {type(exc).__name__}: {exc}")
        return

    for label, fn in (
        ("default_research_workflow()", default_research_workflow),
        ("single_agent_baseline_workflow()", single_agent_baseline_workflow),
    ):
        plan = fn()
        print(f"\n  {label}")
        print(f"    节点数 = {len(plan.nodes)}；返工规则数 = {len(plan.feedback)}")
        print(f"    {'id':<14}{'kind':<16}{'agent_id':<12}{'depends_on':<22}payload")
        for n in plan.nodes:
            print(
                f"    {n.id:<14}{n.kind:<16}{(n.agent_id or '-'):<12}"
                f"{','.join(n.depends_on) or '-':<22}{n.payload or '-'}"
            )
        used = sorted({n.agent_id for n in plan.nodes if n.agent_id})
        print(f"    覆盖 agent: {used}")
        if plan.feedback:
            for f in plan.feedback:
                print(
                    f"    feedback: {f.from_node} → {f.to_node} "
                    f"max_iterations={f.max_iterations} on={f.on_verdicts}"
                )
        else:
            print("    feedback: （无）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--struct", action="store_true", help="只打印工作流结构")
    a = ap.parse_args()

    show_structure()
    if a.struct:
        return 0

    print()
    print("=" * 92)
    print("  docs/ 里的行号引用体检")
    print("=" * 92)

    if not DOCS.is_dir():
        print("  找不到 docs/")
        return 1

    total = 0
    problems = 0
    per_file: dict[str, list[int]] = {}
    #: 本次实际遇到的"解析不了"的**出现次数**，按字面路径计数
    #: （必须计次不能去重：同一个文件可能被引用多次，
    #   上一版用去重集合的个数去抵扣，凭空多报了 2 处"空行/越界"。）
    unresolved_seen: set[str] = set()
    unresolved_hits: dict[str, int] = {}
    for doc in sorted(DOCS.glob("*.md")):
        text = doc.read_text(encoding="utf-8")
        doc_lines = text.splitlines()
        for m in CITE.finditer(text):
            raw, ln = m.group(1), int(m.group(2))
            path = resolve(raw)
            total += 1
            if path is None:
                problems += 1
                unresolved_hits[raw] = unresolved_hits.get(raw, 0) + 1
                unresolved_seen.add(raw)
                print(f"  [路径解析不了] {doc.name}: {raw}:{ln}")
                continue
            src = path.read_text(encoding="utf-8", errors="replace").splitlines()
            rel = path.relative_to(ROOT).as_posix()
            per_file.setdefault(rel, []).append(ln)
            here = src[ln - 1].strip() if 1 <= ln <= len(src) else None
            where = next(
                (i for i, line in enumerate(doc_lines, 1) if f"{raw}:{ln}" in line), "?"
            )
            if here is None:
                problems += 1
                print(f"  [越界] {doc.name}:{where} {rel}:{ln}（文件仅 {len(src)} 行）")
            elif not here:
                problems += 1
                print(f"  [空行] {doc.name}:{where} {rel}:{ln}")

    print()
    print(f"  共 {total} 处 `.py:行号` 引用；指向空行/越界/无法解析的 {problems} 处")
    print()
    print("  各文件被引用的行号（交叉核对时看这个）：")
    for rel in sorted(per_file):
        n = len(per_file[rel])
        print(f"    {rel}  ← {n} 处")

    # ---- 退出码 ----------------------------------------------------------
    #
    # 这里曾经**无条件 return 0** —— 也就是说它统计了一堆问题，
    # 却从不以失败退出。接进 CI 就是一个永远绿的检查：
    # 报告写着"7 处问题"，CI 显示 ✓。
    #
    # **一个不可能变红的检查等于没有检查**，而且比没有更糟 ——
    # 它会让人以为这件事被守住了。
    #
    # 但也不能简单地"有问题就红"：有 3 处是**有意保留**的
    # （`.venv-upstream` 里的第三方文件、以及一个历史记录里提过的
    #  从未存在的文件名）。所以分两类：
    #   * UNRESOLVABLE_OK —— 允许解析不了，但**数量对不上要报**
    #   * 空行 / 越界     —— 一律算失败
    # 空行/越界 = 总问题数 − 白名单内的"解析不了"**出现次数**
    # （第一版用去重后的文件名个数去减，导致 3 次出现的同一个文件
    #   只被扣掉 1 次，凭空多报 2 处"空行/越界"。）
    ok_hits = sum(n for raw, n in unresolved_hits.items() if raw in UNRESOLVABLE_OK)
    bad = problems - ok_hits
    stale_allow = sorted(set(UNRESOLVABLE_OK) - set(unresolved_seen))
    unresolved_bad = sorted(r for r in unresolved_seen if r not in UNRESOLVABLE_OK)

    if bad == 0 and not stale_allow and not unresolved_bad:
        print()
        print(f"  ✓ 没有需要处理的引用（{ok_hits} 处“解析不了”已在白名单内，各有原因）")
        return 0

    print()
    print(f"  ✗ 有 {bad + len(unresolved_bad)} 处需要处理：")
    for r in unresolved_bad:
        print(f"      路径解析不了（且不在白名单）：{r}")
    if bad:
        print(f"      空行 / 越界：{bad} 处")
    print("    空行/越界 → 用 tools/fix_known_citations.py 改到真实定义行。")
    print("    路径解析不了 → 若确实是仓库外文件，加进本脚本 UNRESOLVABLE_OK 并写明原因。")
    if stale_allow:
        print(f"  ✗ 白名单里有 {len(stale_allow)} 条已经用不上了（文档改过了，请删掉）：")
        for r in stale_allow:
            print(f"      {r}")
        print("    白名单条目失效**必须报出来** —— 否则它会慢慢长成垃圾桶，")
        print("    而垃圾桶会让整项检查失去意义。")
    return 1


if __name__ == "__main__":
    sys.exit(main())

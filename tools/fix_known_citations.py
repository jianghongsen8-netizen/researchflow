"""把 docs/ 里若干**已知指错**的行号引用改成真实定义行。

## 与 `repair_line_citations.py` 的区别（重要）

`repair_line_citations.py` 的规则是"指向空行 → 移到下一个有内容的行"。
**这条规则在这里是错的**，实测证据：

* `01_PRD.md` 引用 `workflows.py:35` 是想指 `default_research_workflow()`，
  而 `:35` 在改动前就是 `ORDERING_CONSTRAINTS` 的注释 —— **本来就指错了**。
  移到 `:36` 只会指到另一处注释，把错误藏起来。
* 同类还有 `engine.py:504-515` 说 `_await_approval`，而 504 是空行、
  真实定义在 505，且原引用在改动前也是错的。

所以本脚本**逐个硬编码**正确目标，不做启发式猜测。
每一条都在下面注明"文档说的是哪个符号"与"该符号的真实定义行"。

## 为什么需要它

这类错误是**静默**的：改了代码行号整体位移，编译器、测试、门禁都不管，
而文档读起来一切正常。它是"文档承诺核对过、实际没有"的典型形态。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

#: (文档, 旧引用, 新引用, 文档说的是哪个符号 → 真实定义行)
FIXES: tuple[tuple[str, str, str, str], ...] = (
    # --- workflows.py ---
    # 三处都把 default_research_workflow() 指到了 :35（ORDERING_CONSTRAINTS 的注释）
    ("01_PRD.md",
     "researchflow/orchestrator/workflows.py:35",
     "researchflow/orchestrator/workflows.py:286",
     "default_research_workflow() → 第 286 行 def"),
    ("02_Architecture.md",
     "researchflow/orchestrator/workflows.py:35",
     "researchflow/orchestrator/workflows.py:286",
     "default_research_workflow() → 第 286 行 def"),
    ("05_Evaluation_Plan.md",
     "researchflow/orchestrator/workflows.py:35",
     "researchflow/orchestrator/workflows.py:286",
     "default_research_workflow() → 第 286 行 def"),
    # 这一处要的是"返工规则定义在哪"。规则本体在第 422 行
    # （FeedbackRule(...) 构造在 default_research_workflow 的返回值里，
    #  而 :130 是 ordering_constraints_text 的 def —— 两者都不对）
    ("05_Evaluation_Plan.md",
     "workflows.py:132",
     "workflows.py:422",
     "FeedbackRule(reviewer → analyst) → 第 422 行构造"),
    # --- engine.py ---
    ("02_Architecture.md",
     "engine.py:777",
     "engine.py:773",
     "_mark_planning_done() → 第 773 行 def"),
    ("02_Architecture.md",
     "engine.py:414",
     "engine.py:415",
     "_set_step() → 第 415 行 def（:414 是空行）"),
    ("03_Agent_Design.md",
     "engine.py:1164",
     "engine.py:1146",
     "_sync_review_verdicts() → 第 1146 行 def"),
    ("05_Evaluation_Plan.md",
     "researchflow/orchestrator/engine.py:277",
     "researchflow/orchestrator/engine.py:301",
     "RunResult 类 → 第 301 行 class（原文写 :277-308，可读作 277 起）"),
    ("05_Evaluation_Plan.md",
     "engine.py:504",
     "engine.py:505",
     "_await_approval() → 第 505 行 def（:504 是空行）"),
    ("05_Evaluation_Plan.md",
     "engine.py:286",
     "engine.py:287",
     "resolve_condition() → 第 287 行 def（:286 是空行）"),
    # --- 下面三处写法不同（写的是裸文件名，或夹在 Mermaid 里），单独列出 ---
    ("02_Architecture.md",
     "workflows.py:35<br/>",
     "workflows.py:286<br/>",
     "Mermaid 节点里的 default_research_workflow() → 第 286 行 def"),
    ("05_Evaluation_Plan.md",
     "workflows.py:35`）",
     "workflows.py:286`）",
     "组 A 工作流的 default_research_workflow() → 第 286 行 def"),
    ("05_Evaluation_Plan.md",
     "engine.py:277-291",
     "engine.py:301-315",
     "RunResult 类 → 第 301 行 class 起（原文 277-291 整体错位）"),
)


def main() -> int:
    apply = "--apply" in sys.argv
    mode = "**写盘**" if apply else "预演（不写盘）"
    print("=" * 78)
    print(f"修正已知指错的行号引用 —— {mode}")
    print("=" * 78)

    changed = 0
    for docname, old, new, why in FIXES:
        p = ROOT / "docs" / docname
        if not p.is_file():
            print(f"  ✗ 找不到 {docname}")
            continue
        text = p.read_text(encoding="utf-8")
        n = text.count(old)
        if n == 0:
            print(f"  · {docname}: 已无 {old}（可能已修）")
            continue
        print(f"  {docname}: {old} → {new}")
        print(f"      {why}    （出现 {n} 次）")
        if apply:
            text = text.replace(old, new)
            p.write_text(text, encoding="utf-8")
        changed += n

    print()
    print(f"  共 {changed} 处")
    if not apply:
        print("\n  这是预演。加 --apply 真的修改。")
        print("  改完必须跑 tools/verify_docs_vs_code.py 确认归零。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

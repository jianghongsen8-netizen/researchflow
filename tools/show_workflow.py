"""打印工作流的**真实**结构：节点、依赖、条件、返工规则。

## 为什么要有这个工具

`docs/12_Agent_Pattern.md` 里有一张架构图。图是**手画的**，
而代码会变 —— 图和代码一旦不一致，图就从"帮助理解"变成"误导"。

所以把图里的每一条结构都变成可复算的输出：跑一下这个脚本，
把打印结果和图对照。对不上就是图过期了。

## 为什么不用 `dot` / `graphviz` 自动出图

因为自动出图会把**语义**（哪个是条件、返工走哪条通道）丢掉，
而这张图的价值恰恰在语义。宁可手画 + 用这个工具核对。

用法：
    python tools/show_workflow.py                    # 默认模板
    python tools/show_workflow.py --all              # 所有预置工作流
    python tools/show_workflow.py --mermaid          # 直接输出 Mermaid 源码
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")


def _wf_builders() -> list[tuple[str, object]]:
    import researchflow.orchestrator.workflows as W
    out = []
    for name in dir(W):
        if not name.startswith("_") and callable(getattr(W, name)):
            fn = getattr(W, name)
            if name.endswith("_workflow") or name.startswith("build"):
                try:
                    if getattr(fn, "__module__", "") == W.__name__:
                        out.append((name, fn))
                except Exception:  # noqa: BLE001
                    # 拿不到 __module__ 就跳过这个候选：它多半是 import 进来的
                    # 别的模块的东西，不是本模块的工作流构造器。
                    continue
    return out


def dump(plan, *, mermaid: bool = False) -> None:
    if mermaid:
        print("flowchart TB")
        for n in plan.nodes:
            label = n.agent_id or n.kind
            shape = f'{{"{n.id}<br/>{label}"}}' if n.kind == "condition" else f'["{n.id}<br/>{label}"]'
            print(f"    {n.id}{shape}")
        for n in plan.nodes:
            for dep in n.depends_on:
                print(f"    {dep} --> {n.id}")
        for r in plan.feedback:
            print(f"    {r.from_node} ==>|{r.on_verdicts} ≤{r.max_iterations}| {r.to_node}")
        return

    print(f"  工作流      : {getattr(plan, 'name', '(无名字)')}")
    print(f"  source      : {plan.source}    （planner = LLM 出的；template = 回退模板）")
    print(f"  节点数      : {len(plan.nodes)}")
    print()
    print(f"  {'id':<20} {'kind':<11} {'agent':<12} depends_on")
    print("  " + "-" * 72)
    for n in plan.nodes:
        cond = ""
        if n.kind == "condition":
            cond = f"   ← 条件: {getattr(n, 'condition', '?')}"
        print(f"  {n.id:<20} {n.kind:<11} {str(n.agent_id or '-'):<12} {n.depends_on}{cond}")

    print()
    if not plan.feedback:
        print("  返工规则    : （无）")
    else:
        print("  返工规则（**不进 depends_on**，否则会造出依赖环）:")
        for r in plan.feedback:
            print(f"    {r.from_node} → {r.to_node}"
                  f"   触发={list(r.on_verdicts)}   上限={r.max_iterations} 次")

    # 条件节点的级联跳过关系：条件为假时，下游哪些会被连带跳过
    conds = [n for n in plan.nodes if n.kind == "condition"]
    if conds:
        print()
        print("  条件节点为假时的实际影响：")
        import researchflow.core.dag as dag
        inert: list[str] = []
        for c in conds:
            down = dag.downstream_of(plan, c.id)
            if down:
                print(f"    {c.id} 为假 → 级联跳过 {down}")
            else:
                inert.append(c.id)
                print(f"    {c.id} 为假 → 级联跳过 （无下游）  ← 不控制任何节点")
        if inert:
            print()
            print(f"  ⚠ {', '.join(inert)} 是**不生效**的条件节点（已知缺口 D39）。")
            print("    它求值为假（甚至可能恒为真）时不跳过任何节点，")
            print("    因此『条件路由』这件事实际只由 needs_code 承担。")
            print("    详见 researchflow/orchestrator/workflows.py 开头一节。")


def main() -> int:
    args = sys.argv[1:]
    mermaid = "--mermaid" in args

    from researchflow.orchestrator.workflows import default_research_workflow

    print("=" * 78)
    print("工作流真实结构（从代码读出来的，不是画出来的）")
    print("=" * 78)

    plan = default_research_workflow()
    dump(plan, mermaid=mermaid)

    if "--all" in args:
        for name, fn in _wf_builders():
            if name == "default_research_workflow":
                continue
            try:
                p = fn()
            except Exception as exc:  # noqa: BLE001
                print(f"\n  （{name} 调用失败: {exc}）")
                continue
            if not hasattr(p, "nodes"):
                continue
            print("\n" + "=" * 78)
            print(f"另一个工作流：{name}")
            print("=" * 78)
            dump(p, mermaid=mermaid)

    print()
    print("  对照 docs/12_Agent_Pattern.md 的架构图：结构应与上面一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

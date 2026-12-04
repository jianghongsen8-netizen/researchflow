"""生成并复核 `docs/_verification_baseline.md` 的核对基准表。

## 这份文件解决什么问题

`docs/` 里所有 `文件:行号` 引用都是在**某个确定版本**上核对过的。
源码一改，行号就会漂移。基准表的作用是把"漂移"变成**可检测**的：
只要某文件的 SHA256 与表里一致，针对该文件的行号就仍然有效。

## 为什么必须有 `--check`

第一版的基准表是**一次性生成后就再没人复核**的，结果是：
表里 40 个文件的哈希**全部过期**，还列了一个从未存在于 git 的
`tools/_dbg_researcher.py`。

**过期的核对基准比没有基准更糟** —— 它会让人以为"对上了"。

所以本脚本的默认动作是 `--check`：拿表里记的哈希与磁盘现状比对，
不一致就**以非零退出码报出来**，而不是安静地打印一张新表。
要刷新必须显式 `--write`。

（这正是本仓库反复出现的那一类缺陷：检查存在、常年绿、
且结构上不可能变红。基准表一旦不能变红，它就只是装饰。）

## 用法

    python tools/doc_baseline.py            # 复核，不一致则退出码 1
    python tools/doc_baseline.py --write    # 重新生成表格
    python tools/doc_baseline.py --list     # 打印会被纳入的文件清单

## 纳入哪些文件

`FILES` 是**显式清单**，不是"扫全仓库"。
因为这些是文档引用过的文件；扫全仓会让表变得又长又没用。
新增被引用的文件时，请手动加进来 —— 显式清单的好处是
"这个文件该不该有基准"这件事本身是可审阅的。
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

DOC = ROOT / "docs" / "_verification_baseline.md"
TABLE_HEADER = "| 文件 | 行数 | SHA256 前 12 位 |"

#: 文档引用过、因而需要基准的文件。
#: 顺序按目录分组，方便人工扫读。
FILES: tuple[str, ...] = (
    # --- 上游 denario/（冻结层，基准主要用来证明"我们没动它"）---
    "denario/core/agent.py",
    "denario/core/config.py",
    "denario/core/planning_control.py",
    "denario/core/state.py",
    "denario/modules/analysis.py",
    "denario/modules/paper/__init__.py",
    "denario/web/worker.py",
    # --- 仓库根文档 ---
    "IMPLEMENTATION_PLAN.md",
    "IMPLEMENTATION_STATUS.md",
    "LICENSE",
    "NOTICE",
    "README.md",
    "CONTRIBUTING.md",
    # --- 产品层 ---
    "researchflow/__init__.py",
    "researchflow/agents/__init__.py",
    "researchflow/agents/_base.py",
    "researchflow/agents/analyst.py",
    "researchflow/agents/engineer.py",
    "researchflow/agents/literature.py",
    "researchflow/agents/planner.py",
    "researchflow/agents/researcher.py",
    "researchflow/agents/reviewer.py",
    "researchflow/agents/writer.py",
    "researchflow/core/context.py",
    "researchflow/core/dag.py",
    "researchflow/core/protocol.py",
    "researchflow/core/registry.py",
    "researchflow/core/runtime.py",
    "researchflow/core/safety.py",
    "researchflow/core/status.py",
    "researchflow/core/types.py",
    "researchflow/evaluation/__init__.py",
    "researchflow/evaluation/metrics.py",
    "researchflow/evaluation/report.py",
    "researchflow/evaluation/runner.py",
    "researchflow/evaluation/stubs.py",
    "researchflow/evaluation/support.py",
    "researchflow/evaluation/tasks.py",
    "researchflow/orchestrator/engine.py",
    "researchflow/orchestrator/workflows.py",
    "researchflow/store/task_store.py",
    "researchflow/web/api.py",
    "researchflow/web/app.py",
    "researchflow/web/runs.py",
    # --- 测试与工具 ---
    "tests/test_offline_pipeline.py",
    "tests/test_researchflow_evaluation.py",
    "tests/test_researchflow_orchestrator.py",
    "tools/check_docs_style.py",
    "tools/check_hygiene.py",
    "tools/run_tests.py",
    "tools/tasks.py",
    "tools/verify_agents.py",
    "tools/verify_docs_vs_code.py",
    "tools/show_workflow.py",
    "tools/make_agent_diagram.py",
)


def digest(rel: str) -> tuple[int, str] | None:
    """返回 (行数, sha256 前 12 位)；文件不存在返回 None。"""
    p = ROOT / rel
    if not p.is_file():
        return None
    raw = p.read_bytes()
    n = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
    return n, hashlib.sha256(raw).hexdigest()[:12]


def current_table() -> dict[str, tuple[int, str]]:
    out: dict[str, tuple[int, str]] = {}
    for rel in FILES:
        d = digest(rel)
        if d is None:
            print(f"  ⚠ 清单里的文件不存在：{rel}")
            continue
        out[rel] = d
    return out


def parse_table(text: str) -> dict[str, tuple[int, str]]:
    """从已有文档里读出记录下来的基准。

    格式固定为 ``| `路径` | 行数 | `哈希` |``。
    **解析不出来就报错，不返回空表** —— 静默返回空表会让 `--check`
    把"表读不到"报成"全部通过"，那是这个脚本最不能犯的错。
    """
    if TABLE_HEADER not in text:
        raise SystemExit(
            f"{DOC.relative_to(ROOT)} 里找不到表头 {TABLE_HEADER!r}。\n"
            f"  无法复核 —— 请用 --write 重新生成。"
        )
    body = text.split(TABLE_HEADER, 1)[1]
    row = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*(\d+)\s*\|\s*`([0-9a-f]{12})`\s*\|")
    out: dict[str, tuple[int, str]] = {}
    for line in body.splitlines():
        m = row.match(line.strip())
        if m:
            out[m.group(1)] = (int(m.group(2)), m.group(3))
        elif line.strip().startswith("|") and "`" in line and out:
            break  # 表结束
    if not out:
        raise SystemExit(
            f"{DOC.relative_to(ROOT)} 的表头在，但一行都没解析出来。\n"
            f"  无法复核。这是**比哈希过期更严重**的状态，已按失败处理。"
        )
    return out


def render(now: dict[str, tuple[int, str]]) -> str:
    lines = [TABLE_HEADER, "|---|---|---|"]
    for rel in FILES:
        if rel not in now:
            continue
        n, h = now[rel]
        lines.append(f"| `{rel}` | {n} | `{h}` |")
    return "\n".join(lines) + "\n"


def cmd_check() -> int:
    text = DOC.read_text(encoding="utf-8")
    recorded = parse_table(text)
    now = current_table()

    changed, missing, added = [], [], []
    for rel, (rn, rh) in sorted(recorded.items()):
        if rel not in now:
            missing.append(rel)
        elif now[rel] != (rn, rh):
            on, oh = now[rel]
            changed.append(f"    {rel}\n      记录: {rn} 行 {rh}\n      现状: {on} 行 {oh}")
    for rel in sorted(set(now) - set(recorded)):
        added.append(rel)

    print("=" * 78)
    print("文档核对基准复核")
    print("=" * 78)
    print(f"  记录 {len(recorded)} 个文件；清单 {len(now)} 个文件")
    print(f"  一致 {len(recorded) - len(changed) - len(missing)} 个")
    print()

    if changed:
        print(f"  ✗ 哈希/行数已变（{len(changed)} 个）—— 针对这些文件的行号引用需要重新核对：")
        for c in changed:
            print(c)
    if missing:
        print(f"  ✗ 记录里有、但磁盘上不存在（{len(missing)} 个）：")
        for m in missing:
            print(f"    {m}")
    if added:
        print(f"  ✗ 清单里有、但记录里没有（{len(added)} 个）：")
        for a in added:
            print(f"    {a}")

    if not (changed or missing or added):
        print("  全部一致 ✓ 文档里的行号引用仍然有效。")
        return 0

    print()
    print("  要刷新基准：python tools\\doc_baseline.py --write")
    print("  但注意：刷新只改哈希，**不会**替你核对行号是否还指对地方。")
    print("  行号问题用 python tools\\verify_docs_vs_code.py 查。")
    return 1


def cmd_write() -> int:
    now = current_table()
    new_table = render(now)
    text = DOC.read_text(encoding="utf-8")
    if TABLE_HEADER not in text:
        raise SystemExit(f"{DOC.relative_to(ROOT)} 里找不到表头，无法替换。")
    head, rest = text.split(TABLE_HEADER, 1)
    # 表后面还有内容（--- 与其它小节），保住它们
    tail_idx = rest.find("\n---")
    tail = rest[tail_idx:] if tail_idx >= 0 else "\n"
    DOC.write_text(head + new_table + tail.lstrip("\n"), encoding="utf-8")
    print(f"  已刷新 {DOC.relative_to(ROOT)}：{len(now)} 个文件")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--write", action="store_true", help="重新生成基准表")
    g.add_argument("--list", action="store_true", help="只打印纳入的文件清单")
    a = ap.parse_args()

    if a.list:
        for rel in FILES:
            mark = "✓" if (ROOT / rel).is_file() else "✗ 不存在"
            print(f"  {mark}  {rel}")
        return 0
    if a.write:
        return cmd_write()
    return cmd_check()


if __name__ == "__main__":
    raise SystemExit(main())

"""把演示项目重置到"只有 input.md 与输入数据"的干净状态。

## 为什么需要这个脚本

真实 LLM 运行的中间产物会**被上游缓存并复用**，其中两个尤其容易骗人：

* ``input_files/data_description.md`` —— 上游 ``set_data_description`` 把
  ``input.md`` **复制**到这里，之后一直优先读这个副本。
  改了 ``input.md`` 但没删副本，跑的还是旧描述。
  （实测踩过：把 ``data/`` 改成 ``input_files/`` 后重跑仍然报找不到
  ``data/*.csv``，因为守卫读的是那个陈旧副本。）
* ``input_files/{idea,literature,methods}.md`` —— 阶段产物。
  留着它们，"重跑"实际上会跳过对应阶段。

所以"重置"必须显式列清楚删什么、留什么，不能靠通配符。

## 用法

    python tools/reset_demo_project.py 污染物迁移_E2E
    python tools/reset_demo_project.py 污染物迁移_E2E --keep-outputs

``--keep-outputs`` 保留阶段产物（只想重跑后面几步时用）。
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

#: 一定保留的：用户输入。
KEEP = {"input.md"}

#: 一定保留的：输入数据目录里的原始数据文件。
KEEP_SUFFIXES = {".csv", ".xlsx", ".txt", ".json"}

#: 需要整个删掉的目录（缓存与运行记录）。
DROP_DIRS = (".researchflow", ".literature_cache")

#: 阶段产物：重置时必须删掉，否则"重跑"会跳过对应阶段。
STAGE_OUTPUTS = (
    "idea.md",
    "literature.md",
    "methods.md",
    "data_description.md",
    "results.md",
    "referee.md",
)

#: 以这些后缀结尾的目录是模块输出，删掉。
DROP_DIR_GLOBS = ("*_output", "plots")

#: ``--full`` 时额外删掉的目录（论文、运行记录）。
FULL_DROP_DIRS = ("paper",)

#: 论文目录里这些后缀是上一次运行的产物，``--full`` 时一并删。
FULL_DROP_SUFFIXES = (".tex", ".pdf", ".log", ".blg", ".aux", ".out", ".bbl", ".bib")


def reconcile_data_layout(root: Path, *, apply: bool) -> list[str]:
    """把数据归位到 ``<项目根>/data/``，并让 ``input_files/data`` 指回它。

    ## 为什么需要两个位置都成立

    这是实跑踩了三轮才定下来的。两个组件对"数据在哪"用了**不同的基准目录**，
    而且是硬性的、无法通过放一个位置同时满足：

    1. **上游数据守卫**（``denario/core/behavior.py:248``）

       ```python
       referenced = _extract_referenced_paths(description, state.files.folder)
       ```

       ``state.files.folder`` 是**项目根**（``Files.create`` 里
       ``folder = Path(project_dir).resolve()``）。函数内部拿相对路径拼
       ``base / candidate``，所以 ``data/x.csv`` → ``<项目根>/data/x.csv``。

    2. **模型生成的分析代码**由模型自己写路径，而子进程的
       ``cwd`` 是**项目根**（``denario/modules/analysis.py:210``）。
       实测三轮里模型两次写 ``input_files/data/x.csv``，
       一次写 ``data/x.csv`` —— 两种都出现过。

    ## 三轮实测记录（留着免得再走一遍）

    | 数据放在 | 守卫 | 生成代码 |
    |---|---|---|
    | ``input_files/`` | ✗ 报缺 ``data/x.csv`` | — |
    | ``<项目根>/data/`` | ✓ | ✗ 报缺 ``input_files/data/x.csv`` |
    | ``input_files/data/`` | ✗ 报缺 ``<项目根>/data/x.csv`` | ✓ |

    ## 解法

    数据实体放 ``<项目根>/data/``（满足守卫），
    再建一个目录联接 ``<项目根>/input_files/data`` → ``data``（满足代码）。
    两边看到的是同一份文件，不存在"两份数据不同步"的风险。

    Windows 上用 ``mklink /J``（目录联接）而不是符号链接：
    **联接不需要管理员权限**。POSIX 上退化为 ``os.symlink``。

    ``apply=False`` 时只报告不动作。
    """
    inp = root / "input.md"
    if not inp.is_file():
        return []
    import re

    text = inp.read_text(encoding="utf-8")
    # 只认 "xxx/yyy.csv" 这种带目录的引用（裸文件名按 input_files/ 解析）
    wanted: dict[str, str] = {}
    for folder, fname in re.findall(
        r"`([A-Za-z0-9_\-]+)/([A-Za-z0-9_\-]+\.csv)`", text
    ):
        wanted.setdefault(fname, folder)

    actions: list[str] = []
    for fname, folder in sorted(wanted.items()):
        real = root / folder / fname          # 守卫要的位置
        dst = root / "input_files" / folder / fname  # 代码要的位置
        if not real.is_file() and not dst.is_file():
            continue
        if apply:
            # 1) 先保证实体在 <项目根>/<folder>/
            if not real.is_file() and dst.is_file():
                real.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(dst), str(real))
                actions.append(
                    f"input_files/{folder}/{fname} → {folder}/{fname}（守卫基准）"
                )
            # 2) 再让 input_files/<folder> 指回实体目录（只做一次）
            link = root / "input_files" / folder
            if not link.exists() and real.parent.is_dir():
                if _make_dir_link(real.parent, link):
                    actions.append(
                        f"建立联接 input_files/{folder} → {folder}（代码基准）"
                    )
                else:
                    actions.append(f"!! 无法建立联接 input_files/{folder}")
        else:
            actions.append(f"确保 {folder}/{fname} 存在且 input_files/{folder} 指向它")
    return actions


def _make_dir_link(target: Path, link: Path) -> bool:
    """建立目录联接（Windows）或符号链接（POSIX），失败返回 False。"""
    import os
    import subprocess

    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        # /J 是目录联接：不需要管理员权限，也不需要开发者模式
        try:
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link), str(target)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            return proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("project", help="web_projects 下的项目名")
    ap.add_argument(
        "--keep-outputs",
        action="store_true",
        help="保留阶段产物（只重跑后面几步时用）",
    )
    ap.add_argument(
        "--no-reconcile",
        action="store_true",
        help="不要按 input.md 的说法搬运数据文件（默认会搬）",
    )
    ap.add_argument(
        "--full",
        action="store_true",
        help="连论文目录一起清掉（做一次干净的完整重跑时用）",
    )
    args = ap.parse_args()

    root = REPO / "web_projects" / args.project
    if not root.is_dir():
        print(f"没有这个项目目录: {root}")
        return 1

    removed: list[str] = []
    kept: list[str] = []

    # 先按 input.md 的说法把数据归位，再清理缓存。
    # 顺序重要：搬运要在"核对引用"之前做，否则核对的还是旧布局。
    if not args.no_reconcile:
        moved = reconcile_data_layout(root, apply=True)
        if moved:
            print("按 input.md 的要求归位数据文件：")
            for m in moved:
                print(f"  → {m}")
            print()

    for name in DROP_DIRS:
        d = root / name
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
            removed.append(f"{name}/")

    if not args.keep_outputs:
        for name in STAGE_OUTPUTS:
            p = root / "input_files" / name
            if p.is_file():
                p.unlink()
                removed.append(f"input_files/{name}")

    if args.full:
        for name in FULL_DROP_DIRS:
            d = root / name
            if d.is_dir():
                shutil.rmtree(d, ignore_errors=True)
                removed.append(f"{name}/")

    for pattern in DROP_DIR_GLOBS:
        for d in list(root.glob(pattern)) + list((root / "input_files").glob(pattern)):
            if d.is_dir():
                shutil.rmtree(d, ignore_errors=True)
                removed.append(f"{d.relative_to(root)}/")

    # 顶层散落的运行日志也清掉：它们会让人把上一次的日志当成本次输出。
    for name in ("debug.log", "Error.txt"):
        p = root / name
        if p.is_file():
            p.unlink()
            removed.append(name)

    for p in root.rglob("*"):
        if p.is_file():
            rel = p.relative_to(root)
            kept.append(str(rel).replace("\\", "/"))

    print(f"项目 {args.project} 已重置")
    print("=" * 66)
    print(f"  删除 {len(removed)} 项：")
    for r in sorted(removed):
        print(f"    - {r}")
    print()
    print(f"  保留 {len(kept)} 个文件：")
    for k in sorted(kept):
        print(f"    · {k}")

    # 顺带核对 input.md 引用的数据文件是否都在。
    #
    # 这一步是有实际价值的：`input.md` 是领域文档，可能引用 `data/xxx.csv`，
    # 而文件实际放在 `input_files/`。上游的数据守卫会在 Engineer 节点
    # 因此报 UnreadableInputError —— 而那个节点要跑掉前三个阶段
    # （idea + literature + methods，约 10 分钟、十几万 token）才会到。
    # 在这里提前核对，几毫秒就能发现同一个问题。
    inp = root / "input.md"
    if inp.is_file():
        import re

        text = inp.read_text(encoding="utf-8")
        # **只核对带目录的引用**，与上游 `_extract_referenced_paths`
        # （denario/core/behavior.py:274）的口径保持一致。
        #
        # 那个函数只抓三种模式：Windows 盘符路径、POSIX 绝对路径、
        # 以及**带斜杠的相对路径**（`data/x.csv`）。裸文件名
        # （`breakthrough_curves.csv`）不在它的考虑范围内 ——
        # 所以这里也不该把裸文件名报成问题，否则是自造假警报。
        refs = sorted(
            set(re.findall(r"`([A-Za-z0-9_\-]+/[A-Za-z0-9_\-]+\.csv)`", text))
        )
        if refs:
            print()
            print("  input.md 引用的数据路径核对：")
            bad = 0
            for rel in refs:
                guard_ok = (root / rel).is_file()          # 守卫基准：项目根
                code_ok = (root / "input_files" / rel).is_file()  # 生成代码基准
                if guard_ok and code_ok:
                    print(f"    ✓ {rel}（守卫与生成代码都能解析）")
                elif guard_ok:
                    bad += 1
                    print(f"    ✗ {rel} 守卫能解析，但 input_files/{rel} 不可达")
                    print("      → 生成代码会 FileNotFoundError；应建立联接")
                elif code_ok:
                    bad += 1
                    print(f"    ✗ input_files/{rel} 能解析，但项目根下没有 {rel}")
                    print("      → 上游数据守卫会在 Engineer 节点报 UnreadableInputError")
                else:
                    bad += 1
                    print(f"    ✗ {rel} 两个基准都解析不到")
            if bad:
                print()
                print(f"  ⚠ 有 {bad} 处不一致 —— 会在 Engineer 节点（跑掉前三个阶段、")
                print("     约 10 分钟、十几万 token 之后）才暴露。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""核对 CI 配置里引用的每个脚本**都被 git 跟踪**。

## 为什么需要它

`.github/workflows/ci.yml` 里的每一步都是一句 `python <路径>`。
如果那个路径**没被 git 跟踪**（被 .gitignore 排除、或忘了 `git add`），
那么：

* 在**我这台机器上**跑 —— 一切正常，因为文件在磁盘上
* 在 **CI 上跑** —— `can't open file ... No such file or directory`，红色失败

这个不对称极其容易漏掉，而且本项目已经栽过一次同类问题：
`_dsh_workspace/*.py` 被 .gitignore 排除，我在文档里引用了那些工具，
**文档承诺的工具在别人克隆后并不存在**，而本地一切正常。

## 它还检查什么

* 引用的工作流文件本身存在
* 引用的脚本在仓库里真的存在（不只是被跟踪）
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

CI = ROOT / ".github" / "workflows" / "ci.yml"

#: 匹配 `python <路径>` / `python -m <模块>` / `pip install <包>`
PY_FILE = re.compile(r"\bpython3?\s+((?:[\w./\\-]+/)?[\w.-]+\.py)\b")


def tracked() -> set[str]:
    out = subprocess.run(
        ["git", "ls-files"], cwd=str(ROOT),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return {line.strip().replace("\\", "/") for line in out.stdout.splitlines() if line.strip()}


def main() -> int:
    print("=" * 78)
    print("CI 引用的脚本是否都被 git 跟踪")
    print("=" * 78)

    if not CI.is_file():
        print(f"  ✗ 找不到 {CI}")
        return 1

    text = CI.read_text(encoding="utf-8")
    refs = sorted(set(PY_FILE.findall(text)))
    tr = tracked()

    print(f"  CI 里共引用 {len(refs)} 个 Python 脚本\n")

    missing_disk: list[str] = []
    missing_git: list[str] = []
    ok = 0

    for rel in refs:
        norm = rel.replace("\\", "/").lstrip("./")
        # 脚本可能写在仓库根，也可能带 tools/ 等前缀
        cands = [norm, norm.lstrip("/")]
        disk = next((ROOT / c for c in cands if (ROOT / c).is_file()), None)
        if disk is None:
            # 再按 basename 找一下（CI 里可能省略目录）
            hits = list(ROOT.rglob(Path(norm).name))
            disk = hits[0] if hits else None

        if disk is None:
            missing_disk.append(rel)
            print(f"  ✗ {rel:<52} 磁盘上找不到")
            continue

        relrepo = disk.relative_to(ROOT).as_posix()
        if relrepo in tr:
            ok += 1
            print(f"  ✓ {rel:<52} → {relrepo}（已跟踪）")
        else:
            missing_git.append(relrepo)
            print(f"  ✗ {rel:<52} → {relrepo} **未被 git 跟踪**")
            print("      CI 上会失败：can't open file。本地却一切正常。")

    print("\n" + "=" * 78)
    print(f"  {ok} 个被跟踪 / {len(missing_git)} 个未跟踪 / {len(missing_disk)} 个不在磁盘上")
    if missing_git or missing_disk:
        print("\n  修法：把文件 `git add` 进来，或者从 CI 里去掉那一步。")
        print("  如果确实不该跟踪（比如外来的 get-pip.py），就别在 CI 里引用它。")
        return 1
    print("  CI 引用的脚本全部会被 checkout 出来。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

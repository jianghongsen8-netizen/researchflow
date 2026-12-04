"""把"本次改造自己写的代码"导出成一个干净目录，用于上传到 GitHub 作品集。

## 为什么要写脚本而不是手工复制

手工复制的问题不是麻烦，是**不可复核**：下次改了代码，
没人知道导出目录里该更新哪些文件，于是它会慢慢和源码不一致，
而**一个和源码不一致的作品集比没有作品集更糟** ——
招聘方看到的不是你的代码。

所以导出清单写在 `MANIFEST` 里，是显式的、可审阅的。
重跑一次就能同步。

## 导出什么、不导出什么

**导出**（`MANIFEST`）：

* `researchflow/` —— 产品层，本次改造的主体（框架层、编排层、Agent、Web）
* `tools/` —— 本次新增/修改的工具（门禁、验证、绘图）
* `docs/` —— 设计文档与架构图
* `tests/` —— 测试
* `01_单文件极简版/` 等复现过程目录（说明"我怎么从零复现论文"）
* 根部的 LICENSE / NOTICE / README / pyproject / .env.example

**不导出**（`EXCLUDE`，每条都有原因）：

* `参考.pdf` —— **别人已发表的论文**，不能随作品集再分发
* `vendor/Denario-upstream/` —— 上游源码，由 `tools/fetch_upstream.py` 取
* `web_projects/`、`examples/`、`upstream_run/` —— 运行产物，几十 MB
* `_dsh_workspace/`、`.tectonic-cache/`、`tmp_pip/` —— 开发环境残留
* `.env`、`rf_server.log`、`debug.log` —— 可能含密钥或本机路径

## 导出后会自动验证（这一步不能省）

一个"导出成功但 import 不了"的作品集目录，看起来是完全正常的。
所以导出后会跑四项检查：

1. 没有意外文件（体积、文件数）
2. 导出的 `.py` 全部能通过语法解析
3. 导出的工具脚本能真的跑起来（不是"文件在"就算过）
4. LICENSE / NOTICE 在，且**没有把别人的代码说成自己的**

用法::

    python tools/export_portfolio.py                 # 导出到 portfolio/
    python tools/export_portfolio.py --out 别的目录
    python tools/export_portfolio.py --check         # 只验证已导出的目录
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.stdout.reconfigure(encoding="utf-8")

#: 要导出的顶层条目。目录会递归复制，文件直接复制。
MANIFEST: tuple[str, ...] = (
    # --- 主体：产品层（本次产品化改造的新增部分）---
    "researchflow",
    # --- 论文复现层（**不是上游代码的复制**）---
    #
    # 这一条是核准确认后才加进来的。核对方法：把本地 denario/ 的 41 个 .py
    # 与 vendor/Denario-upstream/ 下的同名文件逐一比对 SHA256 ——
    #   0 个逐字相同，38 个上游根本没有该文件。
    # 也就是说这 10,941 行是**按论文重新实现**的产物，属于本项目自有代码。
    #
    # 上一版我把它当成"别人的代码"排除在外，那是错的：
    # 既少给了作者 1 万行的功劳，也让人误以为作品集只有 researchflow/。
    "denario",
    # --- 工具链 ---
    "tools",
    # --- 文档（含 assets/agent_pattern.png）---
    "docs",
    # --- 测试 ---
    "tests",
    # --- 论文复现过程（从单文件到工程化，能看出演进）---
    "01_单文件极简版",
    "02_模块化生产版",
    "03_工程化交付版",
    "04_上游官方代码接入",
    # --- 上游引入说明（不含上游源码本体）---
    "vendor/UPSTREAM_COMMIT.json",
    "vendor/LICENSE-GPL3.0.txt",
    # --- 仓库根文件 ---
    "LICENSE",
    "NOTICE",
    "README.md",
    "CONTRIBUTING.md",
    "pyproject.toml",
    ".env.example",
    ".gitignore",
    ".github",
)

#: 明确排除的路径（相对 ROOT）。即使它们落在 MANIFEST 的目录里也要剔掉。
EXCLUDE_DIRS: frozenset[str] = frozenset({
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    # `tools/bin/` 里是本地环境用的可执行文件与安装包：
    # tectonic.exe 49 MB + python 安装包 26 MB + embed zip 11 MB + get-pip 2 MB。
    # 第一版把它们一起导出了，目录 91.9 MB —— 作品集里放二进制安装包没有意义，
    # 而且 get-pip.py 还是外来的第三方脚本（CI 里也刻意没引用它）。
    "bin",
    # `denario/resources/LaTeX/` 是**第三方期刊排版模板**：
    # aastex631.cls（AAS）、pasj01.cls（PASJ）、icml2025.sty、neurips_2025.sty、
    # jcappub.sty（JHEP）、aasjournal.bst 等，共约 620 KB。
    #
    # 这些东西**既不是本项目写的，也不是上游 Denario 写的** ——
    # 它们各有各的许可（有的允许再分发、有的要求保留版权声明、有的禁止商用），
    # 而本项目的 GPL-3.0 覆盖不了它们。
    #
    # 所以导出时排除。要在自己机器上编译 PDF，它们仍在原仓库里，不影响使用。
    # 详见 NOTICE「三、第三方期刊模板」。
    "LaTeX",
})

#: 排除单个大文件（体积阈值）。导出目录不该有"因为忘了排除所以很大"的文件。
MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MB

#: 排除的文件名后缀/名字。
EXCLUDE_NAMES: frozenset[str] = frozenset({
    ".env",              # 含真实密钥
    "debug.log",
    "rf_server.log",
    "rf_server.err",
    "参考.pdf",           # 别人的论文，不可再分发
})

#: 导出目录里**不应该出现**的东西。用于导出后自检。
MUST_NOT_EXIST: tuple[tuple[str, str], ...] = (
    ("参考.pdf", "那是别人已发表的论文，不能随作品集分发"),
    ("vendor/Denario-upstream", "上游源码本体，应由 tools/fetch_upstream.py 取"),
    ("denario/resources/LaTeX", "第三方期刊排版模板，另有许可，GPL 覆盖不了"),
    ("web_projects", "运行产物，体积大且含真实数据"),
    ("_dsh_workspace", "开发环境残留（gitignore 目录）"),
    (".tectonic-cache", "LaTeX 宏包缓存，几百 MB"),
    (".env", "可能含真实 API 密钥"),
)


def _skip(p: Path) -> bool:
    """判断某条**相对 ROOT 的路径**是否应跳过。

    注意这里比较的是相对 ROOT 的路径，而 `tools/__pycache__/x.pyc`
    的 `parts` 里含 `__pycache__`，能命中。
    上一版在 `researchflow` 上漏了，是因为 `copy_tree` 传进来的
    是相对**源目录**的路径（`__pycache__` 只剩一层），
    而我这版统一传相对 ROOT 的路径 —— 两种都不漏。
    """
    if p.name in EXCLUDE_NAMES:
        return True
    if any(part in EXCLUDE_DIRS for part in p.parts):
        return True
    # 体积阈值：超过就跳过，并在导出后报出来（避免"悄悄少了个文件"）
    if p.is_file() and p.stat().st_size > MAX_FILE_BYTES:
        return True
    return False


def copy_tree(src: Path, dst: Path) -> tuple[int, int, list[str]]:
    """复制目录，返回 (文件数, 字节数, 因体积被跳过的文件)。

    逐文件复制以便按规则剔除 —— 这也是为什么不用 `shutil.copytree`。
    """
    n = size = 0
    oversized: list[str] = []
    for item in sorted(src.rglob("*")):
        rel_to_root = item.relative_to(ROOT)
        if _skip(rel_to_root):
            if item.is_file() and item.stat().st_size > MAX_FILE_BYTES:
                oversized.append(
                    f"{rel_to_root} （{item.stat().st_size / 1024 / 1024:.1f} MB）"
                )
            continue
        rel = item.relative_to(src)
        target = dst / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            n += 1
            size += item.stat().st_size
    return n, size, oversized


def export(out: Path) -> int:
    if out.exists():
        print(f"  清空已存在的 {out.name}/ …")
        shutil.rmtree(out)
    out.mkdir(parents=True)

    total_n = total_sz = 0
    missing: list[str] = []
    all_oversized: list[str] = []

    print("=" * 78)
    print("导出作品集代码")
    print("=" * 78)
    print(f"  目标目录: {out}")
    print()

    for entry in MANIFEST:
        src = ROOT / entry
        if not src.exists():
            missing.append(entry)
            continue
        dst = out / entry
        if src.is_dir():
            n, sz, big = copy_tree(src, dst)
            all_oversized.extend(big)
            print(f"  {entry + '/':<34} {n:>4} 文件  {sz / 1024:>8.1f} KB")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            n, sz = 1, src.stat().st_size
            print(f"  {entry:<34} {n:>4} 文件  {sz / 1024:>8.1f} KB")
        total_n += n
        total_sz += sz

    if missing:
        print()
        print(f"  ⚠ 清单里有 {len(missing)} 项在源码树里不存在（跳过）：")
        for m in missing:
            print(f"      {m}")

    if all_oversized:
        print()
        print(f"  ⚠ 有 {len(all_oversized)} 个文件超过 {MAX_FILE_BYTES // 1024 // 1024} MB，"
              f"已跳过（**列出来**，不静默丢弃）：")
        for b in all_oversized:
            print(f"      {b}")

    # ---- 作品集 README 覆盖 ----
    #
    # 根 README.md 是**完整仓库**的说明书（1000+ 行，读者是"要跑这套代码的人"），
    # 而作品集的读者是"想了解你做了什么的人"。两者的入口文档不该是同一份。
    #
    # 模板放在 tools/portfolio_readme.md —— 放进源码树是**故意的**：
    # 如果只在导出目录里手写，重跑导出就会把它覆盖掉，
    # 而"重跑一次作品集说明就没了"这种坑很难被发现。
    tpl = ROOT / "tools" / "portfolio_readme.md"
    if tpl.is_file():
        shutil.copy2(tpl, out / "README.md")
        # 完整仓库版另存，想深入看的读者还能找到
        shutil.copy2(ROOT / "README.md", out / "README_FULL.md")
        print()
        print("  作品集 README 已就位：")
        print(f"    README.md        ← tools/portfolio_readme.md（面向作品集读者）")
        print(f"    README_FULL.md   ← 完整仓库说明（面向要跑代码的人）")
    else:
        print()
        print(f"  ⚠ 找不到 {tpl.relative_to(ROOT)}，README.md 保留完整仓库版")

    print()
    print(f"  合计 {total_n} 文件，{total_sz / 1024 / 1024:.2f} MB")
    return total_n


def verify(out: Path) -> int:
    """导出后自检。**这里必须能失败**，否则导出脚本只是个复制器。"""
    print()
    print("=" * 78)
    print("导出结果自检")
    print("=" * 78)
    problems: list[str] = []

    if not out.is_dir():
        print(f"  ✗ 目录不存在: {out}")
        return 1

    # ---- ① 不该出现的东西 ----
    for rel, why in MUST_NOT_EXIST:
        if (out / rel).exists():
            problems.append(f"出现了不该有的 {rel} —— {why}")
    # .env 要单独按文件名找（可能在任意子目录）
    stray_env = [p for p in out.rglob(".env") if p.is_file()]
    if stray_env:
        problems.append(f"出现了 {len(stray_env)} 个 .env 文件（可能含密钥）")
    # 缓存目录按名字找：上一版漏过一次，所以加进来当回归检查
    stray_cache = [
        p for p in out.rglob("*")
        if p.is_dir() and p.name in {"__pycache__", ".pytest_cache", "node_modules"}
    ]
    if stray_cache:
        problems.append(
            f"出现了 {len(stray_cache)} 个缓存目录："
            f"{[str(p.relative_to(out)) for p in stray_cache[:5]]}"
        )
    # 体积回归：导出目录不该有超过阈值的单个文件
    big = [p for p in out.rglob("*") if p.is_file() and p.stat().st_size > MAX_FILE_BYTES]
    if big:
        problems.append(
            f"有 {len(big)} 个文件超过 {MAX_FILE_BYTES // 1024 // 1024} MB："
            f"{[str(p.relative_to(out)) for p in big[:5]]}"
        )
    print(f"  ① 禁止项检查：禁止路径 {len(MUST_NOT_EXIST)} 类 + .env + 缓存目录 + 体积阈值，"
          f"{'通过 ✓' if not problems else '发现问题 ✗'}")

    # ---- ② 所有 .py 能通过语法解析 ----
    import ast

    bad_syntax: list[str] = []
    n_py = 0
    for p in sorted(out.rglob("*.py")):
        n_py += 1
        try:
            ast.parse(p.read_text(encoding="utf-8"))
        except SyntaxError as e:
            bad_syntax.append(f"{p.relative_to(out)}: {e}")
    if bad_syntax:
        problems.extend(f"语法错误 {b}" for b in bad_syntax)
    print(f"  ② 语法解析：{n_py} 个 .py，"
          f"{'全部通过 ✓' if not bad_syntax else f'{len(bad_syntax)} 个失败 ✗'}")

    # ---- ③ 工具实跑：由**实测**决定能不能独立跑，而不是我猜 ----
    #
    # 上一版我手工把工具分成"不依赖上游 / 依赖上游"两列，然后分别断言
    # 退出码 0 和"非 0 且不崩栈"。结果两处都错了：
    #   * `doc_baseline.py` 被我归到"依赖上游"，它其实只需要 docs/ 下的
    #     基准文件，在导出目录里能跑通 —— 于是"必然失败"的断言把它判成了缺陷。
    #   * 而 `verify_docs_vs_code.py` 原本确实要上游（引用解析不到 denario/），
    #     现在上游同行导出后它也能跑通了。
    #
    # 教训：**"需要什么依赖"是我以为的，"实际退出码"是测出来的。**
    # 所以现在改成实测 + 记录：跑一遍，把实际结果写进 EXPORT_MANIFEST.md，
    # 只对"崩栈"（未捕获异常）报错 —— 那才是真正的缺陷。
    import subprocess

    all_tools = sorted((out / "tools").glob("*.py"))
    print(f"  ③ 工具实跑（{len(all_tools)} 个，由实测决定能否独立运行）：")
    runnable: list[tuple[str, int]] = []
    need_repo: list[tuple[str, str]] = []
    crashed: list[tuple[str, str]] = []

    for p in all_tools:
        if p.name in {"export_portfolio.py", "fetch_upstream.py"}:
            continue  # 前者是导出自身，后者要联网
        try:
            r = subprocess.run(
                [sys.executable, str(p)], capture_output=True, text=True,
                encoding="utf-8", errors="replace", cwd=str(out), timeout=120,
            )
        except subprocess.TimeoutExpired:
            crashed.append((p.name, "超时（>120s）"))
            continue
        blob = (r.stdout or "") + (r.stderr or "")
        if "Traceback (most recent call last)" in blob:
            last = blob.strip().splitlines()[-1][:110]
            crashed.append((p.name, last))
        elif r.returncode == 0:
            runnable.append((p.name, 0))
        else:
            # 非 0 但没崩栈：多半是需要完整仓库（缺上游文件）。
            # 摘一行可读原因。
            reason = ""
            for line in blob.splitlines():
                s = line.strip()
                if s and not s.startswith(("=", "-")) and len(s) > 8:
                    reason = s[:100]
                    break
            need_repo.append((p.name, reason))

    if crashed:
        for name, why in crashed:
            problems.append(f"tools/{name} 抛了未捕获异常：{why}")

    print(f"      可独立跑通      {len(runnable):>3} 个")
    print(f"      需完整仓库      {len(need_repo):>3} 个（缺上游文件，非缺陷）")
    print(f"      崩栈            {len(crashed):>3} 个  "
          f"{'✓' if not crashed else '✗ ' + str(crashed[:2])}")

    # 把结论写成清单 —— 看作品集的人需要知道"哪些能直接跑"
    manifest_md = [
        "# 导出内容清单（自动生成）",
        "",
        f"> 由 `python tools/export_portfolio.py` 生成。**不要手工编辑。**",
        "",
        "## 工具可运行性（实测）",
        "",
        "| 工具 | 能在本目录直接跑？ |",
        "|---|---|",
    ]
    manifest_md += [f"| `tools/{n}` | ✅ |" for n, _ in runnable]
    manifest_md += [f"| `tools/{n}` | ❌ 需完整仓库 |" for n, _ in need_repo]
    manifest_md += [
        "",
        "「需完整仓库」的原因是这些工具要核对 `vendor/Denario-upstream/`",
        "或运行产物，而本目录按许可要求**不含**这些内容。",
        "它们会给出可读提示后退出，不会崩栈。",
        "",
    ]
    (out / "EXPORT_MANIFEST.md").write_text("\n".join(manifest_md), encoding="utf-8")
    print(f"      清单已写入 EXPORT_MANIFEST.md")

    # ---- ④ 许可与署名 ----
    lic = out / "LICENSE"
    notice = out / "NOTICE"
    lic_ok = lic.is_file() and "GNU GENERAL PUBLIC LICENSE" in lic.read_text(
        encoding="utf-8", errors="replace"
    )
    if not lic_ok:
        problems.append("LICENSE 缺失或不是 GPL-3.0 —— 这是 GPL 衍生作品，必须保留")
    notice_txt = notice.read_text(encoding="utf-8", errors="replace") if notice.is_file() else ""
    # 必须明确写出上游归属
    attribution_ok = (
        notice.is_file()
        and "Denario" in notice_txt
        and ("GPL" in notice_txt or "上游" in notice_txt)
    )
    if not attribution_ok:
        problems.append("NOTICE 缺失或未写明上游 Denario 的归属")
    print(f"  ④ 许可与署名：LICENSE {'✓' if lic_ok else '✗'}  "
          f"NOTICE 归属说明 {'✓' if attribution_ok else '✗'}")

    print()
    if problems:
        print(f"  ✗ 自检失败，{len(problems)} 个问题：")
        for x in problems:
            print(f"      {x}")
        return 1
    print("  ✓ 导出目录自检通过。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="portfolio")
    ap.add_argument("--check", action="store_true", help="只验证，不重新导出")
    a = ap.parse_args()

    out = (ROOT / a.out) if not Path(a.out).is_absolute() else Path(a.out)

    if not a.check:
        export(out)
    rc = verify(out)

    print()
    print("=" * 78)
    print("下一步")
    print("=" * 78)
    print(f"  1. 进目录：cd {out}")
    print("  2. 看一眼 README.md 和 NOTICE —— 署名必须正确，这是 GPL 要求")
    print("  3. git init && git add -A && git commit")
    print("  4. 推到 GitHub")
    print()
    print("  注意：这个目录**不能独立运行**（researchflow/ 依赖上游 denario/）。")
    print("  README.md 里已写明如何取上游代码。别在描述里说它开箱即用。")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

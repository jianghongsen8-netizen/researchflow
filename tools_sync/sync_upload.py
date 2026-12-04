"""从主仓库同步到 github_upload 的收尾脚本。

## 为什么同步需要一个脚本

手工 robocopy 会带进来一批**不该上传的东西**，而且不会报错：

1. ``tools/bin/`` 里的 Python 安装器与 pip wheel（约 40 MB）——
   它们只在搭建上游运行时用一次，测试不需要。
   **但 ``tectonic.exe`` 必须留**：缺了它 ``tests/test_offline_pipeline.py``
   的 doctor 检查会失败（``UnboundLocalError: local variable 'bundled'``）。
2. ``__pycache__`` / ``*.bak``。
3. `web_projects/` 与 `.tectonic-cache/`（跑测试时会再生）。
4. ``docs/`` 里不属于产品子集的历史记录文档。
5. ``tools/verify_docs_vs_code.py`` 的白名单（见 _fix_upload_whitelist.py）。

这些清理**每次都一样**，所以写成脚本。上一次我手工做，
结果第二次同步把 tools/bin 又灌回来了（90 MB）、
把白名单修正覆盖掉了（门禁失败）。

用法：在仓库根执行 ``python github_upload/tools_sync/sync_upload.py``
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
DST = ROOT / "github_upload"

#: 产品子集里包含的文档。其余历史记录文档不进上传目录。
KEEP_DOCS = {
    "PRODUCT_PRD_V2.md", "USER_FLOW_V2.md", "AGENT_ARCHITECTURE_V2.md",
    "API_CHANGES_V2.md", "EVALUATION_PROTOCOL.md", "BAD_CASE_REPORT.md",
    "ACCEPTANCE_REPORT_V2.md", "PHASE0_AUDIT_V2.md",
    "06_Security.md", "10_Limitations.md", "07_API_Reference.md",
}

#: tools/bin 里只留这一个。
KEEP_BIN = {"tectonic.exe"}

#: 注意：**不包含 README.md**。
#:
#: 上传目录的 README 是**独立写的作品集版本**（以 ResearchFlow 为主语），
#: 而主仓库的 README 是 Denario 复现文档（1200+ 行，含四个学习路径）。
#: 两者内容不同，直接覆盖会把作品集版本冲掉 —— 我犯过一次：
#: 用 Copy-Item 覆盖之后首行变成了"# Denario 复现：…"，
#: 而 .gitignore 和门禁都不会报任何问题。
SYNC_DIRS = [
    ("researchflow", "researchflow"),
    ("tests", "tests"),
    ("tools", "tools"),
    ("docs", "docs"),
    ("screenshots", "screenshots"),
    # CI 配置必须同步 —— 缺了它，上传版就是**零 CI**：
    # 而 tools/tasks.py 里明写着"CI 跑的是同样这几件事，见
    # .github/workflows/ci.yml"。没有 .github/ 时那句话是失真的，
    # 评审人 clone 下来也看不到任何绿灯。
    #
    # 实测漏过一次：整份 github_upload 里没有 .github/，
    # 而根仓库的 ci.yml 恰好是修掉"CI 少跑 64% 测试"那个盲区的补丁。
    (".github", ".github"),
    # 独立验证案例。**必须同步**：``tests/test_rf_btc_tool.py`` 读
    # ``rf_case/btc_input.csv`` 作为输入夹具（是输入，不是结果），
    # 缺了它 14 条测试直接 FileNotFoundError。
    #
    # 它不是"研究数据"：README.txt 写明是脚本用固定种子 42 生成的合成数据、
    # 不包含用户研究信息、也没有真实 Agent 运行/Token/成本。
    # 体积 0.08 MB，整体带上比"只带一个 CSV"更自洽（run_case.py 可复算）。
    ("rf_case", "rf_case"),
    # 演示数据只带**生成脚本**与 README，不带生成出来的 CSV ——
    # 数据由固定种子脚本可复算（这是"可复现"的一部分），
    # 而 CSV 本身在上传目录里既占地方又容易被当成真实监测数据。
    ("examples/污染物迁移演示", "examples/污染物迁移演示"),
]

#: 根目录下需要**逐个同步**的单文件。
#:
#: README.md **不在**这里：上传目录的 README 是独立写的作品集版本
#: （以 ResearchFlow 为主语），主仓库那份是 Denario 复现文档（1200+ 行）。
#: 两者内容不同，覆盖会把作品集版本冲掉 —— 我犯过一次。
#:
#: LICENSE / NOTICE **必须在**这里：它们由 ``tools/make_license.py`` 生成，
#: 而生成器的署名头（``_HEADER``）与手改过的 LICENSE 必须一致。
#: 实测漏过一次：把署名从 "ResearchFlow AI contributors" 统一成 "jhs" 时，
#: 主仓库改了、LICENSE 也改了，但同步清单里没有 LICENSE，
#: 于是**交付版仍是旧署名**，而同步脚本一路报 ✓ 不报任何问题。
#: 这类"改了主仓库却到不了交付版"的分叉，正是这个脚本要防的事。
#:
#: pyproject.toml / requirements.txt / .gitignore / .env.example **不在**这里：
#: 交付版这几份是按"独立仓库"重写过的（依赖范围、忽略规则都不同），
#: 覆盖会破坏交付版 —— 与 README.md 同理。
SYNC_FILES = [
    ("CONTRIBUTING.md", "CONTRIBUTING.md"),
    ("LICENSE", "LICENSE"),
    ("NOTICE", "NOTICE"),
]

#: 演示数据目录里只同步这些文件。
KEEP_EXAMPLE_FILES = {"generate_data.py", "README.md"}


def robocopy(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["robocopy", str(src), str(dst), "/E", "/NFL", "/NDL", "/NJH", "/NJS",
         "/NP", "/XF", "*.pyc", "*.pyo", "*.bak"],
        capture_output=True,
    )


def main() -> int:
    print(f"仓库根: {ROOT}")
    if not DST.is_dir():
        print(f"✗ 上传目录不存在: {DST}")
        return 1

    for src_name, dst_name in SYNC_DIRS:
        src = ROOT / src_name
        if not src.is_dir():
            print(f"  跳过（主仓库没有 {src_name}）")
            continue
        robocopy(src, DST / dst_name)
        print(f"  ✓ 同步 {src_name}/")

    for src_name, dst_name in SYNC_FILES:
        src = ROOT / src_name
        if not src.is_file():
            print(f"  跳过（主仓库没有 {src_name}）")
            continue
        (DST / dst_name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, DST / dst_name)
        print(f"  ✓ 同步 {src_name}")

    # --- 收尾清理 ---
    n_pyc = n_bak = 0
    for p in DST.rglob("__pycache__"):
        shutil.rmtree(p, ignore_errors=True)
        n_pyc += 1
    for pat in ("*.pyc", "*.bak"):
        for p in DST.rglob(pat):
            p.unlink(missing_ok=True)
            n_bak += 1
    print(f"  ✓ 清掉 {n_pyc} 个 __pycache__、{n_bak} 个 .pyc/.bak")

    for name in ("web_projects", ".tectonic-cache"):
        p = DST / name
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
            print(f"  ✓ 清掉 {name}/")

    # docs 只留产品子集
    dropped = []
    for p in (DST / "docs").glob("*.md"):
        if p.name not in KEEP_DOCS:
            p.unlink()
            dropped.append(p.name)
    print(f"  ✓ docs 保留 {len(KEEP_DOCS & {p.name for p in (DST / 'docs').glob('*.md')})} 份"
          f"，移除 {len(dropped)} 份非产品文档")

    # tools/bin 只留 tectonic
    bindir = DST / "tools" / "bin"
    if bindir.is_dir():
        removed = 0
        for p in bindir.iterdir():
            if p.name not in KEEP_BIN:
                p.unlink() if p.is_file() else shutil.rmtree(p, ignore_errors=True)
                removed += 1
        print(f"  ✓ tools/bin 只保留 {sorted(KEEP_BIN)}，移除 {removed} 项")

    # 演示数据只留生成脚本与说明
    exdir = DST / "examples" / "污染物迁移演示"
    if exdir.is_dir():
        removed = 0
        for p in exdir.iterdir():
            if p.name not in KEEP_EXAMPLE_FILES:
                p.unlink() if p.is_file() else shutil.rmtree(p, ignore_errors=True)
                removed += 1
        print(f"  ✓ 演示数据只保留 {sorted(KEEP_EXAMPLE_FILES)}，移除 {removed} 项")

    # 白名单修正（同步会覆盖掉它）
    fixer = DST / "tools_sync" / "_fix_upload_whitelist.py"
    if fixer.is_file():
        r = subprocess.run([sys.executable, str(fixer)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        print("  " + (r.stdout or r.stderr or "").strip())

    # 死链修正（docs/ 被整目录同步，而其中两份文档被 KEEP_DOCS 剔除，
    # 于是指向它们的链接在交付版里 404 —— 同样会被同步覆盖掉）
    deadfix = DST / "tools_sync" / "_fix_upload_deadlinks.py"
    if deadfix.is_file():
        r = subprocess.run([sys.executable, str(deadfix)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace")
        print((r.stdout or r.stderr or "").strip())

    files = [p for p in DST.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in files) / 1024 / 1024
    print()
    print(f"上传目录: {len(files)} 个文件 / {total:.2f} MB")

    if (DST / ".env").exists():
        print("✗ 发现 .env —— 不该出现在上传目录！")
        return 1
    print("✓ 未发现 .env")

    # 上传版必须自带接口基线：tools/tasks.py 的 CHECK_SEQUENCE 里 `api` 是
    # 第 2 环，缺了它整条门禁会在第 2 步就停住，后面 5 项一个都不跑
    # （实测：`还没有基线快照，先跑 python tools/api_snapshot.py save`）。
    # 它是**工具状态**，所以别把它加进 .gitignore。
    if not (DST / "tools" / ".api_snapshot.json").is_file():
        print("✗ 缺少 tools/.api_snapshot.json —— 门禁的 api 任务会直接失败！")
        return 1
    print("✓ 接口基线就位（tools/.api_snapshot.json）")

    # 同理：CI 配置缺失时 tasks.py 里"CI 跑的是同样这几件事"是失真的。
    if not (DST / ".github" / "workflows" / "ci.yml").is_file():
        print("✗ 缺少 .github/workflows/ci.yml —— 上传版会变成零 CI！")
        return 1
    print("✓ CI 配置就位（.github/workflows/ci.yml）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

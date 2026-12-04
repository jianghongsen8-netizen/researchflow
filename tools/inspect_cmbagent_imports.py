"""检查 cmbagent 的 wheel 里到底 import 了什么，判断哪些依赖是硬需求。

## 为什么要查这个

`healpy` 在 Windows 上**只有源码包**（`healpy-1.20.1.tar.gz`，66.3 MB），装它需要
C++ 编译器加 cfitsio/pkg-config 系统库。如果 `healpy` 只是 cmbagent 某个可选功能
才用到的，那就有绕过的余地；如果是顶层硬 import，那 cmbagent 在 Windows 上就
真的装不上。

同理要查 `camb`、`cobaya` 这些宇宙学包——项目做的是地下水，用不到它们。

## 判据

分三档，因为"出现在 import 里"和"真的执行"是两回事：

* **顶层 import**：`import X` / `from X import ...` 在模块最外层，导入 cmbagent
  就会立刻执行 → 装不上就必炸
* **函数内 import**：缩进在 `def` 里的 import，只有调用那个函数才执行
* **注释/字符串里提到**：不算
"""

from __future__ import annotations

import ast
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

WHEEL_DIR = Path(".tmp") / "cmbwheel"

#: 关注这些包——它们要么只有源码包（要编译），要么是重型科学栈
WATCH = {
    "healpy", "camb", "cobaya", "getdist", "astropy", "emcee",
    "xgboost", "scikit_learn", "sklearn", "statsmodels", "linearmodels",
    "streamlit", "plotly", "seaborn", "yfinance", "docker",
    "pandas", "numpy", "matplotlib", "h5py", "pyarrow",
    "cmbagent_autogen", "autogen", "sqlalchemy", "peewee",
}


def module_of(node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.Import):
        return [a.name.split(".")[0] for a in node.names]
    if node.level:              # 相对导入，不看
        return []
    return [(node.module or "").split(".")[0]]


def analyse(src: str) -> tuple[set[str], set[str]]:
    """返回 (顶层 import 的模块, 函数内的模块)。"""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return set(), set()

    top: set[str] = set()
    nested: set[str] = set()

    # 顶层语句里找 import
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            top.update(module_of(node))
        # try/except ImportError 包裹的也算顶层（总会执行）
        elif isinstance(node, ast.Try):
            for sub in node.body:
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    top.update(module_of(sub))

    # 函数/方法里的 import
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            for sub in ast.walk(node):
                if isinstance(sub, (ast.Import, ast.ImportFrom)):
                    nested.update(module_of(sub))

    return top - nested, nested


def main() -> int:
    # 用 glob 找 wheel，不写死文件名——版本号一变就断，而且这里只关心"是哪两个包"。
    # 之前写死路径时因为 Windows 的 \ 与 Python 的 / 混用报过一次"找不到"，
    # glob 顺带也避开了这类问题。
    wheels = sorted(WHEEL_DIR.glob("cmbagent*.whl"))
    if not wheels:
        print(f"  在 {WHEEL_DIR} 里没找到 cmbagent 的 wheel")
        print("  先跑：python -m pip download --no-deps -d .tmp\\cmbwheel cmbagent cmbagent_autogen")
        return 1

    top_all: dict[str, list[str]] = defaultdict(list)
    nested_all: dict[str, list[str]] = defaultdict(list)
    n_files = 0

    for wheel in wheels:
        with zipfile.ZipFile(wheel) as z:
            for name in z.namelist():
                if not name.endswith(".py"):
                    continue
                n_files += 1
                src = z.read(name).decode("utf-8", errors="replace")
                top, nested = analyse(src)
                for m in top:
                    top_all[m].append(f"{wheel.stem.split('-')[0]}:{name}")
                for m in nested:
                    nested_all[m].append(f"{wheel.stem.split('-')[0]}:{name}")

    print("cmbagent wheel 的 import 分析")
    print("=" * 70)
    print(f"  扫描 {n_files} 个 .py，来自 {len(wheels)} 个 wheel：")
    for w in wheels:
        print(f"    {w.name}")

    print("\n  【关注的包】")
    print(f"  {'包名':<18} {'顶层import':<10} {'函数内':<8} 判断")
    print("  " + "-" * 64)
    for m in sorted(WATCH):
        t = len(top_all.get(m, []))
        n = len(nested_all.get(m, []))
        if t:
            verdict = "**硬依赖**，装不上就必炸"
        elif n:
            verdict = "可选，只在特定函数里用"
        else:
            verdict = "没被 import"
        if t or n:
            print(f"  {m:<18} {t:<10} {n:<8} {verdict}")
        else:
            print(f"  {m:<18} {t:<10} {n:<8} {verdict}")

    # 顶层 import 的完整清单，用来和 pip 解析出的依赖对比
    print("\n  【全部顶层 import 的第三方模块】")
    stdlib = set(sys.stdlib_module_names)
    third = sorted(m for m in top_all if m not in stdlib and m)
    for m in third:
        print(f"    {m:<24} 出现在 {len(top_all[m])} 个文件")

    if top_all.get("healpy"):
        print("\n  >>> healpy 是**顶层** import，位置：")
        for f in top_all["healpy"][:12]:
            print(f"      {f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""把打过补丁的上游代码复制成一份可运行的副本，并去掉 cmbagent 的硬依赖。

## 为什么不直接改 vendor/

`vendor/Denario-upstream/` 是**上游原样的存档**，它的价值就在于"和官方一致
（只加上我们那几处 gateway 补丁）"。把 `import cmbagent` 删掉会让它不再能
逐字对照官方仓库。所以：

    vendor/Denario-upstream/   <- 原样 + 仅 gateway 补丁（可对照官方）
    upstream_run/denario_runtime/  <- 可运行副本（额外去掉 cmbagent）

## 为什么要去掉 cmbagent

`vendor/Denario-upstream/denario/denario.py` 第 8 行是**顶层** `import cmbagent`：

    import cmbagent            # L8
    from cmbagent import preprocess_task   # L21

而 `denario/__init__.py` 又会 `from .denario import Denario, ...`，于是
**连 `import denario.config` 都会失败**——整个包被这一个第三方依赖卡死。
实测在 Python 3.12 下：

    denario.config    -> ModuleNotFoundError: No module named 'cmbagent'

### cmbagent 为什么不好装

PyPI 上 `cmbagent` 的 `requires_dist` 有 35 条，其中包含一整套宇宙学与重型
科学栈：`camb`、`cobaya`、`healpy`、`astropy`、`emcee`、`xgboost`、`streamlit`、
`scikit-learn`、`statsmodels`、`linearmodels`、`h5py`……在 Windows 上编译
`healpy` / `camb` 需要 Fortran 与 C 编译器，成本很高。

### 去掉之后损失什么

`cmbagent` 是论文里 **III B / III D / III E 三个阶段的规划-控制后端**
（`planning_and_control_context_carryover`）。去掉它意味着：

| 阶段 | 能跑吗 | 说明 |
|---|---|---|
| III B idea | ✅ | `mode="fast"` 走 langgraph，不用 cmbagent |
| III C novel | ✅ | 走 langgraph |
| III D method | ✅ | `mode="fast"` 走 langgraph |
| III E results | ⚠️ | 上游此处**只**有 cmbagent 路径，跑不了 |
| III F paper | ✅ | 走 langgraph（`cmbagent_keywords=False` 时不调 cmbagent） |
| III G referee | ✅ | 走 langgraph |

**III E 是论文最核心的分析阶段**（代码执行 + 规划-控制深度循环），这里跑不到，
必须如实标注，不能假装跑通了。

## 做法

副本里把 `cmbagent` 换成一个**会在被调用时大声报错**的替身模块
（`_cmbagent_stub.py`）：import 能过，但真调用到就抛清晰异常并说明原因。
比"静默返回假数据"安全得多——后者会让人以为跑通了。
"""

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "vendor" / "Denario-upstream" / "denario"
DST = ROOT / "upstream_run" / "denario_runtime"

STUB_NAME = "_cmbagent_stub.py"

STUB = '''"""cmbagent 的替身 —— 仅让 import 通过，被调用时明确报错。

这个文件**不是** cmbagent 的替代实现。它存在的唯一理由是：上游
``denario.py`` 顶层有 ``import cmbagent``，而 cmbagent 在 Windows 上要拉一整套
宇宙学依赖（camb / cobaya / healpy / astropy …），编译成本很高。

为什么不做成"能用"的替身：cmbagent 承担的是论文 III B/D/E 的**规划-控制**
循环（planner → controller → 多智能体迭代），不是几个函数调用的壳。写个假实现
只会产出看似合理、实则无意义的结果——那比直接失败更糟。

所以这里**只保证 import 通过**，任何真实调用都会抛异常并说明应该怎么办。
"""

_PLANNING_FUNCS = (
    "planning_and_control_context_carryover",
    "planning_and_control",
)

_MSG = (
    "cmbagent 未安装，而这段代码需要它。\\n"
    "\\n"
    "cmbagent 是论文 III B / III D / III E 的规划-控制后端。它不在本环境里，"
    "原因是在 Windows 上安装它会拉入 camb / cobaya / healpy / astropy 等"
    "需要 Fortran/C 编译器的宇宙学依赖。\\n"
    "\\n"
    "能用的替代路径：这三个阶段改用 mode='fast'（langgraph 后端），"
    "上游自己描述为 \\"faster but less reliable\\"，两者图结构一致、"
    "规划-控制的深度不同。\\n"
    "\\n"
    "要真的用 cmbagent：在 Linux/WSL 或 conda 环境里 "
    "python tools/patch_upstream_gateway.py --apply 之后 pip install cmbagent。"
)


def __getattr__(name):
    """任何属性访问都返回一个"调用即报错"的桩函数。

    用 __getattr__ 而不是逐个定义，是为了让上游将来新增的 cmbagent 调用
    也能被同样清晰地拦住，而不是变成 AttributeError。
    """
    def _stub(*_args, **_kwargs):
        raise RuntimeError(f"cmbagent.{name}() 不可用：\\n\\n{_MSG}")

    _stub.__name__ = name
    _stub.__doc__ = _MSG
    return _stub
'''


def build() -> int:
    if not SRC.is_dir():
        print(f"  找不到上游源码 {SRC}")
        return 1

    print(f"  源（上游原样 + gateway 补丁）：{SRC}")
    print(f"  目标（可运行副本）：{DST}")

    if DST.exists():
        shutil.rmtree(DST)
    shutil.copytree(SRC, DST, ignore=shutil.ignore_patterns(
        "__pycache__", "*.pyc", "*.upstream-orig"))

    # --- 1. 放入 cmbagent 替身 -------------------------------------------
    (DST / STUB_NAME).write_text(STUB, encoding="utf-8")
    print(f"  写入 {STUB_NAME}")

    # --- 2. 把上游文件里的 cmbagent 换成替身 -------------------------------
    # 上游四种写法都要处理：
    #   import cmbagent
    #   from cmbagent import preprocess_task
    #   cmbagent.xxx(...)             <- 运行时调用，替身的 __getattr__ 会拦
    #   from .prompts import ..., cmbagent_keywords_prompt   <- 名字里有 cmbagent 但不是模块
    changed: list[str] = []
    for py in sorted(DST.rglob("*.py")):
        if py.name == STUB_NAME:
            continue
        t = py.read_text(encoding="utf-8")
        orig = t

        # 用**相对导入**（`from . import _cmbagent_stub`），不用绝对导入。
        # 原因是副本的包名是 denario_runtime 而不是 denario，写死绝对名字会坏：
        # 第一版就是这么写的（import denario._cmbagent_stub），实测
        # ModuleNotFoundError: No module named 'denario'。
        # 相对导入对包名无所谓，副本改叫什么都能用。
        #
        # 顶层文件的相对导入是 `from . import`；子目录里的要退一级
        # （paper_agents/paper_node.py -> `from .. import`）。
        depth = len(py.relative_to(DST).parts) - 1     # 0 = 包根
        dots = "." * (depth + 1)

        t = re.sub(r"^(\s*)import cmbagent\s*$",
                   rf"\1from {dots} import _cmbagent_stub as cmbagent"
                   rf"  # [runtime-copy] 见 _cmbagent_stub.py",
                   t, flags=re.M)

        def _from_sub(m: re.Match, _dots=dots) -> str:
            # _dots 显式绑定成默认参数：它来自外层循环变量。虽然 re.sub 是在
            # 同一次迭代里立即回调（取到的就是当次的值，实测输出正确），
            # 但让闭包依赖"立刻被调用"这个前提太脆，绑定一次到位。
            names = m.group(2).strip()
            return (f"{m.group(1)}from {_dots} import _cmbagent_stub"
                    f"  # [runtime-copy] 原为 from cmbagent import {names}\n"
                    f"{m.group(1)}{names.split(',')[0].strip()} = "
                    f"_cmbagent_stub.{names.split(',')[0].strip()}")

        t = re.sub(r"^(\s*)from cmbagent import ([^\n#]+?)\s*$", _from_sub, t, flags=re.M)

        if t != orig:
            py.write_text(t, encoding="utf-8")
            changed.append(py.relative_to(DST).as_posix())

    print(f"  替换 cmbagent 导入的文件（{len(changed)} 个）：")
    for c in changed:
        print(f"    {c}")

    # --- 3. 验证没有遗留的裸 cmbagent 导入 --------------------------------
    leftovers: list[str] = []
    for py in sorted(DST.rglob("*.py")):
        if py.name == STUB_NAME:
            continue
        for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            s = line.strip()
            if s in ("import cmbagent",) or s.startswith("from cmbagent import"):
                leftovers.append(f"{py.relative_to(DST).as_posix()}:{i}  {s}")
    if leftovers:
        print("  !! 仍有未替换的 cmbagent 导入：")
        for x in leftovers:
            print(f"    {x}")
        return 1
    print("  没有遗留的裸 cmbagent 导入 ✓")

    print()
    print("  完成。用这个副本跑：")
    print("    .\\.python312\\python.exe tools/run_upstream_demo.py --runtime upstream_run/denario_runtime")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="生成去 cmbagent 的可运行上游副本")
    ap.add_argument("--check", action="store_true", help="只检查现状")
    args = ap.parse_args()

    if args.check:
        print("可运行副本状态")
        print("=" * 66)
        print(f"  {DST}：" + ("存在" if DST.is_dir() else "不存在"))
        if DST.is_dir():
            n = len(list(DST.rglob("*.py")))
            print(f"    {n} 个 .py，含替身 {(DST/STUB_NAME).is_file()}")
        return 0
    return build()


if __name__ == "__main__":
    raise SystemExit(main())

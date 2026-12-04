"""搭出上游 Denario 的可运行环境（专用 venv，不污染宿主）。

这个脚本把踩过的坑按顺序固化下来。每一步都写了**为什么**，因为跳过任何一步
都会以别的形式报错，而那些报错通常离真因很远（最典型的是"模型找不到"其实是
模型名默认值硬编码）。

## 环境长什么样

    .python312full/     NuGet 拿到的完整 Python 3.12.10（含 venv/ensurepip）
    .venv-upstream/     上游专用 venv（本脚本的产物，宿主 Python 3.10 不受影响）

两者都在 .gitignore 里，可随时删掉重建。

## 四个坑，按踩到的顺序

### 坑 1：python.org 的安装包装不上

`python-3.12.10-amd64.exe` 即使传 `InstallAllUsers=0` 也会挂住。实测盯 60 秒：

    第 5s … 第 60s   CPU=0s  内存=2.6MB（完全不动）
    目标目录 -> False（始终没被创建）

零 CPU + 内存不动 + 目录不出现 = **在等 UAC 提权对话框**。当前用户不是管理员，
非交互会话里没有对话框可点。`InstallAllUsers=0` 并不代表不需要提权：
bootstrapper 在写 launcher、文件关联等位置时仍会请求提升。

**解法**：`setup_python312_nuget.py` 从 nuget.org 取官方发布的 `python` 包
（完整标准库 zip，14.5 MB，无安装器、无注册表、无提权）。实测含
`Lib/venv` 与 `Lib/ensurepip`——这两个正是 embeddable 包缺的。

### 坑 2：embeddable 包建不了 venv

`.python312/` 用的是 `python-3.12.10-embed-amd64.zip`，它按设计砍掉了
`venv`、`ensurepip`、`setuptools`、`tkinter`。补 setuptools 可以靠装 wheel，
但 `venv`/`ensurepip` 是解释器的一部分，补不回来。所以要另取一份完整 Python。

### 坑 3：cmbagent 的 requires_dist 列了一堆根本没用到的重包

直接 `pip install cmbagent` 会在 `healpy` 上失败：

    Downloading healpy-1.20.1.tar.gz (66.3 MB)
    ERROR: Failed to build 'healpy' when installing build dependencies

healpy 在 Windows 上没有 wheel，编译它需要 C++ 编译器加 cfitsio/pkg-config。

但用 `tools/inspect_cmbagent_imports.py` 做 AST 分析后发现，
`healpy`、`camb`、`cobaya`（只在 base_agent 里用它的 YAML 加载器）、
`astropy`、`emcee`、`getdist`、`xgboost`、`scikit-learn`、`streamlit`、
`plotly`、`seaborn`、`yfinance`、`linearmodels` 这些**在代码里一次都没被
import**，纯粹是作者面向宇宙学顺手列的。

真正需要的是：`cmbagent_autogen`（autogen 的一个分支）、`pandas`、`numpy`、
`matplotlib`、`docker`（导入但不真用）、`cobaya`（只用 YAML 加载器）、
`streamlit`、`ipython`、`mistralai`（版本有要求，见坑 5）、`arxiv`。

**解法**：`pip install --no-deps cmbagent cmbagent_autogen`，
再按实际 import 报错逐个补。

### 坑 4：cmbagent 与 langgraph 模式对 openai 的版本要求互斥

    cmbagent_autogen  requires  openai==1.99.9
    langchain-openai  requires  openai>=2.45.0
    fhlmi / litellm   requires  openai>=2.x

**这两个装不进同一个环境。** 这不是配置问题，是真实的版本冲突。

所以本仓库有**两套环境**，对应上游自己的两种模式：

| 上游模式 | 环境 | 说明 |
|---|---|---|
| `fast`（langgraph） | `.python312/` | 走 langchain-openai，需 openai>=2 |
| `cmbagent` | `.venv-upstream/` | 走 cmbagent_autogen，需 openai==1.99.9 |

上游 `denario.py` 的 `mode` 参数本来就在这两条路之间切，所以按模式拆环境与
上游的设计是一致的，不是我们硬拆的。

### 坑 5：mistralai 新版没有顶层 Mistral

`cmbagent/ocr.py` 顶层 `from mistralai import Mistral, DocumentURLChunk`。
mistralai 3.x 改成了命名空间包，顶层拿不到 `Mistral`，于是
`import cmbagent` 直接 ImportError。降到 `mistralai==1.12.4` 解决。

注意 `cmbagent/__init__.py` 里还顶层导入了 `.ocr` 和 `.arxiv_downloader`，
所以这两个模块的可导入性是 `import cmbagent` 的硬前提——`arxiv` 也要装上。

### 坑 6：gateway 的 base_url 与模型名（本仓库自己的补丁）

cmbagent 和上游 denario 一样，客户端全写死官方端点，`get_model_config()`
返回的 dict 里**没有 `base_url`**。而且它还硬编码了模型名
（`gpt-4.1-2025-04-14`、`o3-mini-2025-01-31` 等），凡是没显式传模型的代码路径
都会拿这些名字去请求网关，网关回 `model not found`。

**解法**：`patch_cmbagent_gateway.py`，详见那个脚本的文档字符串。

## 用法

    python tools/setup_upstream_env.py            # 全流程
    python tools/setup_upstream_env.py --check    # 只检查
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FULL_PY = ROOT / ".python312full"
VENV = ROOT / ".venv-upstream"
VPY = VENV / "Scripts" / "python.exe"

#: 上游 pyproject 的直接依赖里，**fast 模式**（langgraph）需要的部分。
#: 注意这里刻意不装 cmbagent——它要 openai==1.99.9，和这些冲突（坑 4）。
FAST_MODE = [
    "langchain-google-genai",
    "langchain-anthropic>=0.3.10",
    "langchain-openai>=0.3.12",
    "langgraph>=0.3.25",
    "google-cloud-aiplatform",
    "google-ai-generativelanguage>=0.6.17",
    "flatbuffers>=24.12.23",
    "filelock>=3.17.0",
    "pymupdf",
    "pillow",
    "jsonschema",
    "futurehouse-client",
    "json5",
    "python-dotenv",
    "tqdm",
]

#: cmbagent 代码里**真正 import** 的包（不是它 requires_dist 里声明的那些）。
#: 这份清单是 `inspect_cmbagent_imports.py` 的 AST 分析结果，不是抄来的。
CMBAGENT_REAL = [
    "openai==1.99.9",          # cmbagent_autogen 硬钉这个版本
    "asyncer==0.0.8",          # cmbagent_autogen 硬钉
    "anyio<5.0.0",
    "diskcache",
    "docker",                  # 导入但执行走本地，不需要 Docker Desktop
    "httpx<1",
    "pandas",
    "pillow",
    "termcolor",
    "tiktoken",
    "websocket-client",
    "matplotlib",
    "streamlit",
    "ipython",
    "fastapi",
    "uvicorn[standard]",
    "websockets",
    "python-multipart",
    "aiohttp",
    "ruamel.yaml",
    "jsonref==1.1.0",
    "mistralai==1.12.4",       # 坑 5：新版没有顶层 Mistral
    "cobaya",                  # base_agent.py 只借它的 YAML 加载器
    "arxiv",                   # cmbagent/__init__.py 顶层导入 arxiv_downloader
]


def run(cmd: list[str], desc: str, quiet: bool = True) -> int:
    print(f"\n  -> {desc}")
    r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        print(f"     失败（退出码 {r.returncode}）")
        tail = (r.stderr or r.stdout or "").strip().splitlines()
        for line in tail[-12:]:
            print(f"     {line}")
        return r.returncode
    if not quiet:
        for line in (r.stdout or "").strip().splitlines()[-6:]:
            print(f"     {line}")
    else:
        # 只报"装了什么"，不报中间过程
        for line in (r.stdout or "").splitlines():
            if line.startswith("Successfully installed"):
                print(f"     {line[:150]}")
    return 0


def pip(args: list[str], desc: str) -> int:
    return run([str(VPY), "-m", "pip", "install",
                "--disable-pip-version-check", "--no-input", *args], desc)


def check_only() -> int:
    print("上游 Denario 环境状态")
    print("=" * 70)
    print(f"  完整 Python : {FULL_PY}"
          f"  {'存在' if (FULL_PY / 'python.exe').is_file() else '** 缺'}")
    for m in ("venv", "ensurepip"):
        print(f"    Lib/{m:<12} {'OK' if (FULL_PY / 'Lib' / m).is_dir() else '** 缺'}")
    print(f"  venv        : {VENV}  {'存在' if VPY.is_file() else '** 缺'}")

    if not VPY.is_file():
        print("\n  还没建好，跑一次不带 --check 的命令")
        return 1

    r = subprocess.run(
        [str(VPY), "-c",
         "import sys;print(sys.version.split()[0])"],
        capture_output=True, text=True, check=False,
    )
    print(f"    Python 版本 : {r.stdout.strip()}")

    # 逐个真的 import 一下，而不是看 pip list。
    # pip list 显示"已安装"不等于"能导入"——mistralai 3.x 就是个反例：
    # 装是装上了，但 cmbagent 要的顶层名字拿不到。
    probe = (
        "import importlib,sys\n"
        "mods=['cmbagent','autogen','autogen.coding','pandas','numpy','matplotlib',"
        "'cobaya.yaml','mistralai','arxiv','langgraph','langchain_openai']\n"
        "bad=[]\n"
        "for m in mods:\n"
        "    try: importlib.import_module(m)\n"
        "    except Exception as e: bad.append((m,type(e).__name__))\n"
        "print('OK' if not bad else 'BAD '+repr(bad))\n"
    )
    r = subprocess.run([str(VPY), "-c", probe], capture_output=True, text=True, check=False)
    out = (r.stdout or "").strip()
    if out.startswith("OK"):
        print("    关键模块导入 : 全部 OK")
    else:
        print(f"    关键模块导入 : ** {out}")

    # 两套环境的 openai 版本必然不同，这正是坑 4 的体现，把它显式打出来
    for name, py in (("venv (cmbagent)", VPY),
                     ("embeddable (fast)", ROOT / ".python312" / "python.exe")):
        if py.is_file():
            r = subprocess.run(
                [str(py), "-c",
                 "import openai;print(openai.__version__)"],
                capture_output=True, text=True, check=False,
            )
            v = (r.stdout or "").strip()
            if v:
                print(f"    {name:<20} openai {v}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="搭上游 Denario 的可运行环境")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--skip-fast", action="store_true",
                    help="不装 fast 模式（langgraph）那组依赖")
    args = ap.parse_args()

    if args.check:
        return check_only()

    print("搭上游 Denario 环境")
    print("=" * 70)

    # 第 1 步：完整 Python（坑 1、2）
    if not (FULL_PY / "python.exe").is_file():
        rc = run([sys.executable, str(ROOT / "tools" / "setup_python312_nuget.py")],
                 "取完整 Python 3.12（NuGet，免管理员）", quiet=False)
        if rc:
            return rc
    else:
        print(f"  [1/5] 完整 Python 已在 {FULL_PY}")

    # 第 2 步：建 venv
    if not VPY.is_file():
        rc = run([str(FULL_PY / "python.exe"), "-m", "venv", str(VENV)], "建 venv")
        if rc:
            return rc
    else:
        print(f"  [2/5] venv 已存在 {VENV}")

    # 第 3 步：pip 基础设施
    if pip(["--upgrade", "pip", "setuptools", "wheel"], "升级 pip/setuptools/wheel"):
        return 1

    # 第 4 步：fast 模式依赖
    #         装它会把 openai 升到 2.x，所以必须**先**装；cmbagent 那步再降回来。
    #         顺序反了会让 cmbagent 被 langchain 的约束顶掉。
    if not args.skip_fast:
        if pip(FAST_MODE, "装 fast 模式依赖（langgraph/langchain 等）"):
            return 1

    # 第 5 步：cmbagent（坑 3、4、5）
    if pip(["--no-deps", "cmbagent", "cmbagent_autogen"],
           "装 cmbagent 与 cmbagent_autogen（--no-deps，跳过它声明但没用的重包）"):
        return 1
    if pip(CMBAGENT_REAL, "补上 cmbagent 代码里真正 import 的包"):
        return 1

    print()
    return check_only()


if __name__ == "__main__":
    raise SystemExit(main())

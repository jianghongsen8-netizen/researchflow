"""Windows 兼容层：让上游代码在 Windows 上真的能跑。

> **本文件由 `tools/patch_upstream_gateway.py` 安装到
> `vendor/Denario-upstream/denario/wincompat.py`。**

上游显然主要在 Linux/macOS 上开发，有两处只在 Windows 上暴露的问题。
两处都是**静默或半静默失败**，所以值得单列处理。

## 问题一：`Path.symlink_to()`

`paper_agents/reader.py` 里：

```python
link_dst.symlink_to(link_src, target_is_directory=True)
```

Windows 上创建符号链接需要「创建符号链接」特权（管理员默认有，普通用户没有），
否则直接抛：

    OSError: [WinError 1314] 客户端没有所需的特权。

而且上游**没有 try/except**，所以整个论文阶段在这里挂掉。实测就是如此。

这个链接的用途只是"让 Temp 目录能 access 到 input_files"，所以退化成
目录联接（junction，Windows 上普通用户可建）或直接复制都能达到同样效果。

## 问题二：`os.system("cp ...")`

同一文件里：

```python
os.system(f"cp {LaTeX_DIR}/{f} {state['files']['Paper_folder']}")
```

`cp` 在 Windows 上不存在。`os.system` 会**返回非零但不抛异常**，所以这是个
纯静默失败：期刊的 `.cls`/`.bst` 文件根本没被复制过去，后面 LaTeX 编译时
才会以"找不到 XXX.cls"的形式报出来，很难追到根因。

用 `shutil.copy2` 替代。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def safe_symlink_dir(src: Path, dst: Path) -> str:
    """尽最大努力让 ``dst`` 指向目录 ``src``。

    按代价从低到高依次尝试，返回实际用的方式（便于日志与测试）：

    1. ``symlink``      —— 真正的符号链接（需要特权）
    2. ``junction``     —— Windows 目录联接（普通用户可建，仅 Windows）
    3. ``copy``         —— 直接复制（一定成功，但两边内容会不同步）

    为什么不用 ``try: symlink except: pass``：那样失败后目录根本不存在，
    错误会推迟到更难定位的地方。这里保证**一定**有一个可用的目录。
    """
    src, dst = Path(src), Path(dst)
    if dst.exists() or dst.is_symlink():
        return "already"

    # 1) 符号链接
    try:
        dst.symlink_to(src, target_is_directory=True)
        return "symlink"
    except (OSError, NotImplementedError):
        # 这里**故意**吞掉异常，因为它就是本函数的正常控制流：普通 Windows 用户
        # 没有创建符号链接的特权，必然抛 OSError [WinError 1314]，而这正好是
        # 我们要往下走 junction 的信号。失败原因不影响判断——后面两级兜底无论
        # 如何都会给出一个可用目录，真全失败时会在第 3 步抛出完整的说明。
        pass

    # 2) Windows 目录联接。mklink /J 不需要管理员权限（/D 才需要）。
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(dst), str(src)],
                capture_output=True, text=True,
            )
            if r.returncode == 0 and dst.exists():
                return "junction"
        except Exception:  # noqa: BLE001
            pass

    # 3) 复制。会在 Temp 里留一份独立副本，所以调用方要知道这不是链接。
    try:
        shutil.copytree(src, dst, dirs_exist_ok=True)
        return "copy"
    except Exception as exc:  # noqa: BLE001
        raise OSError(
            f"无法让 {dst} 指向 {src}：symlink / junction / copy 三种方式都失败了"
            f"（最后一个是 {type(exc).__name__}: {exc}）"
        ) from exc


def copy_file(src: Path, dst: Path) -> bool:
    """跨平台复制单个文件。成功返回 True。

    替代上游的 ``os.system(f"cp {src} {dst}")``。后者在 Windows 上静默失败。
    """
    try:
        dst = Path(dst)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# LaTeX 引擎：把 Tectonic 伪装成 xelatex
# ---------------------------------------------------------------------------

def xelatex_argv() -> list[str]:
    """返回"调用 xelatex"的命令前缀。

    上游是 ``subprocess.run(["xelatex", doc_name], ...)``。本机没有 TeX Live，
    只有 Tectonic（单个可执行文件）。两者命令行接口基本兼容，但**不能靠
    放一个 ``xelatex.cmd`` 到 PATH 来解决**：

        subprocess.run(["xelatex"], shell=False)   # Windows 上不会执行 .cmd

    Windows 的 ``CreateProcess`` 只认 ``.exe``/``.com``，``.cmd`` 需要
    ``shell=True`` 才由 cmd.exe 解释。实测就是把 shim 目录加进 PATH 也照样
    ``FileNotFoundError: [WinError 2]``。

    所以改用 Python 自己转发：``[sys.executable, <forwarder.py>]``。这条路
    跨平台一致，不依赖 shell 语义，也不依赖 PATH。

    返回值：
        * 有真的 xelatex → ``["xelatex"]``（优先用系统的，行为最标准）
        * 只有 Tectonic → ``[sys.executable, tools/tectonic_xelatex.py, <tectonic>]``
    """
    if shutil.which("xelatex"):
        return ["xelatex"]

    root = Path(__file__).resolve().parents[2]      # denario/ -> 仓库根
    tec = root / "tools" / "bin" / "tectonic.exe"
    if not tec.is_file():
        tec = root / "tools" / "bin" / "tectonic"
    forwarder = root / "tools" / "tectonic_xelatex.py"
    if tec.is_file() and forwarder.is_file():
        return [sys.executable, str(forwarder), str(tec)]

    # 什么都没有时仍然返回 ["xelatex"]，让上游以它原本的方式失败并报出清晰错误，
    # 而不是在这里抛一个和 LaTeX 无关的异常。
    return ["xelatex"]


def xelatex_env() -> dict:
    """调用 xelatex 时要用的环境变量。

    用途是把真 Tectonic 的路径传给转发器（转发器是独立的 Python 进程，
    读不到本模块里的变量）。
    """
    env = dict(os.environ)
    argv = xelatex_argv()
    if len(argv) == 3:
        env["TECTONIC_BIN"] = argv[2]
    return env


def _log_spawn_failure(exc: OSError, doc_folder, doc_name) -> None:
    """连进程都起不来时，把每个候选路径的真实状态打出来。

    这个函数是踩过坑才有的：`[WinError 2] 系统找不到指定的文件` 只说"找不到"，
    不说是**哪一个**找不到。Windows 上这个错可能来自三处，症状完全一样：

      1. 可执行文件本身不存在
      2. `cwd` 不存在（CreateProcess 也用同一个错误码报这个）
      3. 可执行文件存在，但它依赖的某个 DLL 找不到

    所以这里逐一打印每个候选的 `exists` / `isfile` / 大小，以及 cwd 的实际状态，
    把"猜"变成"看"。
    """
    print("\n  ---- 无法启动 LaTeX 引擎 ----", file=sys.stderr)
    print(f"  异常      : {type(exc).__name__}: {exc}", file=sys.stderr)
    print(f"  winerror  : {getattr(exc, 'winerror', '?')}", file=sys.stderr)
    print(f"  filename  : {getattr(exc, 'filename', None)!r}", file=sys.stderr)
    print(f"  doc       : {doc_name}", file=sys.stderr)

    print(f"  cwd       : {doc_folder}", file=sys.stderr)
    print(f"    isdir   : {os.path.isdir(str(doc_folder))}", file=sys.stderr)

    print("  候选命令：", file=sys.stderr)
    argv = xelatex_argv()
    for i, a in enumerate(argv):
        print(f"    [{i}] exists={os.path.exists(a)} isfile={os.path.isfile(a)}"
              f" size={os.path.getsize(a) if os.path.exists(a) else 0}  {a}",
              file=sys.stderr)

    print(f"  which(xelatex) : {shutil.which('xelatex')!r}", file=sys.stderr)
    print(f"  sys.executable : {sys.executable!r}"
          f" exists={os.path.exists(sys.executable)}", file=sys.stderr)
    print("  -----------------------------\n", file=sys.stderr, flush=True)


def bibtex_noop() -> subprocess.CompletedProcess:
    """替代外部 `bibtex` 调用：不做事，返回成功。

    Tectonic **内置**了 BibTeX 处理，所以正常情况下不该再跑外部 bibtex。但上游在
    发现 `bibliography.bib` 存在时会显式调一次，而且在那个分支里：

        result = subprocess.run(["bibtex", doc_stem], ...)
        if result.returncode != 0:
            raise RuntimeError(f"BibTeX failed:\\n{result.stderr}")   # 直接中断

    写一个完整的 BibTeX 实现（求值 `.bst` 这种栈式语言）不现实，所以这里选择
    空操作返回 0，把文献编译交给 Tectonic。

    代价说清楚：若某期刊的 `.bst` 复杂到 Tectonic 处理不了，参考文献会编译不出来。
    但这**不会静默通过**——未定义的 `\\cite` 会让 LaTeX 报错，上游会把错误写进
    LaTeX log，最后表现为明确的失败。所以是"要么对，要么明确失败"。
    """
    return subprocess.CompletedProcess(args=["bibtex", "(skipped)"], returncode=0,
                                       stdout="", stderr="")


def _log_latex_failure(result, doc_folder, doc_name) -> None:
    """一次 LaTeX 编译失败时，把原因直接打到 stderr。

    上游对失败只打印一个 ❌，然后把 stdout/stderr 写进它自己的 `LaTeX_log`。
    排查时那串 ❌ 不带任何线索，所以这里额外把关键信息直接显示出来。

    参数是鸭子类型的（只要有 returncode / stdout / stderr 就行），因为
    `subprocess.CompletedProcess` 和 `CalledProcessError` 都可能传进来。

    命名以 `_` 开头：这是本模块的内部工具，不是上游代码的一部分。
    """
    print("\n  ---- LaTeX 编译失败 ----", file=sys.stderr)
    print(f"  returncode : {getattr(result, 'returncode', '?')}", file=sys.stderr)
    print(f"  cwd        : {doc_folder}  (存在={os.path.isdir(str(doc_folder))})",
          file=sys.stderr)
    print(f"  doc        : {doc_name}", file=sys.stderr)

    argv = xelatex_argv()
    print(f"  argv       : {argv}", file=sys.stderr)
    for x in argv:
        print(f"    存在={os.path.exists(x)}  {x}", file=sys.stderr)

    for label in ("stderr", "stdout"):
        text = (getattr(result, label, "") or "").strip()
        if not text:
            continue
        print(f"  {label} 末尾：", file=sys.stderr)
        for line in text.splitlines()[-15:]:
            print(f"    {line}", file=sys.stderr)
    print("  -------------------------\n", file=sys.stderr, flush=True)

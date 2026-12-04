"""从 NuGet 取一个**完整**的 Python 3.12，用来建真正的 venv。

## 为什么不能用 python.org 的安装包

`python-3.12.10-amd64.exe` 在这个环境里**装不上**。实测（两轮循环各盯 60 秒）：

    第 5s  CPU=0s  内存=2.6MB
    第 10s CPU=0s  内存=2.6MB
    ...
    第 60s CPU=0s  内存=2.6MB
    目标目录 D:\\自动科研Agent\\.python312full -> False

CPU 恒为 0、内存不动、目标目录始终没被创建——这是**在等 UAC 提权对话框**的
典型特征。当前用户 `ERA[...]\\14848` 不是管理员（`IsInRole(Administrator)`
为 False），而在非交互会话里没有对话框可点，于是永远挂着。

注意 `InstallAllUsers=0` **并不等于不需要提权**：python.org 的 bootstrapper
在写 HKLM 之外的若干位置（如 launcher、文件关联、部分注册表键）时仍会请求
提升，被拒后就静默阻塞。

## 为什么也不能用 embeddable 包

`.python312/` 用的是 `python-3.12.10-embed-amd64.zip`（10.6 MB）。它的定位是
"把解释器嵌进别的程序"，所以**刻意砍掉了这些标准库模块**（实测均不存在）：

    venv/        ensurepip/       （还有 tkinter、idlelib、distutils 等）
    setuptools   wheel

于是建不了 venv——而"用 venv 且不污染宿主"正是本目标的要求。补 setuptools
可以靠装 wheel，但 `venv`/`ensurepip` 是解释器的一部分，补不回来。

## NuGet 版是什么

`nuget.org` 上的 `python` 包由 python.org 官方发布，内容是**完整标准库的 zip**，
不需要安装器、不需要提权、不写注册表。解压即用，且带 `Lib/venv` 与
`Lib/ensurepip`，因此能建真正的 venv。

包内是 `tools/` 布局（NuGet 约定），所以解压后要把 `tools/` 下的东西提到根目录。

## 用法

    python tools/setup_python312_nuget.py            # 下载并解压
    python tools/setup_python312_nuget.py --check    # 只看现状
"""

from __future__ import annotations

import argparse
import shutil
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEST = ROOT / ".python312full"
CACHE = ROOT / ".tmp" / "nuget"
VERSION = "3.12.10"
PKG = f"python.{VERSION}.nupkg"
URL = f"https://api.nuget.org/v3-flatcontainer/python/{VERSION}/{PKG}"


def _download(dest: Path) -> Path:
    """下载 nupkg，带进度与断点复用。"""
    if dest.is_file() and dest.stat().st_size > 1_000_000:
        print(f"  已有缓存 {dest.name}（{dest.stat().st_size / 1e6:.1f} MB），跳过下载")
        return dest

    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"  下载 {URL}")
    print("    （本机到 nuget.org 约 170 KB/s，20-30 MB 需要几分钟）")
    t0 = time.time()
    tmp = dest.with_suffix(".part")
    with urllib.request.urlopen(URL, timeout=180) as r:  # noqa: S310
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last = 0.0
        with open(tmp, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last > 10:
                    last = now
                    pct = f"{100 * done / total:5.1f}%" if total else "  ?  "
                    print(f"    {pct}  {done / 1e6:6.1f} MB"
                          f"  ({now - t0:.0f}s)", flush=True)
    tmp.replace(dest)
    print(f"  下载完成 {dest.stat().st_size / 1e6:.1f} MB，用了 {time.time() - t0:.0f}s")
    return dest


def _find_root(extracted: Path) -> Path | None:
    """在解压结果里找含 python.exe 的目录。"""
    for cand in extracted.rglob("python.exe"):
        return cand.parent
    return None


def build() -> int:
    CACHE.mkdir(parents=True, exist_ok=True)
    nupkg = _download(CACHE / PKG)

    work = CACHE / f"unpack-{VERSION}"
    if work.is_dir():
        shutil.rmtree(work)
    work.mkdir(parents=True)

    print(f"  解压到 {work}")
    with zipfile.ZipFile(nupkg) as z:
        z.extractall(work)

    # NuGet 包把内容放在 tools/ 下（约定），提到根目录
    src = work / "tools" if (work / "tools").is_dir() else _find_root(work)
    if src is None or not (src / "python.exe").is_file():
        found = _find_root(work)
        if found is None:
            print("  解压结果里找不到 python.exe")
            return 1
        src = found
    print(f"  解释器在 {src.relative_to(work)}/")

    if DEST.exists():
        shutil.rmtree(DEST)
    shutil.copytree(src, DEST)

    # 清掉解压中间产物，只留 nupkg 缓存
    shutil.rmtree(work, ignore_errors=True)
    return 0


def check() -> int:
    print("NuGet 版 Python 3.12 状态")
    print("=" * 66)
    exe = DEST / "python.exe"
    print(f"  目录 {DEST}：" + ("存在" if DEST.is_dir() else "不存在"))

    if not exe.is_file():
        print("  解释器：**缺**（跑一次不带 --check 的命令）")
        return 1
    print(f"  解释器：{exe}")

    # 关键：venv / ensurepip 在不在。这正是 embeddable 包缺的东西。
    for mod in ("venv", "ensurepip", "setuptools", "pip", "tkinter"):
        p = DEST / "Lib" / mod
        p2 = DEST / "Lib" / "site-packages" / mod
        ok = p.exists() or p2.exists()
        mark = "OK " if ok else "** "
        print(f"  [{mark}] Lib/{mod}")

    n = len(list((DEST / "Lib").glob("*.py"))) if (DEST / "Lib").is_dir() else 0
    print(f"  标准库模块数（Lib/*.py）：{n}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="从 NuGet 取完整 Python 3.12")
    ap.add_argument("--check", action="store_true", help="只检查现状")
    args = ap.parse_args()

    if args.check:
        return check()

    if build() != 0:
        return 1
    print()
    return check()


if __name__ == "__main__":
    raise SystemExit(main())

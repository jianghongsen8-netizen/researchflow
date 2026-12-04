"""免安装地准备一个 Python 3.12（embeddable 包），供上游 Denario 使用。

## 为什么不能用官方安装程序

python.org 的 ``python-3.12.x-amd64.exe`` 即使加 ``/quiet InstallAllUsers=0``
**仍然需要提权**，本机当前用户不是管理员，实测卡在权限提示上（进程存在但
CPU 占用为 0，安装目录始终没被创建）。所以安装程序这条路走不通。

## 为什么用 embeddable 包

``python-3.12.10-embed-amd64.zip`` 只有 10.6 MB，**解压即用，不需要安装、
不需要管理员权限、不写注册表、不碰系统 PATH**。缺点是没有 pip 和 venv，
需要手工补齐——下面的步骤就是把这两件事做掉。

## 做了什么

1. 下载 embeddable zip 并解压到 ``.python312/``（在仓库内，不进主库）
2. 改 ``python312._pth``：去掉 ``import site`` 的注释，并加一行
   ``Lib\\site-packages`` —— 这是让 pip 装进去的包能被 import 的关键，
   embeddable 包默认**关掉了 site-packages**，不补这一步装了也 import 不到
3. 用 get-pip.py 装 pip
4. 验证能用

## 用法

    python tools/setup_embeddable_python.py
    python tools/setup_embeddable_python.py --check     # 只检查现状
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / ".python312"
CACHE = ROOT / "tools" / "bin"

VERSION = "3.12.10"
ZIP_URL = f"https://www.python.org/ftp/python/{VERSION}/python-{VERSION}-embed-amd64.zip"
GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"


def python_exe() -> Path:
    return TARGET / "python.exe"


def is_ready() -> bool:
    """已经可用就返回 True（能 import 且能跑 pip）。"""
    py = python_exe()
    if not py.is_file():
        return False
    try:
        r = subprocess.run([str(py), "-c", "import sys; print(sys.version)"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0 or "3.12" not in r.stdout:
            return False
        r2 = subprocess.run([str(py), "-m", "pip", "--version"],
                            capture_output=True, text=True, timeout=120)
        return r2.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def fetch(url: str, dst: Path) -> Path:
    """带进度地下载。已存在且大小 >1MB 就跳过。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_file() and dst.stat().st_size > 1024 * 1024:
        print(f"  已有 {dst.name}（{dst.stat().st_size/1024/1024:.1f} MB），跳过下载")
        return dst
    print(f"  下载 {url}")
    t0 = time.time()
    try:
        urllib.request.urlretrieve(url, dst)
    except Exception as exc:
        raise SystemExit(f"  下载失败: {type(exc).__name__}: {exc}") from exc
    dt = time.time() - t0
    mb = dst.stat().st_size / 1024 / 1024
    print(f"    {mb:.1f} MB，{dt:.0f}s（{mb*1024/max(dt,1):.0f} KB/s）")
    return dst


def fix_pth() -> Path:
    """让 embeddable 包能 import 到 pip 装的包。

    embeddable 包自带一个 ``python312._pth``，内容是：

        python312.zip
        .
        #import site          <- 默认被注释掉

    两处必须改：
      * 放开 ``import site``：否则 site 模块不运行，不处理 .pth 文件
      * 加 ``Lib\\site-packages``：否则 pip 装到那里也 import 不到

    这两步任缺一个，症状都是"pip 说装成功了，但 import 就是找不到"。
    """
    pth = TARGET / "python312._pth"
    if not pth.is_file():
        raise SystemExit(f"  找不到 {pth}——embeddable 包结构不符预期")

    lines = pth.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    have_site_pkg = False
    site_uncommented = False

    for raw in lines:
        s = raw.strip()
        if s.replace(" ", "").lower() == "#importsite":
            out.append("import site")
            site_uncommented = True
            continue
        if s.lower() == "import site":
            out.append("import site")
            site_uncommented = True
            continue
        if s.replace("/", "\\").lower() == "lib\\site-packages":
            have_site_pkg = True
        out.append(raw)

    if not site_uncommented:
        out.append("import site")
    if not have_site_pkg:
        out.append("Lib\\site-packages")

    pth.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"  已修 {pth.name}：import site={'开' if site_uncommented else '补上'}, "
          f"site-packages={'原有' if have_site_pkg else '补上'}")
    return pth


def bootstrap_pip() -> int:
    """装 pip。embeddable 包不自带 pip。"""
    (TARGET / "Lib" / "site-packages").mkdir(parents=True, exist_ok=True)
    get_pip = CACHE / "get-pip.py"
    fetch(GET_PIP_URL, get_pip)

    print("  用 get-pip.py 安装 pip（本机约 170 KB/s，这一步可能要 1-2 分钟）")
    t0 = time.time()
    r = subprocess.run([str(python_exe()), str(get_pip),
                        "--no-warn-script-location"],
                       capture_output=True, text=True, timeout=1800)
    print(f"  退出码 {r.returncode}，用了 {time.time()-t0:.0f}s")
    tail = (r.stdout or "").strip().splitlines()[-4:]
    for line in tail:
        print(f"    {line}")
    if r.returncode != 0:
        err = (r.stderr or "").strip().splitlines()[-6:]
        for line in err:
            print(f"    [stderr] {line}")
        return r.returncode
    return 0


def prepare() -> int:
    print(f"准备 Python {VERSION}（embeddable，免安装免管理员）")
    print("=" * 68)

    if is_ready():
        print(f"  已经可用：{python_exe()}")
        _report()
        return 0

    # --- 解压 -------------------------------------------------------------
    if TARGET.is_dir() and python_exe().is_file():
        print(f"  {TARGET} 已存在，跳过解压")
    else:
        zf = fetch(ZIP_URL, CACHE / f"python-{VERSION}-embed-amd64.zip")
        if TARGET.exists():
            shutil.rmtree(TARGET)
        TARGET.mkdir(parents=True, exist_ok=True)
        print(f"  解压到 {TARGET}")
        with zipfile.ZipFile(zf) as z:
            z.extractall(TARGET)
    print(f"  python.exe: {python_exe().is_file()}")

    r = subprocess.run([str(python_exe()), "-c", "import sys; print(sys.version)"],
                       capture_output=True, text=True, timeout=60)
    print(f"  版本: {r.stdout.strip() or r.stderr.strip()}")

    # --- 修 ._pth 与装 pip ------------------------------------------------
    fix_pth()
    if bootstrap_pip() != 0:
        print("\n  pip 安装失败。")
        return 1

    # --- 验证 -------------------------------------------------------------
    print()
    if is_ready():
        print("  准备完成 ✓")
        _report()
        return 0
    print("  仍然不可用——检查上面的输出。")
    return 1


def _report() -> None:
    py = python_exe()
    r = subprocess.run([str(py), "-m", "pip", "--version"],
                       capture_output=True, text=True, timeout=120)
    print(f"    {r.stdout.strip() or r.stderr.strip()}")
    print()
    print("  这是**没有 venv 的裸解释器**，直接把它当 venv 用即可：")
    print(f'    "{py}" -m pip install <包名>')
    print("  说明：embeddable 包不带 venv 模块，所以不做 venv 隔离。")
    print(f"  它完全在仓库内（{TARGET.name}/），不碰系统 PATH 与注册表，")
    print("  已加入 .gitignore。")


def main() -> int:
    ap = argparse.ArgumentParser(description=f"免安装准备 Python {VERSION}")
    ap.add_argument("--check", action="store_true", help="只检查现状")
    args = ap.parse_args()

    if args.check:
        print(f"Python {VERSION}（embeddable）状态")
        print("=" * 68)
        print(f"  目录 {TARGET}：" + ("存在" if TARGET.is_dir() else "不存在"))
        print(f"  python.exe：" + ("有" if python_exe().is_file() else "没有"))
        print(f"  可用（含 pip）：{'是' if is_ready() else '否'}")
        return 0
    return prepare()


if __name__ == "__main__":
    raise SystemExit(main())

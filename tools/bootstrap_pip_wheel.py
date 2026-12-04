"""给 embeddable Python 装 pip —— 直接下 wheel，绕开 get-pip.py。

## 为什么不用 get-pip.py

``get-pip.py`` 把 pip 的 wheel 以 base85 内嵌在脚本里，运行时解到一个临时目录：

    tmpdir = tempfile.mkdtemp()
    pip_zip.extractall(tmpdir)          # <- 这里 WinError 5

在本机的沙箱下，``mkdtemp()`` 能成功建出目录，但紧接着 ``extractall`` 建第一层
子目录（``<tmpdir>\\pip``）就被拒绝，而手工 ``os.makedirs()`` 建同样路径却没问题。
不去深挖这个差异了——直接下 pip 的 wheel 更可控，也更透明（能看到下了什么版本）。

## 做什么

1. 从 PyPI 拿 pip 的 wheel URL
2. 下载到 ``tools/bin/`` 缓存
3. 解压到 ``.python312/Lib/site-packages/``
4. 验证 ``python -m pip --version``
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY312 = ROOT / ".python312"
PY = PY312 / "python.exe"
SITE_PACKAGES = PY312 / "Lib" / "site-packages"
CACHE = ROOT / "tools" / "bin"


def pypi_json(pkg: str) -> dict:
    with urllib.request.urlopen(f"https://pypi.org/pypi/{pkg}/json", timeout=60) as r:
        return json.load(r)


def pip_wheel_url() -> tuple[str, str]:
    """返回 (版本, wheel 下载地址)。"""
    d = pypi_json("pip")
    ver = d["info"]["version"]
    cands = [u for u in d["releases"][ver]
             if u["filename"].endswith(".whl") and "py3-none-any" in u["filename"]]
    if not cands:
        raise SystemExit(f"  pip {ver} 没有 py3-none-any wheel，无法这样安装")
    w = cands[0]
    return ver, w["url"]


def download(url: str, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_file() and dst.stat().st_size > 1024 * 500:
        print(f"  已有 {dst.name}（{dst.stat().st_size/1024/1024:.1f} MB），跳过下载")
        return dst
    print(f"  下载 {url}")
    t0 = time.time()
    urllib.request.urlretrieve(url, dst)
    mb = dst.stat().st_size / 1024 / 1024
    print(f"    {mb:.1f} MB，{time.time()-t0:.0f}s")
    return dst


def install_from_wheel(whl: Path) -> None:
    """把 wheel 解到 site-packages。

    普通情况下应该用 ``pip install``，但我们正是为了装 pip 才做这一步，
    所以只能手工解开。wheel 就是 zip，解开即可用（纯 Python 包，无需编译）。
    """
    SITE_PACKAGES.mkdir(parents=True, exist_ok=True)
    print(f"  解压到 {SITE_PACKAGES}")
    with zipfile.ZipFile(whl) as z:
        names = z.namelist()
        z.extractall(SITE_PACKAGES)
    print(f"    {len(names)} 个条目")

    # wheel 里的 .data/purelib、.data/platlib 需要挪到 site-packages 根部，
    # 否则 pip 的模块不在 import 路径上。pip 的 wheel 恰好有 .data/purelib。
    moved = 0
    for data_dir in list(SITE_PACKAGES.glob("*.data")):
        for sub in ("purelib", "platlib"):
            src = data_dir / sub
            if not src.is_dir():
                continue
            for item in src.iterdir():
                dst = SITE_PACKAGES / item.name
                if dst.exists():
                    if dst.is_dir():
                        shutil.rmtree(dst)
                    else:
                        dst.unlink()
                shutil.move(str(item), str(dst))
                moved += 1
        shutil.rmtree(data_dir, ignore_errors=True)
    # 脚本目录（pip.exe 之类）在本方案里用不到，但要保证 bin 目录存在
    if moved:
        print(f"    从 .data/ 挪出 {moved} 项")


def verify() -> bool:
    print("  验证：")
    r = subprocess.run([str(PY), "-m", "pip", "--version"],
                       capture_output=True, text=True, timeout=180)
    if r.returncode == 0:
        print(f"    {r.stdout.strip()}")
        return True
    print(f"    失败（退出码 {r.returncode}）")
    for line in (r.stderr or "").strip().splitlines()[-6:]:
        print(f"      {line}")
    return False


def main() -> int:
    print("给 embeddable Python 装 pip（直接下 wheel）")
    print("=" * 68)
    if not PY.is_file():
        print(f"  找不到 {PY}")
        print("  先跑 tools/setup_embeddable_python.py")
        return 1

    try:
        ver, url = pip_wheel_url()
    except SystemExit as e:
        print(e)
        return 1
    print(f"  PyPI 上 pip 最新版 {ver}")

    whl = download(url, CACHE / f"pip-{ver}-py3-none-any.whl")
    install_from_wheel(whl)

    if verify():
        print("\n  pip 就绪 ✓")
        print(f'  用法："{PY}" -m pip install <包名>')
        return 0
    print("\n  仍不可用。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

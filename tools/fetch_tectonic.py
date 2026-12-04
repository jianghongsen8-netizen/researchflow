"""下载并解压 Tectonic（单文件 TeX 引擎），放到 ``tools/bin/tectonic.exe``。

为什么需要它: 本机原先是**完全没有 LaTeX 工具链**的（``pdflatex``/``xelatex``/
``latexmk``/``miktex`` 都不存在），所以论文模块只能退化到内置的简化 PDF 写出器。
装上 Tectonic 之后就能编译出正式的 APS ``revtex4-2`` 排版。

Tectonic 的优点是很适合这种场景: 单个二进制、免安装、不碰系统 PATH，
宏包按需从网络抓取并缓存，首次之后基本是离线的。

用法::

    python tools/fetch_tectonic.py              # 装最新版
    python tools/fetch_tectonic.py --tag 0.17.0 # 指定版本
"""

from __future__ import annotations

import argparse
import io
import json
import socket
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "tools" / "bin"
RELEASES = "https://api.github.com/repos/tectonic-typesetting/tectonic/releases"


def _get(url: str, *, timeout: int = 120) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "denario-repro/0.1 (tectonic fetcher)",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _release(tag: str | None) -> dict:
    url = f"{RELEASES}/{'tags/' + tag if tag else 'latest'}"
    return json.loads(_get(url).decode("utf-8"))


def _pick_asset(release: dict) -> dict:
    """挑选 Windows x86_64 资产。优先 msvc（与官方 CI 一致）。"""
    assets = [a for a in release.get("assets", []) if a["name"].endswith(".zip")]
    for needle in ("x86_64-pc-windows-msvc", "x86_64-pc-windows-gnu"):
        for asset in assets:
            if needle in asset["name"]:
                return asset
    raise SystemExit(
        "没有找到 Windows 构建。可用资产:\n  "
        + "\n  ".join(a["name"] for a in assets)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="下载 Tectonic 到 tools/bin/")
    parser.add_argument("--tag", default=None, help="版本号，默认最新")
    parser.add_argument("--force", action="store_true", help="已存在也重新下载")
    args = parser.parse_args(argv)

    target = DEST / "tectonic.exe"
    if target.is_file() and not args.force:
        print(f"已存在: {target}")
        print("要覆盖请加 --force")
        return 0

    socket.setdefaulttimeout(180)
    release = _release(args.tag)
    asset = _pick_asset(release)
    print(f"版本   : {release['tag_name']}")
    print(f"资产   : {asset['name']}  ({asset['size'] / 1e6:.1f} MB)")

    blob = _get(asset["browser_download_url"])
    print(f"已下载 : {len(blob) / 1e6:.1f} MB")

    archive = zipfile.ZipFile(io.BytesIO(blob))
    members = [n for n in archive.namelist() if n.lower().endswith(".exe")]
    if not members:
        raise SystemExit(f"压缩包里没有 .exe: {archive.namelist()}")

    DEST.mkdir(parents=True, exist_ok=True)
    with archive.open(members[0]) as src:
        target.write_bytes(src.read())
    print(f"已安装 : {target}  ({target.stat().st_size / 1e6:.1f} MB)")
    print()
    print("验证:")
    print(f'  "{target}" --version')
    return 0


if __name__ == "__main__":
    sys.exit(main())

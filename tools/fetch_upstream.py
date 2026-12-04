"""重新下载 Denario 官方源码到 ``vendor/Denario-upstream``。

来源: https://github.com/Denario-AI/Denario （GPL-3.0）

用法::

    python tools/fetch_upstream.py            # 下载并解压，同时记录提交号
    python tools/fetch_upstream.py --force    # 覆盖已存在的目录

同时会:
* 把 LICENSE 复制到 ``vendor/LICENSE-GPL3.0.txt``
* 把来源提交信息写入 ``vendor/UPSTREAM_COMMIT.json``（便于核查复现基线）

之所以同时下载 PyPI sdist，是因为 sdist 与 GitHub 快照理论上应当一致，
两者对拍可以确认拿到的确实是发布版本。
"""

from __future__ import annotations

import argparse
import io
import json
import tarfile
import zipfile
from pathlib import Path

import requests

REPO = "Denario-AI/Denario"
BRANCHES = ("master", "main")
USER_AGENT = {"User-Agent": "Mozilla/5.0 (DenarioRepro fetch script)"}

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor"
TARGET = VENDOR / "Denario-upstream"


def download_github_snapshot(destination: Path) -> str:
    """下载并解压 GitHub 快照，返回使用的分支名。"""
    for branch in BRANCHES:
        url = f"https://codeload.github.com/{REPO}/zip/refs/heads/{branch}"
        try:
            response = requests.get(url, headers=USER_AGENT, timeout=300)
            response.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            print(f"  [{branch}] 失败: {type(exc).__name__}: {str(exc)[:120]}")
            continue

        destination.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            archive.extractall(VENDOR / "_extract")
        # zip 内层是一个 "Denario-<branch>/" 目录，把它搬到目标位置
        inner = VENDOR / "_extract" / f"Denario-{branch}"
        if not inner.is_dir():
            candidates = list((VENDOR / "_extract").iterdir())
            if not candidates:
                raise RuntimeError("解压后目录为空")
            inner = candidates[0]
        for item in inner.iterdir():
            target = destination / item.name
            if target.exists():
                if target.is_dir():
                    import shutil

                    shutil.rmtree(target)
                else:
                    target.unlink()
            item.rename(target)
        import shutil

        shutil.rmtree(VENDOR / "_extract", ignore_errors=True)
        print(f"  [OK] 分支 {branch}: {len(response.content)} 字节")
        return branch
    raise RuntimeError("GitHub 快照下载失败（master 与 main 都试过了）")


def record_commit() -> dict:
    """记录上游提交号，作为复现基线。"""
    try:
        data = requests.get(
            f"https://api.github.com/repos/{REPO}/commits/master",
            headers=USER_AGENT,
            timeout=60,
        ).json()
        info = {
            "repo": f"https://github.com/{REPO}",
            "sha": data.get("sha", ""),
            "date": (data.get("commit", {}).get("committer", {}) or {}).get("date", ""),
            "message": (data.get("commit", {}).get("message", "") or "").splitlines()[0],
            "source": "codeload zip refs/heads/master",
            "license": "GPL-3.0",
        }
    except Exception as exc:  # noqa: BLE001
        info = {"repo": f"https://github.com/{REPO}", "error": str(exc)[:200]}
    (VENDOR / "UPSTREAM_COMMIT.json").write_text(
        json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return info


def download_pypi_sdist() -> str | None:
    """下载最新的 PyPI sdist，用于与 GitHub 快照对拍。"""
    try:
        meta = requests.get("https://pypi.org/pypi/denario/json", headers=USER_AGENT, timeout=60).json()
        version = meta["info"]["version"]
        sdist = next(
            (f for f in meta["releases"][version] if f["filename"].endswith(".tar.gz")), None
        )
        if sdist is None:
            return None
        blob = requests.get(sdist["url"], headers=USER_AGENT, timeout=300).content
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
            archive.extractall(VENDOR / "pypi-sdist")
        print(f"  [OK] PyPI denario {version}: {len(blob)} 字节")
        return version
    except Exception as exc:  # noqa: BLE001
        print(f"  [跳过] PyPI sdist 下载失败: {type(exc).__name__}: {str(exc)[:120]}")
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="下载 Denario 官方源码")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的 vendor 目录")
    args = parser.parse_args()

    if TARGET.exists() and not args.force:
        print(f"{TARGET} 已存在。用 --force 覆盖。")
        return 0

    VENDOR.mkdir(parents=True, exist_ok=True)
    print("1. 下载 GitHub 快照…")
    branch = download_github_snapshot(TARGET)

    print("2. 复制 LICENSE…")
    license_src = TARGET / "LICENSE"
    if license_src.is_file():
        (VENDOR / "LICENSE-GPL3.0.txt").write_bytes(license_src.read_bytes())
        print("  [OK] vendor/LICENSE-GPL3.0.txt")

    print("3. 记录上游提交号…")
    info = record_commit()
    print(f"  sha={info.get('sha', 'n/a')[:12]} date={info.get('date', 'n/a')}")

    print("4. 下载 PyPI sdist 用于对拍…")
    version = download_pypi_sdist()
    if version:
        (VENDOR / "UPSTREAM_VERSION.txt").write_text(
            f"github_branch={branch}\npypi_version={version}\n", encoding="utf-8"
        )
    print("\n完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

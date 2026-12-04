"""仓库根目录定位。

## 为什么需要这个文件

原本各处用 ``Path(__file__).resolve().parents[N]`` 定位仓库根。这个写法
**在文件被移动时会静默失效**，而且失效方式很隐蔽。

实测踩到的坑：把 ``denario/modules/paper.py`` 拆成 ``denario/modules/paper/latex.py``
之后，文件深了一层，但 ``parents[2]`` 没改：

    老：denario/modules/paper.py      parents[2] = <仓库根>     ✓
    新：denario/modules/paper/latex.py parents[2] = <仓库根>/denario  ✗

后果是 ``_latex_available()`` 找不到仓库自带的 ``tools/bin/tectonic.exe``，
``TECTONIC_CACHE_DIR`` 也指向了不存在的目录。而**所有测试都没抓到**：
测试环境里要么 tectonic 在 PATH 上，要么根本走不到编译那一步。

## 做法

向上逐级找含 ``pyproject.toml`` 的目录。这样文件在包内怎么挪都不受影响。
找不到时返回 ``None``，由调用方决定怎么办（而不是返回一个错的值）。
"""

from __future__ import annotations

from pathlib import Path

#: 标记仓库根的文件名。用 pyproject.toml 是因为它一定在仓库根，
#: 而 .git 在源码分发包里没有。
_ROOT_MARKER = "pyproject.toml"

_cache: Path | None | bool = False        # False = 还没算过


def find_repo_root(start: Path | None = None) -> Path | None:
    """从 ``start``（默认本文件所在目录）向上找仓库根。

    Returns
    -------
    Path | None
        含 ``pyproject.toml`` 的目录；找不到则 ``None``。
    """
    global _cache
    if start is None and _cache is not False:
        return _cache  # type: ignore[return-value]

    here = (start or Path(__file__)).resolve()
    for candidate in [here, *here.parents]:
        if (candidate / _ROOT_MARKER).is_file():
            if start is None:
                _cache = candidate
            return candidate

    if start is None:
        _cache = None
    return None


def repo_root_or_raise() -> Path:
    """同 :func:`find_repo_root`，但找不到就抛错。

    用于"没有仓库根就没法工作"的场景（例如必须找到自带的 Tectonic）。
    刻意不返回一个猜测值——错的路径会带来更难查的失败。
    """
    root = find_repo_root()
    if root is None:
        raise RuntimeError(
            f"找不到仓库根（向上找不到 {_ROOT_MARKER}）。"
            f"从 {Path(__file__).resolve()} 开始找了它的所有父目录。"
        )
    return root


def repo_path(*parts: str) -> Path | None:
    """仓库根下的某个路径；找不到仓库根时返回 ``None``。"""
    root = find_repo_root()
    return root.joinpath(*parts) if root is not None else None


__all__ = ["find_repo_root", "repo_path", "repo_root_or_raise"]

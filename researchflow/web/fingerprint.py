"""长驻服务的代码新鲜度指纹。

## 解决什么问题

``researchflow.web.app`` 是个**长驻进程**，而 ``researchflow/`` 的代码会被不断
修改。改完之后忘记重启服务，客户端就会**静默地跑到旧代码上**：

* HTTP 请求正常返回，状态码正常，日志正常；
* 唯一的症状是"结果与预期不符"，而它极易被误判成逻辑缺陷。

这个坑真实发生过：修好阶段顺序约束后重跑完整流程仍然失败，
查了一阵子才发现 8780 端口上跑的是修改之前启动的那个进程。

## 做法

把 ``researchflow/`` 下所有 ``.py`` 文件的内容按**路径排序**后拼接求 SHA256。
客户端（``tools/run_e2e.py`` 等）用同一个函数在自己这边算一遍，
两边不一致就说明服务落后于磁盘上的代码。

## 为什么不看进程启动时间

因为"服务比文件新"并不等于"服务是新的"——文件可能在与服务启动
同一秒内被改（实测差值只有几十秒）。指纹比时间戳可靠。

## 为什么还要一个"路由指纹"

源码指纹抓不到"服务加载的是旧代码"这件事（见 :func:`route_fingerprint`
的说明：它读磁盘，所以磁盘与磁盘永远一致）。所以在 ``/info`` 里
额外报一份**路由清单指纹**：旧进程的路由表里没有新加的路由，
于是"加了接口忘记重启"能被直接指出来，而不是给一个假的"一致 ✓"。

## 代价

每次 ``/info`` 请求都要读一遍全部源文件（约 1.3 万行）。
实测在几十毫秒量级，而 ``/info`` 只在客户端启动时拉一次，
不在这条路径上的接口不受影响。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

#: 参与指纹计算的包目录。相对仓库根。
#: 只算 ``researchflow``：``denario/`` 是冻结的上游能力层，
#: 它变了就该整个重跑验证，而不是靠一个指纹提示。
FINGERPRINT_PACKAGE = "researchflow"


def package_root() -> Path:
    """返回 ``researchflow`` 包的根目录。"""
    return Path(__file__).resolve().parents[1]


def code_fingerprint(package: str = FINGERPRINT_PACKAGE) -> str:
    """返回该包全部 ``.py`` 内容的 SHA256 前 16 位。

    路径排序保证结果与文件系统返回顺序无关；
    ``__pycache__`` 被排除（编译产物不属于源码）。
    文件名本身也参与哈希，所以"改名"同样会改变指纹。
    """
    root = package_root()
    if package != FINGERPRINT_PACKAGE:  # pragma: no cover - 目前只有一个调用点
        root = root.parent / package

    h = hashlib.sha256()
    files = sorted(
        p for p in root.rglob("*.py") if "__pycache__" not in p.parts
    )
    for path in files:
        h.update(str(path.relative_to(root)).replace("\\", "/").encode("utf-8"))
        h.update(b"\0")
        try:
            h.update(path.read_bytes())
        except OSError:
            # 读不到就当它是空的：指纹会因此变化，客户端会提示"服务是旧的"，
            # 这比让 /info 整个 500 要好。
            h.update(b"<unreadable>")
        h.update(b"\0")
    h.update(f"{len(files)}".encode("ascii"))
    return h.hexdigest()[:16]


def route_fingerprint(routes: list[tuple[str, str]]) -> str:
    """返回**路由清单**的 SHA256 前 16 位（``(HTTP 方法, 路径)`` 列表）。

    ## 为什么源码指纹不够

    ``code_fingerprint()`` 在服务里是**每次请求现算**的（它读磁盘，
    不是启动时快照），所以它只能证明"磁盘上的源码与磁盘上的源码一致" ——
    **永远相等**。它能抓到的只有"磁盘上的 .py 被读到一半不一致"这类情况，
    抓不到真正要抓的那件事：**服务进程加载的代码与磁盘不同**。

    实测踩到的具体形态：给 V2 接口新增了 ``POST /projects/{name}/cases/btc``
    与 ``GET /tools`` 两条路由，重启前打过去是 404，而 ``/info`` 报"一致 ✓"。
    也就是说这个检查在"加了新接口、忘记重启"时给出的是**肯定答复**，
    比不检查更危险。

    路由清单是**只有在新代码真的被加载后才会变**的东西：旧进程的路由表
    里没有新路径。所以拿它做对照，"是否需要重启"就有了确定答案。

    排序后再算，避免注册顺序影响结果。
    """
    h = hashlib.sha256()
    for method, path in sorted(set(routes)):
        h.update(f"{method.upper()} {path}".encode("utf-8"))
        h.update(b"\0")
    h.update(f"{len(set(routes))}".encode("ascii"))
    return h.hexdigest()[:16]


def describe() -> dict[str, object]:
    """指纹 + 参与计算的文件数，便于人工核对。"""
    root = package_root()
    files = [p for p in root.rglob("*.py") if "__pycache__" not in p.parts]
    return {
        "code_fingerprint": code_fingerprint(),
        "n_source_files": len(files),
    }


__all__ = [
    "FINGERPRINT_PACKAGE",
    "code_fingerprint",
    "describe",
    "package_root",
    "route_fingerprint",
]

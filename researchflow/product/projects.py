"""项目目录解析：**一条路径安全逻辑，不写第二份**。

## 为什么这里只是"转发"而不是自己实现

项目名会拼进文件路径，所以它是本项目最大的一个路径穿越面。
既有实现 ``denario.web.app._safe_project`` 已经处理了 ``..``、绝对路径、
Windows 盘符、非法字符等九类情况，并且有测试覆盖
（``tests/test_web_frontend.py::test_project_name_validation_blocks_traversal``）。

V2.0 新增了上传、下载、导出三处都需要"项目名 → 目录"的解析。
如果这三处各写一遍，就会产生四份可能不一致的判断 —— 而其中只要有一份
漏了一个 case，整个安全边界就破了。所以这里**只做转发与缓存**，
判断逻辑一个字都不重写。

## 新建项目为什么单独一个函数

创建目录要用**白名单**而不是黑名单：新建的目录名必须自己生成或严格校验，
因为一旦建出 ``..`` 之外的目录，后续所有"必须落在项目根内"的检查都会
以那个错误的根为基准。所以 :func:`validate_project_name` 用一条
保守的正则 + 保留名清单，不依赖操作系统的容忍度。
"""

from __future__ import annotations

import re
from pathlib import Path

#: 项目名白名单：中文、字母、数字、下划线、连字符、空格、常见括号与点。
#:
#: **刻意不允许** ``/ \ : * ? " < > |`` 与 ``..``：前者在 Windows 上是
#: 非法文件名字符或路径分隔符，后者是路径穿越。
#: 允许中文是必须的 —— 现有演示项目就叫 ``RF演示_污染物迁移``。
_PROJECT_NAME_RE = re.compile(r"^[\w\u4e00-\u9fff][\w\u4e00-\u9fff \-.()（）]{0,63}$")

#: Windows 保留设备名。建成 ``CON`` 这样的目录在 Windows 上会失败或行为诡异。
_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


class InvalidProjectNameError(ValueError):
    """项目名不合法 —— 拒绝而不是清洗。"""


def is_internal_project(name: str) -> bool:
    """下划线开头的项目视为**内部项目**，不在产品界面的项目列表里显示。

    ``tests/test_researchflow_store.py`` 会在 ``web_projects/_test_store``
    下建工作目录。那个位置是刻意的：denario 的 ``load_env`` 要沿父链找
    ``.env``，把测试目录放到系统临时目录会以"api_key 为空"的 401 失败，
    而那个报错完全指不到真正的原因。

    所以目录**该存在**。但它不该出现在产品界面上 ——
    用户打开"研究项目"看到 ``_test_store`` 会以为是自己的项目。

    ``_`` 前缀本来就是"内部/私有"的通行约定，用它做判据是最小改动：
    既不挪测试目录（会重新触发上面的坑），也不删它（会破坏测试）。
    """
    return (name or "").startswith("_")


#: 把一个**名字合法**的项目标记为内部项目的标记文件（相对于项目目录）。
#:
#: ## 为什么还需要这个，光有 ``_`` 前缀不够
#:
#: ``RF演示_污染物迁移`` 是 ``tools/verify_rf_api.py`` 造出来的
#: （建项目时传的说明就是 ``"测试用"``），10 条运行全是接口校验的残留。
#: 但它的**名字是合法的产品名字**，改不了也不该改：
#:
#: 1. 改名会让它在磁盘上"消失"，而文档、脚本、既有产物都按这个名字引用；
#: 2. 直接把目录删掉会连 10 条**真实失败记录**一起删掉 ——
#:    而那批数据正是 ``docs/BAD_CASE_REPORT.md`` 与
#:    ``docs/ACCEPTANCE_REPORT_V2.md`` 里"失败不会被篡改成完成"的引用来源。
#:    把真实失败擦掉和虚构成功是同一种失真。
#:
#: 所以判据从"名字长什么样"改成"有没有这个标记"：
#: 数据一个字节不动，只是不在界面上出现。
INTERNAL_MARKER = ".researchflow/internal"

#: 标记文件里写的一句说明。给人和审计看，不是给程序解析的。
#:
#: 格式约定（解析依赖它，改这里要同时改 ``is_internal_dir``）：
#:   第 1 行   固定标题
#:   第 2-N 行 固定说明
#:   最后可选 ``理由：<一句话>``
INTERNAL_MARKER_NOTE = (
    "此文件把本目录标记为内部项目：它不出现在产品界面的项目列表与任务中心里。\n"
    "数据未被删除或修改，删掉这个文件即可让它重新出现。\n"
    "用途：测试夹具、接口校验脚本的残留、历史归档。\n"
)

#: 理由行的前缀。只认这个前缀 —— 第一版按"哪行不含固定标题"来取，
#: 结果取到了固定说明的第 2 行（"数据未被删除或修改……"），
#: 于是界面上把固定说明当成了项目自己的理由。**按否定条件挑行是错的**，
#: 必须按正向标记挑。
INTERNAL_REASON_PREFIX = "理由："


def is_internal_dir(path: Path) -> tuple[bool, str]:
    """判断一个**目录**是否内部项目，并给出原因。

    Returns
    -------
    tuple[bool, str]
        ``(是否内部, 原因)``。原因用于在界面上说明"为什么没列出这些" ——
        静默隐藏会让用户看到"目录里 5 个、界面 2 个"却无从判断。
    """
    name = path.name
    if name.startswith("_"):
        return True, "下划线前缀（保留给测试与内部用途）"
    marker = path / INTERNAL_MARKER
    if marker.is_file():
        try:
            note = marker.read_text(encoding="utf-8-sig").splitlines()
        except OSError:
            note = []
        # **按正向前缀挑**，不要按"不含固定标题"这种否定条件挑 ——
        # 后者会取到固定说明的第 2 行，把模板文字当成项目自己的理由。
        reason = ""
        for line in note:
            if line.startswith(INTERNAL_REASON_PREFIX):
                reason = line[len(INTERNAL_REASON_PREFIX):].strip()
                break
        return True, reason or "已标记为内部项目（标记文件里没有写理由）"
    return False, ""


def mark_internal(project_dir: Path, reason: str = "") -> Path:
    """把一个已存在的项目标记为内部项目。**不删除、不改名、不移动任何数据。**"""
    marker = project_dir / INTERNAL_MARKER
    marker.parent.mkdir(parents=True, exist_ok=True)
    text = INTERNAL_MARKER_NOTE
    if reason:
        text = text + f"\n{INTERNAL_REASON_PREFIX}{reason}\n"
    marker.write_text(text, encoding="utf-8")
    return marker


def unmark_internal(project_dir: Path) -> bool:
    """取消内部标记。返回是否真的删掉了标记文件。"""
    marker = project_dir / INTERNAL_MARKER
    if marker.is_file():
        marker.unlink()
        return True
    return False


def validate_project_name(name: str) -> str:
    """校验并返回项目名。

    **清洗是更糟的选择**：把 ``..\\..\\etc`` 清洗成 ``etc`` 会让调用方
    以为它拿到了自己请求的那个名字，而实际写入的是另一个目录。
    拒绝会让调用方立刻知道自己传错了。
    """
    raw = (name or "").strip()
    if not raw:
        raise InvalidProjectNameError("项目名不能为空")
    if len(raw) > 64:
        raise InvalidProjectNameError(f"项目名过长（{len(raw)} > 64）: {raw[:40]}…")
    if raw.startswith(".") or ".." in raw:
        raise InvalidProjectNameError(
            f"项目名不能以点开头或包含 '..'（路径穿越风险）: {raw!r}"
        )
    if not _PROJECT_NAME_RE.match(raw):
        raise InvalidProjectNameError(
            f"项目名含不允许的字符: {raw!r}。"
            "只允许中英文、数字、空格、下划线、连字符与括号。"
        )
    if raw.lower().split(".")[0] in _RESERVED:
        raise InvalidProjectNameError(f"项目名是系统保留名: {raw!r}")

    # 下划线开头会被 ``is_internal_project`` 当成内部项目而**不在列表里显示**。
    # 这是刻意保留的命名空间（测试脚本要用），但用户不该无意中撞进来：
    # 建完之后在界面上找不到自己的项目，而系统不会给任何提示。
    # 所以在这里直接拒绝，并说明为什么。
    if is_internal_project(raw):
        raise InvalidProjectNameError(
            f"项目名不能以下划线开头: {raw!r}。"
            "下划线开头的名字保留给内部/测试用途，这类项目不会出现在项目列表中。"
            "请换一个不以 '_' 开头的名字。"
        )
    return raw


def projects_root() -> Path:
    """项目根目录。转发既有实现，避免两处真相。"""
    from denario.web.app import PROJECTS_DIR

    return Path(PROJECTS_DIR)


def resolve_project(name: str, *, require_exists: bool = True) -> Path:
    """项目名 → 真实目录（含越界检查）。

    直接复用既有 ``_safe_project``。它返回的路径可能不存在，
    所以 ``require_exists=True`` 时再判一次，并给出与旧接口一致的报错文本。
    """
    from denario.web.app import _safe_project

    path = Path(_safe_project(name))
    if require_exists and not path.is_dir():
        raise FileNotFoundError(f"项目不存在: {name}")
    return path


def project_meta(project_dir: Path) -> dict:
    """项目的展示信息。

    ``stages_done`` 的判据是"上游模块的输出目录存在且非空"，
    **不是**"我们记录了一个完成标记"。理由：标记会与实际不一致
    （用户手动删了目录、或上游写到一半失败），而目录本身是事实。
    """
    pdir = Path(project_dir)
    stages = [
        ("idea", "idea_generation_output"),
        ("literature", "literature_output"),
        ("methods", "methods_generation_output"),
        ("analysis", "analysis_output"),
        ("paper", "paper/paper_v1.tex"),
    ]
    done: list[str] = []
    for key, rel in stages:
        target = pdir / rel
        if target.is_dir():
            if any(target.iterdir()):
                done.append(key)
        elif target.is_file():
            done.append(key)

    meta: dict = {
        "name": pdir.name,
        "path": str(pdir),
        "stages_done": done,
        "has_input_md": (pdir / "input.md").is_file(),
        "created_at": 0.0,
        "updated_at": 0.0,
        "n_data_files": 0,
        "n_runs": 0,
    }
    try:
        stat = pdir.stat()
        meta["created_at"] = stat.st_ctime
        meta["updated_at"] = stat.st_mtime
    except OSError:
        pass

    for sub in ("data", "input_files"):
        d = pdir / sub
        if d.is_dir():
            meta["n_data_files"] += sum(1 for p in d.iterdir() if p.is_file())

    runs_root = pdir / ".researchflow" / "runs"
    if runs_root.is_dir():
        meta["n_runs"] = sum(1 for p in runs_root.iterdir() if p.is_dir())

    return meta


__all__ = [
    "InvalidProjectNameError",
    "project_meta",
    "projects_root",
    "resolve_project",
    "validate_project_name",
]

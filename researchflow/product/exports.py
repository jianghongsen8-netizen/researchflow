"""受控下载与成果包导出。

## 一条安全逻辑，四个入口共用

下载单个文件、导出成果包、报告正文、图表查看 —— 这四个入口都需要
"把用户给的一个相对路径解析成项目里的真实文件"。它们共用
:func:`resolve_artifact`，**不各写一份**。

理由与 ``projects.py`` 一样：路径校验只要有一份漏了，整个边界就破了，
而四份实现里漏一份是很容易发生的事。共用还带来第二个好处：
"什么算越界"这个问题的答案在文档里只有一处，可以被审查。

## 四道检查，逐条说明

1. **拒绝绝对路径**（``C:\\x`` / ``/etc/passwd`` / ``\\\\server\\share``）
   带盘符或 UNC 前缀的输入一律拒。``Path("C:/x").is_absolute()`` 在
   Windows 上是 True，但在其他平台未必，所以这里显式判前缀。
2. **拒绝 ``..`` 成分**在**解析前**就拒。``resolve()`` 之后才判的话，
   我们依赖的是"解析逻辑正确"，而提前拒绝不依赖任何解析实现。
3. **拒绝符号链接**。一个指向项目外的链接会让"路径看起来在项目内"
   而实际读到别处。这是最容易被忽略的一条 —— ``resolve()`` 会把
   链接展开，但如果先展开再判断包含关系，就变成"用链接的目标做判断"，
   而链接本身仍在项目里。所以这里**先判 is_symlink，一票否决**。
4. **resolve 后复核仍在项目内**。纵深防御的最后一道，不依赖前三步正确。

## 为什么导出要限制体积

一次真实运行可能产出几百 MB（本项目的演示项目里有 6.7 MB 的 PDF × 4 个版本、
131 KB 的水头数据、720 KB 的分析日志）。把它们全部打进一个 zip 会：

* 占用与运行数成正比的磁盘（导出包要落盘才能被下载）；
* 让接口的一次请求耗时不可预测。

所以导出有 ``max_total_bytes`` 与 ``max_files`` 上限，
**超限时如实报告被跳过的文件清单**，而不是静默截断。
"包里少了几个文件但没说"比"导出失败"更糟。
"""

from __future__ import annotations

import fnmatch
import io
import json
import os
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: 单次下载的大小上限（超过就要求用导出包或分片，避免一次响应把内存吃满）。
MAX_DOWNLOAD_BYTES = 256 * 1024 * 1024

#: 成果包默认上限
DEFAULT_MAX_TOTAL_BYTES = 120 * 1024 * 1024
DEFAULT_MAX_FILES = 800

#: 导出时**总是排除**的路径模式。
#:
#: 理由逐条：
#:
#: * ``.env`` / ``*.key`` / ``*.pem`` —— 凭据绝不能进成果包。
#:   这条是硬要求，不是偏好：成果包会被下载、转发、放进作品集。
#: * ``.researchflow/events.jsonl`` —— 单次运行的原始事件流可能极大，
#:   而它的内容已经以只读形式提供在界面上。
#: * ``.literature_cache`` —— 上游模块的检索缓存，是**中间缓存**不是成果，
#:   且体积可观。
#: * ``__pycache__`` / ``*.pyc`` —— 无意义。
#: * ``*.part`` —— 上传中断留下的半成品。
EXCLUDED_PATTERNS: tuple[str, ...] = (
    ".env", ".env.*", "*.key", "*.pem", "*.pfx", "*.p12",
    ".researchflow/events.jsonl",
    ".literature_cache/*", ".literature_cache/**/*",
    "__pycache__", "__pycache__/*", "**/__pycache__/*", "*.pyc",
    "*.part", ".git/*", ".git/**/*",
)


class ArtifactPathError(ValueError):
    """路径不合法或越出项目范围。"""

    def __init__(self, reason: str, *, path: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.path = path


def _reject_absolute(raw: str) -> None:
    s = raw.strip()
    if not s:
        raise ArtifactPathError("路径不能为空", path=raw)
    if s.startswith(("/", "\\")):
        raise ArtifactPathError(f"不接受绝对路径或 UNC 路径: {raw!r}", path=raw)
    # Windows 盘符：C: / c:/ / C:\
    if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
        raise ArtifactPathError(f"不接受带盘符的路径: {raw!r}", path=raw)
    if "\x00" in s:
        raise ArtifactPathError("路径含 NUL 字节", path=raw)


def normalize_rel_path(raw: str) -> str:
    """把用户给的相对路径规约成 POSIX 风格并做**解析前**的越界检查。"""
    _reject_absolute(raw)
    unified = raw.replace("\\", "/").strip()
    parts: list[str] = []
    for seg in unified.split("/"):
        seg = seg.strip()
        if seg in ("", "."):
            continue
        if seg == "..":
            raise ArtifactPathError(
                f"路径含 '..' 成分，已拒绝: {raw!r}", path=raw
            )
        parts.append(seg)
    if not parts:
        raise ArtifactPathError(f"路径解析后为空: {raw!r}", path=raw)
    return "/".join(parts)


def resolve_artifact(project_dir: Path, rel_path: str) -> Path:
    """把相对路径解析成项目内的真实文件路径。

    返回的路径**保证**：存在、是普通文件、不是符号链接、位于项目目录内。
    任何一条不满足就抛 :class:`ArtifactPathError` —— 调用方把它转成 400/404，
    **不要**自己再判一次。
    """
    rel = normalize_rel_path(rel_path)
    project = Path(project_dir).resolve()
    target = project / rel

    # 逐段检查符号链接：只要路径上任何一段是链接就拒绝。
    # 不能只在最后判 target.is_symlink()：中间目录是链接时最后那个文件
    # 本身不是链接，但它已经在项目外了。
    cursor = project
    for seg in rel.split("/"):
        cursor = cursor / seg
        if cursor.is_symlink():
            raise ArtifactPathError(
                f"路径经过符号链接 {seg!r}，已拒绝（可能是越界访问）", path=rel_path
            )

    try:
        resolved = target.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ArtifactPathError(f"路径不存在或无法访问: {rel_path!r}（{exc}）", path=rel_path)

    try:
        resolved.relative_to(project)
    except ValueError:
        raise ArtifactPathError(
            f"路径越出项目目录，已拒绝: {rel_path!r}", path=rel_path
        )

    if not resolved.is_file():
        raise ArtifactPathError(f"不是一个文件: {rel_path!r}", path=rel_path)
    return resolved


def safe_download(project_dir: Path, rel_path: str) -> tuple[Path, int]:
    """解析下载目标并做大小检查。返回 ``(绝对路径, 字节数)``。"""
    path = resolve_artifact(project_dir, rel_path)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise ArtifactPathError(f"无法读取文件大小: {exc}", path=rel_path)
    if size > MAX_DOWNLOAD_BYTES:
        raise ArtifactPathError(
            f"文件 {rel_path!r} 有 {size / 1048576:.1f} MB，"
            f"超过单文件下载上限 {MAX_DOWNLOAD_BYTES / 1048576:.0f} MB。"
            "请改用成果包导出或直接在服务器上查看。",
            path=rel_path,
        )
    return path, size


# --------------------------------------------------------------------------
# 成果包导出
# --------------------------------------------------------------------------


@dataclass
class ExportPlan:
    """一次导出的计划：哪些文件会进包、哪些被排除。"""

    files: list[tuple[str, Path, int]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    total_bytes: int = 0
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_files": len(self.files),
            "total_bytes": self.total_bytes,
            "skipped": self.skipped,
            "truncated": self.truncated,
        }


def _is_excluded(rel: str) -> bool:
    rel_posix = rel.replace("\\", "/")
    for pat in EXCLUDED_PATTERNS:
        if fnmatch.fnmatch(rel_posix, pat):
            return True
        # 目录级模式（``__pycache__``）要能匹配它下面的任何文件
        if "/" not in pat and any(seg == pat for seg in rel_posix.split("/")):
            return True
    return False


#: 必须排除且必须**留痕**的敏感文件名 / 目录名。
#:
#: 与 :data:`EXCLUDED_PATTERNS` 的区别是这里带"为什么"，会被写进
#: MANIFEST 的 ``skipped`` 里。分开写是因为前者的用途是"过滤候选"，
#: 后者的用途是"向用户交代"。
_SENSITIVE_NAMES: tuple[tuple[str, str], ...] = (
    (".env", "安全排除：环境变量文件可能含 API 密钥"),
    ("secret.key", "安全排除：密钥文件"),
    ("id_rsa", "安全排除：SSH 私钥"),
    ("id_ed25519", "安全排除：SSH 私钥"),
    (".literature_cache", "排除：上游检索缓存属中间产物，不是研究成果"),
    (".git", "排除：版本库内部数据"),
    ("__pycache__", "排除：Python 字节码缓存"),
)


def _sensitive_present(project: Path) -> list[tuple[str, str]]:
    """列出项目根下真实存在的敏感项（含 ``.env.*`` 与 ``*.key`` / ``*.pem``）。"""
    out: list[tuple[str, str]] = []
    if not project.is_dir():
        return out
    try:
        entries = sorted(project.iterdir())
    except OSError:
        return out
    known = {name for name, _ in _SENSITIVE_NAMES}
    for entry in entries:
        name = entry.name
        reason = ""
        for cand, why in _SENSITIVE_NAMES:
            if name == cand:
                reason = why
                break
        if not reason:
            if name.startswith(".env."):
                reason = "安全排除：环境变量文件可能含 API 密钥"
            elif name.lower().endswith((".key", ".pem", ".pfx", ".p12")):
                reason = "安全排除：密钥/证书文件"
        if not reason:
            continue
        if entry.is_dir():
            # 目录：报告一条就够，不必把里面每个文件都列出来
            try:
                n = sum(1 for _ in entry.rglob("*") if _.is_file())
            except OSError:
                n = 0
            out.append((name, f"{reason}（目录，内含 {n} 个文件，全部未打包）"))
        else:
            out.append((name, reason))
    if (project / ".researchflow" / "events.jsonl").is_file():
        out.append(
            (
                ".researchflow/events.jsonl",
                "排除：原始事件流体积大，已在界面上只读提供",
            )
        )
    return out


def _walk_files(root: Path) -> Iterable[tuple[str, Path]]:
    """遍历 root 下的文件，跳过隐藏目录与噪声目录。"""
    skip_dirs = {".git", "__pycache__", ".literature_cache"}
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames[:] = [
            d for d in dirnames if d not in skip_dirs and not d.startswith(".")
        ]
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            full = Path(dirpath) / fn
            if full.is_symlink():
                continue
            try:
                rel = full.relative_to(root).as_posix()
            except ValueError:
                continue
            yield rel, full


def plan_export(
    project_dir: Path,
    *,
    run_id: str = "",
    include: Iterable[str] = (),
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
) -> ExportPlan:
    """决定成果包里放什么。

    ## 默认范围

    * ``run_id`` 给定时：只打该次运行的目录 + 项目根下的成果目录
      （``input_files`` / ``analysis_output`` / ``paper`` / ``data``）。
      **不打**整个 ``.researchflow``（那里面有其他运行）。
    * ``run_id`` 为空时：打整个项目（排除 :data:`EXCLUDED_PATTERNS`）。

    ## 超限时的行为

    按"先成果后中间产物"的顺序装包：``paper`` → ``input_files/plots`` →
    ``analysis_output`` → ``data`` → 其余。达到上限就停，并把**被跳过的
    每个文件与原因**记进 ``skipped``。调用方必须把这份清单显示给用户 ——
    一个"少了几个文件但没说"的成果包会让人以为研究就只有这些产出。

    ## 为什么先单独扫一遍"敏感文件"

    :func:`_walk_files` 会跳过隐藏文件与噪声目录，所以 ``.env``
    **本来就不会进候选**。但这带来一个问题：它不进候选，也就不会出现在
    ``skipped`` 里，于是 MANIFEST 里看不出"我们主动排除了凭据"。

    这件事必须**显式留痕**：用户拿到成果包后需要能确认"密钥没有被带出去"，
    而不是只能相信它没被带出去。所以这里在遍历之前，先把项目根下确实
    存在的敏感文件列进 ``skipped``，理由写明是安全排除。
    """
    project = Path(project_dir).resolve()
    plan = ExportPlan()

    for rel, reason in _sensitive_present(project):
        plan.skipped.append({"rel_path": rel, "reason": reason})

    # 优先级：值越小越先装
    def priority(rel: str) -> int:
        if rel.startswith("paper/"):
            return 0
        if rel.startswith("input_files/plots/"):
            return 1
        if rel.startswith("analysis_output/"):
            return 2
        if rel.startswith("data/"):
            return 3
        if rel.startswith("input_files/"):
            return 4
        if rel.startswith("literature_output/"):
            return 5
        if rel.startswith(".researchflow/"):
            return 8
        return 6

    candidates: list[tuple[str, Path]] = []
    if run_id:
        run_root = project / ".researchflow" / "runs" / run_id
        if run_root.is_dir():
            for rel, full in _walk_files(run_root):
                candidates.append((f".researchflow/runs/{run_id}/{rel}", full))
        for sub in ("input_files", "analysis_output", "paper", "data", "literature_output"):
            d = project / sub
            if d.is_dir():
                for rel, full in _walk_files(d):
                    candidates.append((f"{sub}/{rel}", full))
    else:
        candidates = list(_walk_files(project))

    candidates.sort(key=lambda item: (priority(item[0]), item[0]))

    for rel, full in candidates:
        if _is_excluded(rel):
            plan.skipped.append({"rel_path": rel, "reason": "按排除规则跳过（凭据/缓存/临时文件）"})
            continue
        try:
            size = full.stat().st_size
        except OSError as exc:
            plan.skipped.append({"rel_path": rel, "reason": f"无法读取: {exc}"})
            continue
        if len(plan.files) >= max_files:
            plan.truncated = True
            plan.skipped.append({"rel_path": rel, "reason": f"超过文件数上限 {max_files}"})
            continue
        if plan.total_bytes + size > max_total_bytes:
            plan.truncated = True
            plan.skipped.append(
                {
                    "rel_path": rel,
                    "reason": (
                        f"超过整包大小上限 {max_total_bytes / 1048576:.0f} MB"
                        f"（累计已达 {plan.total_bytes / 1048576:.1f} MB）"
                    ),
                }
            )
            continue
        plan.files.append((rel, full, size))
        plan.total_bytes += size

    return plan


@dataclass
class ExportResult:
    """一次导出的结果。"""

    zip_path: str
    zip_name: str
    n_files: int
    total_bytes: int
    zip_bytes: int
    run_id: str = ""
    project: str = ""
    created_at: float = 0.0
    skipped: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False
    manifest: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "zip_name": self.zip_name,
            "zip_rel_path": _rel_to_project(self.zip_path),
            "n_files": self.n_files,
            "total_bytes": self.total_bytes,
            "zip_bytes": self.zip_bytes,
            "run_id": self.run_id,
            "project": self.project,
            "created_at": self.created_at,
            "created_iso": time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(self.created_at)
            ),
            "skipped": self.skipped,
            "truncated": self.truncated,
            "manifest": self.manifest,
        }


def _rel_to_project(abs_path: str) -> str:
    """把导出包的绝对路径表达成项目内相对路径（供下载接口用）。"""
    try:
        p = Path(abs_path)
        # 导出目录固定为 <project>/.researchflow/exports/
        parts = p.parts
        idx = parts.index(".researchflow")
        return "/".join(parts[idx:])
    except (ValueError, IndexError):
        return p.name


def _manifest(
    *, project: str, run_id: str, plan: ExportPlan, extra: dict[str, Any]
) -> dict[str, Any]:
    """成果包清单。**放在包里**，让包自身可解释。"""
    return {
        "product": "ResearchFlow AI V2.0",
        "project": project,
        "run_id": run_id,
        "exported_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "n_files": len(plan.files),
        "total_bytes": plan.total_bytes,
        "truncated": plan.truncated,
        "skipped": plan.skipped,
        "files": [{"rel_path": rel, "size": size} for rel, _p, size in plan.files],
        "note": (
            "本包由 ResearchFlow 从**真实存在的项目文件**打包，未生成任何新内容。"
            "skipped 里列出的文件因为排除规则或体积上限没有被包含，"
            "这不是「没有产出」，请对照该清单。"
        ),
        **extra,
    }


def build_export(
    project_dir: Path,
    *,
    run_id: str = "",
    include: Iterable[str] = (),
    extra_manifest: dict[str, Any] | None = None,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    zip_name: str = "",
) -> ExportResult:
    """真的生成一个 zip 成果包并落盘。

    落盘位置：``<project>/.researchflow/exports/<name>.zip``。
    落在项目内有两个好处：它自动受"下载必须落在项目内"的校验保护，
    而且删项目时会一起被删掉，不会留下孤儿文件。
    """
    project = Path(project_dir).resolve()
    plan = plan_export(
        project,
        run_id=run_id,
        include=include,
        max_total_bytes=max_total_bytes,
        max_files=max_files,
    )

    out_dir = project / ".researchflow" / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    if not zip_name:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safe_run = run_id or "project"
        zip_name = f"{project.name}_{safe_run}_{stamp}.zip"
    # 文件名清理：zip 名会进 Content-Disposition 与磁盘路径
    zip_name = "".join(c for c in zip_name if c.isalnum() or c in "._-（）()")
    if not zip_name.lower().endswith(".zip"):
        zip_name += ".zip"

    zip_path = out_dir / zip_name
    manifest = _manifest(
        project=project.name,
        run_id=run_id,
        plan=plan,
        extra=dict(extra_manifest or {}),
    )

    # 边写边算：先把 manifest 写成 zip 里的第一个条目，
    # 这样即使后面某个文件读失败，包本身仍然是自解释的。
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("MANIFEST.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        for rel, full, _size in plan.files:
            try:
                zf.write(full, arcname=rel)
            except OSError as exc:
                manifest["skipped"].append(
                    {"rel_path": rel, "reason": f"打包时读取失败: {exc}"}
                )
    tmp = zip_path.with_suffix(zip_path.suffix + ".part")
    tmp.write_bytes(buf.getvalue())
    try:
        tmp.replace(zip_path)
    except OSError:
        zip_path.write_bytes(buf.getvalue())
        try:
            tmp.unlink()
        except OSError:
            pass

    return ExportResult(
        zip_path=str(zip_path),
        zip_name=zip_name,
        n_files=len(plan.files),
        total_bytes=plan.total_bytes,
        zip_bytes=zip_path.stat().st_size,
        run_id=run_id,
        project=project.name,
        created_at=time.time(),
        skipped=plan.skipped,
        truncated=plan.truncated,
        manifest=manifest,
    )


def list_exports(project_dir: Path) -> list[dict[str, Any]]:
    """列出项目里已有的成果包（真读目录，不维护第二份索引）。"""
    d = Path(project_dir) / ".researchflow" / "exports"
    if not d.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.zip")):
        if not p.is_file():
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        out.append(
            {
                "zip_name": p.name,
                "rel_path": f".researchflow/exports/{p.name}",
                "zip_bytes": st.st_size,
                "created_at": st.st_mtime,
                "created_iso": time.strftime(
                    "%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime)
                ),
            }
        )
    out.sort(key=lambda d2: d2["created_at"], reverse=True)
    return out


__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "EXCLUDED_PATTERNS",
    "MAX_DOWNLOAD_BYTES",
    "ArtifactPathError",
    "ExportPlan",
    "ExportResult",
    "build_export",
    "list_exports",
    "normalize_rel_path",
    "plan_export",
    "resolve_artifact",
    "safe_download",
]

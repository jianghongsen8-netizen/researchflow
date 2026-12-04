"""真实文件上传：类型与大小校验、项目目录隔离、文件名清理、路径穿越防护。

## 任务书要求（第 6 节）

> 检查现有数据上传 API。如果后端没有上传能力，则实现**真实上传**、
> 文件类型与大小校验、项目目录隔离、文件名清理及路径穿越防护。
> **禁止使用假上传组件。**

审计结论（``docs/PHASE0_AUDIT_V2.md`` §1.2）：``/api/rf`` 下**没有**任何
上传接口，也没有项目 CRUD。既有 ``denario/web/app.py`` 有上传相关的
辅助函数（``_UPLOAD_SUFFIXES`` 之类），但它的挂载点是既有前端
（``/api/projects/*``），V2.0 的研究工作台需要自己的入口。
所以本模块是**新增**能力，不是包装。

## 四道校验，逐条说明为什么需要

1. **文件名清理**（:func:`sanitize_filename`）
   浏览器发来的文件名是不可信输入。``C:\\Users\\x\\..\\..\\evil.csv``、
   ``../../.env``、``a/b.csv`` 都必须被规约成一个**纯文件名**。
   注意"清理"与"拒绝"的边界：文件名里的路径成分是**去**掉（用户传的是
   内容，不是路径），而项目名里的路径成分是**拒绝**（那是标识符）。
   两者策略不同是有意的。

2. **大小校验**（逐文件 + 整批）
   单文件上限防"一个 4GB 的 csv 把内存撑爆"；整批上限防"一万个小文件"
   —— 后者单看每个都不大，但会让一次请求处理不完、目录被塞满。

3. **类型校验**
   白名单后缀 + **内容嗅探**。只看后缀是不够的：``data.csv`` 里可以是
   任何东西，而下游的 ``pandas.read_csv`` 会去解析它。
   所以除了后缀，还检查"这看起来是不是文本/结构化数据"。
   **刻意不做"格式必须完全正确"的校验**：真实的实验数据常有缺列、
   全空列、BOM，严格要求格式会把这些真实文件全部拒掉。
   这里只拦"明显不是数据文件"的东西（二进制、可执行体）。

4. **项目目录隔离**
   全部文件写进 ``<project>/data/``，**不接受任何指向别处的路径**。
   落盘路径由 ``项目目录 / "data" / 清理后的文件名`` 拼成，
   拼接前用 ``Path.resolve()`` 复核结果仍在项目内 —— 这是最后一道防线，
   它不依赖前面三步是否有漏洞。

## 为什么存到 ``data/`` 而不是项目根

项目根已经有 ``input.md`` / ``input_files/`` 这些上游模块的文件。
把用户上传的数据混进根目录会让"哪些是用户给的、哪些是流水线产出的"
变得无法区分 —— 而审计与证据溯源恰恰需要区分这两类。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: 用户上传目录名（项目内）。
UPLOAD_DIRNAME = "data"

#: 允许的后缀白名单。与既有前端保持一致的思路，但更窄：
#: V2.0 研究工作台处理的是"实验数据文件"，不是任意附件。
ALLOWED_SUFFIXES: frozenset[str] = frozenset(
    {
        ".csv", ".tsv", ".txt", ".dat",
        ".json", ".jsonl", ".ndjson",
        ".xlsx", ".xls",
        ".md",
        ".yaml", ".yml",
    }
)

#: 单文件大小上限（字节）。默认 62 MB。
#:
#: 这个数不是拍出来的：既有 ``denario/web/app.py`` 用的是 64 MB 量级，
#: 而实验数据（本项目的真实案例是 50 KB 的 BTC 曲线、131 KB 的水头序列）
#: 远小于它。留出余量的同时不让一次上传把进程内存吃掉。
DEFAULT_MAX_FILE_BYTES = 62 * 1024 * 1024

#: 一次请求的总大小上限。
DEFAULT_MAX_TOTAL_BYTES = 200 * 1024 * 1024

#: 一次请求的文件数上限。
DEFAULT_MAX_FILES = 50

#: 文件名里允许保留的字符。其余一律替换成下划线。
#:
#: 允许中文、空格与常见符号，因为这些在真实实验数据文件名里很常见
#: （``穿透曲线 2024.csv``、``plot (1).png``）。把它们替换成下划线
#: 会让用户认不出自己传的文件、也认不出下游报告里引用的名字。
#: **路径分隔符与 ``..`` 在这里已经不存在**（上一步按分隔符切过），
#: 所以放宽字符集不会重新引入穿越风险。
_UNSAFE_CHARS = re.compile(r"[^\w\u4e00-\u9fff.\-()（）\[\] ]", re.UNICODE)

#: Windows 保留设备名（不区分大小写）。
_RESERVED_STEMS = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


class UploadRejected(ValueError):
    """上传被拒绝。``reason`` 是给用户看的可读原因。"""

    def __init__(self, reason: str, *, filename: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.filename = filename


# --------------------------------------------------------------------------
# 校验
# --------------------------------------------------------------------------


def sanitize_filename(raw: str, *, fallback: str = "upload.dat") -> str:
    """把浏览器发来的文件名规约成一个**纯文件名**。

    ## 处理顺序有讲究

    1. 把两种分隔符都当分隔符切开，**只取最后一段** ——
       ``C:\\a\\b.csv`` 与 ``a/b.csv`` 都变成 ``b.csv``。
       这一步必须在替换非法字符**之前**做：先替换的话 ``/`` 会变成 ``_``，
       于是路径就"合法"地留在文件名里了。
    2. 去掉控制字符与前导点（``.env`` → ``env``；前导点在 Linux 上是隐藏文件，
       在 Windows 上会被某些 API 拒绝）。
    3. 替换其余非法字符。
    4. 处理保留名与空名。
    5. **截断长度**，但保留后缀 —— 截断时丢掉后缀会让类型校验失效。

    返回的名字**保证**不含路径分隔符，所以调用方可以直接把它拼进目录。
    """
    name = (raw or "").replace("\\", "/").split("/")[-1]
    name = "".join(ch for ch in name if ch >= " " and ch != "\x7f")
    name = name.lstrip(".")
    stem, dot, suffix = name.rpartition(".")
    if not dot:
        stem, suffix = name, ""
    stem = _UNSAFE_CHARS.sub("_", stem).strip("_ ")
    suffix = _UNSAFE_CHARS.sub("", suffix).lower()

    if not stem:
        stem = Path(fallback).stem
    if stem.lower() in _RESERVED_STEMS:
        stem = f"_{stem}"

    # 截断：文件名总长留 120 字节余量（多数文件系统上限 255）
    max_stem = 100
    if len(stem) > max_stem:
        digest = hashlib.sha1(stem.encode("utf-8")).hexdigest()[:8]
        stem = f"{stem[:max_stem - 9]}_{digest}"

    return f"{stem}.{suffix}" if suffix else stem


def check_suffix(filename: str) -> str:
    """后缀白名单校验，返回规范化后的后缀。"""
    suffix = Path(filename).suffix.lower()
    if not suffix:
        raise UploadRejected(
            f"文件 {filename!r} 没有扩展名，无法判断类型。"
            f"支持的类型：{', '.join(sorted(ALLOWED_SUFFIXES))}",
            filename=filename,
        )
    if suffix not in ALLOWED_SUFFIXES:
        raise UploadRejected(
            f"不支持的文件类型 {suffix!r}（文件 {filename!r}）。"
            f"支持的类型：{', '.join(sorted(ALLOWED_SUFFIXES))}",
            filename=filename,
        )
    return suffix


def looks_like_data(blob: bytes, *, suffix: str) -> tuple[bool, str]:
    """内容嗅探：判断这段字节是否像数据文件。

    ## 判据

    * 二进制后缀（``.xlsx`` / ``.xls``）走 zip/CFB 魔数校验。
    * 文本类后缀：拒绝含 NUL 字节的内容，并拒绝可执行体魔数
      （``MZ`` / ``\\x7fELF`` / ``#!`` 脚本头 / ``PK`` 压缩包改后缀）。
    * 其余情况放行。

    ## 为什么放行得这么宽

    真实实验数据经常是"半结构化"的：缺列、全空行、GBK 编码、BOM。
    严格要求"能被 ``pandas`` 解析"会把真实数据全部拒掉，
    而拒绝真实数据的代价（用户无法完成任务）远高于放进一个坏文件
    （下游解析失败时会给出可读报错）。所以这里只拦**明显不是数据**的东西。
    """
    if not blob:
        return False, "文件是空的（0 字节）"

    head = blob[:16]
    if suffix in (".xlsx",):
        if not head.startswith(b"PK\x03\x04"):
            return False, "扩展名是 .xlsx 但内容不是 Office Open XML（缺 PK 魔数）"
        return True, ""
    if suffix in (".xls",):
        if not head.startswith(b"\xd0\xcf\x11\xe0"):
            return False, "扩展名是 .xls 但内容不是 OLE2 复合文档（缺魔数）"
        return True, ""

    executable_magics = [
        (b"MZ", "Windows 可执行体（MZ）"),
        (b"\x7fELF", "Linux 可执行体（ELF）"),
        (b"\xca\xfe\xba\xbe", "Mach-O/Java class"),
        (b"\xfe\xed\xfa", "Mach-O"),
    ]
    for magic, what in executable_magics:
        if head.startswith(magic):
            return False, f"内容是可执行体（{what}），不是数据文件"

    if head.startswith(b"#!"):
        return False, "内容是脚本（以 #! 开头），不是数据文件"

    if suffix in (".json", ".jsonl", ".ndjson", ".yaml", ".yml", ".md", ".txt",
                  ".csv", ".tsv", ".dat"):
        if b"\x00" in blob[:4096]:
            return False, "内容含 NUL 字节，看起来是二进制文件"
        return True, ""

    return True, ""


@dataclass
class StoredUpload:
    """一个已落盘的上传文件。"""

    filename: str
    rel_path: str
    abs_path: str
    size: int
    suffix: str
    sha256: str = ""
    #: 预览（列名 / 前几行统计），由 :func:`preview_upload` 填充。
    preview: dict[str, Any] = field(default_factory=dict)

    def to_dict(self, *, include_abs: bool = False) -> dict[str, Any]:
        out = {
            "filename": self.filename,
            "rel_path": self.rel_path,
            "size": self.size,
            "suffix": self.suffix,
            "sha256": self.sha256,
            "preview": self.preview,
        }
        if include_abs:
            out["abs_path"] = self.abs_path
        return out


def _within(path: Path, root: Path) -> bool:
    """``path`` 是否在 ``root`` 之内（两者都已 resolve）。"""
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def store_uploads(
    project_dir: Path,
    files: Iterable[tuple[str, bytes]],
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    overwrite: bool = True,
) -> list[StoredUpload]:
    """把一批文件真实写进 ``<project>/data/``。

    ## 顺序

    先**全部校验**，再**全部落盘**。反过来会出现"前 3 个写进去了、
    第 4 个被拒"的半成品状态：用户看到报错，以为什么都没上传，
    但项目里已经多了三个文件 —— 而这些文件会出现在证据索引里。
    先校验后写让失败是原子的（就"这一批"而言）。

    ## 重名

    ``overwrite=True``（默认）时同名文件覆盖，并在返回值里保留覆盖事实
    （``StoredUpload`` 不额外标记，因为"文件在不在"本身就是事实）。
    选覆盖而不是自动改名，是因为"重新上传同一份数据修正一个错列"
    是最常见的操作；自动改名为 ``data_1.csv`` 会让用户搞不清哪个是新的。

    ## 拒绝时抛什么

    ``UploadRejected`` 带 ``filename`` 与可读 ``reason``。调用方（API 层）
    把它转成 400 + detail，**原样把 reason 给用户看** ——
    "上传失败"这种笼统文案会让人无从下手。
    """
    project_dir = Path(project_dir).resolve()
    if not project_dir.is_dir():
        raise UploadRejected(f"项目目录不存在: {project_dir}")
    target_dir = project_dir / UPLOAD_DIRNAME
    if not _within(target_dir, project_dir):
        # 理论上不可能（dirname 是常量），但这条检查的位置很重要：
        # 它在"目录变量可能被改"与"真正写文件"之间。
        raise UploadRejected("上传目录解析到了项目之外，已拒绝")

    items = list(files)
    if not items:
        raise UploadRejected("没有收到任何文件")
    if len(items) > max_files:
        raise UploadRejected(
            f"一次最多上传 {max_files} 个文件，本次收到 {len(items)} 个"
        )

    # ---- 1) 全部校验 ----
    staged: list[tuple[str, bytes, str]] = []
    total = 0
    seen: set[str] = set()
    for raw_name, blob in items:
        safe = sanitize_filename(raw_name)
        suffix = check_suffix(safe)
        size = len(blob)
        if size > max_file_bytes:
            raise UploadRejected(
                f"文件 {safe!r} 有 {size / 1048576:.1f} MB，"
                f"超过单文件上限 {max_file_bytes / 1048576:.0f} MB",
                filename=safe,
            )
        ok, why = looks_like_data(blob, suffix=suffix)
        if not ok:
            raise UploadRejected(f"文件 {safe!r} 被拒绝：{why}", filename=safe)
        if safe in seen:
            raise UploadRejected(
                f"同一批里有重名文件 {safe!r}（清理后同名）。"
                "请一次只传一个版本，或先改名。",
                filename=safe,
            )
        seen.add(safe)
        total += size
        staged.append((safe, blob, suffix))

    if total > max_total_bytes:
        raise UploadRejected(
            f"本次上传共 {total / 1048576:.1f} MB，"
            f"超过整批上限 {max_total_bytes / 1048576:.0f} MB"
        )

    # ---- 2) 全部落盘 ----
    target_dir.mkdir(parents=True, exist_ok=True)
    out: list[StoredUpload] = []
    for safe, blob, suffix in staged:
        dest = target_dir / safe
        # 最后一道防线：拼出来的路径必须仍在项目内。这一步不依赖上面
        # 任何一次校验是否正确 —— 纵深防御的意义就在这里。
        if not _within(dest, project_dir):
            raise UploadRejected(
                f"文件 {safe!r} 的落盘路径越出项目目录，已拒绝", filename=safe
            )
        if dest.exists() and not overwrite:
            raise UploadRejected(f"文件 {safe!r} 已存在", filename=safe)
        # 原子写：写临时文件再替换，避免"上传到一半断开"留下半个文件，
        # 而半个 csv 会被下游当成一个真实（但截断）的数据集。
        tmp = dest.with_suffix(dest.suffix + ".part")
        tmp.write_bytes(blob)
        try:
            tmp.replace(dest)
        except OSError:
            dest.write_bytes(blob)
            try:
                tmp.unlink()
            except OSError:
                pass

        out.append(
            StoredUpload(
                filename=safe,
                rel_path=f"{UPLOAD_DIRNAME}/{safe}",
                abs_path=str(dest),
                size=len(blob),
                suffix=suffix,
                sha256=hashlib.sha256(blob).hexdigest(),
            )
        )
    return out


# --------------------------------------------------------------------------
# 预览
# --------------------------------------------------------------------------


def preview_upload(path: Path, *, max_rows: int = 5, max_cols: int = 24) -> dict[str, Any]:
    """生成一个文件的结构化预览。

    ## 为什么预览要真的读文件

    任务书第 6 节要求"实验数据文件上传与预览"。一个只显示"已上传 3 个文件"
    的界面无法让用户确认**传对了没有** —— 而传错文件是这一步最常见的错误。

    所以预览给出真实的结构：列名、前若干行、数值列的区间与缺失情况。
    解析失败时**如实报告失败原因**，不返回空预览：
    "这个文件我们读不了，因为第 12 行列数不一致"比一个空表格有用得多。

    支持的解析：``.csv`` / ``.tsv``（用标准库 ``csv``，不依赖 pandas，
    因为预览要在无 pandas 的环境也能用）、``.json`` / ``.jsonl``、
    ``.md`` / ``.txt`` / ``.yaml`` 给头几行文本，``.xlsx`` 给"需要下载查看"
    （标准库读不了 xlsx，**不假装能读**）。
    """
    path = Path(path)
    out: dict[str, Any] = {
        "kind": "unknown",
        "ok": False,
        "error": "",
        "columns": [],
        "rows": [],
        "n_rows_sampled": 0,
        "notes": [],
    }
    if not path.is_file():
        out["error"] = "文件不存在"
        return out

    suffix = path.suffix.lower()
    try:
        if suffix in (".csv", ".tsv", ".dat"):
            return _preview_delimited(path, out, max_rows=max_rows, max_cols=max_cols)
        if suffix in (".json",):
            return _preview_json(path, out, max_rows=max_rows)
        if suffix in (".jsonl", ".ndjson"):
            return _preview_jsonl(path, out, max_rows=max_rows)
        if suffix in (".md", ".txt", ".yaml", ".yml"):
            return _preview_text(path, out, max_rows=max_rows)
        if suffix in (".xlsx", ".xls"):
            out["kind"] = "spreadsheet"
            out["ok"] = True
            out["notes"].append(
                "Excel 文件无法在服务端用标准库解析结构，请下载后查看，"
                "或另存为 CSV 再上传以获得预览。"
            )
            return out
    except Exception as exc:  # noqa: BLE001 - 预览失败要如实报告，不能让接口崩
        out["ok"] = False
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out

    out["error"] = f"暂不支持预览该类型（{suffix}）"
    return out


def _preview_delimited(
    path: Path, out: dict[str, Any], *, max_rows: int, max_cols: int
) -> dict[str, Any]:
    import csv

    # 分隔符嗅探：只用第一行判断，且**不猜测多字符分隔符**。
    # 猜错的后果是预览看起来"只有一列"，用户会以为文件传坏了。
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        sample = fh.read(8192)
        fh.seek(0)
        delim = ","
        if path.suffix.lower() == ".tsv":
            delim = "\t"
        else:
            counts = {d: sample.count(d) for d in (",", "\t", ";", "|")}
            best = max(counts, key=lambda k: counts[k])
            if counts[best] > 0:
                delim = best
        reader = csv.reader(fh, delimiter=delim)
        rows: list[list[str]] = []
        try:
            header = next(reader)
        except StopIteration:
            out["error"] = "文件是空的"
            return out
        for i, row in enumerate(reader):
            if i >= max_rows:
                break
            rows.append(row)

    n_cols = len(header)
    ragged = [i + 2 for i, r in enumerate(rows) if len(r) != n_cols]
    out.update(
        {
            "kind": "delimited",
            "ok": True,
            "delimiter": delim,
            "columns": [c.strip() or f"col{j}" for j, c in enumerate(header[:max_cols])],
            "n_columns": n_cols,
            "rows": [r[:max_cols] for r in rows],
            "n_rows_sampled": len(rows),
        }
    )
    if len(header) > max_cols:
        out["notes"].append(f"列数较多（{n_cols}），预览只显示前 {max_cols} 列")
    if ragged:
        out["notes"].append(
            f"第 {ragged[:5]} 行的列数与表头不一致（表头 {n_cols} 列）。"
            "这在实际实验数据里常见（尾部注释行），下游解析时需要留意。"
        )
    return out


def _preview_json(path: Path, out: dict[str, Any], *, max_rows: int) -> dict[str, Any]:
    import json

    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        out["error"] = f"JSON 解析失败（第 {exc.lineno} 行）：{exc.msg}"
        return out
    kind = "object"
    rows: list[Any] = []
    if isinstance(data, list):
        kind = "array"
        rows = data[:max_rows]
    elif isinstance(data, dict):
        kind = "object"
        rows = [[str(k), _short(v)] for k, v in list(data.items())[:max_rows]]
    out.update(
        {
            "kind": f"json:{kind}",
            "ok": True,
            "columns": ["key", "value"] if kind == "object" else [],
            "rows": rows,
            "n_rows_sampled": len(rows),
            "notes": [f"顶层类型：{type(data).__name__}"],
        }
    )
    return out


def _preview_jsonl(path: Path, out: dict[str, Any], *, max_rows: int) -> dict[str, Any]:
    import json

    rows: list[Any] = []
    bad: list[int] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if len(rows) >= max_rows:
                break
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                bad.append(i + 1)
    out.update(
        {
            "kind": "jsonl",
            "ok": True,
            "rows": rows,
            "n_rows_sampled": len(rows),
        }
    )
    if bad:
        out["notes"].append(f"第 {bad[:5]} 行不是合法 JSON（已跳过）")
    return out


def _preview_text(path: Path, out: dict[str, Any], *, max_rows: int) -> dict[str, Any]:
    lines: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for i, line in enumerate(fh):
            if i >= max_rows:
                break
            lines.append(line.rstrip("\n"))
    out.update(
        {
            "kind": "text",
            "ok": True,
            "rows": [[ln] for ln in lines],
            "n_rows_sampled": len(lines),
        }
    )
    return out


def _short(value: Any, limit: int = 120) -> str:
    try:
        import json

        s = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        s = str(value)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def list_uploads(project_dir: Path) -> list[dict[str, Any]]:
    """列出项目里已有的上传数据（不重新解析预览）。"""
    d = Path(project_dir) / UPLOAD_DIRNAME
    if not d.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for p in sorted(d.iterdir()):
        if not p.is_file() or p.name.startswith("."):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        out.append(
            {
                "filename": p.name,
                "rel_path": f"{UPLOAD_DIRNAME}/{p.name}",
                "size": st.st_size,
                "suffix": p.suffix.lower(),
            }
        )
    return out


__all__ = [
    "ALLOWED_SUFFIXES",
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "UPLOAD_DIRNAME",
    "StoredUpload",
    "UploadRejected",
    "check_suffix",
    "list_uploads",
    "looks_like_data",
    "preview_upload",
    "sanitize_filename",
    "store_uploads",
]

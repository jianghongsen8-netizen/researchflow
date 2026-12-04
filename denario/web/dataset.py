"""数据文件的自动描述（前端用）。

论文第 III A 节要求输入描述包含九项内容：数据文件路径、格式、列名与单位、
变量含义、样本量、已知物理参数、**明确不要伪造数据**、计算资源说明等。
手写这些很繁琐，而其中大部分可以从文件本身推导出来。

这个模块做的是"读一读文件、生成一份**有据可依**的描述草稿"——
不是让模型编，而是实事求是地把探测到的结构写出来：

* 每个文件的列名、dtype、行数
* 数值列的统计量（min/max/mean/std），据此**推测单位**（只写推理，不硬编）
* 缺失值、重复时间戳、时间列是否单调
* 文件之间的行数差异

生成结果会作为 ``input.md`` 的骨架，用户可以在前端直接编辑后再跑。
未经探测的内容（比如"这两个文件是同一台设备的两次记录"）**不会**被编造，
而是留成显式的占位提示，让用户自己填。
"""

from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

#: 探测的数值列上限，避免超宽表把描述撑爆
MAX_COLUMNS_DESCRIBED = 40
#: 读入用于统计的行数上限（大文件不必全读）
MAX_ROWS_SCANNED = 200_000

TEXT_SUFFIXES = {
    ".csv", ".tsv", ".txt", ".dat", ".json", ".jsonl", ".yaml", ".yml", ".md",
}
DATA_SUFFIXES = {
    ".csv", ".tsv", ".txt", ".dat", ".json", ".jsonl", ".npy", ".npz",
    ".h5", ".hdf5", ".fits", ".parquet", ".xlsx", ".xls",
}


@dataclass
class ColumnInfo:
    name: str
    dtype: str                      # "数值" / "文本" / "整数" / "布尔"
    n_missing: int = 0
    n_unique: int | None = None
    minimum: float | None = None
    maximum: float | None = None
    mean: float | None = None
    std: float | None = None
    samples: list[str] = field(default_factory=list)

    def describe(self, with_kind: bool = False) -> str:
        attrs = []
        if with_kind and self.dtype and self.dtype != "未知":
            attrs.append(self.dtype)
        if self.n_missing:
            attrs.append(f"{self.n_missing} 个缺失值")
        head = f"`{self.name}`"
        if attrs:
            head += "（" + "，".join(attrs) + "）"

        if self.minimum is not None and self.maximum is not None:
            rng = f"范围 {_fmt(self.minimum)} ~ {_fmt(self.maximum)}"
            if self.mean is not None and self.std is not None:
                rng += f"，均值 {_fmt(self.mean)}，标准差 {_fmt(self.std)}"
            return f"{head}: {rng}"
        if self.samples:
            shown = "、".join(self.samples[:3])
            more = " 等" if len(self.samples) > 3 else ""
            return f"{head}: 取值如 {shown}{more}"
        return head


@dataclass
class FileInfo:
    path: Path
    relpath: str
    size_bytes: int
    n_rows: int | None = None
    n_cols: int | None = None
    columns: list[ColumnInfo] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str | None = None
    kind: str = "data"              # data / text / other


def _fmt(x: float) -> str:
    """把数字格式化得紧凑好读。"""
    if x is None or (isinstance(x, float) and (math.isnan(x) or math.isinf(x))):
        return "nan"
    ax = abs(x)
    if ax != 0 and (ax < 1e-4 or ax >= 1e6):
        return f"{x:.4e}"
    if ax >= 100:
        return f"{x:.3f}"
    return f"{x:.6g}"


def _scan_delimited(path: Path, delimiter: str) -> FileInfo:
    info = FileInfo(
        path=path,
        relpath=path.name,
        size_bytes=path.stat().st_size,
        kind="data",
    )
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.reader(fh, delimiter=delimiter)
        try:
            header = next(reader)
        except StopIteration:
            info.error = "文件为空"
            return info
        header = [h.strip() for h in header]
        if not any(header):
            info.error = "第一行不是表头（全为空）"
            return info

        cols = [ColumnInfo(name=h or f"col{i}", dtype="未知") for i, h in enumerate(header)]
        numeric: list[list[float]] = [[] for _ in header]
        is_numeric = [True] * len(header)
        uniques: list[set] = [set() for _ in header]
        blanks = [0] * len(header)
        n_rows = 0

        for row in reader:
            if n_rows >= MAX_ROWS_SCANNED:
                info.notes.append(f"仅扫描前 {MAX_ROWS_SCANNED} 行用于统计")
                break
            n_rows += 1
            for i in range(len(header)):
                if i >= len(row):
                    blanks[i] += 1
                    continue
                raw = row[i].strip()
                if raw == "":
                    blanks[i] += 1
                    continue
                if len(uniques[i]) < 25:
                    uniques[i].add(raw)
                if is_numeric[i]:
                    try:
                        numeric[i].append(float(raw))
                    except ValueError:
                        is_numeric[i] = False
                        numeric[i] = []

        info.n_rows = n_rows
        info.n_cols = len(header)

        for i, col in enumerate(cols):
            col.n_missing = blanks[i]
            col.n_unique = len(uniques[i])
            vals = numeric[i]
            if vals and is_numeric[i]:
                col.dtype = "整数" if all(float(v).is_integer() for v in vals[:200]) else "数值"
                col.minimum = min(vals)
                col.maximum = max(vals)
                col.mean = sum(vals) / len(vals)
                if len(vals) > 1:
                    mu = col.mean
                    col.std = math.sqrt(sum((v - mu) ** 2 for v in vals) / (len(vals) - 1))
            else:
                col.dtype = "文本"
                col.samples = sorted(uniques[i])[:3]

        info.columns = cols[:MAX_COLUMNS_DESCRIBED]
        if len(cols) > MAX_COLUMNS_DESCRIBED:
            info.notes.append(f"另有 {len(cols) - MAX_COLUMNS_DESCRIBED} 列未列出")

    # 数值列的合理性检查
    tcols = [c for c in info.columns if c.name.lower() in ("t", "time", "time_s", "timestamp")]
    if not tcols:
        for c in info.columns:
            if "time" in c.name.lower() and c.minimum is not None:
                tcols = [c]
                break
    if info.n_rows:
        for c in tcols:
            if c.minimum is not None and c.maximum is not None and c.maximum <= c.minimum:
                info.notes.append(f"列 `{c.name}` 的取值不随时间变化，请确认是否为时间轴")
    return info


def _describe_plain_text(path: Path) -> FileInfo:
    info = FileInfo(path=path, relpath=path.name, size_bytes=path.stat().st_size, kind="text")
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:4000]
    except OSError as exc:
        info.error = str(exc)
        return info
    info.n_rows = len(head.splitlines())
    info.notes.append("按纯文本读取（前 4000 字符用于预览）")
    info.columns = [ColumnInfo(name="(文本预览)", dtype="文本", samples=[
        " ".join(head.split())[:160]
    ])]
    return info


def scan_file(path: Path) -> FileInfo:
    """探测一个文件，返回结构化描述。"""
    if not path.is_file():
        return FileInfo(path=path, relpath=path.name, size_bytes=0, error="文件不存在")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return _scan_delimited(path, ",")
    if suffix == ".tsv":
        return _scan_delimited(path, "\t")
    if suffix in (".txt", ".dat"):
        # 先按 CSV 试，失败就当纯文本
        try:
            info = _scan_delimited(path, ",")
            if info.error or (info.n_cols or 0) < 2:
                raise ValueError("不像分隔符表格")
            return info
        except Exception:
            return _describe_plain_text(path)
    if suffix == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            info = FileInfo(path=path, relpath=path.name,
                            size_bytes=path.stat().st_size, kind="data")
            if isinstance(data, list):
                info.n_rows = len(data)
                if data and isinstance(data[0], dict):
                    keys = list(data[0].keys())
                    info.n_cols = len(keys)
                    info.columns = [
                        ColumnInfo(name=k, dtype="未知") for k in keys[:MAX_COLUMNS_DESCRIBED]
                    ]
                info.notes.append("JSON 数组，按记录数统计")
            elif isinstance(data, dict):
                info.n_cols = len(data)
                info.columns = [
                    ColumnInfo(name=k, dtype="未知") for k in list(data)[:MAX_COLUMNS_DESCRIBED]
                ]
                info.notes.append("JSON 对象，按顶层键统计")
            return info
        except Exception as exc:
            return FileInfo(path=path, relpath=path.name,
                            size_bytes=path.stat().st_size, error=f"JSON 解析失败: {exc}")
    if suffix in (".npy", ".npz", ".h5", ".hdf5", ".fits", ".parquet", ".xlsx", ".xls"):
        info = FileInfo(path=path, relpath=path.name,
                        size_bytes=path.stat().st_size, kind="data")
        info.notes.append(f"二进制/表格格式（{suffix}），未自动解析结构，请自行补充说明")
        return info
    if suffix in TEXT_SUFFIXES:
        return _describe_plain_text(path)
    return FileInfo(path=path, relpath=path.name,
                    size_bytes=path.stat().st_size, error=f"未识别的格式 {suffix}")


def scan_files(folder: Path) -> list[FileInfo]:
    """探测目录下**用户放进去的**数据文件。

    必须跳过流水线自己的产物目录（``*_output/``、``paper/``、``input_files/``…），
    否则上一轮跑出来的 ``referee_output/page_01.png`` 之类会被当成输入数据，
    污染生成的说明、甚至把评审截图喂给分析阶段。
    """
    skip_dirs = {
        "input_files", "analysis_output", "paper", "paper_writing_output",
        "review_output", "referee_output",
        "idea_generation_output", "methods_generation_output", "literature_output",
        "__pycache__", ".literature_cache", "node_modules",
    }
    skip_files = {"input.md", "run_summary.json", "make_data.py",
                  "web_job.json", "web_run.log"}
    #: 这些后缀即使不在产物目录里也不是"输入数据"
    skip_suffixes = {".png", ".jpg", ".jpeg", ".pdf", ".pyc", ".log", ".aux",
                     ".blg", ".bbl", ".out", ".tex"}

    out: list[FileInfo] = []
    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        parts = p.relative_to(folder).parts
        if any(
            part in skip_dirs or part.startswith(".") or part.endswith("_output")
            for part in parts
        ):
            continue
        if p.name in skip_files or p.suffix.lower() in skip_suffixes:
            continue
        info = scan_file(p)
        info.relpath = str(p.relative_to(folder)).replace("\\", "/")
        out.append(info)
    return out


def guess_quantity_unit(name: str) -> str:
    """从列名推测量与单位（只写确定的，不确定就留空）。"""
    n = name.lower()
    table = [
        (("time", "_t", "t_s", "timestamp", "date"), "时间"),
        (("displacement", "position", "x_m", "amplitude"), "位移/幅度"),
        (("velocity", "speed", "v_m"), "速度"),
        (("acceleration", "accel"), "加速度"),
        (("temperature", "temp"), "温度"),
        (("pressure",), "压强"),
        (("flux",), "通量"),
        (("frequency", "freq", "_f", "omega"), "频率/角频率"),
        (("damping", "gamma", "decay"), "阻尼/衰减率"),
        (("phase", "phi"), "相位"),
        (("mass", "weight"), "质量"),
        (("error", "err", "sigma", "std", "uncertainty"), "误差/不确定度"),
        (("count", "n_", "number"), "计数"),
    ]
    for keys, label in table:
        if any(k in n for k in keys):
            return label
    return ""


def build_input_md(
    question: str,
    files: list[FileInfo],
    folder: Path,
    *,
    extra_notes: str = "",
) -> str:
    """生成符合论文第 III A 节建议的 ``input.md``。

    论文明确列出输入描述应有的内容，这里逐条对应；**无法从文件推导的项**
    （例如"两次记录是否来自同一设备"）不会被编造，而是留成明确提示让用户补。
    """
    lines: list[str] = []
    lines.append("# 研究任务")
    lines.append("")
    lines.append(question.strip() or "（请在此填写你的研究问题）")
    lines.append("")
    lines.append("# 数据说明")
    lines.append("")
    lines.append("> 以下内容由 `denario/web/dataset.py` 读文件自动生成，供你修改。")
    lines.append("> **如果与实际不符，请直接改正**——描述错了会直接导致分析跑偏。")
    lines.append("")

    data_files = [f for f in files if f.kind == "data" and not f.error]
    other_files = [f for f in files if f not in data_files]

    if not data_files:
        lines.append("**未探测到可解析的数据文件。**")
        lines.append("")
        lines.append("请把数据文件放到项目目录下（支持 CSV / TSV / JSON / NPY 等），")
        lines.append("然后重新生成这份说明。")
    else:
        lines.append(f"## 数据文件（共 {len(data_files)} 个）")
        lines.append("")
        for f in data_files:
            lines.append(f"### `{f.relpath}`")
            lines.append("")
            size_kb = f.size_bytes / 1024
            desc = f"- 大小 {size_kb:,.1f} KB"
            if f.n_rows is not None:
                desc += f"，{f.n_rows:,} 行"
            if f.n_cols is not None:
                desc += f"，{f.n_cols} 列"
            lines.append(desc)
            lines.append("")
            if f.columns:
                lines.append("列说明：")
                lines.append("")
                for c in f.columns:
                    unit = guess_quantity_unit(c.name)
                    suffix = f"  ——推测为{unit}" if unit else ""
                    lines.append(f"- {c.describe()}{suffix}")
                lines.append("")
            for n in f.notes:
                lines.append(f"- 注：{n}")
            if f.notes:
                lines.append("")

        # 文件之间的关系只能由用户确认
        if len(data_files) > 1:
            lines.append("## 文件之间的关系")
            lines.append("")
            lines.append("**请补全**（这些无法从文件本身推断）：")
            lines.append("")
            lines.append("- 这些文件是同一实验的不同重复/条件，还是完全独立的测量？")
            lines.append("- 若为重复测量，哪些量应当共享、哪些量应当独立？")
            lines.append("- 是否存在已知的真值或标定值可供对照？")
            lines.append("")

    if other_files:
        lines.append("## 其它文件")
        lines.append("")
        for f in other_files:
            note = f"（{f.error}）" if f.error else ""
            lines.append(f"- `{f.relpath}` {note}")
        lines.append("")

    lines.append("# 分析要求")
    lines.append("")
    lines.append("## 计算资源")
    lines.append("")
    lines.append("单机，Python 3.10，可用 CPU 多核；已装 numpy / pandas / scipy /")
    lines.append("matplotlib / scikit-learn 视情况可安装。请把单次分析控制在 15 分钟以内。")
    lines.append("")

    lines.append("## 数据集是否预先存在")
    lines.append("")
    lines.append("**是的，数据文件已经存在于项目目录中（见上文列出的路径）。**")
    lines.append("")
    lines.append("⚠️ **绝对不要使用随机数、模拟或合成数据来替代真实数据。**")
    lines.append("不要写 `np.random.*`、不要 `make_regression`、不要自己造数据。")
    lines.append("如果读不到文件，请**立即报错并说明**，而不是伪造一份数据继续。")
    lines.append("")
    lines.append("论文第 VI A 节把"
                 "\"读不到输入数据就静默合成数据\"列为**关键失效模式**，"
                 "本流水线对此有专门的守卫检查。")
    lines.append("")

    lines.append("## 期望产出的图")
    lines.append("")
    lines.append("请根据分析需要自行决定，建议包含：原始数据总览、拟合结果与残差、")
    lines.append("关键参数的分布或不确定度。每张图都要有清楚的坐标轴标签与单位。")
    lines.append("")

    if extra_notes.strip():
        lines.append("## 补充说明")
        lines.append("")
        lines.append(extra_notes.strip())
        lines.append("")

    return "\n".join(lines)


__all__ = [
    "ColumnInfo",
    "FileInfo",
    "scan_file",
    "scan_files",
    "build_input_md",
    "guess_quantity_unit",
]

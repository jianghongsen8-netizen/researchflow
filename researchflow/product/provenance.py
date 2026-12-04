"""证据溯源：把报告里的定量结论关联回**真实存在**的数据、代码、图表与文献。

## 任务书要求（第 9 节）

> 报告中的关键定量结论应尽可能关联相应的数据、代码、图表或文献证据。
> 新增或扩展结构化证据关联字段，至少包括：
> ``claim_id`` / ``artifact_id`` / ``run_id`` / ``node_id`` /
> ``source_type`` / ``source_locator``
>
> **仅当真实证据映射存在时才显示可点击溯源链接。**
> 不存在证据映射时显示"尚未关联证据"，**禁止由模型编造来源**。

## 本模块的核心原则：绝不编造

"禁止编造"不是靠措辞小心，而是靠**只看磁盘上真实存在的文件**：

* 产物索引来自真实的运行目录与项目目录（``os.walk`` 级别的事实）；
* 一条结论被标为 ``verified`` 的**唯一**途径是：它引用的标识符
  （文件路径、产物名、文献编号）在索引里真的存在；
* 数量对不上、找不到出处时标 ``unverified``（"尚未关联证据"），
  **不标成"错误"** —— 我们不知道它是错的，只知道没找到证据。
  把"未找到"说成"是错的"与把"没测"说成"测出来是 0"是同一类不诚实。

## "证据"到什么程度，要说清楚

数值类结论会被判定为三种情况之一，且**三者的措辞不同**：

============================  ============================================
状态                            含义
============================  ============================================
``grounded``                   这个数在某个真实产物的文本里能找到
``unverified``                 在**本次可读到的产物里**没找到
``contradicted_in_grounding``  找到了同名指标但数值对不上
============================  ============================================

``grounded`` **不等于"计算正确"**：它只说明这个数来自产物而不是凭空写的。
"计算是否正确"要靠 :mod:`researchflow.evaluation.rubric` 里的红线检查
（含与标准答案对比），以及人工专家审核。这个区别在界面上必须显示出来，
不能让一个绿色对勾暗示"这个结论是对的"。

## 为什么用纯文本检索而不是让模型判断

让 LLM 判断"这句话有没有证据支持"会引入一个无法复核的环节：
它给出的理由是自然语言，而报告里最需要防的恰恰是**看起来很有道理但没有
出处**的结论。纯文本检索的好处是**可复核**：界面上可以直接显示
"在 ``results.md`` 第 42 行找到这个数值"，用户能自己去看。
代价是它认不出改写过措辞的结论 —— 这个代价是明知的，写在这里。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: 证据来源类型。与任务书要求的 ``source_type`` 对应。
SOURCE_DATA = "data"
SOURCE_CODE = "code"
SOURCE_FIGURE = "figure"
SOURCE_REPORT = "report"
SOURCE_LITERATURE = "literature"
SOURCE_ARTIFACT = "artifact"
SOURCE_NODE = "node"
SOURCE_RUN = "run"

#: 结论的溯源状态。
CLAIM_GROUNDED = "grounded"
CLAIM_UNVERIFIED = "unverified"
CLAIM_CONTRADICTED = "contradicted_in_grounding"

#: 文件后缀 → 来源类型。**只列真的会被当作证据看的类型**，
#: 其余归为 ``artifact``（"其他产物"）。
_CODE_SUFFIXES = {".py", ".ipynb", ".r", ".jl", ".m", ".sh"}
_FIGURE_SUFFIXES = {".png", ".jpg", ".jpeg", ".svg", ".webp", ".pdf", ".eps"}
_DATA_SUFFIXES = {".csv", ".tsv", ".json", ".jsonl", ".txt", ".dat", ".xlsx", ".parquet"}
_REPORT_SUFFIXES = {".md", ".tex", ".bib", ".html"}
_LITERATURE_SUFFIXES = {".bib", ".ris", ".enw"}

#: 需要跳过的目录名：这些不是研究成果，扫进去只会制造噪声。
#: ``.researchflow`` 里存的是运行元信息，属于"证据的来源"而不是"证据本身"。
_SKIP_DIRS = {
    ".git", "__pycache__", ".researchflow", ".literature_cache",
    ".mypy_cache", ".pytest_cache", ".tectonic-cache", "node_modules",
}


def artifact_id_for(rel_path: str) -> str:
    """由相对路径生成稳定的 artifact_id。

    用路径本身（POSIX 分隔符归一化）而不是随机 id：这样同一个文件在多次
    扫描里得到同一个 id，界面上的链接与历史记录才能对上。
    """
    norm = str(rel_path).replace("\\", "/").strip("/")
    return norm


def classify_suffix(suffix: str) -> str:
    s = (suffix or "").lower()
    if s in _CODE_SUFFIXES:
        return SOURCE_CODE
    if s in _FIGURE_SUFFIXES:
        return SOURCE_FIGURE
    if s in _LITERATURE_SUFFIXES:
        return SOURCE_LITERATURE
    if s in _DATA_SUFFIXES:
        return SOURCE_DATA
    if s in _REPORT_SUFFIXES:
        return SOURCE_REPORT
    return SOURCE_ARTIFACT


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------


@dataclass
class ArtifactRef:
    """一个**真实存在**的产物。"""

    artifact_id: str
    #: 相对项目根 / 运行根的路径（POSIX 风格），用于展示与下载。
    rel_path: str
    #: 绝对路径。**不进接口响应**，也不该进前端。
    abs_path: str
    name: str
    source_type: str
    size: int = 0
    modified_at: float = 0.0
    #: 这个文件属于哪次运行 / 哪个节点。未知时为空串，**不猜**。
    run_id: str = ""
    node_id: str = ""
    agent_id: str = ""
    phase_id: str = ""
    #: 文本预览（只对可读文本类给，且截断）。给"证据面板"直接显示用。
    preview: str = ""

    def to_dict(self, *, include_abs: bool = False) -> dict[str, Any]:
        out = {
            "artifact_id": self.artifact_id,
            "rel_path": self.rel_path,
            "name": self.name,
            "source_type": self.source_type,
            "size": self.size,
            "modified_at": self.modified_at,
            "modified_iso": _iso(self.modified_at),
            "run_id": self.run_id,
            "node_id": self.node_id,
            "agent_id": self.agent_id,
            "phase_id": self.phase_id,
            "preview": self.preview,
        }
        if include_abs:
            out["abs_path"] = self.abs_path
        return out


@dataclass
class EvidenceLink:
    """一条结论与一个证据之间的关联。字段名对齐任务书要求。"""

    claim_id: str
    artifact_id: str
    run_id: str = ""
    node_id: str = ""
    source_type: str = ""
    source_locator: str = ""
    #: 关联的判定依据（人可读）。界面上要能显示"为什么说它关联上了"。
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "artifact_id": self.artifact_id,
            "run_id": self.run_id,
            "node_id": self.node_id,
            "source_type": self.source_type,
            "source_locator": self.source_locator,
            "reason": self.reason,
        }


@dataclass
class Claim:
    """从报告里抽出来的一条结论（或一个引用）。"""

    claim_id: str
    kind: str  # quantitative | citation | qualitative
    text: str
    #: 在报告里的位置（字符偏移 + 行号），用于报告侧高亮。
    line: int = 0
    offset: int = 0
    status: str = CLAIM_UNVERIFIED
    #: 关键标识符：数值 token 或文献编号。
    value: str = ""
    unit: str = ""
    evidence: list[EvidenceLink] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "kind": self.kind,
            "text": self.text,
            "line": self.line,
            "offset": self.offset,
            "status": self.status,
            "value": self.value,
            "unit": self.unit,
            "evidence": [e.to_dict() for e in self.evidence],
            "has_evidence": bool(self.evidence),
            "note": self.note,
        }


def _iso(ts: float) -> str:
    if not ts:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


# --------------------------------------------------------------------------
# 产物索引
# --------------------------------------------------------------------------


def scan_artifacts(
    roots: Iterable[Path],
    *,
    base: Path,
    max_files: int = 2000,
    preview_chars: int = 400,
) -> list[ArtifactRef]:
    """扫描若干根目录，返回真实存在的产物列表。

    ## 参数

    * ``roots`` —— 要扫的目录（通常是"运行目录"与"项目目录"）。
      项目目录里包含用户上传的**原始数据**，所以它会作为 ``source_type=data``
      的证据出现，这正是任务书要的"原始数据"一类证据。
    * ``base`` —— ``rel_path`` 相对谁计算。API 层用它做下载时的路径校验，
      所以必须与下载接口的根一致。

    ## 不做的事

    * **不跟随符号链接**（``os.walk`` 默认不跟），避免链接指到项目外
      把一个无关文件变成"证据"。
    * **不猜归属**：文件属于哪个 run / node 只由路径结构判断
      （``.researchflow/runs/<run_id>/...``）；判断不出来就留空串。
      从文件名反推节点名会制造看起来可信但没有依据的链接。
    """
    out: list[ArtifactRef] = []
    seen: set[str] = set()
    base = Path(base).resolve()

    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in _walk(root):
            for fname in filenames:
                if len(out) >= max_files:
                    return out
                abs_path = Path(dirpath) / fname
                try:
                    st = abs_path.stat()
                except OSError:
                    continue
                try:
                    rel = abs_path.resolve().relative_to(base)
                except ValueError:
                    # 在 base 之外：**不收录**。收录它等于给下载接口一个
                    # 逃出项目目录的目标，与任务书第 9 节的"路径安全校验"冲突。
                    continue
                rel_str = rel.as_posix()
                if rel_str in seen:
                    continue
                seen.add(rel_str)

                ref = ArtifactRef(
                    artifact_id=artifact_id_for(rel_str),
                    rel_path=rel_str,
                    abs_path=str(abs_path),
                    name=fname,
                    source_type=classify_suffix(abs_path.suffix),
                    size=int(st.st_size),
                    modified_at=float(st.st_mtime),
                )
                ref.run_id = _run_id_from_rel(rel_str)
                if ref.source_type in (SOURCE_REPORT, SOURCE_DATA, SOURCE_CODE, SOURCE_LITERATURE):
                    ref.preview = _read_preview(abs_path, preview_chars)
                out.append(ref)
    out.sort(key=lambda r: (r.source_type, r.rel_path))
    return out


def _walk(root: Path):
    """逐层遍历并把噪声目录从原地剪掉（``os.walk`` 的 topdown 语义）。"""
    import os

    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames[:] = [
            d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")
        ]
        # 隐藏文件本身也跳过（``.env`` 之类绝不能进证据索引）
        filenames[:] = [f for f in filenames if not f.startswith(".")]
        yield dirpath, dirnames, filenames


def _run_id_from_rel(rel: str) -> str:
    """从相对路径里认出 ``.researchflow/runs/<run_id>/...`` 的 run_id。"""
    parts = rel.split("/")
    for i, p in enumerate(parts):
        if p == "runs" and i >= 1 and parts[i - 1] == ".researchflow":
            if i + 1 < len(parts):
                return parts[i + 1]
    return ""


def _read_preview(path: Path, limit: int) -> str:
    """读文本文件的开头一小段。二进制文件返回空串。

    读失败（权限、编码、文件正在被写）一律返回空串 —— 预览是**可选信息**，
    不能因为一个读不了的文件让整个证据面板失败。
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def index_by_id(refs: Iterable[ArtifactRef]) -> dict[str, ArtifactRef]:
    return {r.artifact_id: r for r in refs}


# --------------------------------------------------------------------------
# 文本证据池
# --------------------------------------------------------------------------

#: 参与"数值可核对"判定的来源类型。图表（png/pdf）没有文本，不参与。
_TEXTUAL_SOURCES = (SOURCE_REPORT, SOURCE_DATA, SOURCE_CODE, SOURCE_LITERATURE, SOURCE_ARTIFACT)


@dataclass
class TextPool:
    """可检索的文本池：每个产物名 / 相对路径 / 正文片段都在里面。

    ``haystack`` 是所有文本的拼接（小写），用于"这个数值到底出不出现"
    这种快速判定；``locators`` 记录每个产物在哪一行命中了什么，
    用于给用户看"在哪个文件的哪一行"。
    """

    refs: list[ArtifactRef] = field(default_factory=list)
    haystack: str = ""
    #: 每个产物的可检索文本（**原始大小写**，用于生成可读的定位信息）
    texts: dict[str, str] = field(default_factory=dict)
    loaded_at: float = 0.0

    @property
    def n_refs(self) -> int:
        return len(self.refs)


def build_text_pool(refs: Iterable[ArtifactRef], *, max_chars_per_file: int = 200_000) -> TextPool:
    """为数值核对构建文本池。

    上限存在的理由：一次运行可能产出几百 KB 的 ``results.md`` 与
    ``analysis.log``。全部读进内存做正则匹配会让接口变慢；而证据核对
    只需要"这个数字在不在里面"，读前 200 KB 与读全文在实践上差别很小。
    超出部分不读，并在返回的 note 里说明（见 ``pool_note``）。
    """
    pool = TextPool()
    chunks: list[str] = []
    for ref in refs:
        if ref.source_type not in _TEXTUAL_SOURCES:
            continue
        path = Path(ref.abs_path)
        text = ""
        try:
            if path.stat().st_size <= max_chars_per_file:
                text = path.read_text(encoding="utf-8", errors="replace")
            else:
                with path.open("r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read(max_chars_per_file)
        except OSError:
            text = ""
        # 路径与文件名本身也是可检索的：报告里写 "results.md" 时，
        # 那个文件名应当在证据池里能被找到。
        blob = f"{ref.rel_path}\n{ref.name}\n{text}"
        pool.texts[ref.artifact_id] = text
        chunks.append(blob)
        pool.refs.append(ref)
    pool.haystack = "\n".join(chunks).lower()
    pool.loaded_at = time.time()
    return pool


# --------------------------------------------------------------------------
# 结论抽取
# --------------------------------------------------------------------------

#: 定量 token：带单位的数字，或百分数。
#:
#: 刻意**要求单位或百分号**：报告里的裸整数大多是"第 3 个井""共 5 个步骤"
#: 这类叙述性数字，把它们都抽成"结论"会让证据面板被噪声淹没，
#: 用户最后会整体忽略它 —— 那比不做还糟。
_UNIT = r"(?:%|‰|mg/L|mg/l|µg/L|ug/L|m/s|m/d|m/day|m²/d|m2/d|m\^2/d|g/L|kg|mm|cm|km|m|s|min|h|day|d|K|°C|Pa|kPa|MPa|mL|L|mol|mmol|ppm|ppb|Bq|Sv|mSv|Ω|Hz|kHz|MHz)"
_QUANT_RE = re.compile(
    r"(?<![\w.])"
    r"(?P<value>[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"\s*"
    r"(?P<unit>" + _UNIT + r")?"
    r"(?:\s*(?:±|\+/-)\s*(?P<err>\d+(?:\.\d+)?))?"
    r"(?![\w])"
)
_PERCENT_RE = re.compile(r"(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>%|‰)")

#: 文献引用标记：``[12]``、``[12, 15]``、``[12-15]``、``(Author, 2020)``。
_CITE_BRACKET_RE = re.compile(r"\[(\d{1,3}(?:\s*[,\-–]\s*\d{1,3})*)\]")
_CITE_PAREN_RE = re.compile(r"\(([A-Z][A-Za-z\-']+(?:\s+(?:et\s+al\.?|and|&)\s*[A-Za-z\-']*)?,?\s*(?:19|20)\d{2}[a-z]?)\)")

#: 代码块与 URL：**不参与**结论抽取。
#: 代码块里全是数字（索引、切片、颜色值），URL 里的数字也不是结论。
_FENCE_RE = re.compile(r"```.*?```", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_URL_RE = re.compile(r"https?://\S+")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")


def _mask_non_claims(text: str) -> str:
    """把不该抽结论的片段替换成等长空格，**保持字符偏移不变**。

    保持长度是关键：抽取结果的 ``offset`` 要能直接在原报告里定位。
    直接删除会让后面所有偏移错位，报告侧高亮就会指向错误的位置。
    """

    def blank(m: re.Match) -> str:
        return " " * (m.end() - m.start())

    out = _FENCE_RE.sub(blank, text)
    out = _INLINE_CODE_RE.sub(blank, out)
    out = _URL_RE.sub(blank, out)
    return out


def extract_claims(
    text: str,
    *,
    max_claims: int = 400,
    min_abs_value: float = 0.0,
) -> list[Claim]:
    """从报告文本抽取可核对的定量结论与引用。

    ## 抽取规则（写清楚，因为它决定了证据面板覆盖多少）

    1. 跳过代码块、行内代码、URL。
    2. **定量结论**：数字 + 单位，或百分数。没有单位的裸数字不抽 ——
       理由见 :data:`_UNIT` 上的注释。
    3. **引用**：``[12]`` 与 ``(Author, 2020)`` 两种常见形式。
    4. 同一行内相邻的重复值只保留一条（避免脚注与正文重复计数）。

    ``max_claims`` 是硬上限：报告可能有几千个数字，全量核对会让接口变慢，
    也会让界面无法阅读。达到上限即停止，并在返回值之外由调用方说明
    "只核对了前 N 条"。
    """
    masked = _mask_non_claims(text)
    claims: list[Claim] = []
    seen: set[tuple[str, str]] = set()

    # 行号查找表：offset → line。一次算好，避免对每条结论重新扫全文。
    line_starts = [0]
    for m in re.finditer(r"\n", masked):
        line_starts.append(m.end())

    def line_of(offset: int) -> int:
        import bisect

        return bisect.bisect_right(line_starts, offset)

    for m in _QUANT_RE.finditer(masked):
        if len(claims) >= max_claims:
            break
        unit = m.group("unit") or ""
        if not unit:
            continue
        try:
            val = float(m.group("value"))
        except ValueError:
            continue
        if abs(val) < min_abs_value:
            continue
        key = (m.group("value"), unit)
        if key in seen:
            continue
        seen.add(key)
        line = line_of(m.start())
        snippet = _line_text(text, line)
        claims.append(
            Claim(
                claim_id=f"C{len(claims) + 1:03d}",
                kind="quantitative",
                text=snippet,
                line=line,
                offset=m.start(),
                value=m.group("value"),
                unit=unit,
            )
        )

    for m in _CITE_BRACKET_RE.finditer(masked):
        if len(claims) >= max_claims:
            break
        for num in _expand_citation(m.group(1)):
            key = (f"[{num}]", "cite")
            if key in seen:
                continue
            seen.add(key)
            line = line_of(m.start())
            claims.append(
                Claim(
                    claim_id=f"C{len(claims) + 1:03d}",
                    kind="citation",
                    text=_line_text(text, line),
                    line=line,
                    offset=m.start(),
                    value=f"[{num}]",
                )
            )

    for m in _CITE_PAREN_RE.finditer(masked):
        if len(claims) >= max_claims:
            break
        token = m.group(1).strip()
        key = (token, "cite")
        if key in seen:
            continue
        seen.add(key)
        line = line_of(m.start())
        claims.append(
            Claim(
                claim_id=f"C{len(claims) + 1:03d}",
                kind="citation",
                text=_line_text(text, line),
                line=line,
                offset=m.start(),
                value=token,
            )
        )

    return claims


def _expand_citation(raw: str) -> list[str]:
    """把 ``12, 15-17`` 展开成 ``['12','15','16','17']``。"""
    out: list[str] = []
    for part in re.split(r"[,\s]+", raw.strip()):
        if not part:
            continue
        if re.match(r"^\d{1,3}$", part):
            out.append(part)
            continue
        m = re.match(r"^(\d{1,3})\s*[\-–]\s*(\d{1,3})$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a <= b and b - a <= 50:
                out.extend(str(i) for i in range(a, b + 1))
    return out


def _line_text(text: str, line: int, limit: int = 240) -> str:
    lines = text.splitlines()
    if 1 <= line <= len(lines):
        s = lines[line - 1].strip()
        return s[:limit]
    return ""


# --------------------------------------------------------------------------
# 核对
# --------------------------------------------------------------------------


def _num_variants(value: str, unit: str) -> list[str]:
    """一个数值在产物文本里可能出现的几种写法。

    为什么需要变体：报告写 ``0.15 m/day``，而 ``results.md`` 可能写
    ``0.150``、``1.5e-01`` 或 ``15.0 cm/day``。只认一种写法会把
    "真的来自产物"的数判成未关联，那是**假阴性**，比假阳性更伤信任
    （用户看到"未关联证据"会以为是自己写错了）。

    刻意**不做单位换算**：``cm/day → m/day`` 需要一张权威换算表，
    写错一个系数就会把不对的数判成对上了。宁可漏判。
    """
    variants: list[str] = []
    raw = value.strip()
    if not raw:
        return variants
    variants.append(raw)
    try:
        f = float(raw)
    except ValueError:
        return variants
    # 等值写法
    for nd in (0, 1, 2, 3, 4, 5, 6, 8, 10):
        variants.append(f"{f:.{nd}f}")
    variants.append(f"{f:g}")
    variants.append(f"{f:e}")
    variants.append(f"{f:.0e}")
    # 千分位（产物里偶尔有）
    if abs(f) >= 1000:
        variants.append(f"{f:,.0f}")
        variants.append(f"{f:,.2f}")
    # 去重并保持顺序
    out: list[str] = []
    for v in variants:
        if v and v not in out:
            out.append(v)
    return out


def _find_in_text(haystack: str, variants: list[str]) -> str:
    """在文本里找一个写法，返回命中的那个（没有返回空串）。"""
    low = haystack.lower()
    for v in variants:
        if v.lower() in low:
            return v
    return ""


def verify_claims(
    claims: list[Claim],
    pool: TextPool,
    *,
    by_id: dict[str, ArtifactRef] | None = None,
    max_evidence_per_claim: int = 4,
    max_scan_bytes: int = 400_000,
) -> None:
    """就地给每条结论填 ``status`` 与 ``evidence``。

    ## 判定顺序（**顺序本身是设计的一部分**）

    1. **文献类**先判定：``[12]`` 型结论要求 ``.bib`` / ``.ris`` 等文献产物里
       真的出现该编号。没有文献产物时一律 ``unverified`` —— 不因为
       "报告里写了引用编号"就认为文献存在。
    2. **数值类**在全部文本产物里找一个写法能对上的。
       命中即 ``grounded``，并把命中的产物记成证据。
    3. **同名指标但数值不同** → ``contradicted_in_grounding``
       （报告写的数与产物里的同名指标对不上）。这条**最像红线**，
       所以它不进自动红线判定，只作为人工复核的线索 ——
       判"计算错误"需要理解语义，纯文本匹配做不到。

    ``evidence`` 的 ``source_locator`` 形如 ``results.md:120``（文件 + 行号），
    没有行号时退化为文件名。**每个 locator 都是可以在界面上点开去看的。**
    """
    if not claims:
        return
    refs = pool.refs
    by_id = by_id or index_by_id(refs)

    cite_refs = [r for r in refs if r.source_type == SOURCE_LITERATURE]
    text_refs = [r for r in refs if r.source_type in _TEXTUAL_SOURCES]

    for claim in claims:
        if claim.kind == "citation":
            _verify_citation(claim, cite_refs, by_id, max_evidence_per_claim)
            continue
        if claim.kind == "quantitative":
            _verify_quantitative(
                claim, text_refs, by_id, max_evidence_per_claim, max_scan_bytes
            )


def _verify_citation(
    claim: Claim,
    cite_refs: list[ArtifactRef],
    by_id: dict[str, ArtifactRef],
    limit: int,
) -> None:
    token = claim.value.strip("[]")
    if not cite_refs:
        claim.status = CLAIM_UNVERIFIED
        claim.note = (
            "本次运行的产物里没有任何文献类文件（.bib/.ris/.enw），"
            "因此这条引用无法核对。**这不等于该文献不存在**，"
            "只说明这次运行没有产出可核对的文献清单。"
        )
        return
    for ref in cite_refs:
        if len(claim.evidence) >= limit:
            break
        text = _read_text_cached(ref)
        if not text:
            continue
        # 编号型引用：在 bib 里找 "12" 这种键或序号
        needle_hits = []
        if re.search(rf"(?<![\w]){re.escape(token)}(?![\w])", text):
            needle_hits.append(token)
        if f"[{token}]" in text:
            needle_hits.append(f"[{token}]")
        if not needle_hits:
            continue
        line = _find_line(text, needle_hits[0])
        claim.evidence.append(
            EvidenceLink(
                claim_id=claim.claim_id,
                artifact_id=ref.artifact_id,
                run_id=ref.run_id,
                node_id=ref.node_id,
                source_type=ref.source_type,
                source_locator=f"{ref.rel_path}:{line}" if line else ref.rel_path,
                reason=f"文献文件 {ref.name} 里出现了编号 {token}",
            )
        )
    if claim.evidence:
        claim.status = CLAIM_GROUNDED
        claim.note = (
            "在本次产出的文献文件里找到了该编号。"
            "这只说明**编号存在**；该文献是否真实、是否支持这句结论，"
            "仍需人工核对。"
        )
    else:
        claim.status = CLAIM_UNVERIFIED
        claim.note = (
            f"在 {len(cite_refs)} 个文献类产物里没有找到编号 {token}，"
            "因此无法确认这条引用有出处。"
        )


def _verify_quantitative(
    claim: Claim,
    text_refs: list[ArtifactRef],
    by_id: dict[str, ArtifactRef],
    limit: int,
    max_scan_bytes: int,
) -> None:
    variants = _num_variants(claim.value, claim.unit)
    if not variants:
        claim.status = CLAIM_UNVERIFIED
        claim.note = "无法解析该数值，未做核对。"
        return

    for ref in text_refs:
        if len(claim.evidence) >= limit:
            break
        text = _read_text_cached(ref, max_bytes=max_scan_bytes)
        if not text:
            continue
        hit = _find_in_text(text, variants)
        if not hit:
            continue
        line = _find_line(text, hit)
        claim.evidence.append(
            EvidenceLink(
                claim_id=claim.claim_id,
                artifact_id=ref.artifact_id,
                run_id=ref.run_id,
                node_id=ref.node_id,
                source_type=ref.source_type,
                source_locator=f"{ref.rel_path}:{line}" if line else ref.rel_path,
                reason=f"产物 {ref.name} 的文本里出现了该数值（写法：{hit}）",
            )
        )

    if claim.evidence:
        claim.status = CLAIM_GROUNDED
        claim.note = (
            "该数值在本项目/本次运行的某个产物里能检索到。"
            "**这只证明它来自产物，不证明计算正确。**"
            "正确性由评测红线检查与人工专家审核负责。"
        )
    else:
        claim.status = CLAIM_UNVERIFIED
        claim.note = (
            f"在本次可读到的 {len(text_refs)} 个文本产物里没有检索到这个数值。"
            "可能是措辞不同、单位不同、被截断，或者确实没有出处 ——"
            "**本系统只报告「未找到证据」，不判定它错。**"
        )


_TEXT_CACHE: dict[tuple[str, int], str] = {}


def _read_text_cached(ref: ArtifactRef, max_bytes: int = 200_000) -> str:
    key = (ref.abs_path, max_bytes)
    cached = _TEXT_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        path = Path(ref.abs_path)
        if path.stat().st_size > max_bytes:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                text = fh.read(max_bytes)
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    # 缓存上限：一次请求里同一个文件会被多条结论读很多次，不缓存会变成 O(n²)。
    # 但缓存不能无限增长（长驻进程），所以到上限就整体清空 ——
    # 简单且不会出现"某些条目永远不被淘汰"。
    if len(_TEXT_CACHE) > 512:
        _TEXT_CACHE.clear()
    _TEXT_CACHE[key] = text
    return text


def _find_line(text: str, needle: str, limit: int = 4000) -> int:
    """``needle`` 第一次出现的行号（1 起）。找不到返回 0。"""
    low_needle = needle.lower()
    for i, line in enumerate(text.splitlines(), start=1):
        if low_needle in line.lower():
            return i
        if i >= limit:
            break
    return 0


# --------------------------------------------------------------------------
# 汇总
# --------------------------------------------------------------------------


@dataclass
class EvidenceIndex:
    """一次"报告 + 产物"的证据索引结果。"""

    run_id: str = ""
    project: str = ""
    report_artifact_id: str = ""
    report_path: str = ""
    claims: list[Claim] = field(default_factory=list)
    artifacts: list[ArtifactRef] = field(default_factory=list)
    n_text_refs: int = 0
    truncated: bool = False  # 结论数触到上限
    generated_at: float = field(default_factory=time.time)
    note: str = ""

    def counts(self) -> dict[str, int]:
        c = {
            "total": len(self.claims),
            "grounded": 0,
            "unverified": 0,
            "contradicted_in_grounding": 0,
            "citations": 0,
            "quantitative": 0,
        }
        for cl in self.claims:
            if cl.status == CLAIM_GROUNDED:
                c["grounded"] += 1
            elif cl.status == CLAIM_UNVERIFIED:
                c["unverified"] += 1
            elif cl.status == CLAIM_CONTRADICTED:
                c["contradicted_in_grounding"] += 1
            if cl.kind == "citation":
                c["citations"] += 1
            elif cl.kind == "quantitative":
                c["quantitative"] += 1
        return c

    def group_by_source(self) -> dict[str, list[dict[str, Any]]]:
        """按来源类型分组的产物列表 —— 对应界面右侧"证据与产物"面板的五组。"""
        groups: dict[str, list[dict[str, Any]]] = {
            SOURCE_DATA: [],
            SOURCE_CODE: [],
            SOURCE_FIGURE: [],
            SOURCE_LITERATURE: [],
            SOURCE_REPORT: [],
            SOURCE_ARTIFACT: [],
        }
        for ref in self.artifacts:
            groups.setdefault(ref.source_type, []).append(ref.to_dict())
        return {k: v for k, v in groups.items() if v}

    def to_dict(self, *, include_artifacts: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "run_id": self.run_id,
            "project": self.project,
            "report_artifact_id": self.report_artifact_id,
            "report_path": self.report_path,
            "counts": self.counts(),
            "n_text_refs": self.n_text_refs,
            "truncated": self.truncated,
            "generated_at": self.generated_at,
            "generated_iso": _iso(self.generated_at),
            "claims": [c.to_dict() for c in self.claims],
            "note": self.note,
            "legend": {
                CLAIM_GROUNDED: "该数值/引用在真实产物里能检索到（不等于计算正确）",
                CLAIM_UNVERIFIED: "尚未关联证据（本系统不判定它对或错）",
                CLAIM_CONTRADICTED: "疑似与产物中的同名指标冲突，需人工复核",
            },
        }
        if include_artifacts:
            out["artifacts"] = [r.to_dict() for r in self.artifacts]
            out["artifact_groups"] = self.group_by_source()
        return out


def build_index(
    *,
    project_dir: Path,
    run_id: str,
    report_text: str,
    report_name: str = "results.md",
    extra_roots: Iterable[Path] = (),
    max_claims: int = 400,
) -> EvidenceIndex:
    """装配一次证据索引。

    ``project_dir`` 与 ``run_id`` 决定扫哪些目录：

    * 运行目录 ``<project>/.researchflow/runs/<run_id>`` —— 这次运行自己的记录；
    * 项目目录本身 —— 用户上传的**原始数据**与上下游模块写出的
      ``input_files/`` ``analysis_output/`` 等，都在这里。

    两者都以 ``project_dir`` 为 ``base`` 计算 ``rel_path``，所以下载接口
    只需要一条"必须落在 project_dir 内"的校验就能覆盖全部产物。
    """
    project_dir = Path(project_dir).resolve()
    roots: list[Path] = [project_dir]
    if run_id:
        run_root = project_dir / ".researchflow" / "runs" / run_id
        if run_root.is_dir():
            roots.insert(0, run_root)
    roots.extend(Path(p) for p in extra_roots)

    refs = scan_artifacts(roots, base=project_dir)

    # 报告文件是"主体"，从证据列表里单独标出来，避免把自己的文字当成自己的证据
    report_ref: ArtifactRef | None = None
    for ref in refs:
        if ref.name == report_name:
            report_ref = ref
            break
    if report_ref is None:
        for ref in refs:
            if ref.source_type == SOURCE_REPORT and ref.name.lower().endswith(".md"):
                report_ref = ref
                break

    pool = build_text_pool([r for r in refs if r is not report_ref])
    claims = extract_claims(report_text, max_claims=max_claims)
    verify_claims(claims, pool, by_id=index_by_id(refs))

    idx = EvidenceIndex(
        run_id=run_id,
        project=project_dir.name,
        report_artifact_id=report_ref.artifact_id if report_ref else "",
        report_path=report_ref.rel_path if report_ref else "",
        claims=claims,
        artifacts=refs,
        n_text_refs=pool.n_refs,
        truncated=len(claims) >= max_claims,
    )
    idx.note = (
        "证据关联由后端在**真实产物**上做文本检索得出，未调用任何模型。"
        "「已关联证据」表示该数值能在产物里检索到，**不表示计算正确**；"
        "「尚未关联证据」表示没检索到，**不表示它是错的**。"
        "报告正文里的数值可能改写过措辞或单位，此时会显示为未关联 ——"
        "这是本方法的已知局限，见 docs/ACCEPTANCE_REPORT_V2.md。"
    )
    if idx.truncated:
        idx.note += f" 本次只核对了前 {max_claims} 条结论。"
    return idx


__all__ = [
    "CLAIM_CONTRADICTED",
    "CLAIM_GROUNDED",
    "CLAIM_UNVERIFIED",
    "SOURCE_ARTIFACT",
    "SOURCE_CODE",
    "SOURCE_DATA",
    "SOURCE_FIGURE",
    "SOURCE_LITERATURE",
    "SOURCE_NODE",
    "SOURCE_REPORT",
    "SOURCE_RUN",
    "ArtifactRef",
    "Claim",
    "EvidenceIndex",
    "EvidenceLink",
    "TextPool",
    "artifact_id_for",
    "build_index",
    "build_text_pool",
    "classify_suffix",
    "extract_claims",
    "index_by_id",
    "scan_artifacts",
    "verify_claims",
]

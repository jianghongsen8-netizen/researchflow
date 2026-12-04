"""期刊 LaTeX 预设。

**与上游的差异（重要，必须说清楚）**

上游 ``denario/paper_agents/latex_presets.py`` 的 ``journal_dict`` 里有 7 个期刊，
清一色是天体物理 / 物理 / 机器学习会议，没有任何地下水或水文期刊::

    NONE / AAS / APS / ICML / JHEP / NeurIPS / PASJ

这是上游团队（Flatiron 天体物理中心）自身领域的产物——论文里的六个 demo 也全是
天体物理。**本复现按使用需求把这 7 个替换成地下水 / 水文领域的 8 个期刊**，
这是对上游的一处刻意偏离，不是遗漏。

**模板从哪来（一个绕不过去的现实约束）**

实测了各家出版社的文档类在 TeX 发行版上的可获得性：

===================  ==========================  ==========
期刊                  文档类                       实测
===================  ==========================  ==========
Journal of Hydrology  ``elsarticle``              ✅ CTAN 有
Adv. Water Resources  ``elsarticle``              ✅ CTAN 有
Water Resources Res.  ``agujournal2019``          ❌ 拿不到
Hydrol. Earth Syst.   ``copernicus``              ❌ 拿不到
Groundwater           ``WileyNJDv5``              ❌ 拿不到
Hydrogeology Journal  ``svjour3``                 ❌ 拿不到
===================  ==========================  ==========

拿不到是因为它们是**出版社私有模板**：AGU、Wiley、Springer 都要求同意条款后才
提供下载，Copernicus 也有自己的分发渠道，因此既不在 CTAN 上，也不能随本仓库
打包分发（许可问题）。

所以本模块采用**双轨**策略：

1. **默认走 ``elsarticle``**（Elsevier 官方类，CTAN 可得，Tectonic 会自动下载）。
   它排版规范、稳定，且地下水领域最常见的两家（Journal of Hydrology、
   Advances in Water Resources）本来就正式使用它。其余期刊用它排版得到的是一份
   **格式规整的预印本**——内容、参考文献、图表都正确，只是不完全等同于出版社的
   最终版式。
2. **放模板即用**：把出版社的 ``.cls`` 放进 ``resources/LaTeX/``，本模块启动时会
   探测到（见 :func:`available_publisher_class`），并把 ``\\documentclass`` 换成它。
   这样你在不放弃正确版式的前提下，不需要改任何代码。

:func:`describe_engine` 会把"当前每个期刊实际用哪个类"如实汇报出来，不做粉饰。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

#: 随包的 LaTeX 资源目录（存放期刊 .cls/.sty/.bst）。
RESOURCES_LATEX = Path(__file__).resolve().parent.parent / "resources" / "LaTeX"

#: 通用兜底文档类。永远存在，保证任何情况下都能编出 PDF。
FALLBACK_CLASS = "elsarticle"

#: TeX 发行版（Tectonic 会自动按需下载）本来就带的文档类。
#:
#: 这与 ``resources/LaTeX/`` 里的"出版社私有模板"是两回事:
#: 后者必须由用户手动放入才能用，前者开箱可用。
ENGINE_BUNDLED_CLASSES = {
    "article", "report", "book",
    "elsarticle",              # Elsevier
    "revtex4-2", "revtex4-1",
}


class Journal(str, Enum):
    """可投稿的地下水 / 水文领域期刊。

    .. note::
       这与上游 ``Journal`` 枚举**不同**——上游是天体物理期刊集合，见模块文档。
    """

    JH = "JH"        # Journal of Hydrology
    AWR = "AWR"      # Advances in Water Resources
    WRR = "WRR"      # Water Resources Research
    HESS = "HESS"    # Hydrology and Earth System Sciences
    GW = "GW"        # Groundwater
    HJ = "HJ"        # Hydrogeology Journal
    WD = "WD"        # Water Resources Management
    NONE = "NONE"    # 不套期刊模板，用最朴素的 article


@dataclass
class LatexPreset:
    """一套期刊模板。

    ``article`` 是实际写进 ``\\documentclass`` 的类名——它**可能**在运行时被
    :func:`resolve_document_class` 换成出版社的类（如果那个类文件在
    ``resources/LaTeX/`` 里）。``preferred_class`` 记录"这家期刊真正想用的类"，
    与 ``article`` 分开，这样"有没有拿到出版社模板"这件事是可查的。
    """

    article: str = FALLBACK_CLASS
    #: 该期刊官方使用的文档类；拿不到时回落到 ``article``。
    preferred_class: str = ""
    journal_name: str = ""
    #: 交给 ``\documentclass[...]`` 的选项。
    layout: str = ""
    #: 稿件类型，仅作展示。
    kind: str = "期刊"
    title: str | None = None
    author: str | None = None
    affiliation: object | None = None
    abstract: object | None = None
    keywords: object | None = None
    usepackage: str = ""
    bibliographystyle: str = ""
    files: list[str] = field(default_factory=list)
    #: 行号：投稿时期刊常要求。``elsarticle`` 用 ``\usepackage{lineno}``。
    line_numbers: bool = False

    def render_abstract(self, text: str) -> str:
        if self.abstract is None:
            return f"\\begin{{abstract}}\n{text}\n\\end{{abstract}}\n"
        return self.abstract(text)  # type: ignore[operator]

    def render_keywords(self, text: str) -> str:
        if self.keywords is None or not text.strip():
            return ""
        return self.keywords(text)  # type: ignore[operator]


# --------------------------------------------------------------------------
# 文档类探测
# --------------------------------------------------------------------------


def available_publisher_class(name: str) -> bool:
    """``resources/LaTeX/`` 里是否有这个文档类（出版社私有模板）。"""
    if not name:
        return False
    stem = name[:-4] if name.lower().endswith(".cls") else name
    return (RESOURCES_LATEX / f"{stem}.cls").is_file()


def class_is_usable(name: str) -> bool:
    """这个文档类是否可用——本地放了模板，或者发行版本来就带。"""
    return available_publisher_class(name) or name in ENGINE_BUNDLED_CLASSES


def resolve_document_class(preset: LatexPreset) -> tuple[str, bool]:
    """决定实际用哪个文档类。

    Returns
    -------
    (类名, 用的是否为"该期刊官方文档类")

    三种情况:

    * ``preferred_class`` 可用 → 用它，标记为官方模板；
    * ``preferred_class`` 拿不到 → 回落到 ``preset.article``，标记为非官方
      （前端据此提示"这是通用排版，不是出版社最终版式"）；
    * ``preferred_class`` 为空 → 说明这个预设**本来就不追求**某个官方类
      （例如 ``NONE`` 用 article），``preset.article`` 就是它自己的选择，
      算官方，不算回落。
    """
    wanted = preset.preferred_class
    if wanted:
        if class_is_usable(wanted):
            return wanted, True
        return preset.article or FALLBACK_CLASS, False
    return preset.article or FALLBACK_CLASS, True


def describe_engine(journal: str | Journal) -> dict[str, object]:
    """如实汇报某期刊当前的排版引擎状态（供 ``denario info`` / 前端展示）。"""
    preset = get_preset(journal)
    cls, native = resolve_document_class(preset)
    official = preset.preferred_class or preset.article
    return {
        "journal": journal.value if isinstance(journal, Journal) else str(journal),
        "name": preset.journal_name,
        "document_class": cls,
        "official_class": official,
        # 只有"官方类"与"实际类"同名时才算真的用上了官方模板。
        # 否则 ``NONE``（article 就是它的官方类）会被误报成"拿到了私有模板"。
        "using_official_template": native and official == cls,
        "files_present": [f for f in preset.files if (RESOURCES_LATEX / f).is_file()],
        "files_missing": [f for f in preset.files if not (RESOURCES_LATEX / f).is_file()],
    }


# --------------------------------------------------------------------------
# 模板定义
# --------------------------------------------------------------------------
#
# elsarticle 的约定（与 article 类不同，容易踩坑）：
#   * 标题块放在 ``\begin{frontmatter} ... \end{frontmatter}`` 里，
#     且必须在 ``\begin{document}`` **之后**；
#   * 参考文献用前言区的 ``\bibliographystyle{elsarticle-num}``
#     配合正文末尾的 ``\bibliography{refs}``，**不需要**手动
#     ``\usepackage{natbib}``（elsarticle 内部已处理）。

def _elsarticle_frontmatter(affiliation: str) -> object:
    """elsarticle 的作者/单位块。

    ``affiliation`` 参数在本项目里承载的是"研究机构或说明"，不一定是真实单位
    （模型生成的论文常常只写一句占位说明），所以不强制套 ``\address`` 的
    多单位语法，避免因为格式假设而编译失败。
    """
    return lambda x: f"\\address{{{x}}}"


latex_jh = LatexPreset(
    article=FALLBACK_CLASS,
    preferred_class=FALLBACK_CLASS,   # Elsevier 官方就用 elsarticle
    journal_name="Journal of Hydrology",
    layout="preprint,12pt",
    affiliation=_elsarticle_frontmatter(""),
    abstract=lambda x: f"\\begin{{abstract}}\n{x}\n\\end{{abstract}}\n",
    keywords=lambda x: f"\\begin{{keyword}}\n{x}\n\\end{{keyword}}",
    bibliographystyle=r"\bibliographystyle{elsarticle-num}",
    line_numbers=True,
)

latex_awr = LatexPreset(
    article=FALLBACK_CLASS,
    preferred_class=FALLBACK_CLASS,   # Elsevier 官方就用 elsarticle
    journal_name="Advances in Water Resources",
    layout="preprint,12pt",
    affiliation=_elsarticle_frontmatter(""),
    abstract=lambda x: f"\\begin{{abstract}}\n{x}\n\\end{{abstract}}\n",
    keywords=lambda x: f"\\begin{{keyword}}\n{x}\n\\end{{keyword}}",
    bibliographystyle=r"\bibliographystyle{elsarticle-num}",
    line_numbers=True,
)

# 下面四家官方用的是 agujournal2019 / copernicus / WileyNJDv5 / svjour3。
# 这些类拿不到（见模块文档），因此先按 elsarticle 排版，并在 preferred_class 里
# 记下"真正想要的那个类"——一旦你把对应的 .cls 放进 resources/LaTeX/，就会自动切换。
latex_wrr = LatexPreset(
    article=FALLBACK_CLASS,
    preferred_class="agujournal2019",
    journal_name="Water Resources Research",
    layout="preprint,12pt",
    affiliation=_elsarticle_frontmatter(""),
    abstract=lambda x: f"\\begin{{abstract}}\n{x}\n\\end{{abstract}}\n",
    keywords=lambda x: f"\\begin{{keyword}}\n{x}\n\\end{{keyword}}",
    bibliographystyle=r"\bibliographystyle{elsarticle-num}",
    files=["agujournal2019.cls"],
)

latex_hess = LatexPreset(
    article=FALLBACK_CLASS,
    preferred_class="copernicus",
    journal_name="Hydrology and Earth System Sciences",
    layout="preprint,12pt",
    affiliation=_elsarticle_frontmatter(""),
    abstract=lambda x: f"\\begin{{abstract}}\n{x}\n\\end{{abstract}}\n",
    keywords=lambda x: f"\\begin{{keyword}}\n{x}\n\\end{{keyword}}",
    bibliographystyle=r"\bibliographystyle{elsarticle-num}",
    files=["copernicus.cls"],
)

latex_gw = LatexPreset(
    article=FALLBACK_CLASS,
    preferred_class="WileyNJDv5",
    journal_name="Groundwater",
    layout="preprint,12pt",
    affiliation=_elsarticle_frontmatter(""),
    abstract=lambda x: f"\\begin{{abstract}}\n{x}\n\\end{{abstract}}\n",
    keywords=lambda x: f"\\begin{{keyword}}\n{x}\n\\end{{keyword}}",
    bibliographystyle=r"\bibliographystyle{elsarticle-num}",
    files=["WileyNJDv5.cls"],
)

latex_hj = LatexPreset(
    article=FALLBACK_CLASS,
    preferred_class="svjour3",
    journal_name="Hydrogeology Journal",
    layout="preprint,12pt",
    affiliation=_elsarticle_frontmatter(""),
    abstract=lambda x: f"\\begin{{abstract}}\n{x}\n\\end{{abstract}}\n",
    keywords=lambda x: f"\\begin{{keyword}}\n{x}\n\\end{{keyword}}",
    bibliographystyle=r"\bibliographystyle{elsarticle-num}",
    files=["svjour3.cls"],
)

latex_wd = LatexPreset(
    article=FALLBACK_CLASS,
    preferred_class="svjour3",
    journal_name="Water Resources Management",
    layout="preprint,12pt",
    affiliation=_elsarticle_frontmatter(""),
    abstract=lambda x: f"\\begin{{abstract}}\n{x}\n\\end{{abstract}}\n",
    keywords=lambda x: f"\\begin{{keyword}}\n{x}\n\\end{{keyword}}",
    bibliographystyle=r"\bibliographystyle{elsarticle-num}",
    files=["svjour3.cls"],
)

#: 不套任何期刊模板：最朴素的 article，用于"只想要一份能读的稿子"。
latex_none = LatexPreset(
    article="article",
    journal_name="（不套期刊模板）",
    kind="通用",
    affiliation=lambda x: rf"\date{{{x}}}",
    abstract=lambda x: f"\\maketitle\n\\begin{{abstract}}\n{x}\n\\end{{abstract}}\n",
    bibliographystyle=r"\bibliographystyle{unsrt}",
)


JOURNAL_DICT: dict[Journal, LatexPreset] = {
    Journal.JH: latex_jh,
    Journal.AWR: latex_awr,
    Journal.WRR: latex_wrr,
    Journal.HESS: latex_hess,
    Journal.GW: latex_gw,
    Journal.HJ: latex_hj,
    Journal.WD: latex_wd,
    Journal.NONE: latex_none,
}
"""地下水 / 水文期刊 -> 模板。

**注意**: 这与上游 ``journal_dict``（AAS/APS/ICML/JHEP/NeurIPS/PASJ）不同，
是本复现按使用需求做的替换，原因见模块文档。
"""

#: 默认期刊。地震/水文类稿件最常投 Journal of Hydrology。
DEFAULT_JOURNAL = Journal.JH

#: 旧项目兼容：上游期刊名（及其文档类名）映射到默认的地下水期刊。
#:
#: 存在的意义很实际——已经跑过的项目目录里 ``run_summary.json`` 记着 ``"APS"``，
#: 换掉期刊集合后这些项目会取不到预设而崩。宁可给一个明确的新默认值，
#: 也不要让历史项目打不开。
#:
#: 注意: 真正不认识的名字（如 ``"Nature"``）**仍然会报错**——不能把所有未知值都
#: 悄悄吞成默认期刊，那样拼错的期刊名会静默变成另一个刊。
_LEGACY_ALIASES = {
    "AAS", "APS", "ICML", "JHEP", "NEURIPS", "PASJ",
    "AASTEX631", "REVTEX4-2", "REVTEX4-1", "PASJ01",
    "ICML2025", "NEURIPS_2025", "JCAPPUB",
}


def get_preset(journal: str | Journal) -> LatexPreset:
    """按期刊取 LaTeX 预设。

    实跑发现的一个 bug（已保留回归测试）: ``JOURNAL_DICT`` 的键是 ``Journal``
    **枚举成员**，而 ``Journal.NeurIPS.value`` 不是全大写，于是
    ``get_preset(Journal.NeurIPS)`` 会直接 ``JOURNAL_DICT[journal]`` 抛 KeyError，
    被 ``except ValueError`` 漏掉，最后报出一个自相矛盾的错。修法是枚举成员先转成
    自己的 ``.value`` 再走统一查找路径。
    """
    if isinstance(journal, Journal):
        journal = journal.value

    if not isinstance(journal, str):
        raise TypeError(f"期刊必须是字符串或 Journal，收到 {type(journal).__name__}")

    raw = journal.strip()
    upper = raw.upper()

    try:
        return JOURNAL_DICT[Journal(upper)]
    except ValueError:
        # 不是已知期刊名（可能是自定义 .cls），交给调用方走通用排版
        pass

    # 别名：完整刊名、文档类名、以及旧的天体物理期刊名
    lowered = raw.lower()
    for key, preset in JOURNAL_DICT.items():
        if key.value.lower() == lowered:
            return preset
        if preset.journal_name.lower() == lowered:
            return preset
        if preset.article.lower() == lowered:
            return preset

    if upper in _LEGACY_ALIASES:
        return JOURNAL_DICT[DEFAULT_JOURNAL]

    raise ValueError(
        f"未知期刊: {journal!r}（可用: {[j.value for j in Journal]}，"
        f"或完整刊名如 'Journal of Hydrology'）"
    )


def all_journals() -> list[dict[str, str]]:
    """给前端用的期刊清单（含中文说明）。"""
    labels = {
        Journal.JH: "Journal of Hydrology（Elsevier，地下水/水文主流刊）",
        Journal.AWR: "Advances in Water Resources（Elsevier）",
        Journal.WRR: "Water Resources Research（AGU）",
        Journal.HESS: "Hydrology and Earth System Sciences（Copernicus）",
        Journal.GW: "Groundwater（Wiley / 美国地下水协会）",
        Journal.HJ: "Hydrogeology Journal（Springer / 国际水文地质学家协会）",
        Journal.WD: "Water Resources Management（Springer）",
        Journal.NONE: "不套期刊模板（通用 article）",
    }
    out = []
    for j in Journal:
        info = describe_engine(j)
        out.append({
            "value": j.value,
            "label": labels.get(j, j.value),
            "name": str(info["name"]),
            "document_class": str(info["document_class"]),
            "official_class": str(info["official_class"]),
            "using_official_template": bool(info["using_official_template"]),
            "files_missing": list(info["files_missing"]),  # type: ignore[arg-type]
        })
    return out


def render_document(
    preset: LatexPreset,
    body: str,
    *,
    title: str = "",
    authors: str = "",
    affiliation: str = "",
    abstract: str = "",
    keywords: str = "",
    extra_packages: list[str] | None = None,
    include_bibliography: bool = True,
) -> str:
    """把正文包成完整的 LaTeX 文档。

    **关于两个实测坑（都有回归测试）**

    1. ``revtex4-2`` 必须把标题块放在 ``\\begin{document}`` **之后**，否则
       ``\\author`` 会去调尚未就位的 ``\\collaboration@sw`` 而报
       ``Undefined control sequence``。本复现已不使用 revtex（期刊集合换成
       地下水领域了），但这条分支保留着，以防将来又用到。
    2. ``\\bibliography{refs}`` **只能出现一次**。曾经 ``_assemble_body`` 和本函数
       各写一次，结果整个 References 小节连标题一起消失（BibTeX 日志却是干净的）。
    """
    doc_class, _native = resolve_document_class(preset)
    is_revtex = doc_class == "revtex4-2"
    is_elsarticle = doc_class == "elsarticle"

    # 行号。elsarticle 有原生支持——``review`` 选项内部会正确处理 lineno；
    # 手工 ``\usepackage{lineno}`` + ``\linenumbers`` 反而会报
    # ``Undefined control sequence``（实测），因为该命令要 lineno 包已加载。
    # 所以这里只对 elsarticle 用选项，其余类才手工加载。
    options = [o for o in [preset.layout] if o]
    if preset.line_numbers:
        if is_elsarticle:
            options[0:0] = ["review"]
        else:
            options.append("lineno")
    layout = f"[{','.join(options)}]" if options else ""
    lines = [f"\\documentclass{layout}{{{doc_class}}}", ""]

    if extra_packages:
        lines.extend(extra_packages)
    # CJK 支持：中文标题/摘要/正文必须能排出来。
    #
    # 实测的坑：不加这个，用默认的 Latin Modern 字体时中文**静默丢失**——
    # LaTeX 只往 stderr 写一行 "Missing character: There is no 平 (U+5E73)"，
    # 编译照样返回 0，PDF 里那些字变成空白。用 pymupdf 提取 PDF 文字才看得出来：
    # 不加 ctex 时提取不到汉字，加了之后能提取到。
    #
    # 用 ctex 宏包而不是换成 ctexart 文档类：栏目/期刊自己的类（elsarticle 等）
    # 不能换掉，加宏包是唯一不破坏版式的办法。ctex 在 xeCJK 之上，Tectonic
    # 用 XeTeX 引擎，所以可行。
    lines.append(r"\usepackage{ctex}")
    lines.append(r"\usepackage{amsmath}")
    lines.append(r"\usepackage{multirow}")
    # revtex 与 elsarticle 内部都已处理引用机制；重复加载 natbib 会破坏它们的宏
    if not is_revtex and not is_elsarticle:
        lines.append(r"\usepackage{natbib}")
    lines.append(r"\usepackage{graphicx}")
    lines.append(r"\usepackage{float}")
    lines.append(r"\usepackage{caption}")
    lines.append(r"\usepackage{subcaption}")
    lines.append(r"\usepackage{xcolor}")
    if preset.usepackage:
        lines.append(preset.usepackage)
    # 参考文献样式必须在前言区（elsarticle 的要求），正文里只留 \bibliography
    if preset.bibliographystyle:
        lines.append(preset.bibliographystyle)
    lines.append("")

    title_line = preset.title + "{" + title + "}" if preset.title is not None else f"\\title{{{title}}}"

    front: list[str] = [title_line]
    if authors:
        front.append(preset.author(authors) if preset.author else f"\\author{{{authors}}}")
    if affiliation:
        if preset.affiliation:
            front.append(preset.affiliation(affiliation))  # type: ignore[operator]
        elif is_revtex:
            front.append(f"\\affiliation{{{affiliation}}}")
        else:
            front.append(f"\\date{{{affiliation}}}")

    if is_elsarticle:
        # elsarticle 的标题/作者/摘要/关键词统统住在 frontmatter 环境里
        lines.append(r"\begin{document}")
        lines.append("")
        lines.append(r"\begin{frontmatter}")
        lines.append("")
        lines.extend(front)
        lines.append("")
        if abstract:
            lines.append(preset.render_abstract(abstract))
        if keywords:
            rendered = preset.render_keywords(keywords)
            if rendered:
                lines.append(rendered)
        lines.append("")
        lines.append(r"\end{frontmatter}")
        lines.append("")
    elif is_revtex:
        lines.append(r"\begin{document}")
        lines.append("")
        lines.extend(front)
        lines.append("")
        if abstract:
            lines.append(preset.render_abstract(abstract))
        if keywords:
            rendered = preset.render_keywords(keywords)
            if rendered:
                lines.append(rendered)
    else:
        lines.extend(front)
        lines.append("")
        lines.append(r"\begin{document}")
        lines.append("")
        if abstract:
            lines.append(preset.render_abstract(abstract))
        if keywords:
            rendered = preset.render_keywords(keywords)
            if rendered:
                lines.append(rendered)
        if preset.abstract is None:
            lines.append(r"\maketitle")

    lines.append("")
    lines.append(body)
    lines.append("")
    # 参考文献：整个文档里只此一处（见 docstring 第 2 条）
    if include_bibliography and doc_class != "article":
        lines.append(r"\bibliography{refs}")
    lines.append(r"\end{document}")
    return "\n".join(lines)


def copy_journal_assets(
    preset: LatexPreset, resources_dir: Path, destination: Path
) -> list[str]:
    """把期刊需要的 .cls/.sty/.bst 复制到论文目录，便于独立编译。"""
    import shutil

    copied: list[str] = []
    for filename in preset.files:
        source = resources_dir / "LaTeX" / filename
        if source.is_file():
            shutil.copy2(source, destination / filename)
            copied.append(filename)
    return copied


#: 兼容旧名字（上游用的叫 LatexPresets）。
LatexPresets = LatexPreset

__all__ = [
    "DEFAULT_JOURNAL",
    "FALLBACK_CLASS",
    "JOURNAL_DICT",
    "Journal",
    "LatexPreset",
    "LatexPresets",
    "all_journals",
    "available_publisher_class",
    "copy_journal_assets",
    "describe_engine",
    "get_preset",
    "render_document",
    "resolve_document_class",
]

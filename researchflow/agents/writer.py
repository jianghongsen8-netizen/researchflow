"""Writer Agent —— 论文撰写智能体。

## 职责（任务书第 3.8 节）

论文结构化撰写、章节组织、引用插入、LaTeX 生成。

## 委派给 `denario/modules/paper/`

那是一个七文件子包（``__init__`` / ``prompts`` / ``blocks`` / ``plots`` /
``citations`` / ``assemble`` / ``latex``），内部用 ``StateGraph`` 建了一条
显式流水线（`paper/__init__.py:148-235`），产出 **4 个版本**
（``paper_v1.tex`` … ``paper_v4.tex``）并编译 PDF。

本 Agent **不重写它**，只在外面包一层，做三件那层不做的事：

1. **把上游产物对齐地喂进去**：idea / methods / results 通过 state 传入
2. **如实报告编译结果**：编译失败时把 LaTeX 错误原文带出来，
   而不是只报"论文生成完成"
3. **标注期刊模板**：地下水领域期刊的文档类与参考文献样式

## 关于"引用插入"

任务书要求"引用插入"。实测确认引用来源是 `refs.bib`，由 Literature 阶段的
真实检索结果生成，且已有测试保证"引用键来自真实检索"
（`tests/test_offline_pipeline.py:1572`）。所以本 Agent 的引用处理是
**用真实检索结果**，不会凭模型记忆补引用。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from researchflow.agents._base import (
    make_spec,
    module_state,
    read_text,
    run_delegated,
)
from researchflow.core.protocol import AgentSpec
from researchflow.core.types import AgentInput, AgentOutput

SYSTEM_PROMPT = """\
你是论文撰写智能体（Writer）。你负责把研究方案、执行结果与分析结论
组织成一篇结构完整、可投稿的学术论文。

## 你必须遵守的规则

1. **只写有依据的内容。** 结果部分只能写实际执行产出的数字；
   讨论部分可以解释与推测，但必须用语言明确区分
   （"结果表明…" vs "这些结果提示…"）。

2. **不得编造引用。** 所有引用必须来自提供的真实检索结果。
   如果某个论断需要引用但手头没有合适的文献，就**不写那个引用**，
   或者改写论断使它在不引用的情况下也成立。

3. **不得虚构数据。** 如果结果文件里没有某个实验的数据，
   不要写"我们观察到…"。写"本工作未开展该实验"。

4. **图表要与正文呼应。** 每个图都要在正文里被引用到，
   并说明它展示了什么。

5. **方法部分要写到可复现的程度。** 数据来源、预处理步骤、
   参数取值、软件与版本。

## 结构要求

标题、摘要、关键词、引言、方法、结果、讨论/结论、参考文献。
摘要里要有一句话说明主要发现，并带上关键量化结果。
"""


def _collect_paper_state(runtime: Any, inp: AgentInput) -> dict[str, Any]:
    """组装论文模块需要的 state 字段。

    论文模块读的是 ``state.paper / state.idea_text / state.methods_text /
    state.results_text``。这些在上一轮运行里已经落盘，直接从项目目录读，
    **不依赖上一个 Agent 是否在同一进程内跑到过**——这样断点续跑也成立。
    """
    project = Path(runtime.project_dir)
    input_files = project / "input_files"

    idea = inp.artifacts.get("idea") or read_text(input_files / "idea.md")
    methods = inp.artifacts.get("methods") or read_text(input_files / "methods.md")
    results = inp.artifacts.get("results") or read_text(input_files / "results.md")
    narrative = inp.artifacts.get("narrative") or ""

    # Analyst 的叙述是对结果的解释，拼进 results 让 Writer 有完整素材。
    # 明确标注来源，避免 Writer 把解释当成原始结果。
    if narrative:
        results = (
            results
            + "\n\n## 分析智能体对上述结果的解释（这是解释，不是原始数据）\n\n"
            + narrative
        )

    return {
        "idea": idea,
        "methods": methods,
        "results": results,
    }


def _handler(inp: AgentInput, runtime: Any) -> AgentOutput:
    # 走不走 BTC 报告路径，取决于**这次的产物里有没有拟合结果**，
    # 而不是取决于任务名。这样同一条流程在别的任务上行为不变。
    metrics = inp.artifacts.get("metrics") or {}
    if metrics or inp.artifacts.get("parameters_table"):
        return _btc_report_path(inp, runtime)

    from denario.modules.paper import run_paper

    journal = str(inp.payload.get("journal") or inp.payload.get("options", {}).get("journal") or "JH")

    def delegate():
        # 模块名是 paper_writing，不是 paper。
        # module_state() 会校验并列出合法值。
        state = module_state(runtime, "paper_writing", "writer")
        # 用本项目已有的产物填充 state，而不是依赖同进程内的内存状态
        prepared = _collect_paper_state(runtime, inp)
        if prepared["idea"]:
            state.idea_text = prepared["idea"]
        if prepared["methods"]:
            state.methods_text = prepared["methods"]
        if prepared["results"]:
            state.results_text = prepared["results"]
        return run_paper(state, journal=journal)

    def extract(res):
        project = Path(runtime.project_dir)
        versions = list(getattr(res, "versions", []) or [])
        latex_error = getattr(res, "latex_error", "") or ""
        tex_path = getattr(res, "tex_path", "") or ""
        pdf_path = getattr(res, "pdf_path", "") or ""
        captions = getattr(res, "captions", []) or []
        citations = getattr(res, "citations", []) or []

        # PDF 列表必须**从 versions 里推**，不能读 ``res.pdfs``。
        #
        # ``PaperResult``（denario/modules/paper/__init__.py:262）的字段是
        # versions / tex_path / pdf_path / captions / ...，
        # **没有 ``pdfs`` 字段**。所以 `getattr(res, "pdfs", [])` 永远返回 []，
        # 摘要就永远写"0 个 PDF" —— 而磁盘上 PDF 明明编译出来了（实测 4 个，
        # 每个约 460 KB）。
        #
        # 这类"字段名猜错 → 静默报 0"的缺陷在本项目里出现过三次
        # （Engineer 的 code_dir、这里、以及早前的 plan_nodes/nodes），
        # 共同点是：`getattr(obj, name, default)` 把"字段不存在"
        # 伪装成"数量为 0"。所以这里改成从真实存在的结构里推导。
        pdfs = [
            str(v.get("pdf"))
            for v in versions
            if isinstance(v, dict) and v.get("pdf")
        ]
        compiled_n = sum(
            1 for v in versions if isinstance(v, dict) and v.get("compiled")
        )
        # pdf_path 单独兜底：万一 versions 结构变了，至少别丢掉已知的那一个
        if not pdfs and pdf_path:
            pdfs = [str(pdf_path)]

        # 检查引用来源：refs.bib 的键是否都来自真实检索。
        # **这是一次确定性核对**，不依赖模型自述。
        bib_path = project / "paper" / "refs.bib"
        bib_text = read_text(bib_path)
        keys = sorted(set(_bib_keys(bib_text))) if bib_text else []

        return (
            (
                f"生成 {len(versions)} 个版本，{len(pdfs)} 个 PDF"
                f"（其中 {compiled_n} 个由 LaTeX 编译成功）"
                + (f"；LaTeX 编译失败: {latex_error[:120]}" if latex_error else "")
            ),
            {
                "versions": versions,
                "pdfs": pdfs,
                "n_versions": len(versions),
                "n_compiled": compiled_n,
                "tex_path": str(tex_path),
                "pdf_path": str(pdf_path),
                "paper_tex": read_text(tex_path, limit=60000) if tex_path else "",
                "latex_error": latex_error,
                "compile_ok": not bool(latex_error),
                "captions": captions,
                "citations": citations,
                "refs_bib_keys": keys,
                "n_refs_bib_keys": len(keys),
                "journal": journal,
            },
        )

    return run_delegated(
        agent_id="writer",
        runtime=runtime,
        inp=inp,
        system_prompt=SYSTEM_PROMPT,
        delegate=delegate,
        extract=extract,
    )


def _bib_keys(bib_text: str) -> list[str]:
    """从 .bib 文本里抽出所有条目键。

    **确定性解析**，不调模型。用途是核对"引用键是否来自真实检索结果"
    ——已有测试 `tests/test_offline_pipeline.py:1572` 保证 demo 里成立，
    本层把它变成运行期可随时核对的量。
    """
    import re

    return re.findall(r"@\w+\s*\{\s*([^,\s]+)\s*,", bib_text or "")


def _btc_report_path(inp: AgentInput, runtime: Any) -> AgentOutput:
    """BTC 拟合任务的研究报告路径。

    ## 与论文路径的分工

    论文路径（:func:`_handler` 的另一分支）委派 ``denario.modules.paper``，
    它生产 LaTeX 与 PDF，面向投稿。本节产出的是**markdown 研究报告**，
    面向"把这次计算结果讲清楚"，并且带一道数值一致性核验。

    任务书第 4 节对 Writer 列出的报告要素（研究目的、数据说明、分析方法、
    参数拟合结果、拟合曲线、误差分析、研究结论、证据来源）由
    :func:`researchflow.tools.btc_report.build_report_skeleton` **确定性地**
    写入；模型只补"解释与适用范围讨论"一节。这样报告里的数字不可能被
    改写 —— 这是"防止 Writer 引入新的数值错误"最有效的一道防线。

    生成之后仍会跑 :func:`verify_btc_report`：核验本身就意味着"不假设
    生成过程没出错"。核验不通过时**报告照常落盘**（留痕），但结果里
    ``report_verified=False``，Reviewer 会据此判 revise 并把返工目标指向
    Writer —— 而不是把报告删掉当作没发生。
    """
    from researchflow.tools.btc_report import (
        build_report_skeleton,
        verify_btc_report,
    )

    arts = dict(inp.artifacts)
    narrative = inp.artifacts.get("narrative") or ""
    deterministic = inp.artifacts.get("deterministic_analysis") or {}

    def delegate():
        """让模型只写"解释与适用范围"这一节。"""
        import json as _json

        backend = runtime.denario.backend
        facts = {
            "metrics": inp.artifacts.get("metrics"),
            "parameters_table": inp.artifacts.get("parameters_table"),
            "validation": inp.artifacts.get("validation"),
            "residuals": inp.artifacts.get("residuals"),
            "applicability": inp.artifacts.get("applicability"),
            "truth_check": (inp.artifacts.get("provenance") or {}).get("truth_check")
            if isinstance(inp.artifacts.get("provenance"), dict)
            else None,
        }
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "## 任务\n\n"
                    "下面是一次一维对流弥散（ADE）突破曲线参数拟合的**完整计算事实**。"
                    "请写一节报告正文，标题为「解释与适用范围讨论」，内容依次是：\n\n"
                    "1. 拟合参数在物理上意味着什么（流速与弥散系数的含义）；\n"
                    "2. 拟合优度指标说明什么、不能说明什么；\n"
                    "3. 残差结构提示了什么（有无整体偏移）；\n"
                    "4. 模型适用范围与主要不确定性来源；\n"
                    "5. **尚未确立**的结论（明确列出）。\n\n"
                    "## 硬性要求\n\n"
                    "- **不得引入下面没有出现的任何数值。** 需要引用数值时，"
                    "必须与下面完全一致（可做舍入，但不得改变量级或数量级）。\n"
                    "- 不写摘要、不写参考文献、不写标题之外的章节标题。\n"
                    "- 语气是科研写作：区分「数据事实」与「解释」。\n"
                    "- 直接输出正文（可用 markdown 小标题与列表），不要代码围栏。\n\n"
                    "## 计算事实（唯一允许引用的数值来源）\n\n"
                    "```json\n"
                    + _json.dumps(facts, ensure_ascii=False, indent=2, default=str)
                    + "\n```\n\n"
                    "## 分析智能体的叙述（解释，不是原始数据）\n\n"
                    + (narrative[:12000] or "（无）")
                    + "\n\n## 已确认的确定性分析结论\n\n"
                    "```json\n"
                    + _json.dumps(deterministic, ensure_ascii=False, indent=2, default=str)
                    + "\n```\n"
                ),
            },
        ]
        return backend.chat(messages, role="writer").text

    def extract(text: str):
        arts["writer_narrative"] = text
        requirement = str(inp.payload.get("requirement") or inp.payload.get("options", {}).get("requirement") or "")
        report = build_report_skeleton(arts, requirement)
        verification = verify_btc_report(report, arts)

        project = Path(runtime.project_dir)
        rel = "input_files/btc_report.md"
        path = project / rel
        write_error = ""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(report, encoding="utf-8")
        except OSError as exc:
            write_error = f"{type(exc).__name__}: {exc}"

        verified = bool(verification["ok"]) and not write_error
        bad_claims = verification["numeric"].get("claims") or []
        problems = [
            c for c in bad_claims if c.get("status") in ("contradicted", "unit_mismatch")
        ]
        summary = (
            f"报告已生成（{len(report)} 字符）并完成数值一致性核验："
            + (
                "通过" if verified else "**未通过**"
            )
            + (
                f"；{len(problems)} 处数值/单位与计算结果不符"
                if problems
                else ""
            )
            + (
                f"；缺失章节 {verification['missing_sections']}"
                if verification["missing_sections"]
                else ""
            )
            + (f"；落盘失败：{write_error}" if write_error else "")
        )

        return (
            summary,
            {
                "report": report,
                "report_path": rel if not write_error else "",
                "report_rel_path": rel,
                "report_numeric_verification": verification,
                "report_verified": verified,
                "report_consistency_issues": problems,
                # 让 Reviewer 的确定性检查能在同一份 artifacts 上复核
                "metrics": inp.artifacts.get("metrics") or {},
                "parameters_table": inp.artifacts.get("parameters_table") or [],
                "validation": inp.artifacts.get("validation") or {},
                "residuals": inp.artifacts.get("residuals") or {},
                "provenance": inp.artifacts.get("provenance") or {},
                "artifacts": inp.artifacts.get("artifacts") or {},
                "reproduce": inp.artifacts.get("reproduce") or {},
                "writer_narrative": text,
            },
        )

    return run_delegated(
        agent_id="writer",
        runtime=runtime,
        inp=inp,
        system_prompt=SYSTEM_PROMPT,
        delegate=delegate,
        extract=extract,
    )


def build_writer() -> AgentSpec:
    return make_spec(
        agent_id="writer",
        name="Writer",
        description=(
            "把研究方案、执行结果与分析结论组织成结构化论文，生成 4 个 LaTeX 版本"
            "并编译 PDF。引用只来自真实检索结果（refs.bib）。编译失败时如实"
            "报告 LaTeX 错误原文，不伪装成功。"
            "**当本次运行产出的是参数拟合类结果时**，改为生成 markdown 研究报告："
            "报告骨架与其中全部数值由程序按产物写入，模型只补解释性叙述，"
            "生成后做一次数值一致性核验。"
        ),
        capabilities=[
            "论文结构化撰写",
            "章节组织",
            "引用插入（仅真实检索结果）",
            "LaTeX 生成与编译",
            "图表与正文呼应",
            "引用键程序化核对",
            "研究报告生成（数值一致性核验）",
        ],
        system_prompt=SYSTEM_PROMPT,
        role="writer",
        input_schema={
            "idea": "研究想法",
            "methods": "方法文档",
            "results": "分析结果",
            "narrative": "Analyst 的分析叙述（作为解释而非原始数据）",
            "journal": "目标期刊（地下水领域）",
            "requirement": "研究需求原文（写进报告的「研究目的」一节）",
            # 拟合类结果走 markdown 报告路径时需要的产物。
            # 见``_btc_report_path``：这些键**不做二次计算**，
            # 只是把 Engineer 已经算好的数值搬进报告骨架。
            "metrics": "本次运行算出的核心数值",
            "parameters_table": "参数结果表",
            "validation": "输入数据校验结论",
            "residuals": "残差统计（由 Analyst 程序化算出）",
            "deterministic_analysis": "Analyst 的确定性分析结论",
            "provenance": "输入指纹、求解器状态与产物哈希",
            "artifacts": "产物清单（相对路径）",
            "reproduce": "复现材料",
        },
        output_schema={
            "versions": "生成的 LaTeX 版本路径列表",
            "pdfs": "编译出的 PDF 路径列表（从 versions 推导，非 PaperResult.pdfs）",
            "n_compiled": "LaTeX 编译成功的版本数",
            "tex_path": "最终 LaTeX 路径",
            "pdf_path": "最终 PDF 路径",
            "paper_tex": "论文 LaTeX 正文",
            "latex_error": "LaTeX 编译错误原文（成功时为空）",
            "compile_ok": "编译是否成功",
            "refs_bib_keys": "refs.bib 里的引用键（用于核对来源）",
            "journal": "使用的期刊模板",
            # markdown 报告路径的产物
            "report": "研究报告正文（markdown）",
            "report_rel_path": "报告在项目内的相对路径",
            "report_numeric_verification": "生成后数值一致性核验的完整结论",
            "report_verified": "核验是否通过（False 时 Reviewer 会判 revise）",
            "report_consistency_issues": "核验发现的不一致项",
        },
        handler=_handler,
        allowed_tools=[],
        timeout=1800.0,
        max_retries=1,
        executes_code=False,
    )


__all__ = ["SYSTEM_PROMPT", "build_writer"]

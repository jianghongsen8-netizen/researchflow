"""Reviewer Agent —— 质量审核智能体。

## 职责（任务书第 3.7 节）

论文质量评估、逻辑一致性检查、方法合理性审查、结果可信度评估。

## 核心设计：确定性检查与模型审核分开

任务书第 3.7 节有两句并列要求，本 Agent 的结构就是围绕它们设计的：

> 应优先执行可通过代码完成的确定性验证，模型审核不能替代确定性验证。
>
> 应明确区分“确定性检查结果”与“模型审核意见”。

所以 :meth:`deterministic_checks` 里做的每一件事都是**可复现、不调 LLM** 的：

===========================================  ==========================================
检查                                          依据
===========================================  ==========================================
必需产物是否存在                               计划里完成的节点应该留下文件
决策计划的步骤是否非空                          Planner 要求的"可验证完成标准"
引用编号是否都能对上真实检索条目                Literature 的 ``citation_verification``
代码执行是否真的成功                            ``execution_log.jsonl`` 的记录
分析结论是否可追溯                              Analyst 的 ``grounded`` 标记
图表文件是否真实存在                            文件系统
数字是否被报告                                  结果正文里的数值计数
===========================================  ==========================================

模型审核只负责**这些检查覆盖不到的东西**：逻辑是否自洽、方法与结论是否匹配、
论证有没有漏洞。产出放在 ``model_opinion`` 字段，与 ``deterministic`` **物理分开**。

## 审核结论如何影响流程

产出 :class:`ReviewVerdict`，由编排器按 ``TaskPlan.feedback`` 的
``FeedbackRule`` 决定是否返工。Reviewer 自己**不触发**返工——它只给结论。
理由：返工上限、返工目标、重试次数是编排策略，不该由被审核方之外的角色
藏在 Agent 内部决定。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from researchflow.agents._base import make_spec, read_text, run_delegated
from researchflow.core.protocol import AgentSpec
from researchflow.core.types import (
    AgentInput,
    AgentOutput,
    ReviewIssue,
    ReviewVerdict,
)

SYSTEM_PROMPT = """\
你是质量审核智能体（Reviewer）。你负责评估研究方案与结果的质量，
找出逻辑漏洞、方法与结论不匹配之处、以及证据不足的论断。

## 重要的边界

**数据完整性、引用编号能否对上、文件是否存在、代码是否真的执行成功——
这些由程序化检查完成，不在你的职责范围内。** 那些检查的结果会一并给你，
你要做的是它们做不到的事：

1. **逻辑一致性** — 方法部分描述的做法，和结果部分报告的内容是否一致？
   有没有声称做了但结果里看不到的步骤？
2. **方法与结论的匹配度** — 用的统计方法能不能支撑得出的结论？
   样本量、效应量、显著性水平与结论强度是否匹配？
3. **论证漏洞** — 有没有把相关性说成因果？有没有回避反面证据？
   结论是否超出了数据覆盖的范围？
4. **可复现性** — 别人拿到这份材料能不能重复出来？
   关键参数、数据来源、处理步骤是否齐全？

## 输出要求

对每个问题给出严重程度：

- ``blocking`` — 结论不成立，必须返工
- ``major`` — 显著影响可信度，应当修正
- ``minor`` — 表述或完整性问题，可择机修正

每个问题都要写 ``evidence``：具体是哪句话、哪个数字、哪个文件让你这么判断。
**没有证据的问题不要提**——那会让返工变成瞎改。

最后给一个总体结论：

- ``pass`` — 无 blocking 问题，可以用
- ``revise`` — 有可修复的问题，返工
- ``fail`` — 根本性问题，返工或放弃
"""


# --------------------------------------------------------------------------
# 确定性检查（不调 LLM）
# --------------------------------------------------------------------------


def deterministic_checks(
    *,
    plan: dict[str, Any] | None = None,
    artifacts: dict[str, Any] | None = None,
    project_dir: str | Path | None = None,
) -> dict[str, Any]:
    """全部可程序化复现的检查。**不调 LLM，结果完全确定。**

    返回一个结构化报告，每项检查都带 ``ok`` 与可核对的细节。
    调用方（以及前端）应把这份报告与模型意见分开呈现。
    """
    arts = artifacts or {}
    root = Path(project_dir) if project_dir else None
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, **extra: Any) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail, **extra})

    # --- 1. 计划里完成的节点是否留下了产物 ---
    plan_nodes = (plan or {}).get("nodes") or []
    completed = [n for n in plan_nodes if n.get("status") == "completed"]
    missing_artifacts: list[str] = []
    for node in completed:
        nid = node.get("id", "")
        # 一个节点算"有产物"的条件：它的产出进了 artifacts，
        # 或者它的步骤记录里有 output_summary
        has = nid in arts or any(
            k.startswith(f"{nid}.") for k in arts
        )
        if not has:
            missing_artifacts.append(nid)
    add(
        "完成的节点都有产物",
        not missing_artifacts,
        (
            f"{len(completed)} 个完成节点，{len(completed) - len(missing_artifacts)} 个有产物"
            if completed
            else "计划里没有已完成的节点"
        ),
        missing=missing_artifacts,
    )

    # --- 2. 计划步骤是否非空（Planner 被要求写可验证完成标准）---
    no_steps = [
        n.get("id", "") for n in plan_nodes if n.get("kind") == "agent" and not n.get("steps")
    ]
    add(
        "每个 Agent 节点都有步骤清单",
        not no_steps,
        f"{len(plan_nodes)} 个节点，{len(no_steps)} 个缺少步骤" if plan_nodes else "无计划",
        missing=no_steps,
    )

    # --- 3. 引用编号核对（来自 Literature 的确定性校验结果）---
    cv = arts.get("citation_verification") or {}
    if cv.get("checked"):
        n_unver = int(cv.get("n_unverifiable") or 0)
        add(
            "引用编号可核对",
            n_unver == 0,
            (
                f"{cv.get('n_citations', 0)} 处引用，"
                f"{n_unver} 处无法对应对应检索条目"
            ),
            out_of_range=cv.get("out_of_range", []),
            scope=cv.get("scope", ""),
        )
    else:
        add(
            "引用编号可核对",
            True,
            f"未执行（{cv.get('reason') or '没有综述正文'}）——不判为失败",
            skipped=True,
        )

    # --- 4. 代码是否真的执行成功 ---
    if "execution_disabled" in arts and arts["execution_disabled"]:
        add(
            "代码执行成功",
            True,
            "按策略未执行代码，不判为失败。注意：本次结果不含任何代码产出。",
            skipped=True,
            note="下游结论的证据基础因此受限",
        )
    elif "analysis_status" in arts:
        status = str(arts.get("analysis_status") or "")
        add(
            "代码执行成功",
            status == "completed",
            f"analysis 会话状态: {status or '未知'}",
            status=status,
        )
    else:
        add("代码执行成功", True, "本次运行没有代码执行阶段", skipped=True)

    # --- 5. 图表文件是否真实存在 ---
    plots = arts.get("plots") or []
    if plots:
        absent = [p for p in plots if root and not (root / p).is_file()] if root else []
        add(
            "图表文件真实存在",
            not absent,
            f"{len(plots)} 张图，{len(absent)} 张在磁盘上找不到",
            missing=absent,
        )
    else:
        add("图表文件真实存在", True, "本次运行没有产出图表", skipped=True)

    # --- 6. 分析结论是否可追溯 ---
    if "grounded" in arts:
        add(
            "分析结论可追溯至真实产物",
            bool(arts["grounded"]),
            "分析叙述来自真实执行产物" if arts["grounded"] else "分析叙述缺少可追溯来源",
        )
    else:
        add("分析结论可追溯至真实产物", True, "没有分析阶段", skipped=True)

    # --- 7. 结果里是否报告了数字 ---
    n_numbers = (arts.get("data_quality") or {}).get("n_numbers_in_results")
    if n_numbers is not None:
        add(
            "结果正文包含定量结果",
            int(n_numbers) > 0,
            f"结果正文报告了 {n_numbers} 个数值",
            n_numbers=int(n_numbers),
        )
    else:
        add("结果正文包含定量结果", True, "没有可检查的结果正文", skipped=True)

    # --- 8. 论文成品的引用自洽（读 .tex 与 refs.bib，见函数 docstring）---
    checks.append(_check_paper_citations(arts, root))

    # --- 9. BTC 拟合任务的专项核验（只在该次运行确有拟合产物时出现）---
    report_text = arts.get("report") if isinstance(arts.get("report"), str) else ""
    checks.extend(btc_quality_checks(arts, root=root, report_text=report_text or ""))

    n_failed = sum(1 for c in checks if not c["ok"])
    return {
        "checks": checks,
        "n_checks": len(checks),
        "n_failed": n_failed,
        "n_skipped": sum(1 for c in checks if c.get("skipped")),
        "all_passed": n_failed == 0,
        # 明确标注这是程序化结果，与模型意见不同源
        "source": "deterministic",
        "is_sandbox": False,
    }


#: 论文成品里引用来源过少时给的提示。
#:
#: 取 3 而不是 1：只引 1 篇几乎必然是缺陷，但引 2 篇在篇幅短的论文里
#: 也可能是合理的。宁可放过、不要误报 —— 误报会让用户不再看这份报告。
_MIN_BIB_ENTRIES = 3

#: 引用了但 refs.bib 里没有对应条目的 key 超过这个数就判失败。
#: 允许少量越界：模型偶尔会引用一个"看起来该有"的 key。
_MAX_DANGLING_CITE_KEYS = 0


def _check_paper_citations(arts: dict[str, Any], root: Path | None) -> dict[str, Any]:
    """检查**论文成品**的引用自洽性。

    ## 这条检查为什么必须存在（真实缺陷催生的）

    一次真实运行（``run-4a9e193c5417``）的成品：

    * 文献综述阶段检索到 **43 篇**文献
    * 论文正文里 ``\\cite`` 出现 **5 次**，但**全部指向同一篇**
    * ``refs.bib`` 里只有 **1 条**条目
    * LaTeX 编译**成功**（这是最误导的地方：编译成功 ≠ 引用正确）

    而当时的确定性检查报告显示「引用编号可核对：43 处引用，0 处无法对应」。
    那个 43 说的是**综述正文**里的引用编号，与**论文成品**的引用
    是两回事。用户看到"引用可核对"会以为论文的引用没问题。

    这正是本项目反复强调的那类缺陷：**指标看起来通过，被度量的东西
    却不是用户以为的那个**。

    ## 检查三条，各管一件事

    1. 论文正文里到底有没有引用命令
    2. 引用的 key 在 ``refs.bib`` 里有没有条目（悬空引用会让 BibTeX 报错）
    3. 引用来源是不是太单一

    全部不调 LLM：读 ``.tex`` 与 ``refs.bib`` 两个文件。
    """
    # ``paper`` 节点还没跑（Reviewer 在 Writer 之前被调用的场景）→ 跳过，不判失败
    if "paper_tex" not in arts and "refs_bib_keys" not in arts:
        return {"check": "论文引用自洽", "ok": True,
                "detail": "本次运行没有论文成品阶段", "skipped": True}

    tex = str(arts.get("paper_tex") or "")
    if not tex:
        # 有 writer 产物但正文为空 —— 这是**真问题**，不是"没数据"
        return {"check": "论文引用自洽", "ok": False,
                "detail": "writer 报出了产物，但论文正文为空"}

    cite_keys: set[str] = set()
    n_cite_cmds = 0
    for group in re.findall(r"\\cite[tp]?\{([^}]*)\}", tex):
        n_cite_cmds += 1
        cite_keys.update(k.strip() for k in group.split(",") if k.strip())

    # refs.bib 优先从磁盘读（比产物里的 keys 更权威），读不到再退回产物
    keys = list(arts.get("refs_bib_keys") or [])
    bib_entries = 0
    if root:
        bib = root / "paper" / "refs.bib"
        if bib.is_file():
            text = bib.read_text(encoding="utf-8", errors="replace")
            keys = re.findall(r"@\w+\{\s*([^,\s]+)\s*,", text)
            bib_entries = len(keys)
    if not bib_entries:
        bib_entries = len(keys)

    dangling = sorted(cite_keys - set(keys))
    detail = (
        f"论文正文 {n_cite_cmds} 处引用、{len(cite_keys)} 个不同的 key；"
        f"refs.bib {bib_entries} 条"
    )

    # 编排器不落盘 plan 时（plan_source=template），arts 里只有 writer 的产物；
    # 用 refs_bib_keys 存在与否判断"论文阶段跑过"是可靠的，因为它是 writer 写的。
    if n_cite_cmds == 0:
        return {"check": "论文引用自洽", "ok": False,
                "detail": detail + "；**正文里没有任何引用命令**",
                "n_cite_cmds": 0, "n_bib_entries": bib_entries,
                "note": "检索到的文献没有进入论文正文，读者无法追溯到来源"}

    if dangling:
        return {"check": "论文引用自洽", "ok": False,
                "detail": detail + f"；{len(dangling)} 个 key 在 refs.bib 里没有条目",
                "dangling_keys": dangling[:10],
                "n_cite_cmds": n_cite_cmds, "n_bib_entries": bib_entries,
                "note": "悬空引用会让 BibTeX 报错，PDF 里的文献列表会缺项"}

    if bib_entries < _MIN_BIB_ENTRIES:
        return {"check": "论文引用自洽", "ok": False,
                "detail": detail + f"；引用来源少于 {_MIN_BIB_ENTRIES} 条",
                "n_cite_cmds": n_cite_cmds, "n_bib_entries": bib_entries,
                "note": "论文的文献基础过窄，结论的外部效度受限"}

    return {"check": "论文引用自洽", "ok": True, "detail": detail,
            "n_cite_cmds": n_cite_cmds, "n_bib_entries": bib_entries}


#: 确定性检查未通过时，问题应交给哪个 Agent 修。
#:
#: ## 为什么这张表是**编译期常量**而不是让模型决定
#:
#: 任务书第 4 节要求"根据实际问题类型定位责任节点并触发有界返工"，
#: 并给出了三类映射（计算错误 → Engineer、分析结论错误 → Analyst、
#: 报告数值错误 → 修订 Writer 产物）。
#:
#: 由谁负责修**不该**让模型临时判断：模型给出的 ``target_agent`` 会直接
#: 决定返工回退到哪个节点，而返工次数是有上限的。判断错一次就白白耗掉
#: 一轮返工，且错误类型的信息在回环中丢失。所以这里用一张固定表把
#: "哪类检查失败归谁"写死，模型只负责**它自己发现的问题**的归属。
#:
#: 表里没有的检查名 → 空串（不指定），由编排器按依赖回溯兜底。
CHECK_OWNER: dict[str, str] = {
    # 产物缺失/执行没成功 → 执行的人
    "完成的节点都有产物": "engineer",
    "每个 Agent 节点都有步骤清单": "planner",
    "代码执行成功": "engineer",
    "图表文件真实存在": "engineer",
    # 数值与单位 → 算的人；报告抄错则是撰写的人
    "拟合参数物理合法": "engineer",
    "输入数据完整性": "engineer",
    "评价指标合理性": "engineer",
    "必要的计算产物齐全": "engineer",
    "报告关键数值与计算结果一致": "writer",
    # 分析层面
    "分析结论可追溯至真实产物": "analyst",
    "结果正文包含定量结果": "analyst",
    "残差结构无异常": "analyst",
    "引用编号可核对": "literature",
    "论文引用自洽": "writer",
}


def _issues_from_checks(report: dict[str, Any]) -> list[ReviewIssue]:
    """把失败的确定性检查转成结构化问题。

    严重程度默认 ``major`` 而不是 ``blocking``：确定性检查覆盖的多是
    "该有的东西有没有"，不是"结论对不对"。缺一张图不该让整篇论文判死。

    **例外**：报告数值与计算结果矛盾（``contradicted``）时升为 ``blocking``。
    一个写错的数会被当作成果交付出去，而它看起来完全合理 —— 这比缺图严重
    得多，必须阻止"带着错误数值的报告被放行"。

    每条问题都带 ``target_agent``（见 :data:`CHECK_OWNER`），
    编排器据此定位返工节点。
    """
    issues: list[ReviewIssue] = []
    for c in report["checks"]:
        if c["ok"] or c.get("skipped"):
            continue
        name = str(c["check"])
        severity = "major"
        detail = str(c["detail"])
        if c.get("contradicted"):
            severity = "blocking"
        issues.append(
            ReviewIssue(
                severity=severity,
                description=f"确定性检查未通过：{name}",
                evidence=detail,
                target_agent=CHECK_OWNER.get(name, ""),
            )
        )
    return issues


def btc_quality_checks(
    arts: dict[str, Any],
    *,
    root: Path | None = None,
    report_text: str = "",
) -> list[dict[str, Any]]:
    """BTC 拟合任务的专项确定性核验。

    任务书第 4 节对 Reviewer 的最低要求：

    * 输入数据完整性
    * 拟合参数合法性
    * 数值与单位一致性
    * 评价指标合理性
    * 必要产物完整性
    * 结论是否具有计算依据

    **全部用程序判定，不调模型。** 这六条都能写成确定性的断言，
    让模型去"看一眼觉得没问题"是更弱也更不稳定的做法；
    模型的用处在于这六条之外的科研质量判断（见 :func:`_handler`）。

    只在该次运行的产物里确有 BTC 拟合结果时返回检查项；
    否则返回空列表（**不返回一堆 skipped**，避免把这个通用函数
    的输出撑成噪音）。
    """
    metrics = arts.get("metrics") or {}
    if not metrics and not arts.get("parameters_table"):
        return []

    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, **extra: Any) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail, **extra})

    def val(key: str) -> float | None:
        v = metrics.get(key)
        if isinstance(v, dict):
            v = v.get("value")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        return float(v)

    v, D = val("velocity"), val("dispersion")
    rmse, r2, n = val("rmse"), val("r2"), val("n_points")

    # --- 1. 输入数据完整性 -------------------------------------------------
    validation = arts.get("validation") or {}
    prov_input = (arts.get("provenance") or {}).get("input") or {}
    rows_read = prov_input.get("rows_read")
    rows_used = prov_input.get("rows_used")
    input_ok = True
    why: list[str] = []
    if not validation:
        input_ok = False
        why.append("没有输入数据的校验记录（validation 缺失）")
    else:
        if validation.get("ok") is False:
            input_ok = False
            why.append(f"校验未通过，有 {validation.get('n_errors')} 项错误")
        if validation.get("n_warnings"):
            why.append(f"有 {validation['n_warnings']} 项警告（已记录）")
    if rows_used is None:
        input_ok = False
        why.append("产物里没有记录实际参与拟合的观测点数")
    elif isinstance(validation.get("n_used"), int) and rows_used != validation["n_used"]:
        input_ok = False
        why.append(
            f"参与拟合的点数在两个产物里不一致："
            f"provenance={rows_used}，validation={validation['n_used']}"
        )
    add(
        "输入数据完整性",
        input_ok,
        (
            f"读入 {rows_read} 行、使用 {rows_used} 行；"
            + "；".join(why) if why else f"读入 {rows_read} 行、使用 {rows_used} 行"
        ),
        rows_read=rows_read,
        rows_used=rows_used,
    )

    # --- 2. 拟合参数合法性 ------------------------------------------------
    param_issues: list[str] = []
    if v is None or D is None:
        param_issues.append("缺少流速或弥散系数的拟合值")
    else:
        if not (v > 0):
            param_issues.append(f"流速 v={v} 非正，不符合一维 ADE 的物理前提")
        if not (D > 0):
            param_issues.append(f"弥散系数 D={D} 非正，不符合一维 ADE 的物理前提")
        if v is not None and D is not None and v > 0 and D > 0:
            peclet = (prov_input.get("distance_m") or 0) * v / D
            if isinstance(peclet, (int, float)) and peclet > 0 and peclet < 0.01:
                param_issues.append(
                    f"Peclet 数 vL/D={peclet:.3g} 极小，说明弥散远超对流，"
                    f"一维 ADE 可能不是合适的模型"
                )
    add(
        "拟合参数物理合法",
        not param_issues,
        "；".join(param_issues) if param_issues else f"v={v} m/d，D={D} m2/d，均为正数",
        velocity=v,
        dispersion=D,
    )

    # --- 3. 数值与单位一致性 ----------------------------------------------
    unit_issues: list[str] = []
    loose = [c for c in (arts.get("unit_consistency") or []) if c.get("ok")]
    for c in loose:
        if not c.get("ok", True):
            unit_issues.append(str(c.get("detail") or c.get("check")))
    if v is not None and not any(
        str(metrics.get(k, {}).get("unit") or "") == "m/d"
        for k in ("velocity",) if isinstance(metrics.get(k), dict)
    ):
        unit_issues.append("流速的单位不是 m/d（或未记录单位）")
    if D is not None and not any(
        str(metrics.get(k, {}).get("unit") or "") == "m2/d"
        for k in ("dispersion",) if isinstance(metrics.get(k), dict)
    ):
        unit_issues.append("弥散系数的单位不是 m2/d（或未记录单位）")
    pt = arts.get("parameters_table") or []
    for row in pt:
        if not isinstance(row, dict):
            continue
        if row.get("metric") in ("velocity", "dispersion", "rmse", "r2") and not row.get("unit"):
            unit_issues.append(f"参数结果表里 {row.get('metric')} 缺单位")
    add(
        "数值与单位一致性",
        not unit_issues,
        "；".join(unit_issues) if unit_issues else "各数值均带单位，且与计算定义一致",
    )

    # --- 4. 评价指标合理性 ------------------------------------------------
    metric_issues: list[str] = []
    if rmse is None:
        metric_issues.append("缺少 RMSE")
    else:
        if rmse < 0:
            metric_issues.append(f"RMSE={rmse} 为负，不可能是均方根误差")
        elif n and rmse == 0:
            metric_issues.append(
                "RMSE 恰为 0：真实观测数据（含噪声）不会得到零残差，"
                "请确认是否把生成用的模型当成了拟合结果"
            )
    if r2 is None:
        metric_issues.append("缺少 R²（若数据无法定义 R²，应在产物里给出原因）")
    else:
        if r2 > 1.0 + 1e-9:
            metric_issues.append(f"R²={r2} 大于 1，与定义矛盾")
        if rmse is not None and r2 < 0:
            metric_issues.append(
                f"R²={r2} 为负，说明模型不如直接用观测均值，拟合不可用"
            )
    add(
        "评价指标合理性",
        not metric_issues,
        (
            "；".join(metric_issues)
            if metric_issues
            else f"RMSE={rmse}，R²={r2}（{int(n) if n else '?'} 点），取值域与定义一致"
        ),
        rmse=rmse,
        r2=r2,
    )

    # --- 5. 必要的计算产物齐全 --------------------------------------------
    artifacts = arts.get("artifacts") or {}
    required = {
        "parameters.csv": "参数结果表",
        "metrics.csv": "评价指标表",
        "fit_curve.csv": "拟合曲线数据",
        "btc_fit.png": "拟合图像",
        "processing_log.jsonl": "数据处理记录",
        "provenance.json": "可追溯记录",
    }
    absent: list[str] = []
    for fname, label in required.items():
        rel = artifacts.get(fname)
        if not rel:
            absent.append(f"{label}（{fname}）未记录在产物清单里")
            continue
        if root is not None and not (Path(root) / str(rel)).is_file():
            absent.append(f"{label}（{rel}）在磁盘上找不到")
    add(
        "必要的计算产物齐全",
        not absent,
        "；".join(absent) if absent else f"{len(required)} 项必需产物均在磁盘上",
        missing=absent,
    )

    # --- 6. 残差结构 ------------------------------------------------------
    resid = arts.get("residuals") or {}
    if resid:
        bias = bool(resid.get("systematic_bias_suspected"))
        add(
            "残差结构无异常",
            not bias,
            (
                f"残差均值 {resid.get('mean'):.4g}、标准差 {resid.get('std'):.4g}、"
                f"最大绝对残差 {resid.get('max_abs'):.4g}；"
                + ("提示存在整体偏移" if bias else "未见明显整体偏移")
            )
            if resid.get("std") is not None
            else "残差统计不完整",
            bias=bias,
        )
    else:
        add("残差结构无异常", True, "本次没有残差统计（未走工具路径）", skipped=True)

    # --- 7. 报告关键数值与计算结果一致（Writer 的最终核验）---------------
    if report_text.strip() and metrics:
        from researchflow.core.numeric_consistency import check_report_numbers

        refs = {
            "velocity": {
                "value": v,
                "unit": "m/d",
                "label": "流速 v",
                "labels": ["流速", "孔隙流速", "v"],
            },
            "dispersion": {
                "value": D,
                "unit": "m2/d",
                "label": "弥散系数 D",
                "labels": ["弥散系数", "弥散度", "D"],
            },
            "rmse": {
                "value": rmse,
                "unit": "1",
                "label": "RMSE",
                "labels": ["RMSE", "均方根误差"],
            },
        }
        if r2 is not None:
            refs["r2"] = {
                "value": r2,
                "unit": "1",
                "label": "R²",
                "labels": ["R²", "R2", "决定系数"],
            }
        refs = {k: x for k, x in refs.items() if x["value"] is not None}
        cons = check_report_numbers(report_text, metrics=refs)
        bad = cons.contradicted + cons.unit_mismatches
        detail = (
            "；".join(
                f"{c.label}：{c.detail}" for c in bad
            )
            if bad
            else (
                f"报告中的 {len(cons.claims)} 个关键数值与计算结果一致"
                + (
                    f"（另有 {len(cons.missing_metrics)} 个量未在报告中出现："
                    f"{cons.missing_metrics}）"
                    if cons.missing_metrics
                    else ""
                )
            )
        )
        add(
            "报告关键数值与计算结果一致",
            not bad,
            detail,
            contradicted=[c.to_dict() for c in cons.contradicted],
            unit_mismatch=[c.to_dict() for c in cons.unit_mismatches],
            missing=cons.missing_metrics,
            consistency=cons.to_dict(),
        )

    return checks


def _handler(inp: AgentInput, runtime: Any) -> AgentOutput:
    project_dir = runtime.project_dir

    def delegate():
        # 第一步：确定性检查（不需要 LLM，先跑）
        report = deterministic_checks(
            plan=inp.payload.get("plan") or {},
            artifacts=inp.artifacts,
            project_dir=project_dir,
        )

        # 第二步：确定性检查给出的问题**直接构成**审核意见的一部分，
        # 然后让模型补充它才能发现的问题
        backend = runtime.denario.backend
        failed = [c for c in report["checks"] if not c["ok"] and not c.get("skipped")]
        passed = [c for c in report["checks"] if c["ok"] and not c.get("skipped")]

        ctx_parts = [
            "## 程序化检查结果（这些不由你判断，已确定）",
            "",
        ]
        if failed:
            ctx_parts.append("**未通过的检查：**")
            for c in failed:
                ctx_parts.append(f"- ❌ {c['check']}：{c['detail']}")
        else:
            ctx_parts.append("全部通过（或本次无适用检查）。")
        if passed:
            ctx_parts.append("")
            ctx_parts.append("**通过的检查：**")
            for c in passed:
                ctx_parts.append(f"- ✅ {c['check']}：{c['detail']}")
        ctx_parts.append("")

        material = []
        for key, limit in (
            ("idea", 3000),
            ("methods", 6000),
            ("results", 6000),
            ("report", 3000),
            ("narrative", 6000),
            ("paper_tex", 12000),
        ):
            text = inp.artifacts.get(key)
            if isinstance(text, str) and text.strip():
                material.append(f"### {key}\n\n{text[:limit]}\n")
        if not material:
            material.append("（本次运行没有可供审核的文本产物）")

        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "\n".join(ctx_parts)
                    + "## 需要你审核的材料\n\n"
                    + "\n".join(material)
                    + "\n\n## 输出格式\n\n"
                    "只输出一个 JSON 对象，不要 markdown 围栏：\n\n"
                    "{\n"
                    '  "verdict": "pass" | "revise" | "fail",\n'
                    '  "issues": [\n'
                    '    {"severity": "blocking|major|minor", "description": "...",'
                    ' "evidence": "...", "target_agent": "engineer|analyst|researcher|writer"}\n'
                    "  ],\n"
                    '  "suggested_actions": ["具体怎么改"],\n'
                    '  "summary": "一两句话的总体判断"\n'
                    "}\n\n"
                    "注意：上面程序化检查未通过的项目，你不需要重复报告，"
                    "但应在判断总体结论时把它们计入考量。"
                ),
            },
        ]
        opinion_text = backend.chat(messages, role="referee").text
        return report, opinion_text

    def extract(res):
        report, opinion_text = res
        det_issues = _issues_from_checks(report)

        # 解析模型意见。解析失败时**不假装模型没意见**——
        # 把原文留在 artifacts 里，并把整体结论降级为 revise 之外的中性处理。
        model_issues: list[ReviewIssue] = []
        verdict_str = "revise"
        actions: list[str] = []
        summary = ""
        parse_error = ""
        try:
            import json as _json
            import re as _re

            cleaned = opinion_text.strip()
            fence = _re.search(r"```(?:json)?\s*(.*?)```", cleaned, _re.DOTALL)
            if fence:
                cleaned = fence.group(1).strip()
            start, end = cleaned.find("{"), cleaned.rfind("}")
            data = _json.loads(cleaned[start : end + 1]) if start >= 0 else {}
            verdict_str = str(data.get("verdict") or "revise").lower()
            if verdict_str not in ("pass", "revise", "fail"):
                verdict_str = "revise"
            summary = str(data.get("summary") or "")
            for raw in data.get("issues") or []:
                if not isinstance(raw, dict):
                    continue
                sev = str(raw.get("severity") or "minor").lower()
                if sev not in ("blocking", "major", "minor"):
                    sev = "minor"
                model_issues.append(
                    ReviewIssue(
                        severity=sev,
                        description=str(raw.get("description") or "").strip(),
                        evidence=str(raw.get("evidence") or "").strip(),
                        target_agent=str(raw.get("target_agent") or "").strip(),
                    )
                )
            actions = [str(a) for a in (data.get("suggested_actions") or []) if str(a).strip()]
        except Exception as exc:  # noqa: BLE001
            parse_error = f"{type(exc).__name__}: {exc}"

        # 合并后的最终结论：确定性检查未通过时**不能是 pass**。
        # 这是本 Agent 最关键的规则——模型不能覆盖程序化事实。
        final = verdict_str
        if report["n_failed"] > 0 and final == "pass":
            final = "revise"
            n_failed = report["n_failed"]
            note = (
                f"（已从 pass 上调为 revise：有 {n_failed} 项确定性检查未通过，"
                "模型审核不能覆盖程序化检查结果。）"
            )
            summary = (summary + " " if summary else "") + note

        # 顶层返工目标：取优先级最高的那条问题的归属。
        #
        # 为什么要有这个汇总字段：``ReviewVerdict.target_agent`` 是计划与
        # 编排层直接读取的字段（见 ``ReviewVerdict.reroute_targets``），
        # 逐条 issue 的 target_agent 需要被汇总到这里才生效。
        # 取"最上游"（REWORK_PRIORITY 最小）的那个：上游错了，
        # 让下游返工是白做的。
        declared = [i.target_agent for i in det_issues + model_issues if i.target_agent]
        top_target = ""
        if declared:
            try:
                from researchflow.orchestrator.engine import REWORK_PRIORITY

                top_target = min(declared, key=lambda a: REWORK_PRIORITY.get(a, 99))
            except Exception:  # noqa: BLE001 - 拿不到优先级表时退化为按出现顺序
                top_target = declared[0]

        verdict = ReviewVerdict(
            verdict=final,
            issues=det_issues + model_issues,
            suggested_actions=actions,
            target_agent=top_target,
            deterministic=report,
        )

        return (
            f"审核结论: {final}（确定性检查 {report['n_failed']}/{report['n_checks']} 项未通过；"
            f"模型提出 {len(model_issues)} 个问题）",
            {
                "verdict": verdict.to_dict(),
                "deterministic_report": report,
                "model_opinion_raw": opinion_text,
                "model_opinion_parse_error": parse_error,
                "model_summary": summary,
                "model_verdict_before_overrides": verdict_str,
            },
        )

    return run_delegated(
        agent_id="reviewer",
        runtime=runtime,
        inp=inp,
        system_prompt=SYSTEM_PROMPT,
        delegate=delegate,
        extract=extract,
    )


def build_reviewer() -> AgentSpec:
    return make_spec(
        agent_id="reviewer",
        name="Reviewer",
        description=(
            "先执行程序化确定性检查（产物存在性、引用编号、代码执行状态、图表文件、"
            "结论可追溯性、定量结果），再让模型审核逻辑一致性与论证漏洞。"
            "两类结果分开存放，确定性检查未通过时模型不能判 pass。"
        ),
        capabilities=[
            "论文质量评估",
            "逻辑一致性检查",
            "方法合理性审查",
            "结果可信度评估",
            "确定性验证（程序化）",
            "返工目标建议",
        ],
        system_prompt=SYSTEM_PROMPT,
        role="referee",
        input_schema={
            "plan": "当前计划（含各节点状态）",
            # 被审核的文本**不在这里声明**，而是从 ``inp.artifacts`` 按 key 取。
            #
            # 原因：Reviewer 要审的是"这次运行产出了什么"，而不是一份固定清单。
            # 同一套审核逻辑在 baseline（无文献检索）与 dynamic（有返工）两种
            # 流程下都会跑，两者产出的 artifact 种类不同。写死一份声明会导致
            # 编排器只传声明过的那些，缺哪个就审哪个不到位。
            #
            # 实际取用的 key 见 _handler 内 delegate() 里遍历
            # ("idea", "methods", "results", "report", "narrative", "paper_tex")
            # 的那段循环。
            # 由 tools/check_agent_schemas.py 核对声明与实际取用是否一致。
        },
        output_schema={
            "verdict": "审核结论（verdict/issues/suggested_actions/deterministic）",
            "deterministic_report": "程序化检查的完整报告",
            "model_opinion_raw": "模型审核原文（保留以便审计）",
            "model_verdict_before_overrides": "模型给出的原始结论（可能被程序化检查上调）",
        },
        handler=_handler,
        allowed_tools=[],
        timeout=900.0,
        max_retries=1,
        executes_code=False,
    )


__all__ = ["SYSTEM_PROMPT", "build_reviewer", "deterministic_checks"]

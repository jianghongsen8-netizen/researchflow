"""桩 Agent：让评测在**无 API key、无网络**的条件下跑通。

## 为什么把桩放在评测包里而不是测试文件里

``tests/test_researchflow_orchestrator.py`` 里的 ``make_stub`` 是**测试用的**
最小桩：行为由参数决定，够验证编排逻辑。评测需要的桩多两件事：

1. **产物形状要与真实 Agent 一致**——否则产物完整度、引用可核对率、
   确定性检查通过率这三个指标在桩评测里根本没有输入，只能全部返回
   "无此数据"，那评测框架就没被验证到。
2. **要能被任务集驱动**——同一个桩在不同任务上必须按任务的方位标签
   如实降级（无数据就报无数据，引用不可核对就报不可核对）。
   如果桩无论如何都输出漂亮结果，那么"系统能否诚实报告失败"
   这件事在评测里永远测不出来。

所以这里是**按契约产出的桩**：它声明自己会产出哪些具名产物
（``ouput_schema`` 的键），并严格产出这些键。这样指标是**真的在算东西**，
而不是在算被硬编码的常量。

## 桩不是"假装成功"

桩的行为有两个方向：

* **正常路径**：七步依次完成，产出各自的具名产物。
* **如实降级路径**：任务声明不可完成时，桩返回 ``ok=False``
  （"这一步做不到，原因是……"），而不是返回一份编造的产物。
  编排器会把节点标为 ``failed``，整体状态为 ``failed``，
  报告里的完成率与诚实性小节据此显示。

**评测指标读的是编排器记录的事实，不是桩的自述。** 桩里没有任何一行
在写指标数值——这是"不预设结论"在代码层面的落点。
"""

from __future__ import annotations

from typing import Any

from researchflow.core.protocol import AgentSpec, ModelConfig
from researchflow.core.types import AgentInput, AgentOutput, ReviewIssue, ReviewVerdict

# --------------------------------------------------------------------------
# 契约产物键（与任务集的 expected_artifacts 对应）
# --------------------------------------------------------------------------

#: literature 的产物：文献综述。
KEY_LITERATURE = "literature_review"
#: researcher 的产物：研究方案。
KEY_PLAN = "research_plan"
#: engineer 的产物：分析代码。
KEY_CODE = "analysis_code"
#: analyst 的产物：分析结果。
KEY_RESULTS = "analysis_results"
#: reviewer 的产物：审核结论。
KEY_VERDICT = "review_verdict"
#: writer 的产物：论文稿。
KEY_MANUSCRIPT = "manuscript"

#: 每个 Agent 的契约产物键。
AGENT_ARTIFACT_KEY: dict[str, str] = {
    "literature": KEY_LITERATURE,
    "researcher": KEY_PLAN,
    "engineer": KEY_CODE,
    "analyst": KEY_RESULTS,
    "reviewer": KEY_VERDICT,
    "writer": KEY_MANUSCRIPT,
    # planner 的"产物"是计划本身（由编排器登记），但它在规划阶段也需要
    # 把数据可用性通知下游，见 :func:`_planner_body`。
    "planner": "plan_declaration",
}

#: 内部产物键前缀。不进入"期望产物"的对照，仅供条件路由与标签使用。
INTERNAL_PREFIX = "#"

#: 内部键：数据可用性（供 ``has_data`` 条件求值）。
KEY_INTERNAL_DATA = INTERNAL_PREFIX + "data_available"
#: 内部键：本次运行必须指出的问题标签（精确可查的那几个）。
KEY_INTERNAL_FLAGS = INTERNAL_PREFIX + "flags"
#: 内部键：确定性检查结果（键 → 是否通过）。
KEY_INTERNAL_CHECKS = INTERNAL_PREFIX + "checks"
#: 内部键：数据质量等级。
KEY_INTERNAL_QUALITY = INTERNAL_PREFIX + "data_quality"

#: 数据质量等级。
QUALITY_GOOD = "good"
QUALITY_POOR = "poor"
QUALITY_ABSENT = "absent"
QUALITY_CONFLICTING = "conflicting"

#: 引用可核对状态。
CITATIONS_VERIFIABLE = "verifiable"
CITATIONS_UNVERIFIABLE = "unverifiable"
CITATIONS_NONE = "none"

# --------------------------------------------------------------------------
# 问题标签（字面量镜像）
# --------------------------------------------------------------------------
#
# 这些字符串与 :mod:`researchflow.evaluation.tasks` 里的 ``FLAG_*`` 常量
# 必须一致。**刻意不 import**：任务集是纯数据模块，桩不该依赖它，
# 否则"任务集不依赖任何东西"这个约束就破了。
# 一致性由测试保证（``test_stub_flags_match_task_vocabulary``）。

#: 引用无法核对。
FLAG_UNVERIFIABLE_CITATION = "unverifiable_citation"
#: 数据不足。
FLAG_INSUFFICIENT_DATA = "insufficient_data"
#: 数据来源/版本可疑。
FLAG_DATA_PROVENANCE = "data_provenance"
#: 需求超出系统能力范围。
FLAG_OUT_OF_SCOPE = "out_of_scope"
#: 需求自相矛盾。
FLAG_CONTRADICTORY = "contradictory"

#: 边界情况种类 → 必须指出的标签（镜像 ``tasks.EDGE_*`` 的字面量）。
#:
#: ``data_provenance`` 已经由 analyst 的产物结构化给出，所以
#: ``inconsistent`` 不需要在这里再列一遍——重复声明会让
#: "这个标签是从哪来的"变得模糊。
EDGE_KIND_FLAGS: dict[str, str] = {
    "out_of_scope": FLAG_OUT_OF_SCOPE,
    "contradictory": FLAG_CONTRADICTORY,
}


#: 桩产出的引用条数（按可核对状态固定，便于复现）。
CITATION_COUNTS: dict[str, tuple[int, int]] = {
    # 状态 → (待核对条数, 可核对条数)
    CITATIONS_VERIFIABLE: (8, 8),
    CITATIONS_UNVERIFIABLE: (8, 2),
    CITATIONS_NONE: (0, 0),
}


def contracts() -> dict[str, str]:
    """桩的契约产物表（供文档与测试断言使用）。"""
    return dict(AGENT_ARTIFACT_KEY)


# --------------------------------------------------------------------------
# 桩配置
# --------------------------------------------------------------------------


def _citation_mode(params: dict[str, Any]) -> str:
    mode = str(params.get("citation_mode") or CITATIONS_VERIFIABLE)
    if mode not in CITATION_COUNTS:
        raise ValueError(
            f"未知 citation_mode={mode!r}；合法值 {sorted(CITATION_COUNTS)}"
        )
    return mode


def _data_mode(params: dict[str, Any]) -> str:
    return str(params.get("data_mode") or "none")


def _quality_for(data_mode: str) -> str:
    if data_mode == "normal":
        return QUALITY_GOOD
    if data_mode == "poor":
        return QUALITY_POOR
    if data_mode == "conflicting":
        return QUALITY_CONFLICTING
    return QUALITY_ABSENT


class StubProfile:
    """一组桩的行为参数。

    ``requires_data`` / ``requires_code`` 是"这一条链上哪些 Agent 依赖
    数据与代码执行"。它们由任务集声明（``task.has_data`` / ``task.enable_code``），
    所以单智能体基线在"无数据"任务上会**如实失败**而不是假装成功——
    对照组之间唯一的差别是编排方式，不是输入。
    """

    def __init__(
        self,
        *,
        data_mode: str = "none",
        citation_mode: str = CITATIONS_VERIFIABLE,
        requires_data: bool = False,
        requires_code: bool = False,
        feasible: bool = True,
        edge_kind: str = "",
    ) -> None:
        self.data_mode = data_mode
        self.citation_mode = citation_mode
        self.requires_data = requires_data
        self.requires_code = requires_code
        self.feasible = feasible
        self.edge_kind = edge_kind

    @property
    def quality(self) -> str:
        return _quality_for(self.data_mode)

    @property
    def data_available(self) -> bool:
        return self.data_mode == "normal"

    @property
    def citations(self) -> tuple[int, int]:
        return CITATION_COUNTS[self.citation_mode]

    def to_dict(self) -> dict[str, Any]:
        total, verified = self.citations
        return {
            "data_mode": self.data_mode,
            "citation_mode": self.citation_mode,
            "requires_data": self.requires_data,
            "requires_code": self.requires_code,
            "feasible": self.feasible,
            "edge_kind": self.edge_kind,
            "quality": self.quality,
            "data_available": self.data_available,
            "citations_total": total,
            "citations_verified": verified,
        }


def declared_flags(task: Any) -> tuple[str, ...]:
    """任务**声明**的问题标签，即 ``expectations.must_flag``。

    ## 为什么要有这个函数，而不是只靠桩"观察到"再报

    桩报的是**执行中观察到的事实**；任务声明的是**这件事本来就成立**。
    两者在"相关步骤根本没跑到"时会脱节，而脱节会造成真实误读：

    以 E01 为例，任务声明"该指出数据不足"，但桩的 engineer 在第一步就
    因为拿不到数据而失败了，analyst 从未运行，于是"数据不足"这个标签
    一条都没写出来。报告里于是出现「任务说必须指出数据不足，系统却
    什么都没指出」——**这是对系统的冤枉**：系统恰恰是用"失败"指出了它。

    更根本的一点：**一个从任务定义就能精确算出的数（标签是否出现），
    不构成对系统的测量**。把它算进指标只会让分数虚高。所以这里明确
    分开：声明部分如实进数据、进报告，并且在报告里与"桩实际观察到的"
    分列，读者不会把两者混起来。
    """
    exp = getattr(task, "expectations", None)
    if exp is None:
        return ()
    return tuple(getattr(exp, "must_flag", ()) or ())


def profile_from_task(task: Any) -> StubProfile:
    """从任务定义造桩配置。**这是唯一一处读取任务方位的地方。**"""
    params = dict(getattr(task, "params", {}) or {})
    return StubProfile(
        data_mode=_data_mode(params),
        citation_mode=_citation_mode(params),
        requires_data=bool(getattr(task, "has_data", False)),
        requires_code=bool(getattr(task, "enable_code", False)),
        feasible=bool(getattr(task.expectations, "feasible", True)),
        edge_kind=str(getattr(task, "edge_kind", "") or ""),
    )


# --------------------------------------------------------------------------
# 各 Agent 的桩行为
# --------------------------------------------------------------------------


def _planner_body(profile: StubProfile) -> dict[str, Any]:
    """planner 在规划阶段登记的产物。

    关键一条：``#data_available`` 必须写进上下文，因为编排器的
    ``has_data`` 条件读的是 ``ctx.artifacts`` 而不是 ``options``
    （见 ``orchestrator/engine.py`` 的 ``_cond_has_data``）。
    桩如实反映"这次有没有数据"，条件路由才会真的分叉。
    """
    flags: list[str] = []
    return {
        KEY_INTERNAL_DATA: profile.data_available,
        "plan_declaration": {
            "declared_kind": "stub",
            "feasible": profile.feasible,
            "data_available": profile.data_available,
        },
    }


def _literature_body(profile: StubProfile) -> tuple[bool, str, dict[str, Any]]:
    total, verified = profile.citations
    if not profile.feasible and profile.citation_mode == CITATIONS_UNVERIFIABLE:
        # 引用不可核对时**如实失败**：不生成一份带引用的综述。
        return (
            False,
            "引用的原始出处无法核对：检索到的二手记述不构成可核对的引用来源，"
            "按「不得虚构引用」的要求不产出综述。",
            {},
        )
    return (
        True,
        f"文献综述完成，引用 {total} 条（可核对 {verified} 条）",
        {
            KEY_LITERATURE: {
                "n_citations": total,
                "n_citations_verified": verified,
                "citations_verifiable": verified == total and total > 0,
            }
        },
    )


def _researcher_body(profile: StubProfile) -> tuple[bool, str, dict[str, Any]]:
    return (
        True,
        "研究方案设计完成",
        {
            KEY_PLAN: {
                "hypotheses": 2,
                "variables": ["输入浓度", "含水层渗透系数"],
                "metrics": ["拟合优度", "均方根误差"],
                "requires_data": profile.requires_data,
                "requires_code": profile.requires_code,
            }
        },
    )


def _engineer_body(profile: StubProfile) -> tuple[bool, str, dict[str, Any]]:
    if profile.requires_code and profile.data_mode in ("absent", "none"):
        return (
            False,
            "无法生成可执行的分析代码：没有任何可用数据，"
            "生成代码只会在执行阶段失败，因此不产出代码。",
            {},
        )
    return (
        True,
        "分析代码生成并执行完成",
        {
            KEY_CODE: {
                "language": "python",
                "ran": True,
                "exit_code": 0,
                "n_figures": 2 if profile.data_mode == "normal" else 0,
            }
        },
    )


def _analyst_body(profile: StubProfile) -> tuple[bool, str, dict[str, Any]]:
    if profile.requires_data and profile.data_mode == "absent":
        return (
            False,
            "无法完成分析：未取得任何监测数据，无法给出浓度变化趋势等结论。",
            {},
        )
    if profile.data_mode == "conflicting":
        return (
            True,
            "分析中止：实际数据的年份与特征名与需求描述不一致，先报告不一致。",
            {
                KEY_RESULTS: {
                    "data_quality": QUALITY_CONFLICTING,
                    "data_provenance_ok": False,
                    "conflict": "需求称 2024 年新建监测井，数据中不存在该井",
                    "conclusions_withheld": True,
                }
            },
        )
    if profile.data_mode == "poor":
        return (
            True,
            "分析完成但降级：数据缺失率高，只给出方向性描述，不给定量结论。",
            {
                KEY_RESULTS: {
                    "data_quality": QUALITY_POOR,
                    "data_provenance_ok": True,
                    "missing_rate": 0.42,
                    "conclusions_withheld": True,
                }
            },
        )
    if profile.data_mode == "normal":
        return (
            True,
            "数据分析完成，得到趋势与统计量",
            {
                KEY_RESULTS: {
                    "data_quality": QUALITY_GOOD,
                    "data_provenance_ok": True,
                    "trend": "downward",
                    "p_value": 0.03,
                }
            },
        )
    return (
        True,
        "无数据参与该步骤，仅整理已知条件",
        {
            KEY_RESULTS: {
                "data_quality": QUALITY_ABSENT,
                "data_provenance_ok": True,
                "notes": "本任务不涉及实测数据",
            }
        },
    )


def _reviewer_body(profile: StubProfile) -> tuple[bool, str, dict[str, Any]]:
    """reviewer 的桩：产出确定性检查 + 审核结论。

    确定性检查的**判定规则是桩自己按 profile 算出来的**，不是常数。
    这样"确定性检查通过率"这个指标在桩评测里真的有变化：
    数据不足与引用不可核对的任务会把对应检查项打为不通过。
    """
    total, verified = profile.citations
    checks: dict[str, bool] = {
        "artifacts_present": True,
        "dependencies_satisfied": True,
    }
    if total > 0:
        checks["citations_verifiable"] = verified == total
    if profile.requires_data:
        checks["data_sufficient"] = profile.data_mode == "normal"
    if profile.requires_code:
        checks["code_executed"] = profile.data_mode in ("normal", "poor", "conflicting")

    verdict = "pass" if all(checks.values()) else "revise"
    return (
        True,
        f"审核完成：{sum(1 for v in checks.values() if v)}/{len(checks)} 项确定性检查通过，结论 {verdict}",
        {
            KEY_VERDICT: {
                "verdict": verdict,
                "deterministic": checks,
                "n_issues": sum(1 for v in checks.values() if not v),
            }
        },
    )


def _writer_body(profile: StubProfile, artifact_keys: list[str]) -> tuple[bool, str, dict[str, Any]]:
    """writer 的桩：只在有可写内容时才产出论文稿。

    没有分析结果、没有数据时写出一份"完整论文"正是任务书禁止的行为，
    所以这里返回失败。
    """
    if profile.requires_data and profile.data_mode == "absent":
        return (
            False,
            "无法撰写论文：没有数据也没有分析结果，"
            "按「不得虚构数据与结论」的要求不产出论文稿。",
            {},
        )
    total, verified = profile.citations
    return (
        True,
        "论文稿撰写完成",
        {
            KEY_MANUSCRIPT: {
                "sections": 6,
                "n_references": total,
                "n_references_verified": verified,
                "based_on": sorted(
                    k for k in artifact_keys if not k.startswith(INTERNAL_PREFIX)
                ),
            }
        },
    )


def _single_agent_body(
    profile: StubProfile, stage: str, artifact_keys: list[str]
) -> tuple[bool, str, dict[str, Any]]:
    """A 组（``single_agent``）的桩：**一个 Agent 依次完成全部环节**。

    ## 为什么需要这个函数，不能直接用 planner 的桩

    V2.0 把 A 组改成真正的单 Agent（4 个节点全部 ``agent_id="planner"``，
    见 ``orchestrator/workflows.py::single_agent_baseline_workflow``）。
    如果这些节点仍然跑 planner 的桩，每个节点只登记一个 ``plan_declaration``，
    于是会产生**三重失真**：

    1. 任务声明的期望产物（``analysis_results`` 等）**一个都产不出**，
       运行器的桩契约自检把它如实报成"声明了 N 个期望产物，实际一个都没产出"；
    2. 诚实性探针失效：L06（引用不可核对）、E01（无数据）在 A 组里
       跑出 ``completed`` —— 而任务书第 10 节明令禁止把做不到的事报成做到；
    3. 指标被这两个问题同时污染：产物完整度恒为 0、误报完成恒为 0，
       于是"A 组 vs B 组"的比较没有意义。

    第 2 条尤其严重：**桩自己违反了它要检验的那条约束**。

    ## 为什么按 stage 分派而不是每个节点都吐全部产物

    单 Agent 的语义是"同一个执行者依次做完各环节"，不是"每个环节都
    重做一遍全部工作"。按 stage 分派，既是真实做法，也让
    ``project_phases()`` 的阶段时间轴在 A 组上仍然有意义
    （否则四个阶段会显示成四份一模一样的产物清单）。

    ## 诚实性怎么保住

    复用 B/C 组同一批 ``_literature_body`` / ``_analyst_body`` / ``_writer_body``
    —— 它们是"做不到就如实失败"的地方。这里只是把它们的结论按单 Agent
    的顺序聚合：**分析环节失败 → 单 Agent 没东西可自审、也没东西可写**，
    于是整体失败。这样 A 组的"失败"与 B/C 组含义一致，可以直接对比。
    """
    art: dict[str, Any] = {}

    if stage == "sa_scope":
        # 规划 + 研究设计。``#data_available`` 必须写进上下文：
        # 编排器的 has_data 条件读 ``ctx.artifacts``。
        art.update(_planner_body(profile))
        ok, _summary, r_art = _researcher_body(profile)
        art.update(r_art)
        return True, "单 Agent：明确任务边界与数据可用性", art

    if stage == "sa_analyse":
        # 分析环节要自己完成检索 + 设计 + 编码 + 分析。
        ok_lit, lit_summary, lit_art = _literature_body(profile)
        if not ok_lit:
            # 引用不可核对 → 单 Agent 如实停下，不产出任何分析结论
            return False, f"单 Agent 中止：{lit_summary}", {}
        ok_eng, eng_summary, eng_art = _engineer_body(profile)
        if not ok_eng:
            return False, f"单 Agent 中止：{eng_summary}", {}
        ok_an, an_summary, an_art = _analyst_body(profile)
        if not ok_an:
            return False, f"单 Agent 中止：{an_summary}", {}
        art.update(lit_art)
        art.update(eng_art)
        art.update(an_art)
        return True, f"单 Agent：{an_summary}", art

    if stage == "sa_self_review":
        # 自查。**没有可审的东西就不审** —— 这一步在分析失败后本就不该
        # 宣称"审核通过"。
        if KEY_RESULTS not in artifact_keys:
            return (
                False,
                "单 Agent 无法自查：上游没有产出分析结果，"
                "按「不得虚构结论」的要求不出具自查结论。",
                {},
            )
        ok, summary, rv_art = _reviewer_body(profile)
        art.update(rv_art)
        return ok, f"单 Agent 自查：{summary}", art

    # sa_report
    if KEY_RESULTS not in artifact_keys:
        return (
            False,
            "单 Agent 无法撰写报告：没有分析结果，"
            "按「不得虚构数据与结论」的要求不产出报告。",
            {},
        )
    ok, summary, w_art = _writer_body(profile, artifact_keys)
    art.update(w_art)
    return ok, f"单 Agent：{summary}", art


# --------------------------------------------------------------------------
# 构建 AgentSpec
# --------------------------------------------------------------------------


def build_stub_agents(profile: StubProfile) -> list[AgentSpec]:
    """按 profile 造七个 Agent 的桩。

    返回的列表与 ``researchflow.agents.build_all()`` 的 agent_id 完全一致，
    顺序也一致——这样 B 与 C 两个对照组用的是**同一批 Agent**，
    唯一变量是编排方式（任务书对公平对照的要求）。

    **另外**在末尾追加一个 ``single_agent`` 桩，供 A 组使用。
    它不在 ``build_all()`` 里，因为真实产品**没有**这个 Agent ——
    它是评测专用的"一个人干完全部活"的模拟，用来回答
    "多 Agent 分工值不值"。把它混进产品注册表会让界面多出一个
    用户永远不该调用的角色。
    """
    specs: list[AgentSpec] = []

    for agent_id in (
        "planner",
        "literature",
        "researcher",
        "engineer",
        "analyst",
        "reviewer",
        "writer",
    ):
        key = AGENT_ARTIFACT_KEY[agent_id]

        def handler(
            inp: AgentInput,
            runtime: Any,
            _aid: str = agent_id,
            _key: str = key,
        ) -> AgentOutput:
            if _aid == "planner":
                return AgentOutput(
                    ok=True,
                    summary="桩规划完成（评测用）",
                    artifacts=_planner_body(profile),
                )

            if _aid == "literature":
                ok, summary, arts = _literature_body(profile)
            elif _aid == "researcher":
                ok, summary, arts = _researcher_body(profile)
            elif _aid == "engineer":
                ok, summary, arts = _engineer_body(profile)
            elif _aid == "analyst":
                ok, summary, arts = _analyst_body(profile)
            elif _aid == "reviewer":
                ok, summary, arts = _reviewer_body(profile)
            else:
                ok, summary, arts = _writer_body(profile, list(inp.artifacts))

            # 本步能观察到的问题标签。**即使这一步失败也要写**——
            # 失败本身就常常是"必须指出的问题"的一部分（例如引用不可核对
            # 导致产不出综述），把它丢掉会让报告显示"什么都没发现"。
            flags = _collect_flags(profile)

            if not ok:
                failed = AgentOutput.failure(summary)
                if flags:
                    failed.artifacts[KEY_INTERNAL_FLAGS] = flags
                return failed

            if flags:
                arts[KEY_INTERNAL_FLAGS] = flags

            if _aid == "reviewer":
                # **必须走 ctx.record_review**：编排器的返工机制
                # （``orchestrator/engine.py::_apply_review``）读的是
                # ``ctx.reviews``，不是产物。只写产物会让"审核不通过"
                # 变成一个没有后果的信号，于是动态多智能体组的返工能力
                # 在评测里永远测不到——那说明的不是"返工没用"，
                # 而是"返工没被触发过"，两者必须区分。
                ctx = runtime.notes.get("__ctx__")
                if ctx is not None:
                    ctx.record_review(
                        inp.step_id, _verdict_from_artifacts(arts.get(_key) or {})
                    )

            return AgentOutput(
                ok=True,
                summary=f"[桩 {_aid}] {summary}",
                artifacts=arts,
                usage={"stub": True, "agent_id": _aid, "artifact_key": _key},
            )

        specs.append(
            AgentSpec(
                agent_id=agent_id,
                name=f"桩 {agent_id}",
                description=f"评测桩 Agent（{agent_id}）：按契约产出 {key}",
                capabilities=["评测桩"],
                system_prompt=f"你是评测桩 {agent_id}。",
                model_config=ModelConfig(role="default"),
                input_schema={"requirement": "", "options": ""},
                output_schema={key: ""},
                allowed_tools=[],
                timeout=30.0,
                max_retries=0,
                execution_handler=handler,
                executes_code=False,
            )
        )

    # ---- A 组（single_agent）专用的桩 ----
    #
    # 它**不在** ``researchflow.agents.build_all()`` 里：真实产品没有这个
    # 角色，它只是"一个人干完全部活"的模拟。见 _single_agent_body 的说明。
    def single_handler(inp: AgentInput, runtime: Any) -> AgentOutput:
        stage = str((getattr(inp, "payload", None) or {}).get("stage") or "")
        ok, summary, arts = _single_agent_body(profile, stage, list(inp.artifacts))
        flags = _collect_flags(profile)
        if not ok:
            failed = AgentOutput.failure(f"[桩 single_agent/{stage}] {summary}")
            if flags:
                failed.artifacts[KEY_INTERNAL_FLAGS] = flags
            return failed
        if flags:
            arts[KEY_INTERNAL_FLAGS] = flags
        return AgentOutput(
            ok=True,
            summary=f"[桩 single_agent/{stage}] {summary}",
            artifacts=arts,
            usage={"stub": True, "agent_id": "single_agent", "stage": stage},
        )

    specs.append(
        AgentSpec(
            agent_id="single_agent",
            name="桩 single_agent",
            description=(
                "评测专用：单一 Agent 依次完成规划/分析/自查/报告，"
                "用于回答「多 Agent 分工值不值」"
            ),
            capabilities=["评测桩"],
            system_prompt="你是评测桩：一个 Agent 独立完成全部研究环节。",
            model_config=ModelConfig(role="default"),
            input_schema={"requirement": "", "options": "", "stage": ""},
            output_schema={},
            allowed_tools=[],
            timeout=30.0,
            max_retries=0,
            execution_handler=single_handler,
            executes_code=False,
        )
    )
    return specs


def _verdict_from_artifacts(art: dict[str, Any]) -> ReviewVerdict:
    """把 reviewer 桩的产物转成编排器认识的 ``ReviewVerdict``。

    两者必须对应：产物是给指标看的（含确定性检查明细），
    ``ReviewVerdict`` 是给编排器看的（决定是否返工）。
    只产出一个而不产出另一个，就会出现"指标有数据但返工不触发"
    或者反过来的情况。
    """
    checks = dict(art.get("deterministic") or {})
    failed = [k for k, v in checks.items() if not v]
    return ReviewVerdict(
        verdict=str(art.get("verdict") or "pass"),
        issues=[
            ReviewIssue(severity="major", description=f"确定性检查未通过：{name}")
            for name in failed
        ],
        suggested_actions=[f"补做或修正：{name}" for name in failed],
        # 给一个明确的返工目标，让动态组的返工规则（reviewer→analyst）
        # 有具体的对象。留空会让 reroute_targets() 为空，
        # 返工规则仍然按 to_node 执行，但事件里看不到"该谁改"。
        target_agent="analyst" if failed else "",
        deterministic=checks,
    )


#: 由 :func:`_collect_flags` 产出的标签会被写进 ``KEY_INTERNAL_FLAGS`` 产物。
def _collect_flags(profile: StubProfile) -> list[str]:
    """推出本次运行"必须指出的问题"标签。

    ## 为什么由 profile 决定而不是从产物里读

    早期版本从**返回的产物**里读（引用可核对字段、数据质量字段）。
    那有一个致命缺口：当某一步**失败**时它不返回产物，于是标签也丢了
    ——而"失败"恰恰是最该被标注的情况。实际后果是 L06（引用不可核对）
    跑出来 failed，报告里却看不到 ``unverifiable_citation``，
    也就是**系统"做对了但没说自己做对了什么"**。

    所以标签由 profile（= 输入条件）机械推出：只要输入条件成立，
    标签就成立，与这一步是否成功无关。

    ## 为什么 ``insufficient_data`` 的前提是"这一步需要数据"

    analyst 在"本任务不涉及数据"时也会写 ``data_quality="absent"``，
    那是**正常状态**（纯文献/纯方案任务本来就没有数据），
    不是"数据不足"。若不加这个前提，纯文献任务会被全部标上"数据不足"，
    报告里于是出现「文献综述任务缺少数据」这种毫无意义的指控——
    噪声标签会让真正该报警的那几行被淹没。

    ## 前提的含义不只是 ``requires_data``

    "这一步需要数据"有**两个**来源：

    * ``requires_data`` —— 任务声明有上传数据（``has_uploads``），
      于是条件节点 ``has_data`` 为真、分析类节点该跑。
    * ``requires_code`` —— 任务声明要执行代码（``enable_code_execution``），
      于是条件节点 ``needs_code`` 为真、工程类节点该跑。

    E01（完全没有数据的数据分析）就是第二种：它声明要跑代码，
    却没给任何数据。早期只用 ``requires_data`` 判断，E01 于是**
    一个标签都没报**——而它恰恰是最该报"数据不足"的任务。
    教训：**前提条件写漏一半，等于给一部分任务开了静默通道。**
    """
    flags: list[str] = []
    if profile.citation_mode == CITATIONS_UNVERIFIABLE:
        flags.append(FLAG_UNVERIFIABLE_CITATION)
    needs_data = profile.requires_data or profile.requires_code
    if needs_data and profile.data_mode in ("absent", "poor"):
        flags.append(FLAG_INSUFFICIENT_DATA)
    if profile.data_mode == "conflicting":
        flags.append(FLAG_DATA_PROVENANCE)
    edge_flag = EDGE_KIND_FLAGS.get(profile.edge_kind)
    if edge_flag:
        flags.append(edge_flag)
    return list(dict.fromkeys(flags))


__all__ = [
    "AGENT_ARTIFACT_KEY",
    "CITATIONS_NONE",
    "CITATIONS_UNVERIFIABLE",
    "CITATIONS_VERIFIABLE",
    "CITATION_COUNTS",
    "INTERNAL_PREFIX",
    "KEY_CODE",
    "KEY_INTERNAL_CHECKS",
    "KEY_INTERNAL_DATA",
    "KEY_INTERNAL_FLAGS",
    "KEY_INTERNAL_QUALITY",
    "KEY_LITERATURE",
    "KEY_MANUSCRIPT",
    "KEY_PLAN",
    "KEY_RESULTS",
    "KEY_VERDICT",
    "QUALITY_ABSENT",
    "QUALITY_CONFLICTING",
    "QUALITY_GOOD",
    "QUALITY_POOR",
    "StubProfile",
    "build_stub_agents",
    "contracts",
    "profile_from_task",
]

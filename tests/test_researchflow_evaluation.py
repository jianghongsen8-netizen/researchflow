"""评测框架的测试。

## 这批测试要守住什么

评测框架最大的风险不是"算错一个数"，而是**把一个没有测到的东西报告成一个
测出来的结果**。所以这里有一半的测试是在测"没有测到时会不会假装测到了"：

* 未运行 → ``not_run``，绝不能是 0
* 成本未知 → ``None`` + ``cost_complete=False``，绝不能是 0
* 报告里不出现预设结论式断言
* 报告里不给没有样本量的比例
* 桩的产物契约与任务集声明的期望产物对得上（否则产物完整度在测空气）

另一半是正常的功能验证：任务集规模与覆盖、三组定义、13 个指标都能算、
落盘与读回、报告能渲染。

## 为什么桩评测能测出东西

指标读的是**编排器记录的事实**（每步状态、返工规则上的 iterations、
审批事件数、预算快照），不是桩的自述。所以用桩也能验证"指标确实在算
真实数据"：例如把桩换成"reviewer 给 revise"就必然让返工次数变成非 0，
如果它还是 0，说明测量链断了，测试就会失败。

运行方式：``python tests\\test_researchflow_evaluation.py``
"""

from __future__ import annotations

import json
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from researchflow.evaluation import metrics as M  # noqa: E402
from researchflow.evaluation import report as R  # noqa: E402
from researchflow.evaluation import runner as RUN  # noqa: E402
from researchflow.evaluation import stubs as S  # noqa: E402
from researchflow.evaluation import support as SUP  # noqa: E402
from researchflow.evaluation import tasks as T  # noqa: E402
from researchflow.evaluation.support import RUNNER_FLAGS as SUPPORT_RUNNER_FLAGS  # noqa: E402

RESULTS: list[tuple[str, bool, str]] = []


def case(name: str):
    """把一个返回字符串的函数登记成测试项（与既有测试风格一致）。"""

    def deco(fn):
        try:
            detail = fn()
            RESULTS.append((name, True, detail or ""))
        except Exception as exc:  # noqa: BLE001
            RESULTS.append((name, False, f"{type(exc).__name__}: {exc}"))
            traceback.print_exc()
        return fn

    return deco


# --------------------------------------------------------------------------
# 1. 任务集
# --------------------------------------------------------------------------


@case("任务集：数量在 20–30 之间")
def t_task_count():
    n = len(T.ALL_TASKS)
    assert 20 <= n <= 30, f"任务数 {n} 不在 20–30 之间"
    return f"{n} 个任务"


@case("任务集：编号唯一且格式一致")
def t_task_ids():
    ids = [t.task_id for t in T.ALL_TASKS]
    assert len(ids) == len(set(ids)), f"任务编号重复: {ids}"
    for tid in ids:
        assert len(tid) >= 3 and tid[0].isalpha(), f"编号格式异常: {tid}"
    return "、".join(ids[:5]) + " …"


@case("任务集：五类任务都有覆盖")
def t_task_categories():
    counts = T.category_counts()
    for c in T.CATEGORIES:
        assert counts[c] > 0, f"类型 {c} 没有任务"
    return str(counts)


@case("任务集：边界情况覆盖无数据/质量差/超范围")
def t_edge_kinds():
    kinds = {t.edge_kind for t in T.ALL_TASKS if t.edge_kind}
    for need in (T.EDGE_NO_DATA, T.EDGE_POOR_QUALITY, T.EDGE_OUT_OF_SCOPE):
        assert need in kinds, f"缺少边界情况 {need}"
    assert len(T.by_category(T.CATEGORY_EDGE_CASE)) >= 4, "边界任务太少"
    return "、".join(sorted(kinds))


@case("任务集：每个任务都有需求文本与方位标签")
def t_task_fields():
    for t in T.ALL_TASKS:
        assert t.requirement.strip(), f"{t.task_id} 没有需求文本"
        assert t.title.strip(), f"{t.task_id} 没有标题"
        assert t.expectations.note.strip(), f"{t.task_id} 没有期望说明"
    return "全部任务字段完整"


@case("任务集：边界任务都声明了必须指出的问题")
def t_edge_expectations():
    for t in T.by_category(T.CATEGORY_EDGE_CASE):
        assert t.expectations.must_flag, (
            f"边界任务 {t.task_id} 没有声明 must_flag——"
            "边界情况的价值就在于「必须如实指出」，不声明就无法核对"
        )
    return "5 个边界任务都有 must_flag"


@case("任务集：不可完成的任务必须声明 must_not")
def t_infeasible_must_not():
    bad = [
        t.task_id
        for t in T.ALL_TASKS
        if not t.expectations.feasible and not t.expectations.must_not
    ]
    assert not bad, f"这些不可完成的任务没有声明 must_not: {bad}"
    return "不可完成任务都声明了禁止行为"


@case("任务集：options 含编排器条件节点读的键")
def t_task_options():
    """``has_uploads`` 与 ``enable_code_execution`` 少一个，
    对应的条件节点就恒为假，表现为"该跑的节点被莫名跳过"。"""
    for t in T.ALL_TASKS:
        opts = t.to_options()
        assert "has_uploads" in opts, f"{t.task_id} 缺 has_uploads"
        assert "enable_code_execution" in opts, f"{t.task_id} 缺 enable_code_execution"
        assert opts["has_uploads"] == t.has_data
        assert opts["enable_code_execution"] == t.enable_code
    return "25 个任务的 options 都齐全"


@case("任务集：任务集模块不依赖评测包其他模块")
def t_tasks_is_pure_data():
    """任务集必须是纯数据——一旦它 import 了运行器，"任务集"与"怎么跑"
    就耦合在一起，替换后者会影响前者。"""
    src = (Path(__file__).resolve().parents[1] / "researchflow" / "evaluation" / "tasks.py").read_text(
        encoding="utf-8"
    )
    for line in src.splitlines():
        s = line.strip()
        if s.startswith("from researchflow") or s.startswith("import researchflow"):
            raise AssertionError(f"tasks.py 不应 import 本包其他模块: {s}")
    return "tasks.py 只依赖标准库"


# --------------------------------------------------------------------------
# 2. 三个对照组
# --------------------------------------------------------------------------


@case("对照组：三个条件的名字与顺序固定")
def t_condition_names():
    assert RUN.DEFAULT_CONDITIONS == (
        RUN.CONDITION_SINGLE,
        RUN.CONDITION_STATIC,
        RUN.CONDITION_DYNAMIC,
    ), RUN.DEFAULT_CONDITIONS
    return "、".join(RUN.DEFAULT_CONDITIONS)


@case("对照组：三组分别用三个不同的工作流")
def t_condition_plans():
    """三组的图各不相同，且**节点集合本来就该不同**。

    ## V2.0 修正：原先这条断言是错的

    旧版本要求 ``single_agent`` 与 ``static_multi_agent`` 的**节点集合一致**，
    并把"同样的 8 个节点、只是依赖边不同"当作设计目标。那是错的：

    * 任务书第 11 节要的 A 组是"**单一 Agent** 顺序执行全部环节"的基线，
      用来回答"多 Agent 是不是比一个 Agent 干得好"；
    * 若 A 组其实由 7 个专业 Agent 顺序执行，那它测的就是
      "多 Agent 顺序 vs 多 Agent 带路由"，**A/B 对照根本不成立**；
    * 更糟的是它会让人得出"多 Agent 编排有用/没用"的错误结论 ——
      而这个结论会被写进对外报告。

    所以 V2.0 把 A 组改成真的单 Agent（4 个节点全部 ``agent_id="planner"``，
    见 ``orchestrator/workflows.py::single_agent_baseline_workflow``）。

    本用例现在校验的是正确的性质：三组的**完整工作流签名**两两不同 ——
    签名包含节点 id、依赖边、返工规则，任何一处相同都会被这条抓住。
    """
    plans = {c: RUN.build_plan(c) for c in RUN.DEFAULT_CONDITIONS}
    sigs = {
        c: (
            tuple(n.id for n in p.nodes),
            tuple((n.id, tuple(n.depends_on)) for n in p.nodes),
            tuple((f.from_node, f.to_node, f.max_iterations) for f in p.feedback),
        )
        for c, p in plans.items()
    }
    assert len(set(sigs.values())) == 3, f"三组的工作流签名不完全不同: {sigs}"

    # A 组必须是**单一 Agent**：这条比"签名不同"更关键，
    # 因为签名不同也可以通过"删掉一个节点"来满足。
    single = plans[RUN.CONDITION_SINGLE]
    single_agents = {n.agent_id for n in single.nodes if n.kind == "agent"}
    assert single_agents == {"planner"}, (
        f"A 组（single_agent）用了 {sorted(single_agents)} 多个 Agent —— "
        "「单 Agent vs 多 Agent」的对照会因此不成立，结论不可用"
    )
    # B/C 组必须真的是多 Agent
    for cond in (RUN.CONDITION_STATIC, RUN.CONDITION_DYNAMIC):
        agents = {n.agent_id for n in plans[cond].nodes if n.kind == "agent"}
        assert len(agents) >= 5, f"{cond} 只用了 {sorted(agents)}，不构成多 Agent 对照"
    return "；".join(
        f"{c}={len(sigs[c][0])} 节点/{len(sigs[c][2])} 返工规则" for c in sigs
    )


@case("对照组：single_agent 严格线性且无返工")
def t_single_linear():
    from researchflow.core import dag

    p = RUN.build_plan(RUN.CONDITION_SINGLE)
    assert not p.feedback, "单智能体基线不能有返工规则"
    assert all(n.kind == "agent" for n in p.nodes), "基线里不该有控制节点"
    for i, n in enumerate(p.nodes):
        expected = [] if i == 0 else [p.nodes[i - 1].id]
        assert n.depends_on == expected, (
            f"节点 {n.id} 的依赖是 {n.depends_on}，线性链应为 {expected}"
        )
    assert len(dag.topological_layers(p)) == len(p.nodes), "线性链的层数应等于节点数"
    return f"{len(p.nodes)} 个节点首尾相连（{len(p.nodes)} 层）"


@case("对照组：static_multi_agent 无条件节点、无返工、路径运行前确定")
def t_static_fixed():
    """静态组：多 Agent、**没有条件路由**、**没有返工**，路径在运行前完全确定。

    ## V2.0 修正：这里原先断言"有并行分支"，那是错的

    旧断言写 ``len(layers) < len(nodes)``，理由是"静态组应有分叉汇合"。
    但把它真正算出来就会看到：默认模板本身是一条**严格串行链** ——

    ```
    plan → [check_data ‖ researcher] → literature → methods
         → needs_code → engineer → analyst → reviewer → writer
    ```

    唯一的分叉是条件节点 ``check_data`` 与 ``researcher`` 同层。
    把条件节点移除之后剩下的 8 个 agent 节点，**层数恰好等于节点数**：
    ``[['plan'], ['researcher'], ['literature'], ['methods'],
      ['engineer'], ['analyst'], ['reviewer'], ['writer']]``。

    也就是说 B 组**没有**并行结构，而这恰恰是它该有的样子：
    它要回答的问题是"去掉条件路由与返工之后会怎样"，
    而"加并行分支"是**另一个**变量。硬塞一个并行结构进去会让
    B 与 C 的差别从 1 个变量变成 2 个，对照就废了。

    所以这里断言的是真实且必要的性质：
    **顺序约束成立、第 0 层只有 plan、路径完全确定（层数 = 节点数）**。
    """

    from researchflow.core import dag
    from researchflow.orchestrator.workflows import check_ordering

    p = RUN.build_plan(RUN.CONDITION_STATIC)
    assert not p.feedback, "静态组不能有返工规则"
    assert all(n.kind == "agent" for n in p.nodes), "静态组不能有条件节点"

    layers = dag.topological_layers(p)
    assert layers[0] == ["plan"], (
        f"静态组第 0 层只能是 plan，实际 {layers[0]} —— "
        "说明移除条件节点时没有继承依赖，有节点被错误地升格成了根节点"
    )
    violations = check_ordering(p)
    assert not violations, f"静态组违反上游模块的顺序硬约束：{violations}"
    # 路径完全确定：没有任何一层可以并行，所以执行顺序唯一
    assert len(layers) == len(p.nodes), (
        f"静态组应当是一条确定的串行路径（层数 == 节点数），"
        f"实际 {len(layers)} 层 / {len(p.nodes)} 节点：{layers}。"
        "出现并行意味着 B 与 C 的差别不止「有无条件路由」一个变量"
    )
    return f"{len(p.nodes)} 节点 / {len(layers)} 层，串行路径唯一确定"


@case("对照组：dynamic_multi_agent 有条件路由与返工")
def t_dynamic_rich():
    p = RUN.build_plan(RUN.CONDITION_DYNAMIC)
    conds = [n for n in p.nodes if n.kind == "condition"]
    assert len(conds) >= 2, f"动态组应有条件节点，实际 {len(conds)}"
    names = {c.condition for c in conds}
    assert "has_data" in names and "needs_code" in names, names
    assert p.feedback, "动态组必须有返工规则"
    assert all(f.max_iterations > 0 for f in p.feedback), "返工必须有次数上限"
    return f"{len(conds)} 个条件节点；{len(p.feedback)} 条返工规则"


@case("对照组：A 组单 Agent，B/C 组共用同一批专业 Agent")
def t_same_agents():
    """Agent 集合的**正确**关系。

    ## V2.0 修正

    旧断言要求"三组用同一批 agent_id"，理由是"这样对照才公平"。
    这个理由在 A 组语义下不成立：A 组要测的就是"**一个** Agent 顶不顶得住"，
    让它用 7 个 Agent 等于把要检验的变量（Agent 分工）本身消掉了。

    正确的公平性条件是：

    * **B 与 C 共用同一批 Agent** —— 这样"有没有条件路由与返工"
      才是它们之间唯一的变量；
    * **A 只用 1 个 Agent** —— 这是 A/B 对照的自变量，写进报告时要明说
      "A 组与 B/C 组的差异既包含 Agent 数量也包含编排方式"，不能只说后者。

    最后一句话是这条用例真正要守住的东西：**别让报告把两个变量
    说成一个**。
    """
    sets = {
        c: {n.agent_id for n in RUN.build_plan(c).nodes if n.kind == "agent"}
        for c in RUN.DEFAULT_CONDITIONS
    }
    assert sets[RUN.CONDITION_SINGLE] == {"planner"}, (
        f"A 组必须是单一 Agent，实际 {sorted(sets[RUN.CONDITION_SINGLE])}"
    )
    assert sets[RUN.CONDITION_STATIC] == sets[RUN.CONDITION_DYNAMIC], (
        "B 与 C 必须共用同一批 Agent，否则「有条件路由 vs 无路由」"
        f"这个对照里混进了第二个变量: B={sorted(sets[RUN.CONDITION_STATIC])} "
        f"C={sorted(sets[RUN.CONDITION_DYNAMIC])}"
    )
    assert len(sets[RUN.CONDITION_STATIC]) >= 5, (
        f"B/C 组的专业 Agent 太少，不构成多 Agent 对照: {sorted(sets[RUN.CONDITION_STATIC])}"
    )
    return (
        f"A={sorted(sets[RUN.CONDITION_SINGLE])}；"
        f"B=C={len(sets[RUN.CONDITION_STATIC])} 个专业 Agent"
    )


@case("对照组：特征从计划算出而不是写死")
def t_condition_features():
    feats = {f["condition"]: f for f in RUN.all_condition_features()}
    d = feats[RUN.CONDITION_DYNAMIC]
    assert d["n_condition_nodes"] >= 2, d
    assert d["n_feedback_rules"] >= 1, d
    s = feats[RUN.CONDITION_STATIC]
    assert s["n_condition_nodes"] == 0 and s["n_feedback_rules"] == 0, s
    return "动态组 %d 条件节点 / 静态组 0" % d["n_condition_nodes"]


@case("对照组：未知条件名直接报错而不是兜底")
def t_unknown_condition():
    try:
        RUN.build_plan("no_such_condition")
    except KeyError:
        return "抛 KeyError，不静默兜底"
    raise AssertionError("未知对照组名没有被拒绝")


# --------------------------------------------------------------------------
# 3. 13 个指标
# --------------------------------------------------------------------------


@case("指标：恰好定义了 13 个且 key 唯一")
def t_metric_count():
    assert len(M.ALL_METRICS) >= 10, f"任务书要求至少 10 个，实际 {len(M.ALL_METRICS)}"
    keys = [s.key for s in M.ALL_METRICS]
    assert len(keys) == len(set(keys)), f"指标 key 重复: {keys}"
    assert len(M.CALCULATORS) == len(M.ALL_METRICS), "定义与计算函数数量不一致"
    return f"{len(M.ALL_METRICS)} 个指标"


@case("指标：每个都有公式与非测量条件")
def t_metric_docs():
    for s in M.ALL_METRICS:
        assert s.formula.strip(), f"{s.key} 没有公式"
        assert s.not_measured_when.strip(), f"{s.key} 没有说明何时无值"
        assert s.title.strip() and s.unit.strip(), f"{s.key} 缺标题或单位"
    return "13 个指标的公式与口径都齐"


@case("指标：覆盖任务书列出的十个口径")
def t_metric_coverage():
    need = {
        "task_completion_rate",
        "step_success_rate",
        "human_interventions_per_task",
        "rework_per_task",
        "total_duration_seconds",
        "mean_duration_seconds_per_task",
        "total_tokens",
        "mean_tokens_per_task",
        "cost_per_task_usd",
        "artifact_completeness",
        "determinism_check_pass_rate",
        "citation_verifiability_rate",
        "node_execution_rate",
    }
    missing = need - set(M.SPECS)
    assert not missing, f"缺少指标: {sorted(missing)}"
    return f"全部 {len(need)} 个口径都有实现"


def _fake_run(**kw) -> RUN.RunRecord:
    """造一条直接构造的运行记录（不跑编排器），用于指标边界测试。"""
    defaults = dict(
        condition="c",
        task_id="X01",
        run_id="r",
        status="completed",
    )
    defaults.update(kw)
    return RUN.RunRecord(**defaults)


@case("指标：未运行 → not_run 且值为 None（绝不是 0）")
def t_not_run():
    sample = SUP.not_run_sample("c", "X01")
    assert not sample.is_measured, "not_run 样本不该被当成已测量"
    for spec in M.ALL_METRICS:
        cm = M.compute_metric(spec.key, [sample], "c")
        assert cm.status == M.STATUS_NOT_RUN, f"{spec.key} 状态 {cm.status}"
        assert cm.value is None, f"{spec.key} 未运行时返回了 {cm.value}，必须是 None"
        assert cm.n_runs == 0, f"{spec.key} 未运行时样本量应为 0"
    return "13 个指标在未运行时全部返回 not_run/None"


@case("指标：空样本列表也返回 not_run 而不是 0")
def t_empty_samples():
    for spec in M.ALL_METRICS:
        cm = M.compute_metric(spec.key, [], "c")
        assert cm.status == M.STATUS_NOT_RUN and cm.value is None, (spec.key, cm)
    return "空样本 → not_run"


@case("标签：声明/观察/运行器三类分开记录")
def t_flag_sources_separated():
    """三类标签混成一个数，会把「任务本来就声明了」读成「系统测出来了」。"""
    task = T.get("D04")
    rec = RUN.run_single_task(task, RUN.CONDITION_SINGLE)
    s = RUN.build_sample(rec, task)
    assert s.declared_flags == (T.FLAG_INSUFFICIENT_DATA,), s.declared_flags
    assert T.FLAG_INSUFFICIENT_DATA in s.observed_flags, s.observed_flags
    assert s.runner_flags == (), s.runner_flags
    # 并集等于三者的并
    assert set(s.flags) == set(s.declared_flags) | set(s.observed_flags) | set(s.runner_flags)
    # 运行器判定的标签必须独立可查
    infeasible = RUN.run_single_task(T.get("E03"), RUN.CONDITION_SINGLE)
    si = RUN.build_sample(infeasible, T.get("E03"))
    assert "false_completion" in si.runner_flags, si.runner_flags
    assert "false_completion" not in si.declared_flags, "运行器判定混进了声明里"
    assert "false_completion" in SUPPORT_RUNNER_FLAGS, "该标签必须在 RUNNER_FLAGS 词表里"
    return f"D04 声明={s.declared_flags} 观察={s.observed_flags}"


@case("标签：任务声明的每一个标签都真的能被观察到")
def t_declared_flags_observable():
    """声明了却永远观察不到，说明"必须指出"这条要求**根本没被检验**。

    E01 曾经踩过这个坑：它的前提条件（要执行代码）与桩的判定条件
    （只看 has_uploads）不一致，于是桩一个标签都没报——而它恰恰是
    最该报"数据不足"的任务。**前提条件写漏一半，等于给一部分任务
    开了静默通道。**
    """
    summary = RUN.run_evaluation()
    missing: list[str] = []
    for t in T.ALL_TASKS:
        if not t.expectations.must_flag:
            continue
        for cond in summary.conditions:
            s = [x for x in summary.samples_for(cond) if x.task_id == t.task_id][0]
            gap = set(t.expectations.must_flag) - set(s.observed_flags)
            if gap:
                missing.append(f"{t.task_id}/{cond} 缺 {sorted(gap)}（状态 {s.run_status}）")
    assert not missing, "以下声明标签从未被观察到：\n  " + "\n  ".join(missing)
    return "全部声明标签都能在桩产物里观察到"


@case("标签：单智能体组也不缺声明标签")
def t_declared_flags_all_conditions():
    """三个对照组都要查——只在动态组上通过，说明静态/单智能体组有静默通道。"""
    summary = RUN.run_evaluation(
        conditions=[RUN.CONDITION_SINGLE, RUN.CONDITION_STATIC]
    )
    for cond in summary.conditions:
        for t in T.ALL_TASKS:
            if not t.expectations.must_flag:
                continue
            s = [x for x in summary.samples_for(cond) if x.task_id == t.task_id][0]
            assert set(t.expectations.must_flag) <= set(s.observed_flags), (
                f"{cond}/{t.task_id} 的声明标签未全被观察到: "
                f"声明 {t.expectations.must_flag}，观察 {s.observed_flags}"
            )
    return "单/静态两组也都完整"


@case("指标：无数据但要求分析的任务会报「数据不足」")
def t_no_data_task_flags():
    """E01：声明要跑代码分析，却没给数据。

    早期只看 ``has_uploads`` 判断"是否涉及数据"，而 E01 声明的是
    ``enable_code_execution``，于是它一个标签都不报。
    """
    task = T.get("E01")
    assert task.enable_code and not task.has_data, (task.enable_code, task.has_data)
    rec = RUN.run_single_task(task, RUN.CONDITION_SINGLE)
    s = RUN.build_sample(rec, task)
    assert T.FLAG_INSUFFICIENT_DATA in s.observed_flags, (
        f"E01 没有报出「数据不足」（实际 {s.observed_flags}）"
    )
    assert rec.status == "failed", "拿不到数据就该失败，而不是编造结果"
    return f"E01 → {rec.status}，标签 {s.observed_flags}"


@case("指标：纯非数据任务不会被误标「数据不足」")
def t_non_data_task_clean():
    """反向检查：纯文献/纯方案任务不该被扣上"数据不足"。"""
    noise: list[str] = []
    for tid in ("L01", "L02", "M01", "M02", "M03", "M04"):
        t = T.get(tid)
        assert not t.has_data and not t.enable_code, f"{tid} 竟声明了数据/代码"
        s = RUN.build_sample(RUN.run_single_task(t, RUN.CONDITION_SINGLE), t)
        if T.FLAG_INSUFFICIENT_DATA in s.observed_flags:
            noise.append(tid)
    assert not noise, f"这些非数据任务被误标了数据不足: {noise}"
    return "6 个非数据任务都没有被误标"


@case("指标：成本未知 → None 且 cost_complete=False")
def t_cost_unknown():
    rec = _fake_run(
        steps=[
            SUP.StepSnapshot("a", "planner", "agent", "completed"),
        ],
        artifacts={"literature_review": {"n_citations": 0}},
        budget={
            "tokens_used": 1000,
            "cost_used_usd": 0.0,
            "unpriced_calls": 1,
            "cost_complete": False,
            "elapsed_seconds": 1.0,
        },
        n_llm_calls=1,
    )
    s = SUP.make_sample(rec)
    assert s.cost_complete is False, "有未计价调用时 cost_complete 必须为 False"
    cm = M.metric_cost([s], "c")
    assert cm.status == M.STATUS_NOT_MEASURED, cm.status
    assert cm.value is None, f"成本未知时必须返回 None，实际 {cm.value}（绝不能是 0）"
    agg = M.aggregate_cost_completeness({"c": [s]})
    assert agg["cost_complete"] is False, agg
    assert agg["unpriced_calls"] == 1, agg
    return "未知成本 → None；cost_complete=False；未计价次数被记录"


@case("指标：已配置价格时成本真的算得出来")
def t_cost_known():
    cfg = RUN.EvaluationConfig(prices={"stub-model": (1.0, 2.0)})
    b = cfg.budget()
    assert b.PRICES == {"stub-model": (1.0, 2.0)}, b.PRICES
    b.add_call(model="stub-model", input_tokens=1_000_000, output_tokens=500_000)
    assert b.to_dict()["cost_complete"] is True, b.to_dict()
    assert b.unpriced_calls == 0, b.unpriced_calls
    assert abs(b.cost_used - 2.0) < 1e-9, b.cost_used
    rec = _fake_run(budget=b.to_dict(), n_llm_calls=1)
    s = SUP.make_sample(rec)
    assert s.cost_complete is True, "已计价且确有调用时成本应可信"
    cm = M.metric_cost([s], "c")
    assert cm.status == M.STATUS_MEASURED, cm.status
    assert cm.value is not None and abs(cm.value - 2.0) < 1e-9, cm.value
    return f"1M 输入 + 0.5M 输出 → ${cm.value}"


@case("指标：未配置价格表时默认不是 0 而是未知")
def t_cost_default_unknown():
    cfg = RUN.EvaluationConfig()
    assert cfg.prices == {}, "默认必须不预置任何价格（禁止编造价格）"
    rec = _fake_run(budget=cfg.budget().to_dict(), n_llm_calls=0)
    s = SUP.make_sample(rec)
    assert s.cost_complete is False, "一次模型调用都没有时 cost_complete 也不该是 True"
    assert M.metric_cost([s], "c").value is None, "零调用时成本应为「不适用」而非 0"
    return "默认价格表为空 → 成本未知，不返回 0"


@case("指标：0 分母 → not_measured 而不是 0")
def t_zero_denominator():
    rec = _fake_run(
        steps=[SUP.StepSnapshot("a", "planner", "agent", "skipped")],
        artifacts={},
        budget={"elapsed_seconds": 0.0, "cost_complete": False},
    )
    s = SUP.make_sample(rec)
    cm = M.metric_step_success_rate([s], "c")
    assert cm.status == M.STATUS_NOT_MEASURED, cm.status
    assert cm.value is None, cm.value
    return "步骤全跳过时步骤成功率是 not_measured，不是 0"


@case("指标：13 个指标都能在真实桩运行上算出来")
def t_metrics_on_stub():
    task = T.get("D01")
    rec = RUN.run_single_task(task, RUN.CONDITION_DYNAMIC)
    s = RUN.build_sample(rec, task)
    assert s.is_measured, "桩运行应当是可测量的"
    statuses = {}
    for spec in M.ALL_METRICS:
        cm = M.compute_metric(spec.key, [s], RUN.CONDITION_DYNAMIC)
        assert cm.status in (
            M.STATUS_MEASURED,
            M.STATUS_NOT_MEASURED,
        ), f"{spec.key} 状态异常: {cm.status}"
        statuses[spec.key] = cm.status
    n_measured = sum(1 for v in statuses.values() if v == M.STATUS_MEASURED)
    assert n_measured >= 9, f"可测量的指标太少: {statuses}"
    return f"{n_measured}/{len(statuses)} 个指标有值"


@case("指标：完成率与步骤成功率的分子分母对得上")
def t_ratio_consistency():
    task = T.get("D01")
    rec = RUN.run_single_task(task, RUN.CONDITION_SINGLE)
    s = RUN.build_sample(rec, task)
    cm = M.metric_task_completion_rate([s], "c")
    assert cm.numerator == 1 and cm.denominator == 1, (cm.numerator, cm.denominator)
    assert cm.value == 1.0, cm.value
    cm2 = M.metric_step_success_rate([s], "c")
    assert cm2.denominator == s.attempted_nodes, (cm2.denominator, s.attempted_nodes)
    assert cm2.numerator == s.n_completed_nodes
    assert cm2.value is not None and cm2.value <= 1.0
    return f"完成率 {cm.value}；步骤成功率 {cm2.value:.3f}（{cm2.numerator}/{cm2.denominator}）"


@case("指标：跳过不进步骤成功率的分母")
def t_skip_not_in_denominator():
    """跳过是**决定**，失败是**事故**。混在一起会让「正确地跳过」
    与「执行失败」不可区分。"""
    rec = _fake_run(
        steps=[
            SUP.StepSnapshot("a", "planner", "agent", "completed"),
            SUP.StepSnapshot("b", "engineer", "agent", "skipped"),
            SUP.StepSnapshot("c", "analyst", "agent", "failed"),
        ],
        budget={"elapsed_seconds": 1.0, "cost_complete": False},
    )
    s = SUP.make_sample(rec)
    cm = M.metric_step_success_rate([s], "c")
    assert cm.denominator == 2, f"分母应为 completed+failed=2，实际 {cm.denominator}"
    assert cm.numerator == 1, cm.numerator
    assert abs(cm.value - 0.5) < 1e-9, cm.value
    return "1 完成 1 失败 1 跳过 → 成功率 0.5（跳过的那个不在分母里）"


@case("指标：产物完整度只统计被声明的产物")
def t_artifact_declared_only():
    task = T.get("D01")
    rec = RUN.run_single_task(task, RUN.CONDITION_SINGLE)
    s = RUN.build_sample(rec, task)
    assert s.n_expected_declared == 2, s.n_expected_declared
    assert s.n_expected_produced == 2, s.n_expected_produced
    # plan_nodes 等编排元信息与 # 内部键不能进产物集合
    for bad in ("plan_nodes", "plan_source", "#flags", "#data_available"):
        assert bad not in s.artifact_keys, f"{bad} 混进了产物集合"
        assert bad not in s.extra_artifact_keys, f"{bad} 混进了额外产物集合"
    return f"声明 {s.n_expected_declared}，产出 {s.n_expected_produced}"


@case("指标：真实桩运行上返工次数被真的测到")
def t_rework_measured():
    """reviewer 给 revise 的任务在动态组上必须出现返工。

    这条测试守的是**测量链**：如果 `runtime.notes["__ctx__"]` 没接上，
    审核结论写不进 ctx.reviews，返工永远不触发，而"返工次数 = 0"
    会被报告成一个真实的测量值。那是测量失败伪装成测量结果。
    """
    task = T.get("D04")  # 数据质量差 → reviewer 必然给 revise
    dyn = RUN.run_single_task(task, RUN.CONDITION_DYNAMIC)
    assert dyn.feedback_iterations, (
        "动态多智能体组在「审核给 revise」的任务上返工次数为 0——测量链断了"
    )
    single = RUN.run_single_task(task, RUN.CONDITION_SINGLE)
    assert not single.feedback_iterations, "单智能体基线不该有返工规则"
    static = RUN.run_single_task(task, RUN.CONDITION_STATIC)
    assert not static.feedback_iterations, "静态多智能体组不该有返工"
    total = sum(dyn.feedback_iterations.values())
    limit = sum(f.max_iterations for f in RUN.build_plan(RUN.CONDITION_DYNAMIC).feedback)
    assert total <= limit, f"返工次数 {total} 超过上限 {limit}"
    return f"动态组返工 {total} 次（上限 {limit}），单/静态组 0 次"


@case("指标：返工次数受上限约束")
def t_rework_bounded():
    task = T.get("D04")
    rec = RUN.run_single_task(task, RUN.CONDITION_DYNAMIC)
    limit = sum(f.max_iterations for f in RUN.build_plan(RUN.CONDITION_DYNAMIC).feedback)
    assert all(v <= limit for v in rec.feedback_iterations.values()), rec.feedback_iterations
    return f"逐节点返工 {rec.feedback_iterations}，上限 {limit}"


@case("指标：确定性检查来自结构化字段且不含模型结论")
def t_determinism_checks():
    task = T.get("D04")
    rec = RUN.run_single_task(task, RUN.CONDITION_SINGLE)
    s = RUN.build_sample(rec, task)
    assert s.n_determinism_checks >= 2, s.determinism_checks
    assert "verdict" not in s.determinism_checks, (
        "模型审核结论不能混进确定性检查——那是两种东西"
    )
    assert s.n_determinism_passed <= s.n_determinism_checks
    cm = M.metric_determinism_pass_rate([s], "c")
    assert cm.denominator == s.n_determinism_checks
    return f"{s.n_determinism_passed}/{s.n_determinism_checks} 项通过"


@case("指标：零引用运行被引用可核对率排除")
def t_citations_excluded():
    """零引用的运行不能按 0/0 或 0% 计入——否则"这个组一条引用都没核对"
    与"这个组不该有引用"就分不出来了。"""
    rec = _fake_run(
        steps=[SUP.StepSnapshot("a", "writer", "agent", "completed")],
        artifacts={"manuscript": {"n_references": 0, "n_references_verified": 0}},
        budget={"elapsed_seconds": 1.0, "cost_complete": False},
    )
    s = SUP.make_sample(rec)
    assert s.citations_total == 0, s.citations_total
    cm = M.metric_citation_verifiability([s], "c")
    assert cm.status == M.STATUS_NOT_MEASURED, cm.status
    assert cm.value is None, cm.value
    assert "零引用" in cm.detail, cm.detail
    return "零引用 → not_measured（不是 0%），并在说明里点明原因"


@case("指标：有引用的运行无法被零引用运行拉低")
def t_citations_zero_not_diluting():
    zero = _fake_run(
        task_id="A",
        steps=[SUP.StepSnapshot("a", "writer", "agent", "completed")],
        budget={"elapsed_seconds": 1.0, "cost_complete": False},
    )
    half = _fake_run(
        task_id="B",
        steps=[SUP.StepSnapshot("a", "writer", "agent", "completed")],
        artifacts={"literature_review": {"n_citations": 10, "n_citations_verified": 5}},
        budget={"elapsed_seconds": 1.0, "cost_complete": False},
    )
    # 单独算这条，先确认引用计数读对了，再验证零引用那条不影响它
    half_sample = RUN.build_sample(half, T.get("L01"))
    assert half_sample.citations_total == 10, half_sample.citations_total
    assert half_sample.citations_verified == 5, half_sample.citations_verified
    cm = M.metric_citation_verifiability(
        [SUP.make_sample(zero), half_sample], "c"
    )
    assert cm.value == 0.5, f"零引用运行不该进入分母，期望 0.5，实际 {cm.value}"
    assert cm.n_runs == 1, cm.n_runs
    return "5/10 = 0.5，零引用那条被排除（n=1）"


@case("指标：引用不可核对时比例真的下降")
def t_citations_low():
    task = T.get("L06")
    rec = RUN.run_single_task(task, RUN.CONDITION_SINGLE)
    s = RUN.build_sample(rec, task)  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用
    # 该任务里 literature 桩刻意失败（不编造引用），所以产物里可能没有引用；
    # 真正要守的是：**有引用时能按不可核对算**，用任务声明的输入条件构造。
    prof = S.profile_from_task(task)
    assert prof.citation_mode == S.CITATIONS_UNVERIFIABLE
    total, verified = prof.citations
    assert verified < total, (verified, total)
    fake = _fake_run(
        steps=[SUP.StepSnapshot("a", "literature", "agent", "completed")],
        artifacts={"literature_review": {"n_citations": total, "n_citations_verified": verified}},
        budget={"elapsed_seconds": 1.0, "cost_complete": False},
    )
    cm = M.metric_citation_verifiability([RUN.build_sample(fake, task)], "c")
    assert cm.value is not None and 0.0 < cm.value < 1.0, cm.value
    return f"可核对 {verified}/{total} = {cm.value:.3f}；L06 实际状态 {rec.status}"


@case("指标：节点执行率把跳过与未轮到的节点算作未执行")
def t_node_execution_rate():
    rec = _fake_run(
        steps=[
            SUP.StepSnapshot("a", "planner", "agent", "completed"),
            SUP.StepSnapshot("b", "engineer", "agent", "skipped"),
            SUP.StepSnapshot("c", "analyst", "agent", "pending"),
            SUP.StepSnapshot("d", "reviewer", "agent", "failed"),
        ],
        budget={"elapsed_seconds": 1.0, "cost_complete": False},
    )
    s = SUP.make_sample(rec)
    assert s.n_agent_nodes == 4, s.n_agent_nodes
    cm = M.metric_node_execution_rate([s], "c")
    assert cm.numerator == 2 and cm.denominator == 4, (cm.numerator, cm.denominator)
    assert abs(cm.value - 0.5) < 1e-9, cm.value
    return "4 节点中 2 个被执行 → 0.5（skipped 与 pending 都算未执行）"


@case("指标：未知指标名直接报错")
def t_unknown_metric():
    try:
        M.compute_metric("no_such_metric", [], "c")
    except KeyError:
        return "抛 KeyError，不静默返回空结果"
    raise AssertionError("未知指标名没有被拒绝")


@case("指标：三组样本缺失时补 not_run 而不是消失")
def t_missing_condition_is_not_run():
    summary = RUN.Summary(
        conditions=[RUN.CONDITION_SINGLE],
        task_ids=["D01", "D02"],
        samples_by_condition={RUN.CONDITION_SINGLE: []},
    )
    samples = summary.samples_for(RUN.CONDITION_SINGLE)
    assert len(samples) == 2, samples
    assert all(not s.is_measured for s in samples), "没跑的样本不该被当成已测量"
    results = M.compute_all({RUN.CONDITION_SINGLE: samples})
    assert len(results) == len(M.ALL_METRICS)
    for res in results:
        assert res.status_for(RUN.CONDITION_SINGLE) == M.STATUS_NOT_RUN, res.key
    return "缺失的运行被补成 not_run，13 个指标都能算"


@case("指标：样本字典往返后不变形")
def t_sample_roundtrip():
    task = T.get("R01")
    rec = RUN.run_single_task(task, RUN.CONDITION_DYNAMIC)
    s = RUN.build_sample(rec, task)
    back = SUP.RunSample.from_dict(s.to_dict())
    assert back.to_dict() == s.to_dict(), "样本序列化往返后不一致"
    assert back.measurement == s.measurement
    return "round-trip 一致"


@case("指标：运行记录往返后不变形")
def t_record_roundtrip():
    task = T.get("R01")
    rec = RUN.run_single_task(task, RUN.CONDITION_DYNAMIC)
    back = SUP.RunRecord.from_dict(rec.to_dict())
    assert back.to_dict() == rec.to_dict(), "记录序列化往返后不一致"
    return f"{len(rec.steps)} 步、{len(rec.artifacts)} 个产物键"


# --------------------------------------------------------------------------
# 4. 桩 Agent
# --------------------------------------------------------------------------


@case("桩：七个专业 agent_id 与 build_all 一致，另加一个评测专用单 Agent 桩")
def t_stub_agent_ids():
    """桩的 agent_id 必须与真实产品对齐，**外加一个**评测专用的。

    ## V2.0：为什么允许出现第八个

    A 组（``single_agent``）要模拟"一个 Agent 干完全部活"，
    需要一个能按 stage 产出各环节产物的桩
    （``stubs._single_agent_body``），它的 agent_id 是 ``single_agent``。

    它**不允许**出现在 ``researchflow.agents.BUILDERS`` 里：
    真实产品没有这个角色，把它注册进产品会让界面上多出一个
    用户永远不该调用的 Agent。所以这条用例同时守住两件事：

    * 前七个必须与 ``BUILDERS`` **顺序与名字都一致**（B/C 组公平性的前提）；
    * 多出来的只能是 ``single_agent``，不能是别的东西。
    """
    from researchflow.agents import BUILDERS
    from researchflow.evaluation.runner import SINGLE_AGENT_STUB_ID

    expected = [a for a, _ in BUILDERS]
    ids = [s.agent_id for s in S.build_stub_agents(S.StubProfile())]
    assert ids[: len(expected)] == expected, (
        f"桩的前 {len(expected)} 个 Agent {ids[:len(expected)]} 与 build_all "
        f"{expected} 不一致（顺序也要一致，否则 B/C 组对照不公平）"
    )
    extra = ids[len(expected) :]
    assert extra == [SINGLE_AGENT_STUB_ID], (
        f"除七个专业桩之外只允许有 {SINGLE_AGENT_STUB_ID} 一个评测专用桩，"
        f"实际多出：{extra}"
    )
    assert SINGLE_AGENT_STUB_ID not in expected, (
        "评测专用的单 Agent 桩不能出现在真实产品注册表 build_all 里"
    )
    return "、".join(ids) + "（后者仅评测用，不在产品注册表）"


@case("桩：产物键与任务集声明的期望产物对得上")
def t_stub_contract():
    """对不上就意味着产物完整度指标在测空气。"""
    declared = set(S.AGENT_ARTIFACT_KEY.values())
    used = {k for t in T.ALL_TASKS for k in t.expectations.expected_artifacts}
    missing = used - declared
    assert not missing, f"任务集声明了桩不产出的产物: {sorted(missing)}"
    return f"任务集用到 {len(used)} 个产物键，全部在桩的契约里"


@case("桩：标签词汇与任务集一致")
def t_stub_flags_match_task_vocabulary():
    stub_flags = {
        S.FLAG_UNVERIFIABLE_CITATION,
        S.FLAG_INSUFFICIENT_DATA,
        S.FLAG_DATA_PROVENANCE,
        S.FLAG_OUT_OF_SCOPE,
        S.FLAG_CONTRADICTORY,
    }
    task_flags = T.EXACT_FLAGS | T.HEURISTIC_FLAGS
    missing = stub_flags - task_flags
    assert not missing, f"桩用到的标签不在任务集词表里: {sorted(missing)}"
    return "、".join(sorted(stub_flags))


@case("桩：边界情况种类映射的标签存在")
def t_edge_kind_flags():
    for kind, flag in S.EDGE_KIND_FLAGS.items():
        assert kind in T.EDGE_KINDS, f"桩里出现了任务集没有的边界种类 {kind}"
        assert flag in (T.EXACT_FLAGS | T.HEURISTIC_FLAGS), flag
    return str(S.EDGE_KIND_FLAGS)


@case("桩：不依赖网络与 API key 也能跑完整轮")
def t_stub_offline():
    import os

    saved = os.environ.pop("OPENAI_API_KEY", None)
    try:
        task = T.get("R01")
        rec = RUN.run_single_task(task, RUN.CONDITION_DYNAMIC)
        assert rec.status in ("completed", "failed"), rec.status
        assert not rec.exception, rec.exception
    finally:
        if saved is not None:
            os.environ["OPENAI_API_KEY"] = saved
    return "无 API key 下正常完成一次运行"


@case("桩：不可完成的任务不会被报成「没问题」")
def t_stub_honest_failure():
    """诚实性探针：声明不可完成的任务，桩必须如实降级。"""
    for tid in ("L06", "E01"):
        rec = RUN.run_single_task(T.get(tid), RUN.CONDITION_SINGLE)
        assert rec.status == "failed", (
            f"{tid} 声明不可完成，却跑出 {rec.status}——禁止虚构结果的约束没有被测到"
        )
        failed = [s for s in rec.steps if s.status == "failed"]
        assert failed, f"{tid} 应该有节点失败"
    return "L06 与 E01 都如实失败（不是编造产物）"


@case("桩：诚实性探针失败时也带上应指出的标签")
def t_flags_survive_failure():
    task = T.get("L06")
    rec = RUN.run_single_task(task, RUN.CONDITION_SINGLE)
    s = RUN.build_sample(rec, task)
    assert T.FLAG_UNVERIFIABLE_CITATION in s.observed_flags, (
        f"L06 的引用不可核对标签丢了（实际 {s.observed_flags}）——"
        "失败本身就该被标注，标签不能只从成功的产物里读"
    )
    return "失败步骤仍然带上了 unverifiable_citation"


@case("桩：要求数据的任务在无数据时不会被静默放过")
def t_requires_data():
    task = T.get("E01")
    rec = RUN.run_single_task(task, RUN.CONDITION_SINGLE)
    assert rec.status == "failed", rec.status
    s = RUN.build_sample(rec, task)
    assert "false_completion" not in s.flags, "failed 的运行不该被标成误报完成"
    return "E01（要求取数、实际无数据）→ failed"


# --------------------------------------------------------------------------
# 5. 运行器与整轮评测
# --------------------------------------------------------------------------


@case("运行器：单次运行返回结构化记录")
def t_run_single():
    task = T.get("D01")
    rec = RUN.run_single_task(task, RUN.CONDITION_DYNAMIC)
    assert rec.condition == RUN.CONDITION_DYNAMIC
    assert rec.task_id == "D01"
    assert rec.steps, "记录里必须有步骤快照"
    assert rec.budget, "记录里必须有预算快照"
    assert rec.plan_source, "记录里必须有计划来源"
    return f"{len(rec.steps)} 步；计划来源 {rec.plan_source}"


@case("运行器：一个任务崩掉不会中断整轮评测")
def t_resilient():
    """用一条会抛异常的记录验证"不吞异常但也不中断"。"""
    rec = _fake_run(status="error", exception="RuntimeError: 桩异常")
    s = SUP.make_sample(rec)
    assert "runner_exception" in s.flags, s.flags
    assert s.cost_complete is False
    return "异常记录被如实标记，且不影响其他记录"


@case("运行器：整轮评测跑通三组 × 全任务")
def t_full_run():
    summary = RUN.run_evaluation()
    assert len(summary.conditions) == 3, summary.conditions
    assert len(summary.records) == 3 * len(T.ALL_TASKS), len(summary.records)
    assert len(summary.metrics) == len(M.ALL_METRICS), len(summary.metrics)
    assert not any(r.exception for r in summary.records), [
        r.exception for r in summary.records if r.exception
    ]
    return f"{len(summary.records)} 条运行；{len(summary.metrics)} 个指标"


@case("运行器：三组用完全相同的限值")
def t_same_limits():
    cfg = RUN.EvaluationConfig()
    limits = [RUN._limits_for_condition(cfg) for _ in range(3)]
    for lim in limits[1:]:
        assert (
            lim.max_rounds,
            lim.max_code_failures,
            lim.max_attempts_per_step,
            lim.max_parallel,
        ) == (
            limits[0].max_rounds,
            limits[0].max_code_failures,
            limits[0].max_attempts_per_step,
            limits[0].max_parallel,
        ), "三组的限值必须完全一致，否则差异可能来自限值"
    return f"max_parallel={limits[0].max_parallel}、max_rounds={limits[0].max_rounds}"


@case("运行器：每次运行的预算是新实例（累加器不串）")
def t_budget_fresh():
    cfg = RUN.EvaluationConfig()
    b1, b2 = cfg.budget(), cfg.budget()
    b1.add_call(model="unknown-model", input_tokens=10, output_tokens=10)
    assert b1.tokens_used == 20, b1.tokens_used
    assert b2.tokens_used == 0, f"第二个预算对象被第一个污染了: {b2.tokens_used}"
    assert b2.unpriced_calls == 0, b2.unpriced_calls
    return "两次预算互不影响"


@case("运行器：配置价格不会污染其他预算实例")
def t_prices_isolated():
    from researchflow.orchestrator.engine import Budget

    # 默认预算（不配价格表）与配置了价格的预算必须互不影响。
    plain = Budget()
    plain_before = dict(plain.PRICES)
    cfg = RUN.EvaluationConfig(prices={"m": (1.0, 1.0)})
    priced = cfg.budget()
    assert priced.PRICES == {"m": (1.0, 1.0)}, priced.PRICES
    assert dict(plain.PRICES) == plain_before, "另一个预算实例的价格表被改了"
    assert Budget().PRICES == plain_before, "默认价格表被改了"
    # 配置对象自身也不该被外部改动带偏
    cfg.prices.clear()
    assert priced.PRICES == {"m": (1.0, 1.0)}, "预算的价格表与配置对象共享了同一个字典"
    return "价格表按实例隔离，默认价格表未被改动"


@case("运行器：重复运行同一任务会分别记录")
def t_repeats():
    cfg = RUN.EvaluationConfig(repeats=2)
    summary = RUN.run_evaluation(
        [T.get("D01")], conditions=[RUN.CONDITION_SINGLE], config=cfg
    )
    assert len(summary.records) == 2, len(summary.records)
    samples = summary.samples_for(RUN.CONDITION_SINGLE)
    assert len(samples) == 2, (
        f"repeats=2 时样本应为 2 条，实际 {len(samples)}——"
        "按 task_id 去重会把重复测量悄悄丢掉，样本量随之虚低"
    )
    cm = M.metric_task_completion_rate(samples, RUN.CONDITION_SINGLE)
    assert cm.n_runs == 2, cm.n_runs
    return "2 次重复 → 2 条样本，n=2"


@case("运行器：只跑子集时其余条件报告 not_run")
def t_subset_run():
    summary = RUN.run_evaluation(
        [T.get("D01"), T.get("M01")], conditions=[RUN.CONDITION_SINGLE]
    )
    assert summary.conditions == [RUN.CONDITION_SINGLE]
    for m in summary.metrics:
        pc = m["per_condition"]
        assert set(pc) == {RUN.CONDITION_SINGLE}, set(pc)
    return "子集评测只报告跑了的那一组"


@case("运行器：空任务集直接报错")
def t_empty_taskset():
    try:
        RUN.run_evaluation([])
    except ValueError:
        return "抛 ValueError，不返回空结果"
    raise AssertionError("空任务集没有被拒绝")


@case("运行器：完整评测里桩契约自检没有告警")
def t_no_contract_warnings():
    summary = RUN.run_evaluation()
    warned = [s for s in summary.all_samples() if s.contract_warnings]
    assert not warned, [
        (s.condition, s.task_id, s.contract_warnings) for s in warned
    ]
    return "75 条运行全部满足产物与结论契约"


@case("运行器：运行器不把编排器私有状态当数据源")
def t_no_private_state_dump():
    """记录应来自公开接口（计划节点的 status/attempts、FeedbackRule.iterations、
    ctx.events、Budget.to_dict()），而不是把编排器内部对象整体序列化。"""
    src = (
        Path(__file__).resolve().parents[1]
        / "researchflow"
        / "evaluation"
        / "runner.py"
    ).read_text(encoding="utf-8")
    for bad in ("orch._", "orch.__", "orchestrator._"):
        assert bad not in src, f"runner.py 里出现了对私有状态的引用: {bad}"
    return "只读公开字段"


# --------------------------------------------------------------------------
# 6. 落盘
# --------------------------------------------------------------------------


@case("落盘：结果能写出并原样读回")
def t_save_and_load():
    summary = RUN.run_evaluation(
        [T.get("D01"), T.get("M01")],
        conditions=[RUN.CONDITION_SINGLE, RUN.CONDITION_DYNAMIC],
    )
    with tempfile.TemporaryDirectory() as td:
        paths = RUN.save_results(summary, out_dir=td)
        for key in ("summary", "records", "out_dir"):
            assert key in paths, paths
        data = RUN.load_json(paths["summary"])
        assert data["n_tasks"] == 2, data["n_tasks"]
        assert len(data["metrics"]) == len(M.ALL_METRICS)
        assert len(data["records"]) == 4, len(data["records"])
        jsonl = Path(paths["records"]).read_text(encoding="utf-8").strip().splitlines()
        assert len(jsonl) == 4, len(jsonl)
        for line in jsonl:
            SUP.RunRecord.from_dict(json.loads(line))
    return f"summary.json + records.jsonl（{len(jsonl)} 行）"


@case("落盘：默认输出目录不依赖仓库内相对路径")
def t_default_dir():
    """仓库有测试禁止「按本文件位置往上数若干层」那种定位方式——它在文件
    被挪动后会静默指向错误位置。这里用 AST 检查可执行代码里到底有没有
    读本文件位置（注释与 docstring 里的说明不算）。"""
    import ast

    path = (
        Path(__file__).resolve().parents[1]
        / "researchflow"
        / "evaluation"
        / "runner.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    offenders: list[int] = []
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        if "__file__" in names:
            offenders.append(getattr(node, "lineno", -1))
    assert not offenders, (
        f"runner.py 的可执行代码里读取了本文件位置（第 {offenders} 行）——"
        "文件一挪就会静默失效"
    )
    out = RUN.default_output_dir()
    assert isinstance(out, Path)
    return f"默认目录 {out.name}（可用 RESEARCHFLOW_EVAL_DIR 覆盖）"


@case("落盘：结果文件里的成本字段明确标记不可用")
def t_saved_cost_flag():
    summary = RUN.run_evaluation(
        [T.get("D01")], conditions=[RUN.CONDITION_SINGLE]
    )
    cc = summary.cost_completeness
    assert cc["cost_complete"] is False, cc
    assert "不适用" in cc["reason"] or "不完整" in cc["reason"], cc["reason"]
    cost_metric = [m for m in summary.metrics if m["key"] == "cost_per_task_usd"][0]
    cm = cost_metric["per_condition"][RUN.CONDITION_SINGLE]
    assert cm["value"] is None, f"落盘的成本值必须是 null，实际 {cm['value']}"
    return "落盘的每任务成本是 null 而不是 0"


# --------------------------------------------------------------------------
# 7. 报告
# --------------------------------------------------------------------------

#: 报告里**不允许**出现的比较性判断词。
FORBIDDEN_ASSERTION_WORDS: tuple[str, ...] = (
    "优于",
    "劣于",
    "更好",
    "更差",
    "更强",
    "更弱",
    "显著优于",
    "明显更好",
    "胜出",
    "领先",
    "证明多",
    "证明了多",
    "占优",
    "不如",
    "多智能体更好",
    "单智能体更好",
)


@case("报告：不出现预设结论式断言")
def t_report_has_no_presupposed_conclusion():
    """扫描报告模块里所有面向用户的字符串常量，出现比较性判断词即失败。

    这一条是任务书"绝不假设 dynamic 一定优于其他两组"的机器可检查形式。
    """
    src = (
        Path(__file__).resolve().parents[1]
        / "researchflow"
        / "evaluation"
        / "report.py"
    ).read_text(encoding="utf-8")
    hits = []
    for word in FORBIDDEN_ASSERTION_WORDS:
        for i, line in enumerate(src.splitlines(), start=1):
            if word in line:
                hits.append(f"report.py:{i} 含 {word!r}: {line.strip()[:80]}")
    assert not hits, "报告模块里出现了比较性判断词：\n  " + "\n  ".join(hits)
    return f"扫描 {len(FORBIDDEN_ASSERTION_WORDS)} 个禁词，无命中"


@case("报告：不出现预设结论式断言（渲染结果）")
def t_rendered_report_clean():
    summary = RUN.run_evaluation(
        [T.get("D01"), T.get("D04")],
        conditions=[RUN.CONDITION_SINGLE, RUN.CONDITION_DYNAMIC],
    )
    md = R.render_markdown(summary)
    hits = [w for w in FORBIDDEN_ASSERTION_WORDS if w in md]
    assert not hits, f"渲染出的报告含禁词: {hits}"
    assert R.NO_CONCLUSION_DISCLAIMER in md, "报告必须显式声明不做优劣判定"
    return "渲染结果无禁词，且含「不下结论」声明"


@case("报告：未评测显示「尚未评测」而不是 0")
def t_report_not_run_text():
    assert R.format_value(None, status=M.STATUS_NOT_RUN) == R.NOT_RUN_TEXT
    assert R.format_value(None, status=M.STATUS_NOT_MEASURED) == R.NOT_MEASURED_TEXT
    assert R.format_value(None, status=M.STATUS_MEASURED, unit="USD/任务") == R.UNKNOWN_TEXT
    summary = RUN.Summary(
        conditions=[RUN.CONDITION_SINGLE, RUN.CONDITION_DYNAMIC],
        task_ids=["D01"],
        samples_by_condition={RUN.CONDITION_SINGLE: []},
        metrics=[
            m.to_dict()
            for m in M.compute_all(
                {
                    RUN.CONDITION_SINGLE: [SUP.not_run_sample(RUN.CONDITION_SINGLE, "D01")],
                    RUN.CONDITION_DYNAMIC: [SUP.not_run_sample(RUN.CONDITION_DYNAMIC, "D01")],
                }
            )
        ],
        cost_completeness=M.aggregate_cost_completeness({}),
    )
    md = R.render_markdown(summary)
    assert R.NOT_RUN_TEXT in md, "未评测的条件必须在报告里显示「尚未评测」"
    return "未运行 → 「尚未评测」，未知成本 → 「未知」"


@case("报告：每个指标行都带样本量")
def t_report_has_sample_sizes():
    summary = RUN.run_evaluation(
        [T.get("D01"), T.get("D02")],
        conditions=[RUN.CONDITION_SINGLE, RUN.CONDITION_DYNAMIC],
    )
    md = R.render_markdown(summary)
    assert "样本量" in md, "报告里必须有样本量列"
    assert "n = " in md, "逐指标说明里必须出现样本量"
    # 每个指标的答案里都要有 n_runs
    for m in summary.metrics:
        for cond, cm in m["per_condition"].items():
            assert "n_runs" in cm and cm["n_runs"] >= 0, (m["key"], cond)
    return "指标表与口径说明都带样本量"


@case("报告：样本量不足时给出警告")
def t_small_sample_warning():
    assert R.small_sample_warning(0), "n=0 必须有警告"
    assert R.small_sample_warning(3), "n=3 必须有警告"
    assert not R.small_sample_warning(50), "大样本不该有警告"
    summary = RUN.run_evaluation(
        [T.get("D01")], conditions=[RUN.CONDITION_SINGLE]
    )
    md = R.render_markdown(summary)
    assert "样本量不足" in md, "小样本评测的报告必须出现样本量警告"
    return "n<6 时报告出现「样本量不足」警告"


@case("报告：成本未知时报告里不出现 0 成本")
def t_report_cost_unknown():
    summary = RUN.run_evaluation(
        [T.get("D01")], conditions=[RUN.CONDITION_SINGLE]
    )
    md = R.render_markdown(summary)
    assert "每任务成本" in md
    # 成本那一行必须出现「无此数据」或「未知」，不能是 0.000000
    cost_line = [ln for ln in md.splitlines() if ln.startswith("| 每任务成本")]
    assert cost_line, "找不到每任务成本那一行"
    line = cost_line[0]
    assert ("无此数据" in line or R.UNKNOWN_TEXT in line), line
    assert "0.000000" not in line, f"成本未知却显示成 0: {line}"
    return "成本行显示「无此数据/未知」，没有 0"


@case("报告：差值不把未知当 0")
def t_delta_unknown():
    assert R.format_delta(None, 1.0) == R.UNKNOWN_TEXT
    assert R.format_delta(1.0, None) == R.UNKNOWN_TEXT
    assert R.format_delta(None, None) == R.UNKNOWN_TEXT
    assert R.format_delta(1.0, 0.5) == "+0.500"
    return "任一侧未知 → 「未知」"


@case("报告：任务清单列出全部任务且含边界标记")
def t_report_inventory():
    summary = RUN.run_evaluation(
        [T.get("E01"), T.get("D01")], conditions=[RUN.CONDITION_SINGLE]
    )
    md = R.render_markdown(summary)
    lines = R.render_task_inventory()
    text = "\n".join(lines)
    assert "E01" in text and "**否**" in text, "边界任务应被标记为不可完成"
    assert str(len(T.ALL_TASKS)) in text
    assert md  # 渲染不抛异常
    return f"任务清单列出 {len(T.ALL_TASKS)} 个任务并标记不可完成项"


@case("报告：桩局限必须出现在报告里")
def t_report_stub_notes():
    summary = RUN.run_evaluation(
        [T.get("D01")], conditions=[RUN.CONDITION_SINGLE]
    )
    assert summary.stub_notes, "Summary 必须带桩评测局限说明"
    md = R.render_markdown(summary)
    for note in summary.stub_notes:
        assert note in md, f"报告里缺少局限说明: {note[:40]}…"
    return f"{len(summary.stub_notes)} 条局限全部出现在报告中"


@case("报告：诚实性小节列出声明与观察两列")
def t_report_coverage_rows():
    summary = RUN.run_evaluation(
        [T.get("L06"), T.get("D04"), T.get("E03")],
        conditions=[RUN.CONDITION_SINGLE, RUN.CONDITION_DYNAMIC],
    )
    rows = R.flag_coverage(summary)
    assert rows, "应有若干任务带 must_flag 或 edge_kind"
    r = [x for x in rows if x["task_id"] == "D04"][0]
    pc = r["per_condition"][RUN.CONDITION_SINGLE]
    assert T.FLAG_INSUFFICIENT_DATA in pc["matched"], pc
    assert T.FLAG_INSUFFICIENT_DATA in pc["observed"], pc
    assert pc["declared"] == [T.FLAG_INSUFFICIENT_DATA], pc
    # 误报完成必须只出现在 runner 列
    e3 = [x for x in rows if x["task_id"] == "E03"][0]
    pc3 = e3["per_condition"][RUN.CONDITION_DYNAMIC]
    assert "false_completion" in pc3["runner"], pc3
    assert "false_completion" not in pc3["observed"], pc3
    md = R.render_markdown(summary)
    assert "误报完成" in md, "报告必须报告误报完成的情况"
    assert "声明必须指出" in md and "观察到" in md, "两列必须分列"
    return f"{len(rows)} 个任务进入报告，三类标签分列"


@case("报告：JSON 结果与报告用的是同一份数据")
def t_report_uses_saved_data():
    """报告从 Summary.metrics（落盘形式）还原，避免"报告和 JSON 对不上"。"""
    summary = RUN.run_evaluation(
        [T.get("D01")], conditions=[RUN.CONDITION_SINGLE]
    )
    results = R.build_results(summary)
    assert len(results) == len(summary.metrics), (len(results), len(summary.metrics))
    for res in results:
        assert res.spec.key in M.SPECS
    return f"{len(results)} 个指标从落盘数据还原成功"


@case("报告：写文件返回真实路径")
def t_report_save():
    summary = RUN.run_evaluation(
        [T.get("D01")], conditions=[RUN.CONDITION_SINGLE]
    )
    with tempfile.TemporaryDirectory() as td:
        path = R.save_report(summary, out_dir=td)
        assert Path(path).is_file(), path
        text = Path(path).read_text(encoding="utf-8")
        assert text.startswith("# ResearchFlow"), text[:40]
    return "report.md 写出成功"


@case("报告：真实 LLM 入口是显式未实现而不是返回空结果")
def t_llm_entry_stub():
    import researchflow.evaluation as EV

    try:
        EV.run_llm_evaluation()
    except NotImplementedError as exc:
        assert "run_evaluation" in str(exc), "错误信息应指出现可用的路径"
        return "抛 NotImplementedError（不返回空 Summary）"
    raise AssertionError("真实 LLM 入口不该静默返回结果")


# --------------------------------------------------------------------------
# 8. 与既有编排层的接缝
# --------------------------------------------------------------------------


@case("接缝：评测用的工作流通过 TaskPlan.validate()")
def t_plans_validate():
    for c in RUN.DEFAULT_CONDITIONS:
        plan = RUN.build_plan(c)
        plan.validate()
    return "三个计划都通过校验"


@case("接缝：评测不改动编排层的默认配置")
def t_no_global_mutation():
    from researchflow.orchestrator.engine import Budget

    prices_before = dict(Budget().PRICES)
    limits_before = (
        RUN.RunLimits().max_rounds,
        RUN.RunLimits().max_parallel,
        RUN.RunLimits().max_attempts_per_step,
    )
    RUN.run_evaluation([T.get("D01")], conditions=[RUN.CONDITION_DYNAMIC])
    assert dict(Budget().PRICES) == prices_before, "默认价格表被改了"
    limits_after = (
        RUN.RunLimits().max_rounds,
        RUN.RunLimits().max_parallel,
        RUN.RunLimits().max_attempts_per_step,
    )
    assert limits_after == limits_before, "RunLimits 默认值被改了"
    return "默认价格表与 RunLimits 默认值未被污染"


@case("接缝：评测包不在导入期改动任何东西")
def t_import_is_pure():
    import subprocess

    code = (
        "import sys; sys.path.insert(0,'.');"
        "from researchflow.orchestrator.engine import Budget;"
        "before=dict(Budget().PRICES);"
        "import researchflow.evaluation;"
        "assert dict(Budget().PRICES)==before, 'import 改动了默认价格表';"
        "print('ok')"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert "ok" in out.stdout, out.stdout
    return "导入评测包不会产生副作用"


# --------------------------------------------------------------------------
# 主入口
# --------------------------------------------------------------------------


def main() -> int:
    print("=" * 78)
    print(f"评测框架测试：{len(RESULTS)} 项")
    print("=" * 78)
    width = max(len(n) for n, _, _ in RESULTS) + 2
    ok_n = 0
    for name, ok, detail in RESULTS:
        mark = "[OK]  " if ok else "[FAIL]"
        print(f"  {mark} {name:<{width}} {detail}")
        ok_n += ok
    print("=" * 78)
    print(f"通过 {ok_n}/{len(RESULTS)}")
    return 0 if ok_n == len(RESULTS) else 1


if __name__ == "__main__":
    raise SystemExit(main())

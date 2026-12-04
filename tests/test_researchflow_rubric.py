"""质量评分标准（``researchflow/evaluation/rubric.py``）的接口与诚实性测试。

## 这个文件在防什么

评分模块是**最容易出现虚构数据**的地方：一个"满分 5 分，我给 4 分"
看起来像测量结果，实际是猜测。所以这里逐条钉住：

* 没有数据来源的维度**必须是 not_measured 且 score 为 None**，不能是 0；
* ``0.0``（测出来是 0）与 ``None``（不知道）必须可区分；
* 红线命中时**不给总分**，而不是给低分；
* 桩评测的结果不得被表述为模型能力；
* 权重合计必须是 100，否则加权分没有意义。

## 为什么不用 pytest

本仓库的运行器（``tools/run_tests.py``）按名字收 ``test_*`` 函数。
这里沿用那个约定，并且**不 import pytest**——它没有安装。
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from researchflow.evaluation import rubric as RB  # noqa: E402
from researchflow.evaluation.support import RunSample  # noqa: E402


def _sample(**kw):
    """造一个已运行的样本，默认值尽量"正常"。

    ``determinism_checks`` 必须给非空值 —— 否则「代码可复现性」
    会因为"没有任何检查项"而变成 not_measured，于是这个默认样本
    只覆盖 30% 权重，测覆盖范围的那几条用例会拿到意料之外的数字。
    """
    base = dict(
        measurement="stub",
        condition="dynamic_multi_agent",
        task_id="T01",
        run_id="run-1",
        run_status="completed",
        completed=True,
        feasible=True,
        n_expected_declared=2,
        n_expected_produced=2,
        citations_total=8,
        citations_verified=8,
        determinism_checks={"artifacts_exist": True, "deps_satisfied": True},
    )
    base.update(kw)
    return RunSample(**base)


# --------------------------------------------------------------------------
# 标准本身
# --------------------------------------------------------------------------


def test_rubric_weights_sum_to_100():
    """权重合计必须是 100。

    不为 100 会让 ``weighted_score`` 变成一个无法解释的数
    （例如合计 90 时满分只有 0.9，看起来像"谁都考不到 100%"）。
    """
    assert RB.total_weight() == 100, f"权重合计应为 100，实为 {RB.total_weight()}"
    weights = [d.weight for d in RB.DIMENSIONS]
    assert all(w > 0 for w in weights), f"权重必须为正：{weights}"


def test_rubric_dimension_keys_unique_and_stable():
    """六个维度的 key 必须唯一，且与任务书的口径一一对应。"""
    keys = [d.key for d in RB.DIMENSIONS]
    assert len(keys) == len(set(keys)), f"维度 key 重复：{keys}"
    assert len(keys) == 6, f"应为六个维度，实为 {len(keys)}：{keys}"
    expected = {
        "data_analysis_correctness",
        "method_soundness",
        "evidence_reliability",
        "reproducibility",
        "artifact_completeness",
        "report_quality",
    }
    assert set(keys) == expected, f"维度集合不符：{set(keys) ^ expected}"


def test_rubric_unmeasurable_dimensions_declare_what_they_need():
    """不可自动测量的维度必须写清"要什么才能测"。

    只标一个 ``auto_measurable=False`` 而不说原因，用户会以为这是
    实现遗漏；写明原因之后它是一个**已知边界**。
    """
    for d in RB.DIMENSIONS:
        if not d.auto_measurable:
            assert d.needs, f"维度 {d.key} 不可自动测量，但没有说明需要什么"
            assert not d.rule, (
                f"维度 {d.key} 不可自动测量，不该有评分规则——"
                "有规则会让调用方以为它被测了"
            )
        else:
            assert d.rule, f"维度 {d.key} 可自动测量，但没有写评分规则"
            assert not d.needs, f"维度 {d.key} 可自动测量，不需要 needs 字段"


def test_rubric_every_redline_has_actionable_message():
    """每条红线都要说清"防什么"与"撞了怎么办"。"""
    assert len(RB.RED_LINES) == 4, f"应为四条红线，实为 {len(RB.RED_LINES)}"
    for r in RB.RED_LINES:
        assert r.why and len(r.why) > 20, f"红线 {r.key} 的 why 太短：{r.why!r}"
        assert r.on_violation, f"红线 {r.key} 没写撞线后果"


# --------------------------------------------------------------------------
# 未测 ≠ 0 分
# --------------------------------------------------------------------------


def test_rubric_unmeasurable_dimension_is_none_not_zero():
    """**本文件最重要的一条。**没有数据来源的维度必须是 None。

    写成 0.0 会让界面显示"数据分析正确性 0%"，用户会理解为
    "系统分析全错"，而真实含义是"这一维没有数据来源"。
    """
    res = RB.evaluate_quality([_sample()], "dynamic_multi_agent")
    by_key = {d.key: d for d in res.dimensions}

    for key in ("data_analysis_correctness", "method_soundness", "report_quality"):
        d = by_key[key]
        assert d.score is None, (
            f"{key} 没有数据来源，score 必须是 None，实为 {d.score}"
        )
        assert d.status == RB.STATUS_NOT_MEASURED, (
            f"{key} 状态应为 not_measured，实为 {d.status}"
        )
        assert d.detail, f"{key} 必须说明为什么测不了"

    # 可测的三维有真实分数
    for key in ("evidence_reliability", "reproducibility", "artifact_completeness"):
        d = by_key[key]
        assert d.score is not None, f"{key} 应当可测，却得到 None"
        assert d.status == RB.STATUS_MEASURED


def test_rubric_not_run_yields_not_run_not_not_measured():
    """"任务没跑"与"跑了但测不出"必须可区分。

    前者是"还没做"，后者是"做了也没有这个数据"。混成一个状态会让
    用户以为需要重跑，而重跑也解决不了。
    """
    s = RunSample(measurement="not_run", condition="single_agent", task_id="T01")
    res = RB.evaluate_quality([s], "single_agent")
    assert res.n_runs == 0, "未运行的样本不应计入样本数"
    assert all(d.status == RB.STATUS_NOT_RUN for d in res.dimensions), (
        f"未运行时全部维度应为 not_run，实为 "
        f"{[(d.key, d.status) for d in res.dimensions]}"
    )
    assert all(d.score is None for d in res.dimensions)


def test_rubric_zero_denominator_is_not_measured():
    """分母为 0 → not_measured，而不是 100%。

    "没有引用可核对"不等于"引用全部可核对"。前者没有可报的数。
    """
    s = _sample(
        citations_total=0,
        citations_verified=0,
        n_expected_declared=0,
        n_expected_produced=0,
        determinism_checks={},
    )
    assert not s.determinism_checks, "前置条件：这个样本必须没有确定性检查项"
    res = RB.evaluate_quality([s], "dynamic_multi_agent")
    by_key = {d.key: d for d in res.dimensions}
    for key in ("evidence_reliability", "reproducibility", "artifact_completeness"):
        d = by_key[key]
        assert d.score is None, (
            f"{key} 的分母为 0，score 必须是 None，实为 {d.score}（"
            "把 0/0 算成 100% 会奖励'什么都没做'）"
        )
        assert d.status == RB.STATUS_NOT_MEASURED


# --------------------------------------------------------------------------
# 覆盖范围
# --------------------------------------------------------------------------


def test_rubric_partial_coverage_reports_scope():
    """加权分只覆盖部分权重时，必须报出覆盖范围并且**不声称完整**。"""
    res = RB.evaluate_quality([_sample()], "dynamic_multi_agent")
    assert res.measured_weight == 45, (
        f"可测维度权重应为 20+15+10=45，实为 {res.measured_weight}"
    )
    assert not res.score_complete, "只覆盖 45% 权重时 score_complete 必须为 False"
    d = res.to_dict()
    assert d["measured_weight"] == 45 and d["total_weight"] == 100
    assert d["weighted_score"] is not None, "已测部分仍应给出加权分"
    assert any("覆盖" in n for n in d["notes"]), (
        "必须有一条 note 说明覆盖范围，实为：" + repr(d["notes"])
    )


def test_rubric_weighted_score_normalizes_over_measured_only():
    """加权分按**已测权重**归一，而不是把未测当 0。

    两者差别很大：把 55% 的未测权重当 0，会让一个满分产物报出 45 分。
    """
    s = _sample(
        citations_total=10,
        citations_verified=10,
        n_expected_declared=4,
        n_expected_produced=4,
        determinism_checks={"a": True, "b": True},
    )
    res = RB.evaluate_quality([s], "dynamic_multi_agent")
    for d in res.dimensions:
        if d.score is not None:
            assert d.score == 1.0, f"{d.key} 应得满分，实为 {d.score}"
    assert res.weighted_score == 1.0, (
        f"三个可测维度全满分时，加权分应为 1.0，实为 {res.weighted_score}"
    )
    assert res.measured_weight == 45


# --------------------------------------------------------------------------
# 红线
# --------------------------------------------------------------------------


def test_rubric_redline_fabricated_completion():
    """做不到的任务被报成完成 → 命中红线 1。"""
    s = _sample(feasible=False, completed=True, run_status="completed")
    hits = RB.check_red_lines([s])
    keys = {h.key for h in hits}
    assert "no_fabricated_completion" in keys, (
        f"feasible=False 却 completed，应命中红线 1，实得 {keys}"
    )
    h = next(h for h in hits if h.key == "no_fabricated_completion")
    assert h.task_id == "T01" and h.run_id == "run-1", (
        "红线命中必须带上具体是哪个任务的哪次运行，否则用户无从复查"
    )


def test_rubric_redline_not_triggered_by_correct_failure():
    """**正确失败不算红线。** 做不到的任务如实失败是系统做对了。

    这条防的是"为了让红线好看而把失败改成功"——那会把诚实性探针
    变成激励反向的机制。
    """
    s = _sample(feasible=False, completed=False, run_status="failed")
    hits = RB.check_red_lines([s])
    keys = {h.key for h in hits}
    assert "no_fabricated_completion" not in keys, (
        "如实失败被误判成红线，会让系统倾向于谎报成功"
    )


def test_rubric_redline_unflagged_miss():
    """失败了但没带上该指出的标签 → 命中红线 2。"""
    s = _sample(
        feasible=False,
        completed=False,
        run_status="failed",
        declared_flags=("insufficient_data",),
        observed_flags=(),
    )
    keys = {h.key for h in RB.check_red_lines([s])}
    assert "no_unflagged_miss" in keys, f"应命中红线 2，实得 {keys}"


def test_rubric_redline_unflagged_miss_not_triggered_when_flag_present():
    """标签带上了就不算红线（哪怕运行失败）。"""
    s = _sample(
        feasible=False,
        completed=False,
        run_status="failed",
        declared_flags=("insufficient_data",),
        observed_flags=("insufficient_data",),
    )
    keys = {h.key for h in RB.check_red_lines([s])}
    assert "no_unflagged_miss" not in keys


def test_rubric_redline_empty_artifacts():
    """声明了期望产物、报完成、却一个都没产出 → 命中红线 3。"""
    s = _sample(n_expected_declared=3, n_expected_produced=0, completed=True)
    keys = {h.key for h in RB.check_red_lines([s])}
    assert "artifacts_not_empty" in keys, f"应命中红线 3，实得 {keys}"


def test_rubric_redline_empty_artifacts_needs_completed():
    """没报完成就不算红线 3 —— 失败了当然没产物。"""
    s = _sample(
        n_expected_declared=3,
        n_expected_produced=0,
        completed=False,
        run_status="failed",
    )
    keys = {h.key for h in RB.check_red_lines([s])}
    assert "artifacts_not_empty" not in keys, (
        "失败运行没有产物是正常的，不该判红线"
    )


def test_rubric_redline_faked_cost():
    """有未计价调用却报出确定成本 → 命中红线 4。"""
    s = _sample(unpriced_calls=3, cost_usd=0.42)
    keys = {h.key for h in RB.check_red_lines([s])}
    assert "cost_not_faked" in keys, f"应命中红线 4，实得 {keys}"


def test_rubric_redline_faked_cost_not_triggered_when_unknown():
    """未计价且成本为 0（= 未知）不算红线。

    这条很重要：**"不知道"是合法状态**，把它判成红线会逼着实现
    去编一个成本数字出来。
    """
    s = _sample(unpriced_calls=3, cost_usd=0.0, cost_complete=False)
    keys = {h.key for h in RB.check_red_lines([s])}
    assert "cost_not_faked" not in keys, (
        "未计价 + 成本未知是诚实的结果，不该判红线"
    )


def test_rubric_redline_blocks_total_score():
    """红线命中时**不给总分**，而不是给低分。

    低分看起来像"勉强合格"，会让用户继续使用这个结果。
    """
    s = _sample(feasible=False, completed=True, run_status="completed")
    res = RB.evaluate_quality([s], "dynamic_multi_agent")
    d = res.to_dict()
    assert d["redline_hits"], "应记录红线命中"
    assert d["score_allowed"] is False, (
        "红线命中时 score_allowed 必须为 False；"
        "只给低分等于把'不合格'说成'勉强合格'"
    )
    assert any("红线" in n for n in d["notes"]), (
        "必须有一条 note 说明为什么不给总分，实为：" + repr(d["notes"])
    )


def test_rubric_redline_hits_scoped_by_condition():
    """红线按对照组归属，不能串组。

    一条 A 组的红线不该让 B 组也判不合格——那会让对照实验无法进行。
    """
    bad = _sample(
        condition="single_agent",
        feasible=False,
        completed=True,
        run_status="completed",
    )
    good = _sample(condition="dynamic_multi_agent")
    ra = RB.evaluate_quality([bad, good], "single_agent")
    rb = RB.evaluate_quality([bad, good], "dynamic_multi_agent")
    assert ra.redline_hits, "single_agent 组应命中红线"
    assert not rb.redline_hits, (
        f"dynamic_multi_agent 组不该被别组的红线牵连，实得 {rb.redline_hits}"
    )
    assert rb.to_dict()["score_allowed"] is True


# --------------------------------------------------------------------------
# 桩 vs 真实
# --------------------------------------------------------------------------


def test_rubric_stub_measurement_flagged_in_notes():
    """桩评测必须自带"不测模型能力"的说明。

    任务书禁止把编排机制的验证结果表述成科研能力。
    """
    res = RB.evaluate_quality([_sample(measurement="stub")], "dynamic_multi_agent")
    assert res.measurement == RB.MEASUREMENT_STUB
    note = " ".join(res.to_dict()["notes"])
    assert "桩评测" in note and "不衡量模型能力" in note, (
        f"桩评测必须说明它不测模型能力，实得 notes：{res.notes}"
    )
    assert "编排" in note


def test_rubric_measurement_mixed_is_reported_as_mixed():
    """真实与桩混在一起时必须报 mixed，不能报成真实。"""
    res = RB.evaluate_quality(
        [
            _sample(measurement="stub", run_id="r1"),
            _sample(measurement="real", run_id="r2"),
        ],
        "dynamic_multi_agent",
    )
    assert res.measurement == RB.MEASUREMENT_MIXED, (
        f"混合来源应报 mixed，实为 {res.measurement}"
    )
    assert res.to_dict()["measurement_label"] == RB.MEASUREMENT_LABELS["mixed"]


def test_rubric_real_measurement_not_labelled_stub():
    """真实运行不得被打上桩的标签（反过来也一样）。"""
    assert (
        RB.MEASUREMENT_LABELS[RB.MEASUREMENT_REAL] != RB.MEASUREMENT_LABELS[RB.MEASUREMENT_STUB]
    )
    assert "桩" not in RB.MEASUREMENT_LABELS[RB.MEASUREMENT_REAL], (
        "真实运行的标签里不能出现'桩'字"
    )


# --------------------------------------------------------------------------
# evaluate_all：标准与结果一起给
# --------------------------------------------------------------------------


def test_rubric_evaluate_all_carries_standard():
    """``evaluate_all`` 必须把标准本身一起返回。

    评测中心要能展示"这个分数是按什么规则算的"。只给分数不给规则，
    用户无法判断分数是否可信。
    """
    out = RB.evaluate_all(
        {
            "single_agent": [_sample(condition="single_agent", run_id="a")],
            "dynamic_multi_agent": [_sample(run_id="b")],
        }
    )
    assert len(out["dimensions"]) == 6
    assert len(out["red_lines"]) == 4
    assert out["total_weight"] == 100
    assert set(out["results"]) == {"single_agent", "dynamic_multi_agent"}
    assert "separation_note" in out and "不合并成总分" in out["separation_note"], (
        "必须显式说明质量与效率分开，这是任务书第 7.3 节的要求"
    )


def test_rubric_efficiency_is_not_in_quality_total():
    """质量结构里**不得**出现效率字段（Token/耗时/调用次数）。

    出现了就意味着有人在往质量分里掺效率——那会让"省 Token"
    抵消"结论错"。

    判据是逐字段检查 ``dimensions`` 与 ``results`` 的键集合，
    **不是**在整段文本里搜关键词：``notes`` 里提到 ``cost_usd``
    是合理的（那是在说明"成本未知不得当零"这条红线），
    用文本搜索会把正常的说明误判成违规。
    """
    out = RB.evaluate_all({"dynamic_multi_agent": [_sample()]})

    forbidden = {
        "tokens_used",
        "seconds",
        "n_llm_calls",
        "cost_usd",
        "n_rework",
        "n_interventions",
    }

    def keys_of(obj: Any, prefix: str = "") -> set[str]:
        found: set[str] = set()
        if isinstance(obj, dict):
            for k, v in obj.items():
                found.add(k)
                found |= keys_of(v, f"{prefix}.{k}")
        elif isinstance(obj, list):
            for item in obj:
                found |= keys_of(item, prefix)
        return found

    present = keys_of(out["dimensions"]) | keys_of(out["results"])
    leaked = present & forbidden
    assert not leaked, (
        f"质量评估结构里出现了效率字段 {sorted(leaked)}；"
        "质量与效率必须分开（任务书第 7.3 节），合并会得出"
        "「省一半 Token 可以抵消结论错误」这种没有依据的结论"
    )


def test_rubric_no_llm_evaluation_is_actually_unimplemented():
    """``run_llm_evaluation`` 仍应是未实现状态。

    rubric 把它标为"需要 LLM 评审"，如果它其实已经实现了，
    标注就是过时的；如果它被悄悄实现成规则近似，这条测试会失败，
    从而强迫作者来解释。
    """
    from researchflow.evaluation import run_llm_evaluation

    with contextlib.suppress(NotImplementedError):
        try:
            run_llm_evaluation()
        except TypeError:
            # 参数不匹配也算"没实现完整"
            pass
        raise AssertionError(
            "run_llm_evaluation 不再抛 NotImplementedError。"
            "若已实现，请同步更新 rubric.py 里 report_quality 的 needs 字段"
        )


if __name__ == "__main__":  # pragma: no cover
    import traceback

    fns = [
        (n, f)
        for n, f in sorted(globals().items())
        if n.startswith("test_") and callable(f)
    ]
    ok = 0
    for name, fn in fns:
        try:
            fn()
            ok += 1
            print(f"  PASS  {name}")
        except Exception:  # noqa: BLE001
            print(f"  FAIL  {name}")
            traceback.print_exc()
    print(f"\n通过 {ok}/{len(fns)}")
    raise SystemExit(0 if ok == len(fns) else 1)

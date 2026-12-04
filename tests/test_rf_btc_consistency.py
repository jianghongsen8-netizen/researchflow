"""报告数值一致性核验的回归测试。

## 这个模块要防的是哪一类缺陷

不是"算错了"，而是"**算对了，写错了**"：报告里的数字与计算结果不一致。
这类缺陷在评审时不显眼 —— 数值量级合理、单位正确、结论也讲得通，
所以它比程序崩溃更危险。核验器本身写错（漏判/误判）会让这道防线失效，
因此这里**逐个钉住判定边界**，而不是只测一个"好例子 + 坏例子"。

## 故意覆盖的三类边界

1. **刀锋边界**：参考值 0.5009 被写成 0.6012。第一版实现用"是否等于
   参考值舍入到 N 位"来判，0 位小数下两边都是 1，于是漏判。
2. **单位解析错位**：``m2/d`` 里的 ``2`` 被当成独立数值，导致正确报告
   被判成"单位写错"，而真正写错的数检不出来。
3. **误报**：报告里合法派生值（点数 81、距离 10、百分比 0.18%）不能
   被判成"某个量的错误写法"。误报的代价是这道核验被整体忽略。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from researchflow.core.numeric_consistency import (  # noqa: E402
    CONTRADICT_REL,
    MATCH_REL,
    check_report_numbers,
    classify_number,
    normalize_unit,
    plausibly_about,
    scan_numeric_tokens,
)
from researchflow.tools.btc_report import (  # noqa: E402
    btc_metric_refs,
    build_report_skeleton,
    verify_btc_report,
)

#: 与 rf_case 参考算例一致的量级（真值 v=0.5、D=0.35）。
METRICS = {
    "velocity": {"value": 0.50088054, "unit": "m/d", "label": "流速 v"},
    "dispersion": {"value": 0.34970430, "unit": "m2/d", "label": "弥散系数 D"},
    "rmse": {"value": 0.00662567, "unit": "1", "label": "RMSE"},
    "r2": {"value": 0.99970799, "unit": "1", "label": "R²"},
}


def _status(report, metric: str) -> str:
    for c in report.claims:
        if c.metric == metric:
            return c.status
    return "missing"


# ---------------------------------------------------------------------------
# 扫描器：数值 + 单位必须被当成一个整体
# ---------------------------------------------------------------------------


def test_scan_numeric_tokens_attaches_trailing_unit():
    """数值后面紧跟的单位要附着到同一个 token 上。"""
    toks = scan_numeric_tokens("v = 0.5009 m/d and D = 0.3497 m2/d")
    assert [t.value for t in toks] == [0.5009, 0.3497], [t.to_dict() for t in toks]
    assert toks[0].unit == "m/d", toks[0].to_dict()
    assert toks[1].unit == "m2/d", toks[1].to_dict()


def test_scan_numeric_tokens_ignores_digit_inside_unit():
    """``m2/d`` 里的 ``2`` 不是一个独立的数值。

    这是踩过的真实缺陷：单独扫数字时 ``m2`` 的 2 被当成数值，
    于是单位比对整条错位 —— 正确的报告被判"单位写错"，
    而真正写错的数反而检不出来。
    """
    toks = scan_numeric_tokens("D = 0.3497 m2/d，R² = 0.9997")
    values = [t.value for t in toks]
    assert 2.0 not in values, values
    assert values == [0.3497, 0.9997], values


def test_scan_numeric_tokens_keeps_bare_numbers():
    """裸数字（点数、百分比）仍然是数值，只是没有单位。"""
    toks = scan_numeric_tokens("共 81 个观测点，相对误差 0.18%")
    assert [t.value for t in toks] == [81.0, 0.18], [t.to_dict() for t in toks]
    assert all(t.unit == "" for t in toks)


def test_scan_numeric_tokens_handles_scientific_notation():
    toks = scan_numeric_tokens("D = 3.497e-1 m2/d")
    assert toks and abs(toks[0].value - 0.3497) < 1e-9, [t.to_dict() for t in toks]
    assert toks[0].unit == "m2/d"


# ---------------------------------------------------------------------------
# 判定分档
# ---------------------------------------------------------------------------


def test_classify_exact_and_rounded_and_contradicted():
    """三档边界各自可复现。"""
    assert classify_number(0.5009, 0.50088054)[0] == "grounded"
    assert classify_number(0.501, 0.50088054)[0] == "grounded"
    assert classify_number(0.5, 0.50088054)[0] == "rounded"
    # 刀锋边界：这一对曾经被判成"合格"
    assert classify_number(0.6012, 0.50088054)[0] == "contradicted"


def test_classify_thresholds_are_the_documented_constants():
    """分档常量本身要能被检查 —— 不然"阈值是多少"只能靠读代码猜。

    边界用"刚过一点"而不是"正好等于"：``ref * (1 + CONTRADICT_REL)`` 在
    浮点下算出来的误差可能略大于常量本身（1.05 * 1.0 得到 1.0500000000000002
    这种），拿它去测 ``<=`` 会让测试结果取决于浮点舍入。
    """
    assert MATCH_REL == 0.001
    assert CONTRADICT_REL == 0.05
    ref = 1.0
    assert classify_number(ref * (1 + MATCH_REL), ref)[0] == "grounded"
    assert classify_number(ref * (1 + MATCH_REL * 2), ref)[0] == "rounded"
    assert classify_number(ref * (1 + CONTRADICT_REL * 0.9), ref)[0] == "rounded"
    assert classify_number(ref * (1 + CONTRADICT_REL * 2), ref)[0] == "contradicted"


def test_normalize_unit_aliases():
    assert normalize_unit("m/day") == "m/d"
    assert normalize_unit("m²/d") == "m2/d"
    assert normalize_unit("m^2/d") == "m2/d"
    assert normalize_unit("无量纲") == "1"
    # 未知单位原样归一化，不猜
    assert normalize_unit("kg/s") == "kg/s"


def test_plausibly_about_rejects_far_off_magnitudes():
    """量级差太远就不该被当成"某个量的错误写法"（压误报的闸门）。"""
    assert plausibly_about(0.6, 0.50088054) is True
    assert plausibly_about(81.0, 0.00662567) is False


# ---------------------------------------------------------------------------
# 端到端判定
# ---------------------------------------------------------------------------


def test_consistent_report_passes():
    text = (
        "拟合得到流速 v = 0.5009 m/d，弥散系数 D = 0.3497 m2/d，"
        "RMSE = 0.0066，R² = 0.9997。共 81 个观测点，迁移距离 10 m。"
    )
    r = check_report_numbers(text, metrics=METRICS)
    assert r.ok is True, r.to_dict()
    assert r.missing_metrics == [], r.missing_metrics
    # 派生值不当成错误，只列出
    assert 81.0 in r.unmatched_numbers, r.unmatched_numbers


def test_wrong_value_is_contradicted_not_missing():
    """写错的数必须判 contradicted，**不能**只报成"没写"。

    两者的返工方向不同：前者是"报告抄错了"，后者是"报告漏了结果"。
    """
    text = "拟合得到流速 v = 0.6012 m/d，D = 0.3497 m2/d，RMSE = 0.0066，R² = 0.9997。"
    r = check_report_numbers(text, metrics=METRICS)
    assert r.ok is False, r.to_dict()
    assert [c.metric for c in r.contradicted] == ["velocity"], r.to_dict()
    assert _status(r, "velocity") == "contradicted"


def test_wrong_unit_is_separate_from_wrong_value():
    """数值对、单位错，要与数值错分开判。"""
    text = "流速 v = 0.5009 m2/d，弥散系数 D = 0.3497 m2/d。"
    r = check_report_numbers(text, metrics=METRICS)
    assert [c.metric for c in r.unit_mismatches] == ["velocity"], r.to_dict()


def test_unit_mismatch_caught_when_value_matches_another_metric():
    """带单位却写错单位时必须被抓到，即使数值是对的。

    真实场景：作者把 v 的单位抄到了 D 上（``D = 0.3497 m2/d`` 写成
    ``D = 0.3497 m/d``）。报告里的数看起来"都对"，只有单位错 ——
    而单位错会让结论的量纲解释全错。

    这条测试守的是一个曾经存在的实现缺陷：早期版本"取第一个单位吻合的
    候选"，于是这个 token 被 v 认领后 D 变成"没写"，单位错误被漏掉。
    修法：给候选打分时**优先看量名是否紧邻**，其次才看单位写法。
    """
    metrics = {
        "velocity": {"value": 0.5009, "unit": "m/d", "label": "流速 v"},
        "dispersion": {"value": 0.3497, "unit": "m2/d", "label": "弥散系数 D"},
    }
    r = check_report_numbers("v = 0.5009 m/d，D = 0.3497 m/d。", metrics=metrics)
    assert r.ok is False, r.to_dict()
    assert [c.metric for c in r.unit_mismatches] == ["dispersion"], r.to_dict()
    assert _status(r, "velocity") == "grounded", r.to_dict()


def test_value_and_unit_both_wrong_is_reported_as_wrong_value():
    """数值与单位同时不符时，报"数值不符"而不是"单位不符"。

    **这是刻意的优先级，不是遗漏。** 报告写 ``D = 0.5009 m2/d`` 而
    D 的计算值是 0.3497 时，最可能的解释是"这个数不是 D 的值"，
    而不是"D 的单位写错了"。把它报成 contradicted 让返工目标指向
    "重新核对报告的 D"，这比报成 unit_mismatch 更贴近实际要改的东西。
    """
    metrics = {
        "velocity": {"value": 0.5009, "unit": "m/d", "label": "流速 v"},
        "dispersion": {"value": 0.3497, "unit": "m2/d", "label": "弥散系数 D"},
    }
    r = check_report_numbers("D = 0.5009 m2/d", metrics=metrics)
    assert r.ok is False, r.to_dict()
    assert "dispersion" in {c.metric for c in r.contradicted}, r.to_dict()
    # 单位写法其实是对的，所以不该报 unit_mismatch
    assert r.unit_mismatches == [], r.to_dict()


def test_ambiguous_same_value_same_unit_is_not_flagged():
    """两个量算出来是**同一个数**、且这个数带的单位与其中之一吻合时，不制造不确定的告警。

    这是已知局限，**明确记下来**而不是假装不存在：报告写
    ``D = 0.5009 m2/d`` 而 v 与 D 的计算值恰好都是 0.5009 时，
    "这个数是在写哪个量"在文本层面两处都说得通。
    此时按单位吻合归给 D 并判合格 —— 因为它确实与某个计算结果完全一致，
    而把一个能对上的数判成错，会让这道核验在用户眼里变成噪音。
    """
    metrics = {
        "velocity": {"value": 0.5009, "unit": "m/d", "label": "流速 v"},
        "dispersion": {"value": 0.5009, "unit": "m2/d", "label": "弥散系数 D"},
    }
    r = check_report_numbers("D = 0.5009 m2/d", metrics=metrics)
    assert [c.metric for c in r.claims] == ["dispersion"], r.to_dict()
    assert r.unit_mismatches == [], r.to_dict()


def test_out_of_range_value_is_contradicted():
    """0..1 的量出现范围外的数，一定是错的。"""
    text = "RMSE = -0.3，R² = 1.4，v = 0.5009 m/d，D = 0.3497 m2/d。"
    r = check_report_numbers(text, metrics=METRICS)
    assert r.ok is False, r.to_dict()
    flagged = {c.metric for c in r.contradicted}
    assert "rmse" in flagged, r.to_dict()


def test_report_without_any_key_number_fails():
    """报告一个关键数都没写：判不合格（漏写关键结果也是缺陷）。"""
    r = check_report_numbers("本次分析完成了参数拟合，效果良好。", metrics=METRICS)
    assert r.ok is False
    assert set(r.missing_metrics) >= {"velocity", "dispersion", "rmse"}


def test_r2_undefined_is_allowed_to_be_absent():
    """R² 无定义时报告里不该出现它 —— 核验器只管给出了参考值的量。"""
    metrics = {k: v for k, v in METRICS.items() if k != "r2"}
    text = "v = 0.5009 m/d，D = 0.3497 m2/d，RMSE = 0.0066。"
    r = check_report_numbers(text, metrics=metrics)
    assert r.ok is True, r.to_dict()
    assert "r2" not in r.checked_metrics


def test_numbers_are_matched_one_to_one_not_reused():
    """同一个数不能被两个量同时认领。

    否则报告写 "v = 0.5009 m/d，D = 0.5009 m2/d" 时，
    两个量都会"匹配成功"，D 那个明显的错误就被掩盖了。
    """
    text = "v = 0.5009 m/d，D = 0.5009 m2/d。RMSE = 0.0066，R² = 0.9997。"
    r = check_report_numbers(text, metrics=METRICS)
    assert r.ok is False, r.to_dict()
    assert "dispersion" in {c.metric for c in r.contradicted + r.unit_mismatches}, r.to_dict()


def test_percent_and_count_are_not_flagged():
    """合法的派生值不能被判错（误报会让这道核验被忽略）。"""
    text = (
        "v = 0.5009 m/d，D = 0.3497 m2/d，RMSE = 0.0066，R² = 0.9997；"
        "相对误差 0.18%，共 81 点，迁移距离 10 m。"
    )
    r = check_report_numbers(text, metrics=METRICS)
    assert r.ok is True, r.to_dict()
    assert r.contradicted == [] and r.unit_mismatches == []


def test_unit_less_metrics_skip_unit_check_instead_of_failing():
    """没有单位信息时跳过单位核对，而不是判错。

    "没有单位信息"与"单位错了"是两件事 —— 混为一谈会把
    一堆本来正确的报告判成不合格。
    """
    r = check_report_numbers(
        "v = 0.5009，D = 0.3497，RMSE = 0.0066，R² = 0.9997。",
        metrics={k: v["value"] for k, v in METRICS.items()},
    )
    assert r.ok is True, r.to_dict()
    assert r.unit_mismatches == []


# ---------------------------------------------------------------------------
# 报告骨架 + 生成后核验
# ---------------------------------------------------------------------------


def _fake_arts(with_plot: bool = False) -> dict:
    arts = {
        "metrics": {
            "velocity": {"value": 0.50088054, "unit": "m/d"},
            "dispersion": {"value": 0.34970430, "unit": "m2/d"},
            "rmse": {"value": 0.00662567, "unit": "1"},
            "r2": {"value": 0.99970799, "unit": "1"},
            "n_points": {"value": 81},
            "distance_m": {"value": 10.0},
        },
        "parameters_table": [
            {"metric": "velocity", "value": 0.50088054, "unit": "m/d"},
            {"metric": "dispersion", "value": 0.34970430, "unit": "m2/d"},
        ],
        "validation": {"ok": True, "n_errors": 0, "n_warnings": 0, "n_used": 81},
        "residuals": {
            "n": 81,
            "mean": 0.0001,
            "std": 0.0066,
            "max_abs": 0.013,
            "min": -0.012,
            "max": 0.013,
            "systematic_bias_suspected": False,
            "criterion": "|mean| > 0.25*std",
            "bias_note": "未见整体偏移",
        },
        "provenance": {
            "input": {
                "csv": "data/btc_input.csv",
                "sha256": "a" * 64,
                "rows_read": 81,
                "rows_used": 81,
                "columns_used": {"time": "time_d", "concentration": "c_over_c0"},
                "distance_m": 10.0,
            },
            "artifact_sha256": {"metrics.csv": "b" * 64},
            "environment": {
                "python": "3.10.11",
                "numpy": "1.26.4",
                "scipy": "1.15.3",
                "matplotlib": "3.10.7",
            },
        },
        "artifacts": {
            "parameters.csv": ".researchflow/runs/r1/btc_fit/parameters.csv",
            "metrics.csv": ".researchflow/runs/r1/btc_fit/metrics.csv",
            "fit_curve.csv": ".researchflow/runs/r1/btc_fit/fit_curve.csv",
            "btc_fit.png": ".researchflow/runs/r1/btc_fit/btc_fit.png",
            "processing_log.jsonl": ".researchflow/runs/r1/btc_fit/processing_log.jsonl",
            "provenance.json": ".researchflow/runs/r1/btc_fit/provenance.json",
        },
    }
    return arts


def test_report_skeleton_has_all_required_sections(tmp_path=None):
    """任务书要求的八个小节必须都在骨架里。"""
    text = build_report_skeleton(_fake_arts(), "反演 v 与 D")
    for needle in (
        "研究目的",
        "数据说明",
        "分析方法",
        "参数拟合结果",
        "拟合曲线",
        "误差分析",
        "研究结论",
        "证据来源",
    ):
        assert needle in text, needle


def test_report_skeleton_numbers_match_metrics(tmp_path=None):
    """骨架里的数值必须来自产物 —— 生成后核验要能直接通过。

    这一条同时验证"骨架 + 核验"是自洽的：骨架由代码写数值，
    核验器再把它读回来判一致性。两者若不自洽，日常运行每次都会
    报出一堆假矛盾，这道防线就废了。
    """
    import tempfile

    root = tmp_path or Path(tempfile.mkdtemp(prefix="btc_report_"))
    arts = _fake_arts()
    # 图像文件真实落盘：骨架里的"拟合曲线"一节会引用它，而
    # verify_btc_report 的章节完整性检查按内容长度判定该节是否有正文。
    plot = root / arts["artifacts"]["btc_fit.png"]
    plot.parent.mkdir(parents=True, exist_ok=True)
    plot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    text = build_report_skeleton(arts, "反演 v 与 D")
    v = verify_btc_report(text, arts)
    assert v["ok"] is True, v
    assert v["missing_sections"] == [], v["missing_sections"]
    assert v["numeric"]["n_contradicted"] == 0, v["numeric"]
    assert v["numeric"]["n_unit_mismatch"] == 0, v["numeric"]


def test_report_skeleton_does_not_claim_truth_for_non_synthetic():
    """非合成数据不得声称"与真值比较" —— 那会变成编造出来的验证。"""
    arts = _fake_arts()
    arts["provenance"]["truth_check"] = {"applicable": False}
    text = build_report_skeleton(arts, "反演 v 与 D")
    assert "与真值的相对误差" not in text


def test_report_skeleton_reports_synthetic_truth_when_applicable():
    arts = _fake_arts()
    arts["provenance"]["truth_check"] = {
        "applicable": True,
        "velocity": 0.5,
        "dispersion": 0.35,
        "relative_error_pct": {"velocity": 0.18, "dispersion": 0.08},
    }
    text = build_report_skeleton(arts, "反演 v 与 D")
    assert "合成数据" in text
    assert "不能代表真实场地" in text


def test_verify_detects_injected_wrong_number_in_report():
    """把骨架里的一个数改掉，核验必须抓到（这就是"防止 Writer 引入数值错误"）。"""
    arts = _fake_arts()
    text = build_report_skeleton(arts, "反演 v 与 D")
    tampered = text.replace("0.5009", "0.6012")
    assert tampered != text, "测试自身失效：骨架里没有出现预期的小数形式"
    v = verify_btc_report(tampered, arts)
    assert v["ok"] is False, v
    assert v["numeric"]["n_contradicted"] >= 1, v["numeric"]


def test_verify_detects_missing_section_body():
    """章节标题在、正文空，也要判缺失。

    只检查"标题是否出现"的话，一个被截断的报告会通过核验。
    """
    arts = _fake_arts()
    text = build_report_skeleton(arts, "反演 v 与 D")
    # 把"误差分析"一节的正文清空（保留标题）
    idx = text.find("## 6. 误差分析")
    nxt = text.find("## 7.", idx)
    stripped = text[: idx + len("## 6. 误差分析")] + "\n" + text[nxt:]
    v = verify_btc_report(stripped, arts)
    assert v["ok"] is False, v
    assert "误差分析" in v["missing_sections"], v["missing_sections"]


def test_metric_refs_skip_undefined_r2():
    arts = _fake_arts()
    arts["metrics"]["r2"] = {"value": None, "unit": "1"}
    refs = btc_metric_refs(arts)
    assert "r2" not in refs, refs
    assert "velocity" in refs and refs["velocity"]["unit"] == "m/d"


def test_evidence_table_points_at_real_files():
    """证据来源表的每一项都要有可定位的路径。"""
    arts = _fake_arts()
    text = build_report_skeleton(arts, "反演 v 与 D")
    assert "data/btc_input.csv" in text
    assert ".researchflow/runs/r1/btc_fit/metrics.csv" in text
    assert "SHA-256" in text

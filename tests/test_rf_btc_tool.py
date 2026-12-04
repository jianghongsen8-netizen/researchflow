"""BTC 参数拟合工具（``btc_fit``）的测试。

## 这个文件要防的四类缺陷

接口层的用例防的是"参数被悄悄忽略"；本文件防的缺陷更具体，每一条都是
本案例的真实风险点：

1. **数值假正确。** 拟合跑完了、指标也写出来了，但数值是错的。
   所以这里**不复用** ``rf_case/fit_metrics.csv`` 作为期望值
   （那是既有产物，拿它当期望会把"两边一起错"当成通过），
   而是用 ``numpy`` 从输入 CSV **独立重算** ADE 曲线与 RMSE，
   并与拟合结果交叉验证。另外用合成数据的**已知真值**（v=0.5, D=0.35）
   做物理合理性断言。

2. **读了预生成结果。** 任务书禁止拿既有 ``fit_metrics.csv`` 冒充本次
   计算。用例做法是**改一个观测值**，要求指标必须随之变化 ——
   如果实现里存在"读缓存/读旧文件"的路径，这条会失败。

3. **路径不受约束。** 产物必须归属当前 Project/Run。用例分别尝试
   ``../../`` 越界与绝对路径，要求都被拒绝。

4. **失败被伪装成成功。** 数据不合格、初值越界、缺输入文件这三种情况
   都必须返回 ``ok=False`` 且给出**可分型**的原因，而不是"成功但没有结果"。

## 为什么这些用例不调用模型

工具本身 ``llm_calls=0``（见 provenance）。这里全部是确定性检查，
毫秒到秒级，可以在无网络环境下反复跑。
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import sys
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

from researchflow.tools import get_tool_registry  # noqa: E402
from researchflow.tools.btc_fit import resolve_input_csv, run_btc_fit  # noqa: E402
from researchflow.tools.btc_model import ade_btc  # noqa: E402

#: 合成数据的真值（``rf_case/README.txt`` 与 ``run_case.py`` 记录）。
TRUTH_V = 0.5
TRUTH_D = 0.35
#: 迁移距离。
DISTANCE = 10.0


# --------------------------------------------------------------------------
# 夹具：造一个项目目录
# --------------------------------------------------------------------------


def _read_case_csv() -> tuple[list[float], list[float]]:
    """读 ``rf_case/btc_input.csv``（案例的**输入**数据，不是结果）。"""
    path = REPO / "rf_case" / "btc_input.csv"
    if not path.is_file():
        raise AssertionError(f"缺少案例输入数据：{path}")
    t: list[float] = []
    c: list[float] = []
    with path.open(encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            t.append(float(row["time_d"]))
            c.append(float(row["c_over_c0"]))
    return t, c


def _make_project(tmp_path: Path, csv_text: str | None = None) -> Path:
    """建一个临时项目：``input_files/btc_input.csv`` + ``.researchflow/runs``。"""
    proj = Path(tmp_path) / "btc_case"
    (proj / "input_files").mkdir(parents=True, exist_ok=True)
    if csv_text is None:
        text = (REPO / "rf_case" / "btc_input.csv").read_text(encoding="utf-8-sig")
    else:
        text = csv_text
    (proj / "input_files" / "btc_input.csv").write_text(text, encoding="utf-8")
    return proj


def _spec(out_dir: str = ".researchflow/runs/run-test/btc_fit", **over) -> dict:
    spec = {
        "input_csv": "input_files/btc_input.csv",
        "out_dir": out_dir,
        "distance_m": DISTANCE,
        "data_type": "synthetic",
        "truth": {"velocity": TRUTH_V, "dispersion": TRUTH_D},
    }
    spec.update(over)
    return spec


def _metrics(run_dir: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    with (run_dir / "metrics.csv").open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            out[row["metric"]] = float(row["value"])
    return out


def _run(proj: Path, **over):
    spec = _spec(**over)
    return run_btc_fit(
        spec,
        project_dir=proj,
        mode="subprocess",
        run_id="run-test",
        project_id=proj.name,
    )


# --------------------------------------------------------------------------
# 1. 数值正确性（独立重算 + 真值）
# --------------------------------------------------------------------------


def test_btc_fit_accuracy_is_verified_against_independent_recompute(tmp_path):
    """拟合出的 (v, D) 必须能**独立复算**出同一份指标，且逼近已知真值。

    这条防的是"数值假正确"：不拿既有 ``fit_metrics.csv`` 当期望值
    （那会把"两边一起错"判成通过），而是用 numpy 从原始观测重算
    ADE 预测值与 RMSE，再与工具报告的指标对账。
    """
    proj = _make_project(tmp_path)
    r = _run(proj)
    assert r.ok, f"工具执行失败：{r.error}"
    m = _metrics(proj / ".researchflow/runs/run-test/btc_fit")

    t, c = _read_case_csv()
    v, D = m["velocity"], m["dispersion"]

    # 合成数据的真值已知，参数必须落在真值附近（1% 以内）
    assert abs(v - TRUTH_V) / TRUTH_V < 0.01, f"v={v} 偏离真值 {TRUTH_V} 超过 1%"
    assert abs(D - TRUTH_D) / TRUTH_D < 0.01, f"D={D} 偏离真值 {TRUTH_D} 超过 1%"

    # 用拟合参数独立重算 RMSE 与 R²，与工具报告值逐位对账
    pred = ade_btc(np.asarray(t), v, D, DISTANCE)
    resid = pred - np.asarray(c)
    rmse = float(np.sqrt(np.mean(resid**2)))
    r2 = float(1 - np.sum(resid**2) / np.sum((np.asarray(c) - np.mean(c)) ** 2))
    assert math.isclose(rmse, m["rmse"], rel_tol=1e-9), (
        f"独立重算 RMSE={rmse!r} 与工具报告 {m['rmse']!r} 不一致"
    )
    assert math.isclose(r2, m["r2"], rel_tol=1e-9), (
        f"独立重算 R²={r2!r} 与工具报告 {m['r2']!r} 不一致"
    )

    # 拟合优度必须是"好"的量级（合成数据由同一模型生成）
    assert m["rmse"] < 0.02, f"RMSE={m['rmse']} 过大，拟合可能没收敛"
    assert m["r2"] > 0.99, f"R²={m['r2']} 过低"


def test_btc_fit_does_not_reuse_prerendered_metrics(tmp_path):
    """改动观测值后，指标必须变化 —— 证明每次都是重新计算。

    这条直接防"读取 ``rf_case/fit_metrics.csv`` 冒充新结果"。
    """
    t, c = _read_case_csv()
    proj_a = _make_project(tmp_path / "a")
    r_a = _run(proj_a)
    assert r_a.ok, r_a.error
    base = _metrics(proj_a / ".researchflow/runs/run-test/btc_fit")

    # 造一份被篡改的数据：整体把浓度抬高一截（曲线形状变了）
    rows = ["time_d,c_over_c0"]
    for ti, ci in zip(t, c):
        rows.append(f"{ti},{min(1.0, ci * 0.8 + 0.1)}")
    proj_b = _make_project(tmp_path / "b", "\n".join(rows) + "\n")
    r_b = _run(proj_b)
    assert r_b.ok, r_b.error
    changed = _metrics(proj_b / ".researchflow/runs/run-test/btc_fit")

    assert changed["velocity"] != base["velocity"], (
        "输入数据变了但 v 没变 —— 说明存在复用既有结果的路径"
    )
    assert changed["rmse"] != base["rmse"], "输入数据变了但 RMSE 没变"

    # 逐值确认工具报告的就是这份新数据算出来的
    tt, cc = [], []
    with (proj_b / "input_files" / "btc_input.csv").open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            tt.append(float(row["time_d"]))
            cc.append(float(row["c_over_c0"]))
    pred = ade_btc(np.asarray(tt), changed["velocity"], changed["dispersion"], DISTANCE)
    rmse = float(np.sqrt(np.mean((pred - np.asarray(cc)) ** 2)))
    assert math.isclose(rmse, changed["rmse"], rel_tol=1e-9)


def test_btc_fit_is_deterministic_for_the_same_input(tmp_path):
    """同一输入 → 同一结果。**可复现性是可演示性的前提。**"""
    proj = _make_project(tmp_path)
    r1 = _run(proj, out_dir=".researchflow/runs/run-1/btc_fit")
    r2 = _run(proj, out_dir=".researchflow/runs/run-2/btc_fit")
    assert r1.ok and r2.ok, f"{r1.error} / {r2.error}"
    m1 = _metrics(proj / ".researchflow/runs/run-1/btc_fit")
    m2 = _metrics(proj / ".researchflow/runs/run-2/btc_fit")
    assert m1 == m2, f"同输入两次运行结果不同：{m1} vs {m2}"


# --------------------------------------------------------------------------
# 2. 产物完整性（任务书第 3 节列出的每一项）
# --------------------------------------------------------------------------


def test_btc_fit_produces_every_required_artifact(tmp_path):
    """任务书要求工具输出至少包含：v、D、RMSE、R²、拟合曲线数据、
    拟合图像、参数结果表、数据处理记录、执行状态与错误信息。

    这里逐项核对**磁盘上真的存在**，而不是核对函数返回值里有没有键 ——
    返回值可以来自任何地方，磁盘上的文件才是交付物。
    """
    proj = _make_project(tmp_path)
    r = _run(proj)
    assert r.ok, r.error
    d = proj / ".researchflow/runs/run-test/btc_fit"

    for name in (
        "parameters.csv",
        "metrics.csv",
        "fit_curve.csv",
        "btc_fit.png",
        "processing_log.jsonl",
        "provenance.json",
        "run_spec.json",
        "reproduce.txt",
    ):
        p = d / name
        assert p.is_file(), f"缺少产物 {name}"
        assert p.stat().st_size > 0, f"产物 {name} 是空文件"

    # 参数结果表里有 v / D / RMSE / R² 四项，且每项都带单位
    with (d / "parameters.csv").open(encoding="utf-8") as f:
        rows = {row["metric"]: row for row in csv.DictReader(f)}
    for key in ("velocity", "dispersion", "rmse", "r2"):
        assert key in rows, f"参数结果表缺少 {key}"
        assert rows[key]["unit"], f"{key} 没有单位"
        assert rows[key]["value"], f"{key} 没有值"

    # 曲线数据逐点，含观测/预测/残差，且点数与输入一致
    with (d / "fit_curve.csv").open(encoding="utf-8") as f:
        curve = list(csv.DictReader(f))
    t, c = _read_case_csv()
    assert len(curve) == len(t), f"曲线点数 {len(curve)} 与输入 {len(t)} 不一致"
    assert set(curve[0]) == {"time_d", "observed", "predicted", "residual"}
    # 残差 = 预测 - 观测，逐点核对（对不上说明表格与数值不是同一次计算）
    for row in curve[:10]:
        assert math.isclose(
            float(row["residual"]),
            float(row["predicted"]) - float(row["observed"]),
            rel_tol=1e-9,
            abs_tol=1e-12,
        )

    # 图像是合法 PNG（魔数校验，不做"文件存在就算过"）
    head = (d / "btc_fit.png").read_bytes()[:8]
    assert head == b"\x89PNG\r\n\x1a\n", "btc_fit.png 不是合法 PNG"

    # 数据处理记录：逐步、可读、含关键步骤
    steps = [
        json.loads(line)
        for line in (d / "processing_log.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    names = [s["step"] for s in steps]
    for required in ("start", "read_input", "validate", "fit", "finish"):
        assert required in names, f"处理记录缺少步骤 {required}（实际 {names}）"


def test_btc_fit_provenance_records_run_and_input_identity(tmp_path):
    """产物必须能回答"这份结果属于哪次运行、用的是哪份数据"。

    这条防的是**归属不清**：结果看起来对，但说不清是哪份输入算的，
    也就无法排除"拿了别处的数据/结果"。
    """
    proj = _make_project(tmp_path)
    r = _run(proj)
    assert r.ok, r.error
    prov = json.loads(
        (proj / ".researchflow/runs/run-test/btc_fit/provenance.json").read_text(
            encoding="utf-8"
        )
    )

    # 1) 输入身份 = 真实文件的 SHA-256（不是"算过就算"）
    raw = (proj / "input_files" / "btc_input.csv").read_bytes()
    assert prov["input"]["sha256"] == hashlib.sha256(raw).hexdigest()
    assert prov["input"]["rows_read"] == 81
    assert prov["input"]["rows_used"] == 81

    # 2) 运行身份：RF_RUN_ID / RF_PROJECT_ID 落进产物
    assert prov["environment_variables"]["RF_RUN_ID"] == "run-test"
    assert prov["environment_variables"]["RF_PROJECT_ID"] == proj.name

    # 3) 求解器原始状态被如实记录（不翻译成"成功/失败"两个字）
    solver = prov["fit"]["solver"]
    assert solver["success"] is True
    assert "message" in solver and solver["n_function_evals"] > 0

    # 4) 不调用模型
    assert prov["llm_calls"] == 0

    # 5) 产物哈希与实际文件一致
    for name, meta in prov["artifacts"].items():
        got = hashlib.sha256(
            (proj / ".researchflow/runs/run-test/btc_fit" / name).read_bytes()
        ).hexdigest()
        assert meta["sha256"] == got, f"{name} 的哈希与 provenance 记录不符"


# --------------------------------------------------------------------------
# 3. 数据校验规则真的在生效
# --------------------------------------------------------------------------


def test_btc_fit_rejects_nonfinite_observation_by_default(tmp_path):
    """默认规则下，NaN 观测必须**拒绝计算**。

    与 ``run_case.py`` 的对照：原脚本对 NaN 只抛 ``ValueError`` 且措辞是
    英文内部消息；本工具要给出**结构化**的校验结论（哪一行、什么规则），
    因为返工决策需要这些信息。
    """
    t, c = _read_case_csv()
    rows = ["time_d,c_over_c0"]
    for i, (ti, ci) in enumerate(zip(t, c)):
        rows.append(f"{ti},{'' if i == 10 else ci}")  # 第 10 行留空 → NaN
    proj = _make_project(tmp_path, "\n".join(rows) + "\n")

    r = _run(proj)
    assert not r.ok, "含非有限观测的数据不应该被接受"
    assert r.outputs.get("error_kind") == "data", (
        f"错误分型应为 data，实际 {r.outputs.get('error_kind')!r}"
    )
    vr = r.outputs.get("validation") or {}
    assert vr.get("ok") is False
    assert any(i["rule"] == "require_finite" for i in vr.get("issues", []))

    # 校验失败也要留下记录，返工才有依据
    d = proj / ".researchflow/runs/run-test/btc_fit"
    assert (d / "processing_log.jsonl").is_file(), "校验失败时缺少处理记录"
    assert (d / "validation_report.json").is_file(), "校验失败时缺少校验报告"


def test_btc_fit_can_explicitly_drop_nonfinite_rows(tmp_path):
    """显式设 ``on_nonfinite="drop"`` 时应丢弃该行并继续，且**如实报告丢弃了什么**。

    "拒绝"与"丢弃"都是正当策略，但它们必须由调用方选择、
    并且处理记录里能看出实际丢了哪几行。
    """
    t, c = _read_case_csv()
    rows = ["time_d,c_over_c0"]
    for i, (ti, ci) in enumerate(zip(t, c)):
        rows.append(f"{ti},{'' if i == 10 else ci}")
    proj = _make_project(tmp_path, "\n".join(rows) + "\n")

    r = _run(proj, validation_rules={"on_nonfinite": "drop"})
    assert r.ok, f"显式 drop 后应能完成拟合：{r.error}"
    prov = json.loads(
        (proj / ".researchflow/runs/run-test/btc_fit/provenance.json").read_text(
            encoding="utf-8"
        )
    )
    assert prov["input"]["rows_read"] == 81
    assert prov["input"]["rows_used"] == 80, (
        f"应使用 80 行（丢弃 1 行），实际 {prov['input']['rows_used']}"
    )
    steps = [
        json.loads(line)
        for line in (
            proj / ".researchflow/runs/run-test/btc_fit/processing_log.jsonl"
        ).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    drop_steps = [s for s in steps if s["step"] == "validate"]
    assert drop_steps and drop_steps[0]["validation"]["dropped"], (
        "丢弃了行但处理记录里没有说明丢了哪一行"
    )


def test_btc_fit_rejects_out_of_range_concentration(tmp_path):
    """浓度超出 [0,1] 必须被拒 —— 这通常意味着**选错了列**。

    静默算下去会得到一组看起来正常的参数，而数据根本不是归一化浓度。
    """
    t, c = _read_case_csv()
    rows = ["time_d,c_over_c0"]
    for i, (ti, ci) in enumerate(zip(t, c)):
        rows.append(f"{ti},{5.0 if i == 5 else ci}")  # 5.0 越界
    proj = _make_project(tmp_path, "\n".join(rows) + "\n")
    r = _run(proj)
    assert not r.ok
    assert any(
        i["rule"] == "concentration_range"
        for i in (r.outputs.get("validation") or {}).get("issues", [])
    )


def test_btc_fit_accepts_a_genuinely_decimated_curve(tmp_path):
    """合法但点少的曲线（12 点）应当能拟合成功。

    这条是上面几条"拒绝"用例的**反面对照**：防止把校验写得过严，
    把正常数据也挡掉。只有拒绝没有接受，等于把工具写成摆设。
    """
    t, c = _read_case_csv()
    idx = list(range(0, len(t), 7))[:12]
    rows = ["time_d,c_over_c0"] + [f"{t[i]},{c[i]}" for i in idx]
    proj = _make_project(tmp_path, "\n".join(rows) + "\n")
    r = _run(proj)
    assert r.ok, f"合法的 12 点曲线被拒绝：{r.error}"
    m = _metrics(proj / ".researchflow/runs/run-test/btc_fit")
    # 点少 → 精度下降是正常的，但真值附近仍应合理（放宽到 5%）
    assert abs(m["velocity"] - TRUTH_V) / TRUTH_V < 0.05


# --------------------------------------------------------------------------
# 4. 路径与归属约束
# --------------------------------------------------------------------------


def test_btc_fit_rejects_output_dir_escaping_the_project(tmp_path):
    """``out_dir`` 越出项目目录必须被拒绝。

    产物归属"当前 Project + Run"不是一句约定：越界写入会让产物跑到别的
    项目里，而界面按项目扫描时看不到它，表现为"算完了但没有结果"。
    """
    proj = _make_project(tmp_path)
    r = _run(proj, out_dir="../../escaped/btc_fit")
    assert not r.ok, "越界的 out_dir 不应被接受"
    assert "越出" in r.error or "越界" in r.error, f"错误说明不清楚：{r.error}"
    assert not (Path(tmp_path).parent / "escaped").exists(), (
        "越界路径竟然真的被写入了"
    )


def test_btc_fit_rejects_absolute_output_dir(tmp_path):
    """绝对路径的 ``out_dir`` 必须被拒绝。"""
    proj = _make_project(tmp_path)
    target = str(Path(tmp_path) / "abs_out")
    r = _run(proj, out_dir=target)
    assert not r.ok, "绝对路径的 out_dir 不应被接受"
    assert not Path(target).exists()


def test_btc_fit_reports_missing_input_instead_of_guessing(tmp_path):
    """没有可用输入数据时，必须**报错**而不是回退到任何既有结果文件。

    这条是"不得使用预先生成的结果冒充本次运行产物"的守门用例。
    分两种情况，两条都要覆盖：

    * 计划指了一个不存在的输入文件 → 报"文件不存在"；
    * 计划没指定输入文件 → 按候选名找，找不到就报"找不到"，**不猜**。
    """
    proj = Path(tmp_path) / "empty_proj"
    (proj / "input_files").mkdir(parents=True)
    # 故意放一份"看起来像结果"的文件，确认它不会被当成输入
    (proj / "input_files" / "fit_metrics.csv").write_text(
        "metric,value,unit\nvelocity,0.5009,m/d\n", encoding="utf-8"
    )

    # 情况一：显式指定了一个不存在的输入
    r = _run(proj)
    assert not r.ok
    assert "不存在" in r.error, f"错误说明不清楚：{r.error}"

    # 情况二：完全不指定输入 → 按候选名找 → 找不到就报错
    r2 = run_btc_fit(
        {"out_dir": ".researchflow/runs/run-test/btc_fit"},
        project_dir=proj,
        run_id="run-test",
    )
    assert not r2.ok
    assert "找不到" in r2.error, f"错误说明不清楚：{r2.error}"

    # 候选清单里不能出现任何"结果"类文件名 —— 否则就是拿结果当输入
    found, tried = resolve_input_csv(proj)
    assert found == ""
    assert not any("metrics" in x for x in tried), (
        f"输入候选里出现了结果文件：{tried}"
    )


# --------------------------------------------------------------------------
# 5. 失败分型（返工路由的依据）
# --------------------------------------------------------------------------


def test_btc_fit_classifies_bad_initial_guess_as_config_error(tmp_path):
    """初值越界属于**配置问题**，必须与"数据问题"分型。

    编排层的返工路由依赖这个区分：数据问题要找数据，配置问题要找 Engineer。
    只给一个"失败"，返工就只能盲目回退到同一个节点。
    """
    proj = _make_project(tmp_path)
    r = _run(proj, fit={"initial": {"velocity": 99.0, "dispersion": 0.6}})
    assert not r.ok
    assert r.outputs.get("error_kind") in ("config", "compute"), (
        f"错误分型不合理：{r.outputs.get('error_kind')!r}"
    )
    assert "初值" in r.error, f"错误说明应指出是初值问题：{r.error}"


def test_btc_fit_surfaces_solver_failure_without_pretending_success(tmp_path):
    """求解器报失败时，工具必须 ``ok=False``，不得给出数值结果。

    但**允许**（并且应该）列出它尝试过的值 —— 排查需要它。
    禁止的是把 failed 当成 success。
    """
    proj = _make_project(tmp_path)
    # max_nfev=1 让求解器在一次求值后就被迫停下
    r = _run(proj, fit={"max_nfev": 1, "initial": {"velocity": 0.4, "dispersion": 0.6}})
    if r.ok:
        # SciPy 有可能在 1 次求值内就满足收敛判据（此时 success=True 是真实的）。
        # 这时不能算失败，但也不能跳过核对：数值仍需与独立重算一致。
        m = _metrics(proj / ".researchflow/runs/run-test/btc_fit")
        t, c = _read_case_csv()
        pred = ade_btc(np.asarray(t), m["velocity"], m["dispersion"], DISTANCE)
        rmse = float(np.sqrt(np.mean((pred - np.asarray(c)) ** 2)))
        assert math.isclose(rmse, m["rmse"], rel_tol=1e-9)
        return
    assert r.outputs.get("error_kind") in ("compute", "config"), r.outputs
    assert not (proj / ".researchflow/runs/run-test/btc_fit/parameters.csv").exists(), (
        "求解失败却写出了参数结果表 —— 下游会把它当成有效结果"
    )


# --------------------------------------------------------------------------
# 6. 工具注册表
# --------------------------------------------------------------------------


def test_btc_fit_is_registered_and_owned_by_engineer_only():
    """工具必须注册、且**只有 Engineer** 有权调用。

    "不新增 Agent 角色"是本任务的硬约束：拟合能力挂在现有 Engineer 上，
    而不是新造一个"BTC Agent"。这条断言把它钉住。
    """
    reg = get_tool_registry()
    assert "btc_fit" in reg.ids(), f"btc_fit 未注册；已注册 {reg.ids()}"

    spec = reg.get("btc_fit")
    assert spec.owner_agents == ["engineer"], (
        f"btc_fit 的调用者应为 ['engineer']，实际 {spec.owner_agents}"
    )
    assert spec.runner is not None and callable(spec.runner)
    # 它真的会执行代码，必须诚实标注
    assert spec.executes_code is True
    assert spec.requires_authorization is True

    # 任务书要求的输入项都在契约里
    names = {p.name for p in spec.params}
    for required in (
        "input_csv",
        "columns",
        "distance_m",
        "fit",
        "validation_rules",
        "out_dir",
    ):
        assert required in names, f"工具输入契约缺少 {required}"

    # 任务书要求的输出项都在契约里
    for key in ("velocity", "dispersion", "rmse", "r2", "artifacts", "processing_log"):
        assert key in spec.outputs, f"工具输出契约缺少 {key}"


def test_tool_registry_and_agent_declarations_agree():
    """Agent 声明的 ``allowed_tools`` 与工具声明的 ``owner_agents`` 必须一致。

    两边不一致的表现是"工具注册了却调不动"，或"Agent 声明了一个不存在的
    工具"——两者都不会在运行时报错，只会让功能静默失效。
    """
    from researchflow.agents import build_all
    from researchflow.tools.registry import get_tool_registry as _reg

    problems = _reg().validate_against_agents(build_all())
    assert not problems, "工具与 Agent 的声明不一致：\n  " + "\n  ".join(problems)

    engineer = next(s for s in build_all() if s.agent_id == "engineer")
    assert "btc_fit" in engineer.allowed_tools


def test_tool_catalog_hides_the_runner_from_planner():
    """给 Planner 的工具目录里**不能**出现实现对象。

    与 Agent 目录同一取舍：把 runner 塞进 prompt 既浪费 token，
    也会诱导模型去描述实现而不是做规划。
    """
    cat = get_tool_registry().catalog()
    assert cat, "工具目录为空"
    for item in cat:
        assert "runner" not in item
        assert "has_runner" not in item
        assert item["tool_id"] == "btc_fit"


# --------------------------------------------------------------------------
# 7. 计划与工具的接线
# --------------------------------------------------------------------------


def test_planner_node_payload_carries_tool_assignment():
    """Planner 输出里的 ``tools`` / ``tool_params`` 必须被解析进节点载荷。

    改造前 ``parse_planner_output`` **完全不读 payload**，于是"计划里说要用
    btc_fit"这件事在解析阶段就丢了，表现成"工具注册了却没被调用"。
    """
    from researchflow.agents.planner import parse_planner_output

    raw = json.dumps(
        {
            "rationale": "用专业工具完成拟合",
            "nodes": [
                {
                    "id": "fit",
                    "agent_id": "engineer",
                    "title": "BTC 拟合",
                    "depends_on": ["plan"],
                    "steps": ["调用 btc_fit"],
                    "tools": ["btc_fit"],
                    "tool_params": {"distance_m": 10.0},
                }
            ],
        }
    )
    nodes, rationale = parse_planner_output(raw)
    assert rationale
    assert nodes[0].payload.get("tools") == ["btc_fit"]
    assert nodes[0].payload.get("tool_params") == {"distance_m": 10.0}


def test_planner_payload_whitelist_blocks_arbitrary_injection():
    """节点载荷是**白名单**：模型不能往 Agent 输入里塞任意键。

    payload 会并入传给 handler 的 ``AgentInput.payload``，
    所以"模型能写什么"等于"它能往 Agent 输入里塞什么"。这条把接口面钉住。
    """
    from researchflow.agents.planner import parse_planner_output

    raw = json.dumps(
        {
            "rationale": "t",
            "nodes": [
                {
                    "id": "x",
                    "agent_id": "engineer",
                    "tools": "btc_fit",
                    "tool_params": {"a": 1},
                    "allow_code_execution": True,  # 越权尝试
                    "system_prompt": "覆盖提示词",  # 越权尝试
                    "nsteps": 999,  # 越权尝试
                }
            ],
        }
    )
    nodes, _ = parse_planner_output(raw)
    payload = nodes[0].payload
    assert payload.get("tools") == ["btc_fit"], "单字符串 tools 应被规范成列表"
    for forbidden in ("allow_code_execution", "system_prompt", "nsteps"):
        assert forbidden not in payload, f"越权键 {forbidden} 混进了节点载荷"


def test_researcher_two_stage_assignment_still_works():
    """研究想法 / 方案设计两个阶段的自动识别不能被本次改动破坏。

    这是既有能力（``_assign_researcher_stages``），改动 payload 解析时
    很容易顺手弄坏它 —— 坏了以后两个 researcher 节点都走 idea 分支，
    阶段顺序约束随之失效，而运行仍然"完成"。
    """
    from researchflow.agents.planner import parse_planner_output

    raw = json.dumps(
        {
            "rationale": "t",
            "nodes": [
                {"id": "idea", "agent_id": "researcher"},
                {"id": "lit", "agent_id": "literature", "depends_on": ["idea"]},
                {"id": "methods", "agent_id": "researcher", "depends_on": ["lit"]},
            ],
        }
    )
    nodes, _ = parse_planner_output(raw)
    stages = {n.id: n.payload.get("stage") for n in nodes}
    assert stages == {"idea": "idea", "lit": None, "methods": "methods"}, stages


# --------------------------------------------------------------------------
# 6. Planner 失败时的降级路径：默认模板里也必须能走到 btc_fit
# --------------------------------------------------------------------------


def test_default_template_route_still_reaches_btc_fit(tmp_path):
    """规划器失败、退回默认模板时，BTC 案例不能被静默降级成通用分析。

    ## 为什么单独测这一条

    正常路径是 Planner 读懂需求、在 engineer 节点上写 ``tools: ["btc_fit"]``。
    但 Planner 是一次 LLM 调用 —— 它超时、返回非 JSON、或说"不需要工具"时，
    编排器会退回 :func:`default_research_workflow`。那个模板里
    **没有任何工具载荷**，engineer 只能靠 ``requirement`` 文本做关键词匹配。

    如果这条路上匹配不上，发生的事情是"运行顺利完成、状态绿色、产物是
    一段通用分析代码"，而用户要的 v / D / RMSE / R² 一个都没有 ——
    没有任何报错。这类静默降级是最难发现的一类失败。

    判据分两段：
      1. 默认模板里有 engineer 节点，且节点载荷里带 ``requirement``
         （否则 engineer 连"这次要做什么"都读不到，工具选择必然为空）；
      2. 用真实需求文本调 ``select_tools``，必须唯一命中 ``btc_fit``。
    """
    from researchflow.orchestrator.workflows import default_research_workflow
    from researchflow.tools.registry import select_tools

    plan = default_research_workflow()
    eng = [n for n in plan.nodes if n.agent_id == "engineer"]
    assert eng, "默认模板里必须有 engineer 节点，否则降级后工具根本没有执行者"

    requirement = (
        "用一维对流弥散方程（ADE）拟合 BTC 突破曲线，反演孔隙流速 v 与"
        "弥散系数 D，给出 RMSE、R²、拟合曲线图与参数结果表。"
    )
    tool_ids, reason = select_tools(
        get_tool_registry(), agent_id="engineer", requested=[], text=requirement
    )
    assert tool_ids == ["btc_fit"], (
        f"默认模板路径下没能唯一命中 btc_fit（实际 {tool_ids}，理由：{reason}）。"
        "这会让 BTC 需求静默降级成通用代码分析。"
    )


def test_engineer_receives_the_requirement_even_without_planner_payload(tmp_path):
    """降级路径上 engineer 拿到的载荷里必须有 ``requirement``。

    这是上一条的前提条件，单独测是因为它由**编排引擎**决定
    （``_payload_for``），不在工具或 Agent 里。默认模板的 engineer
    节点 ``payload`` 是空的，一旦引擎停止注入 requirement，
    工具选择就只能看到空文本 —— 于是所有关键词匹配全部落空。

    注意方法名是 ``_payload_for``（不是 ``_payload_for_node``）：
    引擎里那个方法经历过一次重命名，而本测试没跟着改，
    结果它成了"调用一个不存在的方法"—— 测试失败的原因与它要防的缺陷
    完全无关，等于这道防线整条失效。
    """
    from researchflow.agents import build_all
    from researchflow.core.context import TaskContext
    from researchflow.core.registry import AgentRegistry
    from researchflow.core.runtime import AgentRuntime
    from researchflow.core.safety import ExecutionPolicy
    from researchflow.orchestrator.engine import Budget, Orchestrator, RunLimits
    from researchflow.orchestrator.workflows import default_research_workflow

    reg = AgentRegistry()
    for spec in build_all():
        reg.register(spec)

    requirement = "反演一维 ADE 的孔隙流速 v 与弥散系数 D"
    ctx = TaskContext(run_id="t", requirement=requirement)
    rt = AgentRuntime(
        denario=None, project_dir=tmp_path, policy=ExecutionPolicy()
    )
    orch = Orchestrator(
        registry=reg, context=ctx, runtime=rt,
        limits=RunLimits(), budget=Budget(),
    )
    plan = default_research_workflow()
    orch.plan = plan
    ctx.plan = plan.to_dict()
    orch._mark_planning_done(plan)

    node = next(n for n in plan.nodes if n.agent_id == "engineer")
    payload = orch._payload_for(node)
    assert payload.get("requirement") == requirement, (
        f"engineer 节点载荷里没有 requirement（实际键：{sorted(payload)}）——"
        "降级路径下工具选择会看到空文本"
    )

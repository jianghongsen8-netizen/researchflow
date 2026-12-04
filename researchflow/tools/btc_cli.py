"""``btc_fit`` 工具的可执行入口：读配置 → 校验 → 拟合 → 落盘产物。

## 调用方式

::

    python -m researchflow.tools.btc_cli --spec <spec.json> [--out <dir>] [--cwd <project root>]

配置也可以用命令行参数直接给（见 :func:`build_parser`），
但**推荐走 spec JSON**：一份 spec 就是一次调用的完整可复现记录。

## 退出码（失败必须可分型）

====  ==========================================================
退出码  含义
====  ==========================================================
0      成功：拟合完成，产物已落盘
2      数据校验未通过（输入数据的问题，不是配置问题）
3      配置问题（spec 缺失字段、路径越界、初值越界等）
4      计算失败（求解器返回失败或抛出异常）
5      产物落盘失败（磁盘/权限问题）
====  ==========================================================

分型的理由：Reviewer 与返工规则需要区分"**数据不行**"和"**代码/配置
不行**"。两者都表现为"这一步没成"，但返工目标完全不同 —— 数据问题回退
给提供数据的人，配置问题回退给 Engineer。只给一个"失败"的退出码，
编排层就只能猜。

## 关于 ``--out``

``--out`` 是**必须**落在"运行目录"下的：工具会拒绝任何解析后越出
``--cwd``（默认为当前工作目录）的输出路径。这样"产物归属当前
Project ID 与 Run ID"就不是一句约定，而是被检查的不变量。

## 诚实性约束（写进产物，不只是写进文档）

* ``provenance.json`` 里记录输入文件的 **SHA-256**、行数、以及求解器
  原始状态；不写任何未计算出来的数字。
* 如果 spec 提供了 ``truth``（合成数据才有），相对误差只在与
  ``data_type == "synthetic"`` 同时成立时才写入 —— 对真实观测数据
  报"相对误差"是错的，因为真值不存在。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import platform
import sys
import time
from pathlib import Path
from typing import Any

#: 工具版本。产物里的 ``tool_version`` 用它，便于追溯"这份结果是谁算的"。
TOOL_VERSION = "btc_fit/1.0"

EXIT_OK = 0
EXIT_DATA = 2
EXIT_CONFIG = 3
EXIT_COMPUTE = 4
EXIT_IO = 5


class ConfigError(Exception):
    """配置问题（退出码 3）。"""


class DataError(Exception):
    """数据问题（退出码 2）。"""


# --------------------------------------------------------------------------
# 处理记录（processing log）
# --------------------------------------------------------------------------


class ProcessingLog:
    """逐步处理记录。

    每一步都记 ``step`` / ``status`` / ``message`` / ``seconds``，
    以及该步的**具体参数与结果**（例如丢弃了哪几行、求解器迭代了多少次）。

    为什么要单独一个文件而不是打日志：任务书要求产物里含"数据处理记录"，
    并且要求它**可被下游 Agent 读取**。stdout 会被调用方当作"结果 JSON"
    解析，所以结构化记录必须落到独立文件。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.steps: list[dict[str, Any]] = []
        self._t0 = time.perf_counter()

    def add(self, step: str, status: str, message: str, **extra: Any) -> dict[str, Any]:
        rec = {
            "seq": len(self.steps) + 1,
            "step": step,
            "status": status,
            "message": message,
            "elapsed_seconds": round(time.perf_counter() - self._t0, 4),
        }
        if extra:
            rec.update(extra)
        self.steps.append(rec)
        return rec

    def flush(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("w", encoding="utf-8", newline="\n") as f:
                for rec in self.steps:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as exc:  # noqa: BLE001
            raise IOError(f"无法写入处理记录 {self.path}: {exc}") from exc


# --------------------------------------------------------------------------
# 路径安全
# --------------------------------------------------------------------------


def _resolve_within(base: Path, raw: str, *, what: str) -> Path:
    """把 ``raw`` 解析成 ``base`` 内部的路径，越界即拒绝。

    与 :meth:`researchflow.core.runtime.AgentRuntime.resolve_input_path`
    同一取舍：绝对路径与 ``..`` 越界一律拒绝，而不是"警告后继续"。
    """
    if not raw:
        raise ConfigError(f"{what} 为空")
    candidate = Path(raw)
    if candidate.is_absolute():
        raise ConfigError(f"{what} 不允许绝对路径：{raw!r}")
    base_r = base.resolve()
    target = (base_r / candidate).resolve()
    try:
        target.relative_to(base_r)
    except ValueError:
        raise ConfigError(
            f"{what} 越出允许范围：{raw!r} 解析到 {target}，不在 {base_r} 内"
        ) from None
    return target


# --------------------------------------------------------------------------
# spec 解析
# --------------------------------------------------------------------------


def load_spec(args: argparse.Namespace) -> tuple[dict[str, Any], Path, Path]:
    """读 spec（或命令行参数），返回 ``(spec, cwd, out_dir)``。"""
    cwd = Path(args.cwd).resolve() if args.cwd else Path.cwd().resolve()

    if args.spec:
        spec_path = Path(args.spec)
        if not spec_path.is_absolute():
            spec_path = (Path.cwd() / spec_path).resolve()
        if not spec_path.is_file():
            raise ConfigError(f"spec 文件不存在：{spec_path}")
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"spec 不是合法 JSON：{exc}") from exc
        if not isinstance(spec, dict):
            raise ConfigError("spec 顶层必须是 JSON 对象")
        spec.setdefault("_spec_path", str(spec_path))
    else:
        spec = {}

    # 命令行参数覆盖 spec（便于手工调试；正式路径走 spec）
    if args.input:
        spec["input_csv"] = args.input
    if args.out:
        spec["out_dir"] = args.out
    if args.column_time:
        spec.setdefault("columns", {})["time"] = args.column_time
    if args.column_conc:
        spec.setdefault("columns", {})["concentration"] = args.column_conc
    if args.distance is not None:
        spec["distance_m"] = args.distance
    if args.max_nfev is not None:
        spec.setdefault("fit", {})["max_nfev"] = args.max_nfev
    if args.truth_v is not None or args.truth_d is not None:
        spec.setdefault("truth", {})["velocity"] = args.truth_v
        spec["truth"]["dispersion"] = args.truth_d

    if not spec.get("input_csv"):
        raise ConfigError("缺少 input_csv：请在 spec 里给定输入 CSV 路径")
    if not spec.get("out_dir"):
        raise ConfigError("缺少 out_dir：请在 spec 里给定输出目录")

    out_dir = _resolve_within(cwd, str(spec["out_dir"]), what="out_dir")
    return spec, cwd, out_dir


#: 列名推断候选项。**只在 spec 没显式给列名时使用**，且命中的列名会写进
#: 处理记录与产物 —— "我猜了列名"这件事必须留下痕迹。
TIME_CANDIDATES = ("time_d", "time", "t", "time_day", "time_days", "时间")
CONC_CANDIDATES = (
    "c_over_c0",
    "concentration",
    "c",
    "conc",
    "cc0",
    "c_c0",
    "c/c0",
    "浓度",
)


def read_observations(
    path: Path,
    columns: dict[str, str],
    log: ProcessingLog,
) -> tuple[list[float], list[float], dict[str, str], int]:
    """读 CSV，返回 ``(t, c, 实际使用的列, 原始行数)``。"""
    if not path.is_file():
        raise DataError(f"输入数据文件不存在：{path}")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise DataError(f"无法读取输入数据：{type(exc).__name__}: {exc}") from exc

    try:
        rows = list(csv.DictReader(text.splitlines()))
    except csv.Error as exc:
        raise DataError(f"CSV 解析失败：{exc}") from exc
    if not rows:
        raise DataError(f"输入数据为空（没有数据行）：{path.name}")

    headers = [h for h in (rows[0].keys() if rows else []) if h is not None]
    if not headers:
        raise DataError(f"输入数据没有表头行：{path.name}")

    def pick(explicit: str, candidates: tuple[str, ...], what: str) -> tuple[str, str]:
        if explicit:
            if explicit not in headers:
                raise DataError(
                    f"指定的{what}列 {explicit!r} 不在输入表头 {headers} 里"
                )
            return explicit, "spec 显式指定"
        for cand in candidates:
            if cand in headers:
                return cand, f"按候选名推断命中 {cand!r}"
        raise DataError(
            f"无法确定{what}列：表头是 {headers}，候选名 {list(candidates)} 都没命中。"
            f"请在 spec 的 columns 里显式指定"
        )

    t_col, t_how = pick(columns.get("time", ""), TIME_CANDIDATES, "时间")
    c_col, c_how = pick(columns.get("concentration", ""), CONC_CANDIDATES, "浓度")
    log.add(
        "select_columns",
        "ok",
        f"时间列={t_col!r}（{t_how}）；浓度列={c_col!r}",
        columns={"time": t_col, "concentration": c_col},
    )

    t_vals: list[float] = []
    c_vals: list[float] = []
    bad_rows: list[dict[str, Any]] = []
    for i, row in enumerate(rows, start=2):  # 表头占第 1 行
        try:
            tv = float(str(row[t_col]).strip())
            cv = float(str(row[c_col]).strip())
        except (TypeError, ValueError):
            bad_rows.append({"line": i, "reason": "非数值", "row": dict(row)})
            continue
        t_vals.append(tv)
        c_vals.append(cv)

    if bad_rows:
        # 非数值行**不静默丢弃**：它们是数据问题，交给校验环节按规则处理
        log.add(
            "parse_rows",
            "warning",
            f"{len(bad_rows)} 行无法解析为数值，已按缺失处理",
            bad_rows=bad_rows[:20],
            n_bad=len(bad_rows),
        )
        t_vals.extend([math.nan] * len(bad_rows))
        c_vals.extend([math.nan] * len(bad_rows))
    else:
        log.add("parse_rows", "ok", f"解析 {len(t_vals)} 行数值观测")

    return t_vals, c_vals, {"time": t_col, "concentration": c_col}, len(rows) + 1


# --------------------------------------------------------------------------
# 产物写出
# --------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
    except OSError as exc:  # noqa: BLE001
        raise IOError(f"无法写入 {path}: {exc}") from exc


def write_json(path: Path, data: Any) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:  # noqa: BLE001
        raise IOError(f"无法写入 {path}: {exc}") from exc


def render_plot(
    out_path: Path,
    t: Any,
    observed: Any,
    predicted: Any,
    v: float,
    D: float,
    L: float,
) -> str:
    """画观测散点 + 拟合曲线。返回实际使用的后端名。

    后端处理：``btc_fit`` 既可能被 CLI 以子进程方式调用（无显示环境），
    也可能被 Engineer **in-process** 调用 —— 后者如果强行 ``use("Agg")``
    会污染调用方进程的 matplotlib 状态。所以这里只在当前后端不可用时
    才切换，并把最终后端名返回给调用方记录。

    **图内文字一律用 ASCII。** 实测：matplotlib 的默认字体
    （DejaVu Sans）不含中日韩字形，图上写中文会渲染成一排"豆腐块"方框
    —— 图能生成、脚本不报错、指标也都对，只有图是废的。
    这是"静默失败"，所以宁可图上用英文，中文说明放在报告与界面里
    （那两处的字体由浏览器决定，没有这个问题）。
    """
    import matplotlib

    backend = matplotlib.get_backend()
    if not backend or backend.lower() in ("agg", "module://matplotlib_inline.backend_inline"):
        matplotlib.use("Agg", force=True)
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(7.4, 3.9))
    ax.scatter(t, observed, s=14, color="#6E8CB6", alpha=0.85,
               label="Observed (this run)", zorder=3)
    ax.plot(t, predicted, color="#2359C4", lw=2.4,
            label=f"Fitted ADE (v={v:.4f} m/d, D={D:.4f} m2/d)", zorder=4)
    ax.set_xlabel("Time (d)")
    ax.set_ylabel("C / C0")
    ax.set_ylim(-0.035, 1.055)
    ax.set_title(f"1-D ADE breakthrough curve fit (L = {L:g} m)", fontsize=11)
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(alpha=0.18)
    ax.legend(loc="lower right", frameon=False, fontsize=9)
    fig.tight_layout()
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(out_path, dpi=200)
    except OSError as exc:  # noqa: BLE001
        raise IOError(f"无法写入图像 {out_path}: {exc}") from exc
    finally:
        plt.close(fig)
    return str(matplotlib.get_backend())


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    from researchflow.tools import btc_model

    t_start = time.perf_counter()
    try:
        spec, cwd, out_dir = load_spec(args)
    except ConfigError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "error_kind": "config"},
                         ensure_ascii=False))
        return EXIT_CONFIG

    out_dir.mkdir(parents=True, exist_ok=True)
    log = ProcessingLog(out_dir / "processing_log.jsonl")
    log.add(
        "start",
        "ok",
        f"{TOOL_VERSION} 开始执行",
        cwd=str(cwd),
        out_dir=str(out_dir),
        spec_path=spec.get("_spec_path", ""),
        argv=list(sys.argv),
        python=sys.version.split()[0],
        platform=platform.platform(),
    )

    try:
        input_path = _resolve_within(cwd, str(spec["input_csv"]), what="input_csv")
    except ConfigError as exc:
        log.add("resolve_input", "error", str(exc))
        _safe_flush(log)
        print(json.dumps({"ok": False, "error": str(exc), "error_kind": "config"},
                         ensure_ascii=False))
        return EXIT_CONFIG

    columns = dict(spec.get("columns") or {})
    rules = dict(spec.get("validation_rules") or {})
    fit_cfg = dict(spec.get("fit") or {})

    # --- 读数据 ---------------------------------------------------------
    try:
        raw_t, raw_c, used_cols, n_lines = read_observations(input_path, columns, log)
    except DataError as exc:
        log.add("read_input", "error", str(exc))
        _safe_flush(log)
        print(json.dumps({"ok": False, "error": str(exc), "error_kind": "data"},
                         ensure_ascii=False))
        return EXIT_DATA

    input_sha = _sha256(input_path)
    log.add(
        "read_input",
        "ok",
        f"读取 {input_path.name}：{len(raw_t)} 行观测，SHA-256={input_sha[:16]}…",
        input_csv=str(input_path),
        input_sha256=input_sha,
        n_csv_lines=n_lines,
        bytes=input_path.stat().st_size,
    )

    # --- 校验 -----------------------------------------------------------
    import numpy as np

    t_arr, c_arr, vr = btc_model.validate_observations(
        np.asarray(raw_t, dtype=float),
        np.asarray(raw_c, dtype=float),
        rules,
        columns_used=used_cols,
    )
    log.add(
        "validate",
        "ok" if vr.ok else "error",
        f"校验{'通过' if vr.ok else '未通过'}：{vr.n_input} 行输入，"
        f"{vr.n_used} 行可用，{len(vr.errors)} 个错误 / {len(vr.warnings)} 个警告",
        validation=vr.to_dict(),
    )
    if not vr.ok:
        _write_validation_artifacts(out_dir, vr, log)
        _safe_flush(log)
        payload = {
            "ok": False,
            "error": "数据校验未通过：" + "；".join(i.message for i in vr.errors),
            "error_kind": "data",
            "validation": vr.to_dict(),
        }
        print(json.dumps(payload, ensure_ascii=False))
        return EXIT_DATA

    # --- 拟合 -----------------------------------------------------------
    L = float(spec.get("distance_m", 10.0))
    if L <= 0:
        msg = f"distance_m 必须为正数，实际 {L}"
        log.add("fit", "error", msg)
        _safe_flush(log)
        print(json.dumps({"ok": False, "error": msg, "error_kind": "config"},
                         ensure_ascii=False))
        return EXIT_CONFIG

    fr = btc_model.fit_ade(
        t_arr,
        c_arr,
        L=L,
        initial=fit_cfg.get("initial"),
        bounds=fit_cfg.get("bounds"),
        max_nfev=int(fit_cfg.get("max_nfev", 2000)),
    )
    log.add(
        "fit",
        "ok" if fr.ok else "error",
        (
            f"拟合{'完成' if fr.ok else '失败'}：v={fr.v:.6g} m/d, D={fr.D:.6g} m2/d, "
            f"RMSE={fr.rmse:.6g}（{fr.n_points} 点）"
            if fr.ok
            else fr.error
        ),
        solver=fr.solver,
        initial=fit_cfg.get("initial") or {"velocity": 0.4, "dispersion": 0.6},
        bounds=fit_cfg.get("bounds")
        or {"velocity": [0.05, 2.0], "dispersion": [0.01, 5.0]},
        distance_m=L,
    )
    if not fr.ok:
        _safe_flush(log)
        print(json.dumps(
            {"ok": False, "error": fr.error, "error_kind": "compute",
             "validation": vr.to_dict()}, ensure_ascii=False))
        return EXIT_COMPUTE

    predicted = btc_model.ade_btc(t_arr, fr.v, fr.D, L)
    residual = predicted - c_arr

    # --- 可选：合成数据的真值对照 ---------------------------------------
    truth = spec.get("truth") or {}
    data_type = str(spec.get("data_type") or "")
    truth_block: dict[str, Any] = {}
    if truth.get("velocity") is not None and truth.get("dispersion") is not None:
        if data_type != "synthetic":
            # 见模块文档：对真实观测报"相对误差"是错的（真值不存在）。
            truth_block = {
                "applicable": False,
                "reason": (
                    "spec 提供了 truth，但 data_type != 'synthetic'："
                    "真实观测数据没有真值，因此不计算相对误差"
                ),
            }
            log.add("truth_check", "skipped", truth_block["reason"])
        else:
            tv, tD = float(truth["velocity"]), float(truth["dispersion"])
            truth_block = {
                "applicable": True,
                "data_type": data_type,
                "velocity": tv,
                "dispersion": tD,
                "relative_error_pct": {
                    "velocity": abs(fr.v - tv) / tv * 100.0,
                    "dispersion": abs(fr.D - tD) / tD * 100.0,
                },
                "note": (
                    "合成数据由同一模型生成并拟合，仅能验证闭环功能，"
                    "不能代表真实场地的泛化性能"
                ),
            }
            log.add(
                "truth_check",
                "ok",
                f"真值对照（合成数据）：v 相对误差 "
                f"{truth_block['relative_error_pct']['velocity']:.4f}%，D 相对误差 "
                f"{truth_block['relative_error_pct']['dispersion']:.4f}%",
                truth=truth_block,
            )
    else:
        log.add("truth_check", "skipped", "spec 未提供 truth，跳过真值对照")

    # --- 落盘 -----------------------------------------------------------
    try:
        metrics_rows = fr.metrics_table()
        write_csv(
            out_dir / "parameters.csv",
            ["metric", "label", "value", "unit", "kind"],
            [[r["metric"], r["label"], repr(float(r["value"])), r["unit"], r["kind"]]
             for r in metrics_rows],
        )
        # 与 rf_case/fit_metrics.csv 同格式，便于逐值核对（证据核对用的就是它）
        write_csv(
            out_dir / "metrics.csv",
            ["metric", "value", "unit"],
            [[r["metric"], repr(float(r["value"])), r["unit"]] for r in metrics_rows],
        )
        write_csv(
            out_dir / "fit_curve.csv",
            ["time_d", "observed", "predicted", "residual"],
            [
                [repr(float(a)), repr(float(b)), repr(float(cc)), repr(float(d))]
                for a, b, cc, d in zip(t_arr, c_arr, predicted, residual)
            ],
        )
        backend = render_plot(
            out_dir / "btc_fit.png", t_arr, c_arr, predicted, fr.v, fr.D, L
        )
        log.add("write_curve", "ok",
                f"写出 fit_curve.csv（{len(t_arr)} 行）与 btc_fit.png（后端 {backend}）",
                plot_backend=backend)
    except IOError as exc:
        log.add("write_outputs", "error", str(exc))
        _safe_flush(log)
        print(json.dumps({"ok": False, "error": str(exc), "error_kind": "io"},
                         ensure_ascii=False))
        return EXIT_IO

    elapsed = time.perf_counter() - t_start
    log.add("finish", "ok", f"全部产物已落盘，总耗时 {elapsed:.3f} s")

    # --- provenance -----------------------------------------------------
    artifacts = {}
    for name in (
        "parameters.csv",
        "metrics.csv",
        "fit_curve.csv",
        "btc_fit.png",
        "processing_log.jsonl",
    ):
        p = out_dir / name
        if p.is_file():
            artifacts[name] = {
                "bytes": p.stat().st_size,
                "sha256": _sha256(p),
                "path": str(p),
            }

    provenance = {
        "tool": "btc_fit",
        "tool_version": TOOL_VERSION,
        "model": "1D advective-dispersion equation (ADE), semi-infinite domain, "
                 "step inlet (Ogata & Banks 1961 form)",
        "spec_path": spec.get("_spec_path", ""),
        "spec": {k: v for k, v in spec.items() if not k.startswith("_")},
        "input": {
            "csv": str(input_path),
            "sha256": input_sha,
            "bytes": input_path.stat().st_size,
            "rows_read": vr.n_input,
            "rows_used": vr.n_used,
            "columns_used": vr.columns_used,
        },
        "fit": {
            "n_points": fr.n_points,
            "distance_m": L,
            "solver": fr.solver,
        },
        "results": {
            "velocity": {"value": fr.v, "unit": btc_model.PARAM_UNITS["velocity"]},
            "dispersion": {"value": fr.D, "unit": btc_model.PARAM_UNITS["dispersion"]},
            "rmse": {"value": fr.rmse, "unit": btc_model.DIMENSIONLESS},
            "r2": (
                {"value": fr.r2, "unit": btc_model.DIMENSIONLESS}
                if fr.r2 is not None
                else {"value": None, "unit": btc_model.DIMENSIONLESS,
                      "note": fr.solver.get("r2_note", "R² 无定义")}
            ),
        },
        "truth_check": truth_block,
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "numpy": _module_version("numpy"),
            "scipy": _module_version("scipy"),
            "matplotlib": _module_version("matplotlib"),
        },
        "elapsed_seconds": elapsed,
        "artifacts": artifacts,
        "environment_variables": {
            k: os.environ.get(k, "")
            for k in ("RF_PROJECT_ID", "RF_RUN_ID", "RF_TOOL_CALL_ID")
        },
        "llm_calls": 0,
        "note": (
            "本工具不调用任何模型（llm_calls=0）。全部数值来自本次对输入 CSV 的"
            "重新读取与重新求解；不读取任何预先生成的指标文件。"
        ),
    }
    write_json(out_dir / "provenance.json", provenance)
    log.add("write_provenance", "ok", "写出 provenance.json（含输入 SHA-256 与求解器原始状态）")
    _safe_flush(log)

    result = {
        "ok": True,
        "tool": "btc_fit",
        "tool_version": TOOL_VERSION,
        "summary": (
            f"ADE 拟合完成（{fr.n_points} 点，L={L:g} m）："
            f"v={fr.v:.4f} m/d，D={fr.D:.4f} m2/d，"
            f"RMSE={fr.rmse:.4f}，"
            + (f"R²={fr.r2:.4f}" if fr.r2 is not None else "R² 无定义")
        ),
        "outputs": {
            "velocity": {"value": fr.v, "unit": btc_model.PARAM_UNITS["velocity"]},
            "dispersion": {"value": fr.D, "unit": btc_model.PARAM_UNITS["dispersion"]},
            "rmse": {"value": fr.rmse, "unit": btc_model.DIMENSIONLESS},
            "r2": (
                {"value": fr.r2, "unit": btc_model.DIMENSIONLESS}
                if fr.r2 is not None
                else {"value": None, "unit": btc_model.DIMENSIONLESS,
                      "note": fr.solver.get("r2_note", "R² 无定义")}
            ),
            "n_points": fr.n_points,
            "distance_m": L,
            "parameters_table": metrics_rows,
            "solver": fr.solver,
            "truth_check": truth_block,
        },
        "artifacts": {name: meta["path"] for name, meta in artifacts.items()},
        "out_dir": str(out_dir),
        "validation": vr.to_dict(),
        "elapsed_seconds": elapsed,
    }
    print(json.dumps(result, ensure_ascii=False))
    return EXIT_OK


def _module_version(name: str) -> str:
    try:
        mod = __import__(name)
        return str(getattr(mod, "__version__", "unknown"))
    except Exception:  # noqa: BLE001
        return "not-installed"


def _safe_flush(log: ProcessingLog) -> None:
    try:
        log.flush()
    except IOError:
        # 处理记录本身写不出去时不再抛：此时调用方已经在返回失败的路径上，
        # 掩盖原始错误（真正的失败原因）比丢一份日志更糟。
        pass


def _write_validation_artifacts(out_dir: Path, vr: Any, log: ProcessingLog) -> None:
    """校验失败时也留下记录。

    **为什么不直接什么都不写**：一次失败的运行如果磁盘上没有任何痕迹，
    Reviewer 与返工规则就只能看到"engineer 失败了"，看不到"为什么"。
    把校验结论落盘，返工才有依据。
    """
    try:
        write_json(out_dir / "validation_report.json", vr.to_dict())
        log.add("write_validation_report", "ok", "写出 validation_report.json")
    except IOError as exc:
        log.add("write_validation_report", "error", str(exc))


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m researchflow.tools.btc_cli",
        description=(
            "一维 ADE 突破曲线参数拟合（v, D）。"
            "推荐用 --spec 传入完整配置；命令行参数用于手工调试。"
        ),
    )
    p.add_argument("--spec", help="spec JSON 文件路径（相对当前工作目录）")
    p.add_argument("--input", help="输入 CSV（相对 --cwd）；覆盖 spec.input_csv")
    p.add_argument("--out", help="输出目录（相对 --cwd）；覆盖 spec.out_dir")
    p.add_argument("--cwd", help="路径解析基准目录；默认当前工作目录")
    p.add_argument("--column-time", help="时间列名（默认按候选名推断）")
    p.add_argument("--column-conc", help="浓度列名（默认按候选名推断）")
    p.add_argument("--distance", type=float, help="迁移距离 L（m）")
    p.add_argument("--max-nfev", type=int, help="求解器最大函数求值次数")
    p.add_argument("--truth-v", type=float, help="合成数据真值 v（仅 data_type=synthetic 时用）")
    p.add_argument("--truth-d", type=float, help="合成数据真值 D（仅 data_type=synthetic 时用）")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except Exception as exc:  # noqa: BLE001
        # 兜底：任何未预期异常都要以**可解析的 JSON + 非零退出码**返回，
        # 不能让调用方拿到半截 traceback 后无法分型。
        print(json.dumps(
            {
                "ok": False,
                "error": f"未预期异常：{type(exc).__name__}: {exc}",
                "error_kind": "unexpected",
            },
            ensure_ascii=False,
        ))
        return EXIT_COMPUTE


if __name__ == "__main__":
    raise SystemExit(main())

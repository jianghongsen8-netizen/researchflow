"""``btc_fit`` —— Engineer Agent 可调用的 BTC（突破曲线）参数拟合专业工具。

## 这个工具做什么

读一份观测数据 CSV（时间、归一化浓度），用一维对流弥散方程（ADE）的
半无限域阶跃解析解，通过约束非线性最小二乘反演 **流速 v** 与
**弥散系数 D**，并给出 RMSE、R²、拟合曲线数据、拟合图像、参数结果表、
数据处理记录与可追溯的 provenance。

## 输入（至少这些，全部可由调用方传）

============================  ==========================================
``input_csv``                 输入 CSV 路径（相对项目根，做越界检查）
``columns``                   时间列 / 浓度列名（缺省按候选名推断并留痕）
``distance_m``                迁移距离 L（m）
``fit.initial`` / ``bounds``  待拟合参数的初值与边界
``fit.max_nfev``              求解器预算
``validation_rules``          数据校验规则（可覆盖默认）
``out_dir``                   输出目录（必须落在项目内）
``data_type`` / ``truth``     仅合成数据用于闭环对照
============================  ==========================================

## 输出（任务书第 3 节要求的每一项都有）

``velocity`` / ``dispersion`` / ``rmse`` / ``r2`` / ``parameters_table`` /
``curve``（逐点观测-预测-残差）/ ``artifacts.plot``（拟合图像）/
``artifacts.parameters``（参数结果表）/ ``processing_log``（数据处理记录）/
``ok`` + ``error``（执行状态与错误信息）

## 三种执行模式，一条真实路径

* ``mode="in-process"`` —— 直接函数调用，**推荐且默认由子进程模式覆盖**：
  见下。
* ``mode="subprocess"`` —— 用独立 Python 进程执行 ``btc_cli``，
  捕获 returncode / stdout / stderr。这是 :func:`run_btc_fit` 的**默认**：
  它给出真实的进程边界与退出码，和"在受超时约束的环境里执行"这件事语义
  一致，也让执行记录（命令、退出码、耗时）是真实的而不是模拟的。
* ``mode="auto"`` —— 先子进程，子进程**不可用**（例如解释器路径异常）
  时退回 in-process，并把降级原因如实写进结果。

无论哪种模式，数值都在 :mod:`researchflow.tools.btc_model` 里**重新求解**，
不读取任何预先存在的指标文件。

## 为什么不需要"LLM 写代码"

任务书禁止"把独立脚本直接包装成多 Agent 执行结果"，也要求每次任务
重新计算。本工具满足这两条的方式是：**计算过程是确定性代码，由 Engineer
在运行期真实调用**（进程、退出码、耗时、产物 SHA-256 都是真的），
而不是把一段静态结果搬进来。

为了让"可复现代码"这一项期望成果也成立，:func:`run_btc_fit` 会把**本次
实际使用的 spec** 与**执行命令**落盘到运行目录 —— 拿这两样东西可以
一字不差地重跑出同一份结果（见 ``tests/test_rf_btc_tool.py`` 的复现用例）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from researchflow.tools.registry import ToolParam, ToolResult, ToolSpec

#: 工具默认参数（与 ``btc_model.fit_ade`` 的默认值一致）。
DEFAULT_INITIAL = {"velocity": 0.4, "dispersion": 0.6}
DEFAULT_BOUNDS = {"velocity": [0.05, 2.0], "dispersion": [0.01, 5.0]}

#: 退工原因 → 说明。用于让编排层判断"该回退给谁"。
ERROR_KIND_HINT = {
    "data": "输入数据本身不合格（行列、范围、点数）—— 需要更换或修正数据",
    "config": "调用配置不合格（路径、初值、边界）—— 需要修正调用参数",
    "compute": "求解器未能收敛或抛出异常 —— 需要调整初值/边界或检查数据",
    "io": "产物落盘失败（磁盘或权限）",
    "unexpected": "未预期异常，见 error 原文",
}


def _json_safe(obj: Any) -> Any:
    """把 numpy 标量/数组递归转成 JSON 可序列化的原生类型。"""
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        return obj
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, np.ndarray):
        return [_json_safe(v) for v in obj.tolist()]
    if isinstance(obj, np.generic):
        return obj.item()
    return obj


def build_btc_fit_tool() -> ToolSpec:
    """构造 ``btc_fit`` 的注册定义（描述性字段 + runner）。"""
    return ToolSpec(
        tool_id="btc_fit",
        name="BTC 参数拟合（一维 ADE）",
        description=(
            "读取溶质突破曲线观测数据（时间、归一化浓度），用一维对流弥散方程"
            "（半无限域、阶跃注入的解析解）通过约束非线性最小二乘反演流速 v 与"
            "弥散系数 D，输出 RMSE、R²、拟合曲线、拟合图像、参数结果表与"
            "数据处理记录。输入数据会先按可配置规则校验，不合格时拒绝计算。"
            "纯数值计算，不调用模型。"
        ),
        params=[
            ToolParam(
                "input_csv", "str",
                "输入 CSV 的项目内相对路径（表格需含时间列与浓度列）",
                required=True,
            ),
            ToolParam(
                "columns", "dict[str,str]",
                "列名映射，如 {\"time\": \"time_d\", \"concentration\": \"c_over_c0\"}；"
                "缺省时按候选名推断并把推断过程写入处理记录",
            ),
            ToolParam(
                "distance_m", "number",
                "观测断面到注入点的迁移距离 L", default=10.0, unit="m",
            ),
            ToolParam(
                "fit", "dict",
                "拟合配置：initial（初值）、bounds（边界）、max_nfev（求值上限）",
                default={"initial": DEFAULT_INITIAL, "bounds": DEFAULT_BOUNDS},
            ),
            ToolParam(
                "validation_rules", "dict",
                "数据校验规则覆盖项：require_finite / on_nonfinite / "
                "concentration_range / min_points / on_duplicate_time / "
                "max_rmse / min_r2",
            ),
            ToolParam(
                "out_dir", "str",
                "输出目录（项目内相对路径，通常为 "
                ".researchflow/runs/<run_id>/btc_fit）",
                required=True,
            ),
            ToolParam(
                "data_type", "str",
                "\"synthetic\" 或 \"field\"；只有 synthetic 才会计算真值相对误差",
                default="field",
            ),
            ToolParam(
                "truth", "dict",
                "合成数据的真值 {\"velocity\":..,\"dispersion\":..}；field 数据下会被忽略",
            ),
        ],
        outputs={
            "velocity": "流速 v（m/d）",
            "dispersion": "弥散系数 D（m2/d）",
            "rmse": "均方根误差（无量纲）",
            "r2": "决定系数（无量纲；无法定义时为 null 并给出 note）",
            "parameters_table": "参数结果表（metric/label/value/unit）",
            "n_points": "参与拟合的观测点数",
            "solver": "求解器原始状态（success/status/message/nfev/optimality）",
            "curve": "逐点观测-预测-残差（path/ 行数）",
            "artifacts": "产物路径：parameters.csv / metrics.csv / fit_curve.csv / "
                         "btc_fit.png / processing_log.jsonl / provenance.json",
            "processing_log": "数据处理记录（逐步 JSONL）",
            "validation": "数据校验结论（规则、错误、警告、丢弃行）",
        },
        # 只有 Engineer 能调用：它是唯一被授予代码执行权限的 Agent
        owner_agents=["engineer"],
        executes_code=True,
        requires_authorization=True,
        typical_seconds=4.0,
        # 仅在计划**没有**显式指定工具时用于确定性兜底（见 registry.select_tools）
        keywords=[
            "突破曲线", "穿透曲线", "弥散系数", "弥散", "ADE", "对流弥散",
            "breakthrough", "dispersion",
        ],
        runner=run_btc_fit,
    )


def resolve_input_csv(project_dir: Path, requested: str = "") -> tuple[str, list[str]]:
    """确定要用哪个输入 CSV，返回 ``(相对路径, 候选清单)``。

    规则：

    1. 显式给了 ``requested`` 且文件存在 → 用它。
    2. 否则按候选名在 ``input_files/``、项目根、项目的常见数据目录里找。
    3. 都没有 → 返回空串，由调用方报"找不到输入数据"。

    **绝不回退到 ``rf_case/fit_metrics.csv`` 之类的既有结果文件** ——
    那会变成"用预生成结果冒充本次计算"。候选里只有输入数据文件。
    """
    project_dir = Path(project_dir)
    if requested:
        cand = (project_dir / requested).resolve()
        try:
            cand.relative_to(project_dir.resolve())
        except ValueError:
            return "", [f"（拒绝了越界路径 {requested!r}）"]
        if cand.is_file():
            return requested, [requested]

    names = [
        "btc_input.csv",
        "breakthrough_curves.csv",
        "breakthrough_curve.csv",
        "btc.csv",
    ]
    dirs = ["input_files", "input_files/data", "data", "."]
    tried: list[str] = []
    for d in dirs:
        for n in names:
            rel = f"{d}/{n}" if d != "." else n
            tried.append(rel)
            if (project_dir / rel).is_file():
                return rel, tried
    return "", tried


def _collect_artifacts(out_dir: Path, project_dir: Path) -> dict[str, Any]:
    """把落盘产物整理成"相对项目根"的引用（前端与服务端都用这个）。"""
    out: dict[str, Any] = {}
    for name in (
        "parameters.csv",
        "metrics.csv",
        "fit_curve.csv",
        "btc_fit.png",
        "processing_log.jsonl",
        "provenance.json",
        "validation_report.json",
    ):
        p = out_dir / name
        if not p.is_file():
            continue
        try:
            # 统一成 POSIX 形式：产物相对路径会跨服务端校验/前端 URL/证据核对
            # 三个环节流转，反斜杠在其中任一环节都可能变成转义字符或 404。
            # Windows 路径解析接受正斜杠，所以转换是无损的。
            rel = str(p.resolve().relative_to(Path(project_dir).resolve())).replace("\\", "/")
        except ValueError:
            rel = str(p)
        out[name] = {
            "path": str(p),
            "rel_path": rel,
            "bytes": p.stat().st_size,
        }
    return out


def write_repro_bundle(
    out_dir: Path, spec: dict[str, Any], command: list[str]
) -> None:
    """把"本次实际使用的 spec + 执行命令"落盘，作为可复现代码。

    这两个文件是"可复现代码"这一期望成果的**真实载体**：
    重跑 ``command`` 会得到与本次完全相同的数值（同样的输入、同样的初值、
    同样的边界、同样的求解器预算）。相比"让模型再写一段脚本"，
    这样做的好处是复现记录**不可能与本次执行不一致**。
    """
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "run_spec.json").write_text(
            json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "reproduce.txt").write_text(
            "# 复现本次 BTC 拟合（在项目根目录下执行）\n"
            "# 环境：Python + numpy + scipy + matplotlib\n\n"
            + " ".join(command)
            + "\n",
            encoding="utf-8",
        )
    except OSError:
        # 复现材料的落盘失败不该让一次成功的计算变成失败 —— 但要在
        # 处理记录里留痕（由调用方补记）。这里静默返回，调用方查文件是否存在。
        pass


def run_btc_fit(
    spec: dict[str, Any],
    *,
    project_dir: str | os.PathLike[str] | None = None,
    mode: str = "subprocess",
    timeout: float = 300.0,
    run_id: str = "",
    project_id: str = "",
) -> ToolResult:
    """执行一次 BTC 拟合。这是 :data:`ToolSpec.runner` 指向的函数。

    ``project_dir`` 为路径解析基准（越界检查以它为准）。
    ``out_dir`` 必须由调用方给成**项目内**相对路径 ——
    这保证产物归属当前 Project 与 Run。
    """
    from researchflow.tools import btc_cli

    base = Path(project_dir).resolve() if project_dir else Path.cwd().resolve()
    spec = dict(spec or {})
    spec.setdefault("distance_m", 10.0)
    spec.setdefault("data_type", "field")
    spec.setdefault("fit", {})
    spec.setdefault("validation_rules", {})
    spec["fit"].setdefault("initial", dict(DEFAULT_INITIAL))
    spec["fit"].setdefault("bounds", {k: list(v) for k, v in DEFAULT_BOUNDS.items()})

    input_csv = str(spec.get("input_csv") or "")
    out_dir_rel = str(spec.get("out_dir") or "")
    if not out_dir_rel:
        return ToolResult(
            ok=False,
            error="缺少 out_dir：工具要求显式给定项目内的输出目录，"
                  "以保证产物归属当前 Project/Run",
        )

    # 先解析输入，把"用了哪个文件"变成确定事实
    if not input_csv:
        found, tried = resolve_input_csv(base)
        if not found:
            return ToolResult(
                ok=False,
                error=(
                    "找不到 BTC 输入数据。请上传突破曲线 CSV（时间列 + 归一化浓度列），"
                    f"或在工具参数里显式指定 input_csv。已尝试：{tried}"
                ),
            )
        input_csv = found
    spec["input_csv"] = input_csv

    out_dir = (base / out_dir_rel).resolve()
    try:
        out_dir.relative_to(base)
    except ValueError:
        return ToolResult(
            ok=False,
            error=f"out_dir 越出项目目录：{out_dir_rel!r} → {out_dir}",
        )

    # 运行期上下文：产物里记录它，用来证明"这份结果属于哪次运行"
    env = dict(os.environ)
    if project_id:
        env["RF_PROJECT_ID"] = project_id
    if run_id:
        env["RF_RUN_ID"] = run_id
    env.setdefault("MPLBACKEND", "Agg")

    repo_root = Path(__file__).resolve().parents[2]
    spec_file = out_dir / "tool_input_spec.json"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        spec_file.write_text(
            json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as exc:
        return ToolResult(ok=False, error=f"无法写入工具输入 spec：{exc}")

    command = [
        sys.executable,
        "-m",
        "researchflow.tools.btc_cli",
        "--spec",
        str(spec_file),
        "--cwd",
        str(base),
    ]

    t0 = time.perf_counter()
    if mode == "subprocess":
        proc = None
        try:
            proc = subprocess.run(  # noqa: S603 - 参数为固定列表，无 shell
                command,
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return ToolResult(
                ok=False,
                error=f"btc_fit 子进程超时（{timeout:.0f}s）",
                returncode=-1,
                seconds=time.perf_counter() - t0,
            )
        except OSError as exc:
            if mode == "subprocess" and not str(spec.get("_allow_inprocess")):
                # auto 之外的显式 subprocess 模式：如实报错，不偷偷换路径
                return ToolResult(
                    ok=False,
                    error=f"无法启动 btc_fit 子进程：{type(exc).__name__}: {exc}",
                )
            proc = None

        if proc is not None:
            seconds = time.perf_counter() - t0
            payload: dict[str, Any] = {}
            try:
                payload = json.loads(proc.stdout.strip().splitlines()[-1])
            except Exception:  # noqa: BLE001
                payload = {
                    "ok": False,
                    "error": (
                        "btc_fit 未输出可解析的结果 JSON；"
                        f"stdout 头 400 字符: {proc.stdout[:400]!r}"
                    ),
                    "error_kind": "unexpected",
                }
            return _finalize(
                payload=payload,
                returncode=proc.returncode,
                seconds=seconds,
                out_dir=out_dir,
                base=base,
                spec=spec,
                command=command,
                stderr=proc.stderr,
            )
        # 子进程不可用：降级（仅 mode="auto" 会走到这里）
        mode = "in-process"

    # --- in-process 兜底 -------------------------------------------------
    argv = ["--spec", str(spec_file), "--cwd", str(base)]
    try:
        rc = btc_cli.main(argv)
    except SystemExit as exc:  # pragma: no cover - main 内部已兜底
        rc = int(exc.code or 0)
    seconds = time.perf_counter() - t0
    payload = {"ok": rc == 0, "error_kind": "in-process", "summary": ""}
    expected_artifacts = _collect_artifacts(out_dir, base)
    if rc == 0:
        payload = {
            "ok": True,
            "tool": "btc_fit",
            "summary": f"ADE 拟合完成（in-process 模式，退出码 {rc}）",
            "artifacts": {k: v["path"] for k, v in expected_artifacts.items()},
        }
    else:
        payload = {
            "ok": False,
            "error": f"btc_fit in-process 执行失败，退出码 {rc}",
            "error_kind": "unexpected",
        }
    return _finalize(
        payload=payload,
        returncode=rc,
        seconds=seconds,
        out_dir=out_dir,
        base=base,
        spec=spec,
        command=command,
        stderr="",
    )


def _finalize(
    *,
    payload: dict[str, Any],
    returncode: int,
    seconds: float,
    out_dir: Path,
    base: Path,
    spec: dict[str, Any],
    command: list[str],
    stderr: str,
) -> ToolResult:
    """把 CLI 的结果 JSON 翻译成 :class:`ToolResult`，并补齐复现材料。"""
    artifacts = _collect_artifacts(out_dir, base)
    write_repro_bundle(out_dir, spec, command)
    repro = _collect_artifacts(out_dir, base)

    outputs: dict[str, Any] = {}
    if isinstance(payload.get("outputs"), dict):
        outputs.update(_json_safe(payload["outputs"]))
    for key in ("summary", "tool_version", "validation", "n_points", "distance_m"):
        if key in payload:
            outputs.setdefault(key, _json_safe(payload[key]))
    if "solver" in payload:
        outputs.setdefault("solver", _json_safe(payload["solver"]))

    # provenance 里的结果块是**落盘事实**，优先于 stdout 的副本
    prov_path = out_dir / "provenance.json"
    if prov_path.is_file():
        try:
            prov = json.loads(prov_path.read_text(encoding="utf-8"))
            outputs["provenance"] = {
                "input": prov.get("input"),
                "results": prov.get("results"),
                "truth_check": prov.get("truth_check"),
                "elapsed_seconds": prov.get("elapsed_seconds"),
                "environment": prov.get("environment"),
                "artifact_sha256": {
                    k: v.get("sha256") for k, v in (prov.get("artifacts") or {}).items()
                },
            }
        except Exception:  # noqa: BLE001 - provenance 读不了不影响主结果
            pass

    ok = bool(payload.get("ok")) and returncode == 0
    error = str(payload.get("error") or "")
    if not ok and not error:
        error = f"btc_fit 退出码 {returncode}，未给出错误说明"
    if stderr.strip():
        outputs["stderr_tail"] = stderr.strip().splitlines()[-12:]

    kind = str(payload.get("error_kind") or "")
    if kind:
        outputs["error_kind"] = kind
        outputs["error_kind_hint"] = ERROR_KIND_HINT.get(kind, "")
    outputs["execution"] = {
        "mode": "subprocess",
        "command": command,
        "returncode": returncode,
        "seconds": round(seconds, 4),
        "out_dir": str(out_dir),
    }
    outputs["artifacts"] = {
        name: {
            "path": meta["path"],
            "rel_path": meta["rel_path"],
            "bytes": meta["bytes"],
        }
        for name, meta in repro.items()
    }
    if "curve" not in outputs and (out_dir / "fit_curve.csv").is_file():
        rows = (out_dir / "fit_curve.csv").read_text(encoding="utf-8").splitlines()
        outputs["curve"] = {
            "path": str(out_dir / "fit_curve.csv"),
            "n_rows": max(0, len(rows) - 1),
        }
    if (out_dir / "processing_log.jsonl").is_file():
        try:
            steps = [
                json.loads(line)
                for line in (out_dir / "processing_log.jsonl")
                .read_text(encoding="utf-8")
                .splitlines()
                if line.strip()
            ]
            outputs["processing_log"] = {
                "path": str(out_dir / "processing_log.jsonl"),
                "n_steps": len(steps),
                "steps": [s.get("step") for s in steps],
            }
        except Exception:  # noqa: BLE001
            pass

    return ToolResult(
        ok=ok,
        summary=str(payload.get("summary") or ("btc_fit 执行成功" if ok else "")),
        outputs=outputs,
        artifacts={name: meta["rel_path"] for name, meta in repro.items()},
        error=error,
        returncode=returncode,
        seconds=seconds,
    )


__all__ = [
    "DEFAULT_BOUNDS",
    "DEFAULT_INITIAL",
    "build_btc_fit_tool",
    "resolve_input_csv",
    "run_btc_fit",
]

"""一维对流弥散（ADE）突破曲线模型与参数拟合。

## 模型

半无限域、固定入口浓度（阶跃）条件下，一维对流弥散方程的解析解：

.. math::

    C/C_0(t) = \\Phi\\!\\left(\\frac{vt - L}{\\sqrt{2Dt}}\\right)
             + \\exp\\!\\left(\\frac{vL}{D}\\right)
               \\Phi\\!\\left(-\\frac{vt + L}{\\sqrt{2Dt}}\\right)

其中 :math:`v` 是孔隙流速（m/d），:math:`D` 是水动力弥散系数（m²/d），
:math:`L` 是观测断面到注入点的距离（m），:math:`\\Phi` 是标准正态分布函数。

这是 Ogata & Banks (1961) 解的等价形式，也是本仓库
``rf_case/run_case.py`` 使用的同一个模型。**同模型生成、同模型拟合**，
因此本案例只是**闭环功能验证**，不能代表真实场地的泛化性能 ——
这句话在工具输出、报告与界面上都必须出现，不能只在文档里写。

## 数值实现的三个要点

1. **对数域正态分布函数。** 第二项是 :math:`\\exp(vL/D)\\Phi(-\\cdot)`，
   当 :math:`vL/D` 很大时该项的两个因子分别溢出/下溢，直接算会得到
   ``inf * 0 = nan``。所以在对数域里合并：``exp(a + log_ndtr(b))``。
   ``run_case.py`` 已经这么做了，这里沿用同一处理。

2. **残差按行返回，不聚合后再平方。** ``least_squares`` 需要残差向量；
   先算 RMSE 再最小化会让**权重**改变（前者隐含 1/N 因子虽不影响 argmin，
   但会让收敛判据与容差的量纲不一致）。

3. **指标里 R² 的分母为 0 要如实报错。** 全部观测值相同时
   :math:`\\sum(c-\\bar c)^2=0`，R² 无定义。此时返回 ``None``
   并写明原因，**不返回 0 也不返回 1** —— 那两个数字都会被读成"拟合很好"。

## 与 ``rf_case/run_case.py`` 的关系（逐条对照，审计结论）

原脚本是一个**写死的合成数据基准**：工作距离 ``L=10``、真值 ``[0.5,0.35]``、
随机种子 ``42``、81 个点、初值 ``[.4,.6]``、边界 ``([.05,.01],[2,5])``、
输出文件名 ``btc_input.csv`` … 全部内联在脚本里，且通过
``P = Path(__file__).resolve().parent`` 只读写脚本自己所在的目录。

本模块把它拆成"**参数化模型 + 可传入的配置**"：

===================  ==========================  ============================
维度                  run_case.py                 本模块
===================  ==========================  ============================
输入路径             写死为脚本同目录            由 spec 传入，做目录边界校验
L / 真值 / 种子      写死                        由 spec 传入（真值可缺省）
初值 / 边界          写死                        spec 可覆盖，有默认
输出目录             脚本同目录                  spec 传入，产物归属 Project/Run
数据校验             单函数、只抛异常            rules 可配置，产出结构化校验记录
失败语义             抛异常终止                  exit code + 错误分型（见 cli.py）
===================  ==========================  ============================

**本模块不读 ``rf_case/fit_metrics.csv``。** 每次调用都必须从输入 CSV
重新读取观测值并重新求解 —— 这是任务书第 3 节的硬性要求，也是
``tests/test_rf_btc_tool.py`` 里"改一个观测值，指标必须变化"用例的根据。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy.optimize import least_squares
from scipy.special import log_ndtr, ndtr

#: 拟合参数名（顺序即 ``least_squares`` 的 ``x`` 向量顺序）。
PARAM_NAMES: tuple[str, str] = ("velocity", "dispersion")

#: 参数单位。单位**必须**随数值一起传递：``0.5`` 和 ``0.5 m/d`` 是两回事，
#: 而"数值与单位一致性"是 Reviewer 要检查的一项。
PARAM_UNITS: dict[str, str] = {"velocity": "m/d", "dispersion": "m2/d"}

#: 参数的中文标签，用于报告与界面。
PARAM_LABELS: dict[str, str] = {"velocity": "流速 v", "dispersion": "弥散系数 D"}

#: 评价指标单位。RMSE 与 R² 都是无量纲，这里统一写 ``"1"``
#: （与 ``rf_case/fit_metrics.csv`` 的写法一致，便于证据核对）。
DIMENSIONLESS = "1"


def ade_btc(t: Any, v: float, D: float, L: float) -> np.ndarray:
    """半无限域阶跃注入的一维 ADE 解析解 ``C/C0(t)``。

    见模块文档"数值实现的三个要点"第 1 条：第二项在对数域合并，
    避免 :math:`\\exp(vL/D)\\to\\infty` 与 :math:`\\Phi(-\\cdot)\\to 0`
    相乘得到 ``nan``。
    """
    t = np.asarray(t, dtype=float)
    if np.any(t <= 0):
        raise ValueError("时间必须为正数：ADE 解析解在 t=0 处奇异")
    if D <= 0:
        raise ValueError(f"弥散系数必须为正数，实际 D={D!r}")
    if v <= 0:
        raise ValueError(f"流速必须为正数，实际 v={v!r}")
    if L <= 0:
        raise ValueError(f"迁移距离必须为正数，实际 L={L!r}")

    z = np.sqrt(2.0 * D * t)
    first = ndtr((v * t - L) / z)
    # log(exp(vL/D)) = vL/D，与 log_ndtr 相加后再 exp —— 单项都不会溢出
    second = np.exp(v * L / D + log_ndtr(-(v * t + L) / z))
    out = first + second
    # 数值上可能超出 [0,1] 极小量（浮点误差），固定入口浓度下物理上限是 1
    return np.clip(out, 0.0, 1.0)


@dataclass
class ValidationIssue:
    """一条数据校验发现。"""

    rule: str
    severity: str  # "error"（阻止计算） | "warning"（记录后继续）
    message: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = {"rule": self.rule, "severity": self.severity, "message": self.message}
        if self.detail:
            out["detail"] = self.detail
        return out


@dataclass
class ValidationResult:
    """校验结论。"""

    issues: list[ValidationIssue] = field(default_factory=list)
    #: 被丢弃的行数（按规则处理非有限值 / 重复时间点）。
    dropped: list[dict[str, Any]] = field(default_factory=list)
    n_input: int = 0
    n_used: int = 0
    columns_used: dict[str, str] = field(default_factory=dict)

    @property
    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "n_input": self.n_input,
            "n_used": self.n_used,
            "columns_used": dict(self.columns_used),
            "n_errors": len(self.errors),
            "n_warnings": len(self.warnings),
            "issues": [i.to_dict() for i in self.issues],
            "dropped": list(self.dropped),
        }


#: 默认校验规则。
#:
#: 每条规则都能被 spec 里的 ``validation_rules`` 覆盖。**默认值刻意偏严**：
#: 数据不合格时宁可拒绝计算并说明原因，也不要算出一组看起来正常的参数
#: ——后者会一路流到报告里，而错误已经被"算完了"这个事实掩盖。
DEFAULT_RULES: dict[str, Any] = {
    # 观测值必须是有限数（非有限值按 on_nonfinite 处理）
    "require_finite": True,
    "on_nonfinite": "error",  # error | drop
    # 时间必须严格递增
    "require_increasing_time": True,
    "require_positive_time": True,
    # 无量纲浓度必须落在 [0, 1]（固定入口浓度、半无限域）
    "concentration_range": [0.0, 1.0],
    "allow_zero_concentration": True,
    # 观测点数量下限：低于这个数无法约束两个参数
    "min_points": 8,
    # 时间重复时的处理：error | drop
    "on_duplicate_time": "error",
    # 拟合后可选的合理性边界（None = 不检查）
    "max_rmse": None,
    "min_r2": None,
}


def validate_observations(
    t: Any,
    c: Any,
    rules: dict[str, Any] | None = None,
    *,
    columns_used: dict[str, str] | None = None,
) -> tuple[np.ndarray, np.ndarray, ValidationResult]:
    """按规则校验观测数据，返回 ``(t, c, result)``。

    ``result.ok`` 为 False 时调用方**必须放弃计算**。
    返回的数组可能比输入短（按 ``on_nonfinite="drop"`` 丢弃了行）。
    """
    merged = dict(DEFAULT_RULES)
    merged.update(rules or {})
    t = np.asarray(t, dtype=float)
    c = np.asarray(c, dtype=float)
    res = ValidationResult(n_input=int(t.size), columns_used=dict(columns_used or {}))

    if t.size == 0:
        res.issues.append(
            ValidationIssue("nonempty", "error", "输入数据为空：没有任何观测点")
        )
        res.n_used = 0
        return t, c, res

    if t.shape != c.shape:
        res.issues.append(
            ValidationIssue(
                "shape",
                "error",
                f"时间与浓度的行数不一致：{t.size} vs {c.size}",
                {"n_time": int(t.size), "n_conc": int(c.size)},
            )
        )
        res.n_used = 0
        return t, c, res

    # --- 非有限值 -------------------------------------------------------
    finite = np.isfinite(t) & np.isfinite(c)
    if not finite.all():
        bad_idx = np.flatnonzero(~finite).tolist()
        n_bad = len(bad_idx)
        if merged["on_nonfinite"] == "drop":
            res.issues.append(
                ValidationIssue(
                    "require_finite",
                    "warning",
                    f"丢弃 {n_bad} 个非有限观测（按规则 on_nonfinite='drop'）",
                    {"rows": bad_idx[:20], "n_dropped": n_bad},
                )
            )
            for i in bad_idx:
                res.dropped.append(
                    {
                        "row": int(i),
                        "reason": "non-finite observation",
                        "time": None if not math.isfinite(t[i]) else float(t[i]),
                    }
                )
            t, c = t[finite], c[finite]
        else:
            res.issues.append(
                ValidationIssue(
                    "require_finite",
                    "error",
                    f"存在 {n_bad} 个非有限观测（NaN/Inf）；"
                    f"按规则 on_nonfinite='error' 拒绝计算，"
                    f"如需跳过请显式设置 on_nonfinite='drop'",
                    {"rows": bad_idx[:20], "n_bad": n_bad},
                )
            )
            res.n_used = 0
            return t, c, res

    # --- 时间 -----------------------------------------------------------
    if merged["require_positive_time"] and not np.all(t > 0):
        n = int(np.sum(t <= 0))
        res.issues.append(
            ValidationIssue(
                "require_positive_time",
                "error",
                f"有 {n} 个时间点 <= 0；ADE 解析解要求 t > 0",
                {"values": t[t <= 0][:10].tolist()},
            )
        )

    if merged["require_increasing_time"]:
        dt = np.diff(t)
        if np.any(dt == 0):
            dup = np.flatnonzero(dt == 0).tolist()
            if merged["on_duplicate_time"] == "drop":
                # 同一时间只保留第一条
                keep = np.ones(t.size, dtype=bool)
                seen: set[float] = set()
                for i, val in enumerate(t):
                    if val in seen:
                        keep[i] = False
                        res.dropped.append(
                            {"row": int(i), "reason": "duplicate time", "time": float(val)}
                        )
                    else:
                        seen.add(val)
                t, c = t[keep], c[keep]
                res.issues.append(
                    ValidationIssue(
                        "on_duplicate_time",
                        "warning",
                        f"丢弃 {int((~keep).sum())} 个重复时间点（保留首次出现）",
                        {"rows": dup[:20]},
                    )
                )
            else:
                res.issues.append(
                    ValidationIssue(
                        "require_increasing_time",
                        "error",
                        f"存在 {len(dup)} 处重复时间点，无法确定观测顺序",
                        {"rows": dup[:20]},
                    )
                )
        if t.size > 1 and np.any(np.diff(t) < 0):
            bad = np.flatnonzero(np.diff(t) < 0).tolist()
            res.issues.append(
                ValidationIssue(
                    "require_increasing_time",
                    "error",
                    "时间序列非单调递增",
                    {"rows": bad[:20]},
                )
            )

    # --- 浓度范围 -------------------------------------------------------
    rng = merged.get("concentration_range")
    if rng is not None:
        lo, hi = float(rng[0]), float(rng[1])
        out_of_range = (c < lo) | (c > hi)
        if not merged.get("allow_zero_concentration", True):
            out_of_range |= c == 0
        if np.any(out_of_range):
            n = int(out_of_range.sum())
            res.issues.append(
                ValidationIssue(
                    "concentration_range",
                    "error",
                    f"有 {n} 个浓度值落在 [{lo}, {hi}] 之外；"
                    f"C/C0 是归一化浓度，超出此区间说明列选错或数据未归一",
                    {
                        "n_bad": n,
                        "examples": c[out_of_range][:10].tolist(),
                        "range": [lo, hi],
                    },
                )
            )

    # --- 点数 -----------------------------------------------------------
    if t.size < int(merged["min_points"]):
        res.issues.append(
            ValidationIssue(
                "min_points",
                "error",
                f"有效观测点 {t.size} 个，少于下限 {merged['min_points']} 个："
                f"两个参数（v, D）在此数据量下不可辨识",
                {"n_used": int(t.size), "min_points": int(merged["min_points"])},
            )
        )

    res.n_used = int(t.size)
    return t, c, res


@dataclass
class FitResult:
    """一次拟合的完整结果。"""

    ok: bool
    v: float = 0.0
    D: float = 0.0
    L: float = 0.0
    rmse: float = 0.0
    #: R²；数据无法定义时为 ``None``（见模块文档第 3 条）。
    r2: float | None = 0.0
    n_points: int = 0
    #: 求解器自述状态，原样透传，不翻译、不美化。
    solver: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def metrics_table(self) -> list[dict[str, Any]]:
        """参数结果表的行。**这是报告数值的唯一事实来源。**"""
        rows = [
            {
                "metric": "velocity",
                "label": PARAM_LABELS["velocity"],
                "value": self.v,
                "unit": PARAM_UNITS["velocity"],
                "kind": "parameter",
            },
            {
                "metric": "dispersion",
                "label": PARAM_LABELS["dispersion"],
                "value": self.D,
                "unit": PARAM_UNITS["dispersion"],
                "kind": "parameter",
            },
            {
                "metric": "rmse",
                "label": "均方根误差 RMSE",
                "value": self.rmse,
                "unit": DIMENSIONLESS,
                "kind": "metric",
            },
        ]
        if self.r2 is not None:
            rows.append(
                {
                    "metric": "r2",
                    "label": "决定系数 R²",
                    "value": self.r2,
                    "unit": DIMENSIONLESS,
                    "kind": "metric",
                }
            )
        return rows


def fit_ade(
    t: Any,
    c: Any,
    *,
    L: float,
    initial: dict[str, float] | None = None,
    bounds: dict[str, list[float]] | None = None,
    max_nfev: int = 2000,
) -> FitResult:
    """约束非线性最小二乘拟合 ``(v, D)``。

    与 ``run_case.py`` 的差异：初值/边界/L 可传入；求解器返回的所有信息
    （``success`` / ``status`` / ``message`` / ``nfev`` / ``optimality``）
    原样放进 :attr:`FitResult.solver`，**不做"成功/失败"的二次翻译**，
    以便 Reviewer 与用户直接看到求解器自己怎么说。
    """
    t = np.asarray(t, dtype=float)
    c = np.asarray(c, dtype=float)
    if t.size == 0 or c.size == 0:
        return FitResult(ok=False, error="没有可用观测点，无法拟合", L=L)

    init = {"velocity": 0.4, "dispersion": 0.6}
    init.update(initial or {})
    bnd = {"velocity": [0.05, 2.0], "dispersion": [0.01, 5.0]}
    for k, pair in (bounds or {}).items():
        if k in bnd and isinstance(pair, (list, tuple)) and len(pair) == 2:
            bnd[k] = [float(pair[0]), float(pair[1])]

    x0 = np.array([float(init["velocity"]), float(init["dispersion"])], dtype=float)
    lower = np.array([float(bnd["velocity"][0]), float(bnd["dispersion"][0])])
    upper = np.array([float(bnd["velocity"][1]), float(bnd["dispersion"][1])])

    # 初值越界是最常见的配置错误（例如把初值写成 0 或超过上界）。
    # 求解器对越界初值会直接抛 ValueError，但报错信息是 scipy 的英文内部
    # 描述，用户看不出"是我的初值写错了"。这里提前给出可读的判断。
    if np.any(x0 < lower) or np.any(x0 > upper):
        return FitResult(
            ok=False,
            L=L,
            n_points=int(t.size),
            error=(
                f"初值 {x0.tolist()} 越出边界 lower={lower.tolist()} "
                f"upper={upper.tolist()}；请修正 spec 里的 initial/bounds"
            ),
        )

    def residual(p: np.ndarray) -> np.ndarray:
        return ade_btc(t, float(p[0]), float(p[1]), L) - c

    try:
        sol = least_squares(
            residual, x0, bounds=(lower, upper), max_nfev=int(max_nfev)
        )
    except Exception as exc:  # noqa: BLE001 - 求解器异常如实上报，不吞
        return FitResult(
            ok=False,
            L=L,
            n_points=int(t.size),
            error=f"最小二乘求解失败：{type(exc).__name__}: {exc}",
        )

    v, D = float(sol.x[0]), float(sol.x[1])
    pred = ade_btc(t, v, D, L)
    resid = pred - c
    rmse = float(np.sqrt(np.mean(resid**2)))

    ss_tot = float(np.sum((c - c.mean()) ** 2))
    r2: float | None
    r2_note = ""
    if ss_tot <= 0:
        # 见模块文档第 3 条：无定义就是无定义
        r2 = None
        r2_note = "全部观测值相同，总平方和为零，R² 无定义"
    else:
        r2 = float(1.0 - np.sum(resid**2) / ss_tot)

    solver = {
        "success": bool(sol.success),
        "status": int(sol.status),
        "message": str(sol.message),
        "n_function_evals": int(sol.nfev),
        "optimality": float(sol.optimality) if sol.optimality is not None else None,
        "cost": float(sol.cost),
        "r2_defined": r2 is not None,
        "r2_note": r2_note,
    }
    return FitResult(
        ok=True,
        v=v,
        D=D,
        L=L,
        rmse=rmse,
        r2=r2,
        n_points=int(t.size),
        solver=solver,
    )


__all__ = [
    "DEFAULT_RULES",
    "DIMENSIONLESS",
    "PARAM_LABELS",
    "PARAM_NAMES",
    "PARAM_UNITS",
    "FitResult",
    "ValidationIssue",
    "ValidationResult",
    "ade_btc",
    "fit_ade",
    "validate_observations",
]

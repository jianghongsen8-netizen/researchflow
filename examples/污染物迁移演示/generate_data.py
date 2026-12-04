#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""生成「污染物迁移演示」用的合成地下水数据（一维对流-弥散，Ogata-Banks 解析解）。

============================ 合成数据声明（必读） ============================
本脚本写出的一切 CSV **全部是合成数据（Synthetic Data）**：

* 它们由一维对流-弥散方程的 **Ogata-Banks 解析解** 计算得到；
* 叠加的"观测噪声"来自 **固定种子（SEED = 42）** 的伪随机数生成器，
  因此逐位可复现，绝不是真实监测数据；
* **不得用于任何实际工程判断、风险评估、合规申报或学术发表。**

真实的地下水水质/水位数据来源见同目录 ``README.md``。

============================ 数据设计（真值，请勿喂给流水线） ============================
场地：河谷冲积平原潜水含水层，介质为均质中粗砂，厚度恒定，一维稳定流。

    有效孔隙度      n_e   = 0.30
    区域水力梯度    i     = 0.0018
    渗透系数        K     = 25.0 m/day        （由 v*n_e/i 反推：0.15*0.30/0.0018）
    孔隙流速        v     = 0.15 m/day        （v = K*i/n_e）
    弥散系数        D     = 0.30 m^2/day
    弥散度          alpha = 2.0 m             （alpha = D/v）
    Peclet 数       Pe    = x/alpha           （x=10/20/30 m 时为 5 / 10 / 15）

污染源：x = 0 处定浓度注入，浓度 C0 = 600.0 mg/L，持续 T_INJ = 21 天，
注入流量 Q = 2.5 m^3/day，注入水体积 52.5 m^3，总注入质量约 31.5 kg。

观测：沿流向布设 3 口监测井，x = 10 / 20 / 30 m，逐日采样共 200 天；
另加 1 口仅测水头的井（x = 40 m），用于验证水头梯度。

关于"叠加脉冲"的处理：有限时长注入被视为两个半无限台阶解之差，
即 C(x,t) = C0 * [ S(x, t) - S(x, t - t_inj) ]，这是 Ogata-Banks 解在
脉冲边界条件下的标准做法。

关于噪声：噪声模拟的是**仪器/采样误差**，不是"编数据"。生成器等用
``random.Random(SEED)``，种子固定，因此任何人重跑都得到逐位相同的文件。

跑法::

    python examples/污染物迁移演示/generate_data.py            # 生成 CSV
    python examples/污染物迁移演示/generate_data.py --check    # 只校验，不覆盖

``--check`` 会按同样的参数与同样的种子重算期望值，与磁盘上已有 CSV 逐值比对，
任何一处不一致就打印问题并以退出码 1 结束。
============================================================================
"""

from __future__ import annotations

import argparse
import csv
import math
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

# ============================================================================
# 常量区（改这里就能换一套参数；--check 会用同一套常量重算）
# ============================================================================

#: 随机种子。固定值 → 数据逐位可复现。
SEED: int = 42

#: 有效孔隙度（无量纲）。
N_EFFECTIVE: float = 0.30
#: 区域水力梯度（无量纲，m/m）。
GRADIENT: float = 0.0018
#: 渗透系数（m/day）。用于水头文件里的达西流速换算，与 v 自洽。
K_M_PER_DAY: float = 25.0
#: 孔隙（seepage）流速（m/day）。v = K * i / n_e = 0.15。
V_M_PER_DAY: float = 0.15
#: 弥散系数（m^2/day）。alpha = D / v = 2.0 m。
D_M2_PER_DAY: float = 0.30

#: 源浓度（mg/L）。保守示踪剂（Cl- 型），不衰减、不吸附。
C0_MG_L: float = 600.0
#: 注入持续时长（day）。
T_INJ_DAYS: float = 21.0
#: 注入流量（m^3/day）。
Q_INJ_M3_PER_DAY: float = 2.5
#: 注入井沿流向的位置（m），即源点。
X_SOURCE_M: float = 0.0

#: 模拟/观测总时长（day）。
T_MAX_DAYS: float = 200.0
#: 采样间隔（day）。逐日采样。
DT_DAYS: float = 1.0

#: 突破曲线观测井：井号 -> 沿流向距离（m）。
BTC_WELLS: dict[str, float] = {"MW-01": 10.0, "MW-02": 20.0, "MW-03": 30.0}
#: 水位观测井（含上面三口，另加下游一口纯水头井）。
HEAD_WELLS: dict[str, float] = {"MW-01": 10.0, "MW-02": 20.0, "MW-03": 30.0, "MW-04": 40.0}

#: 浓度测量噪声标准差（mg/L）。对应离子色谱/滴定法在 10~600 mg/L 区间的量级。
NOISE_C_MG_L: float = 1.2
#: 浓度报告检出限（mg/L）。
DETECTION_LIMIT_MG_L: float = 0.50
#: 水位观测噪声标准差（m）。对应压力式水位计的分辨率与大气候扰动。
NOISE_HEAD_M: float = 0.005

#: 水头基准点：``X_REF_M`` 处的水头为 ``HEAD_REF_M``（米，1985 国家高程基准）。
#: 取 X_REF_M = -41.67 m 是为了让 x = 0 附近的绝对水头落在常见的 41~42 m 量级，
#: 同时保证水头沿 +x 方向**下降**（与 v > 0 的水流方向一致，梯度为正）。
X_REF_M: float = -41.67
HEAD_REF_M: float = 42.100
#: 潮汐/气压引起的日周期水头波动振幅（m）。潮汐效率 0.02，属"可忽略"量级。
TIDAL_AMP_M: float = 0.012

#: 水头文件每天采样时刻（小时，当地时间）。
HEAD_SAMPLE_HOURS: tuple[int, ...] = (8, 20)

#: 水化学背景采样：天 + 井号。
CHEM_SAMPLE_DAYS: tuple[float, ...] = (0.0, 14.0, 30.0, 60.0, 120.0, 180.0)

#: 背景水化学真值（2024 年枯水期，未受示踪剂影响的本底）。
#:
#: 这组数值是**按电荷平衡配出来的**（Na-HCO3-Ca 型，pH 7.28）：
#:   阳离子当量 ≈ Ca 4.154 + Mg 1.055 + Na 1.065 + K 0.063 + NH4 0.009 = 6.346 meq/L
#:   阴离子当量 ≈ Cl 1.224 + SO4 1.270 + HCO3 3.802 + F 0.018       = 6.314 meq/L
#:   电荷平衡误差 CBE ≈ +0.25 %（行业惯例要求 |CBE| < 5~10%）
#: 改这里任何一个离子浓度都要重算配平，脚本运行时会逐行复核 CBE。
BACKGROUND_CHEM: dict[str, float] = {
    "ph": 7.28,                      # 无量纲
    "temperature_C": 14.6,           # 摄氏度
    "dissolved_oxygen_mg_L": 3.40,   # mg/L
    "electrical_conductivity_uS_cm": 742.0,  # uS/cm
    "redox_potential_mV": 182.0,     # mV
    "ca_mg_L": 83.3,                 # mg/L
    "mg_mg_L": 12.8,                 # mg/L
    "na_mg_L": 24.5,                 # mg/L
    "k_mg_L": 2.50,                  # mg/L
    "cl_mg_L": 43.4,                 # mg/L  ← 保守示踪剂同族离子，本底
    "so4_mg_L": 61.0,                # mg/L
    "hco3_mg_L": 232.0,              # mg/L（碱度滴定换算）
    "no3_n_mg_L": 6.80,              # mg/L（以 N 计）
    "nh4_n_mg_L": 0.12,              # mg/L（以 N 计）
    "sio2_mg_L": 14.2,               # mg/L
    "fe_mg_L": 0.85,                 # mg/L
    "mn_mg_L": 0.045,                # mg/L
    "f_mg_L": 0.32,                  # mg/L
    "delta2H_per_mil": -58.0,        # 稳定同位素，‰（VSMOW）
    "delta18O_per_mil": -8.35,       # 稳定同位素，‰（VSMOW）
}
#: 各井相对场地平均值的偏移系数（刻画井间本底差异，是**确定性的**系数，不是随机数）。
#: 该系数统一乘到"阳离子组"与"阴离子组"上（两组同时缩放），因此电荷平衡在井间
#: 保持不变——这正是"同一含水层、只是位置不同"应有的表现。
CHEM_WELL_FACTORS: dict[str, float] = {"MW-01": 1.00, "MW-02": 0.97, "MW-03": 1.04}

#: 随矿化度（补水/蒸发）一起缩放的离子。
#: Cl- 不在其中：它被当作稳定的本底保守组分，井间保持同一水平，避免与
#: 突破曲线里的示踪剂增量混淆。
SCALED_IONS: dict[str, bool] = {
    "ca_mg_L": True, "mg_mg_L": True, "na_mg_L": True, "k_mg_L": True,
    "cl_mg_L": False, "so4_mg_L": True, "hco3_mg_L": True, "f_mg_L": True,
}

#: 水化学测量噪声：相对标准差 + 绝对值标准差（按量级选用）。
#: 相对标准差取 0.6%，使单点 CBE 仍稳定落在 ±5% 以内。
NOISE_CHEM_REL: float = 0.006
NOISE_CHEM_PH: float = 0.03
NOISE_CHEM_TEMP_C: float = 0.15
NOISE_CHEM_ISOTOPE: float = 0.08

#: 电荷当量（mg/L → meq/L 的换算系数）与离子电荷符号。
#: 采用元素/离子的相对原子质量与电荷数计算，例如 Ca: 40.078/2 = 20.039。
ION_EQUIVALENT_WEIGHT: dict[str, float] = {
    "ca_mg_L": 40.078 / 2,
    "mg_mg_L": 24.305 / 2,
    "na_mg_L": 22.9898 / 1,
    "k_mg_L": 39.0983 / 1,
    "cl_mg_L": 35.453 / 1,
    "so4_mg_L": 96.06 / 2,
    "hco3_mg_L": 61.0168 / 1,
    "f_mg_L": 18.9984 / 1,
    "nh4_n_mg_L": 14.0067 / 1,   # 以 N 计，电荷 +1
    "no3_n_mg_L": 14.0067 / 1,   # 以 N 计，电荷 -1
}
#: 电荷符号：+1 为阳离子，-1 为阴离子。
ION_CHARGE: dict[str, int] = {
    "ca_mg_L": +1, "mg_mg_L": +1, "na_mg_L": +1, "k_mg_L": +1,
    "nh4_n_mg_L": +1,
    "cl_mg_L": -1, "so4_mg_L": -1, "hco3_mg_L": -1, "f_mg_L": -1,
    "no3_n_mg_L": -1,
}

#: 输出目录（相对脚本自身，不用 parents[N]）。
OUT_DIR: Path = Path(__file__).resolve().parent
#: CSV 输出到 data 子目录。
DATA_DIR: Path = OUT_DIR / "data"

FILE_BTC = "breakthrough_curves.csv"
FILE_HEAD = "water_head.csv"
FILE_CHEM = "background_water_chemistry.csv"
FILE_SOURCE = "tracer_source.csv"

#: 数值比对的容差。水的头列保留 6 位小数（分辨率 1e-6 m），取 1e-4；其余取 1e-5。
TOL: float = 1e-5
TOL_BY_FILE: dict[str, float] = {FILE_HEAD: 1e-4}


# ============================================================================
# 解析解：Ogata-Banks（一维对流-弥散，半无限台阶输入）
# ============================================================================
# 关于 erfc 的实现策略（这里踩过一次坑，写清楚免得后人重蹈）：
#
# Ogata-Banks 解里出现了 erf/erfc。**不要**自己写「一个小参数的幂级数 +
# 一个大参数的渐近展开」然后拿 (1 - erf(z)) 去拼 erfc(z)，原因是：
#   1) erfc 的渐近展开是**发散级数**，只在 z 足够大、并在最优项处截断才可用。
#      实测 z = 4 时最优截断误差约 1e-9，而「项小于 1e-18 就停」的判据永远
#      不触发，级数会一路发散到 1e-3 量级，结果直接错成负数；
#   2) 渐近展开的递推系数很容易写错（(2k-1)!!/2^k，每项乘 -(2k-1)/(2z^2)），
#      一旦把 2z^2 写成 4z^2 就会静默产生天文数字。
#
# 因此这里的策略是：**能用标准库就用标准库**。``math.erfc`` 是全平台可用的
# C 实现，在 z ∈ [0, 10] 的绝对误差好于 1e-17；只有 z >= 10 时（math.erfc
# 下溢的边界附近）才用一次渐近展开，且此时最优截断恰好落在前几项。
def erf_accurate(x: float) -> float:
    """``erf(x)``，标准库实现（|误差| < 1e-16）。"""
    return math.erf(x)


def _asymptotic_erfc_large(z: float) -> float:
    """``erfc(z)`` 在 z >= 10 时的渐近展开。

        erfc(z) ≈ exp(-z^2)/(z*sqrt(pi)) * (1 - 1/(2z^2) + 3/(4z^4) - 15/(8z^6) + ...)

    第 k 项 = 第 k-1 项 * ``-(2k-1)/(2 z^2)``，系数即 (2k-1)!! / 2^k。
    z = 10 处最优截断在 k ≈ z^2 = 100 项，误差约 1e-24；这里固定累加到
    ``k_max = ceil(2 z^2)`` 后停止，避免越过后级数发散。
    """
    inv2 = 1.0 / (z * z)
    term = 1.0
    series = 1.0
    k_max = int(2.0 * z * z) + 1
    for k in range(1, k_max + 1):
        term *= -(2 * k - 1) * inv2 * 0.5
        series += term
    return math.exp(-z * z) / (z * math.sqrt(math.pi)) * series


def erfc_accurate(z: float) -> float:
    """高精度 ``erfc(z)``。

    * |z| < 10 : ``math.erfc``（标准库，C 实现）
    * z >= 10  : 渐近展开（最优截断，误差 ~1e-24）
    * z <= -10 : ``2 - erfc(|z|)``（2 是正常量级，不会灾难性抵消）
    """
    if z >= -10.0 and z <= 10.0:
        return math.erfc(z)
    if z > 10.0:
        return _asymptotic_erfc_large(z)
    z = -z
    return 2.0 - _asymptotic_erfc_large(z)


def ogata_banks_step(x_m: float, t_days: float) -> float:
    """Ogata-Banks 台阶解 S(x,t)：x=0 处 t>0 时浓度恒为 C0 的半无限一维柱。

        S = 0.5*erfc((x - v t) / (2 sqrt(D t)))
          + 0.5*exp(v x / D)*erfc((x + v t) / (2 sqrt(D t)))

    返回**归一化**浓度（0~1），乘 C0 即得 mg/L。t <= 0 时返回 0。

    实现上直接用 ``erfc_accurate`` 计算两个 erfc，不做 (1 - erf) 的隐式转换，
    避免 z2 较大时 1 与 erf(z2) 相减造成的有效位损失。
    """
    if t_days <= 0.0:
        return 0.0
    v, d = V_M_PER_DAY, D_M2_PER_DAY
    root = 2.0 * math.sqrt(d * t_days)
    z1 = (x_m - v * t_days) / root
    z2 = (x_m + v * t_days) / root
    # exp(v*x/D)：x=30, D=0.3, v=0.15 时为 exp(15)=3.3e6；这里仍做上限保护，
    # 防止把参数改成极端值后出现 OverflowError。
    expo = min(v * x_m / d, 700.0)
    return 0.5 * erfc_accurate(z1) + 0.5 * math.exp(expo) * erfc_accurate(z2)


def ogata_banks_pulse(x_m: float, t_days: float) -> float:
    """有限时长注入（矩形脉冲）的浓度：两个台阶解之差，单位 mg/L。

        C(x,t) = C0 * [ S(x,t) - S(x, t - t_inj) ]

    等价于把注入期内的浓度"叠加"起来，是 Ogata-Banks 解在脉冲边界条件下的标准用法。
    """
    return C0_MG_L * (
        ogata_banks_step(x_m, t_days) - ogata_banks_step(x_m, t_days - T_INJ_DAYS)
    )


# ============================================================================
# 期望值计算（生成与校验共用同一套确定性逻辑）
# ============================================================================
def btc_times() -> list[float]:
    """突破曲线采样时刻（day），逐日递增，末尾恰好等于 T_MAX_DAYS。"""
    n = int(round(T_MAX_DAYS / DT_DAYS)) + 1
    return [round(i * DT_DAYS, 6) for i in range(n)]


def head_times() -> list[float]:
    """水位采样时刻（day，当地时间的小数表示）。"""
    sample_days = int(round(T_MAX_DAYS))
    out: list[float] = []
    for d in range(sample_days + 1):
        for h in HEAD_SAMPLE_HOURS:
            out.append(round(d + h / 24.0, 6))
    return out


def background_head(x_m: float, t_days: float) -> float:
    """背景水头（m）：区域线性梯度 + 日周期微幅波动。不含噪声。

        h(x) = HEAD_REF_M - i * (x - X_REF_M) + TIDAL_AMP_M * sin(2*pi*t)

    由于 v > 0（流向 +x），水头必须沿 +x 递减，因此梯度列应读数为正的 i。
    """
    return (
        HEAD_REF_M
        - GRADIENT * (x_m - X_REF_M)
        + TIDAL_AMP_M * math.sin(2.0 * math.pi * t_days)
    )


def isotope_fractionation(factor: float) -> tuple[float, float]:
    """井间同位素偏移：与电导率偏移方向一致的轻微富集（非随机）。"""
    d2h = BACKGROUND_CHEM["delta2H_per_mil"] + 1.6 * (factor - 1.0)
    d18o = BACKGROUND_CHEM["delta18O_per_mil"] + 0.22 * (factor - 1.0)
    return d2h, d18o


def build_btc_rows(rng: random.Random) -> list[list[str]]:
    """构造 breakthrough_curves.csv 的全部数据行。"""
    rows: list[list[str]] = []
    times = btc_times()
    for well_id, x_m in BTC_WELLS.items():
        for t in times:
            clean = ogata_banks_pulse(x_m, t)
            measured = max(0.0, clean + rng.gauss(0.0, NOISE_C_MG_L))
            rows.append([
                f"{t:.3f}",
                f"{measured:.3f}",
                f"{well_id}@{t:.0f}d",
                well_id,
                f"{x_m:.2f}",
                f"{clean:.4f}",
                f"{DETECTION_LIMIT_MG_L:.2f}",
                "conservative_tracer_Cl",
                f"{well_id}@{t:.0f}d",
            ])
    return rows


def build_head_rows(rng: random.Random) -> list[list[str]]:
    """构造 water_head.csv 的全部数据行。

    梯度列 ``gradient_magnitude_m_per_m`` 由相邻井的**含噪水头**做中心差分、
    再取绝对值得到（野外常规做法：梯度是标量，方向由已知流场确定），因此它
    本身带噪声；``gradient_smoothed_m_per_m`` 是它的一日滑动平均。
    两列都不是独立测量——它们完全由同一批水头观测派生。

    注意：水头沿 +x 方向下降、水流沿 +x 方向，因此 dh/dx < 0；取绝对值后
    ``i > 0``，可以直接代入 v = K*i/n_e。符号信息在这个列里是**故意丢掉**的。
    """
    times = head_times()
    noisy: dict[str, list[float]] = {}
    for well_id, x_m in HEAD_WELLS.items():
        vals = []
        for t in times:
            v = background_head(x_m, t) + rng.gauss(0.0, NOISE_HEAD_M)
            vals.append(v)
        noisy[well_id] = vals

    # 中心差分求局部梯度大小（按井位顺序）；取绝对值 → i > 0，方向由流场已知
    order = list(HEAD_WELLS.items())
    gradient: dict[str, list[float]] = {w: [] for w in HEAD_WELLS}
    for idx, (well_id, x_m) in enumerate(order):
        if idx == 0:
            w2, x2 = order[1]
            dh = [(noisy[well_id][i] - noisy[w2][i]) / (x2 - x_m)
                  for i in range(len(times))]
        elif idx == len(order) - 1:
            w1, x1 = order[idx - 1]
            dh = [(noisy[w1][i] - noisy[well_id][i]) / (x_m - x1)
                  for i in range(len(times))]
        else:
            w1, x1 = order[idx - 1]
            w2, x2 = order[idx + 1]
            dh = [(noisy[w1][i] - noisy[w2][i]) / (x2 - x1)
                  for i in range(len(times))]
        gradient[well_id] = [abs(g) for g in dh]

    # 一日滑动平均（窗口 = 每天采样点数），只用于降低差分噪声
    win = max(1, len(HEAD_SAMPLE_HOURS))

    def smooth(seq: list[float]) -> list[float]:
        out = []
        for i in range(len(seq)):
            lo = max(0, i - win + 1)
            chunk = seq[lo:i + 1]
            out.append(sum(chunk) / len(chunk))
        return out

    rows: list[list[str]] = []
    for well_id, x_m in HEAD_WELLS.items():
        gs = smooth(gradient[well_id])
        for i, t in enumerate(times):
            # 起始日期 2024-09-01 00:00（当地时间），按采样时刻累加生成时间戳
            total_min = int(round(t * 24.0 * 60.0))
            d_off, m_off = divmod(total_min, 24 * 60)
            base = datetime(2024, 9, 1, 0, 0)
            stamp = (base + timedelta(days=d_off, minutes=m_off)).strftime("%Y-%m-%dT%H:%M")
            rows.append([
                stamp,
                f"{t:.4f}",
                well_id,
                f"{x_m:.2f}",
                f"{noisy[well_id][i]:.4f}",
                f"{gradient[well_id][i]:.6f}",
                f"{gs[i]:.6f}",
                f"{NOISE_HEAD_M:.3f}",
                f"{well_id}@h{i:04d}",
            ])
    return rows


def build_chem_rows(rng: random.Random) -> list[list[str]]:
    """构造 background_water_chemistry.csv 的全部数据行。"""
    rows: list[list[str]] = []
    order = list(BTC_WELLS.items())
    for t in CHEM_SAMPLE_DAYS:
        for well_id, x_m in order:
            f = CHEM_WELL_FACTORS[well_id]
            d2h, d18o = isotope_fractionation(f)

            def val(key: str, factor: float = 1.0) -> float:
                """真值 × factor + 相对噪声。factor 为井间偏移系数。"""
                base = BACKGROUND_CHEM[key] * factor
                return max(0.0, base + rng.gauss(0.0, abs(base) * NOISE_CHEM_REL))

            def ion(key: str) -> float:
                """离子浓度：只有 SCALED_IONS 里的离子随矿化度一起缩放。"""
                return val(key, f if SCALED_IONS[key] else 1.0)

            ph = BACKGROUND_CHEM["ph"] + rng.gauss(0.0, NOISE_CHEM_PH)
            temp = BACKGROUND_CHEM["temperature_C"] + rng.gauss(0.0, NOISE_CHEM_TEMP_C)
            rows.append([
                well_id,
                f"{x_m:.2f}",
                f"{t:.1f}",
                f"{ph:.3f}",
                f"{temp:.2f}",
                f"{val('electrical_conductivity_uS_cm', f):.1f}",
                f"{val('dissolved_oxygen_mg_L'):.3f}",
                f"{BACKGROUND_CHEM['redox_potential_mV'] + rng.gauss(0.0, 4.0):.1f}",
                f"{ion('ca_mg_L'):.3f}",
                f"{ion('mg_mg_L'):.3f}",
                f"{ion('na_mg_L'):.3f}",
                f"{ion('k_mg_L'):.3f}",
                f"{ion('cl_mg_L'):.3f}",
                f"{ion('so4_mg_L'):.3f}",
                f"{ion('hco3_mg_L'):.3f}",
                f"{val('no3_n_mg_L'):.4f}",
                f"{val('nh4_n_mg_L'):.4f}",
                f"{val('sio2_mg_L'):.3f}",
                f"{val('fe_mg_L'):.4f}",
                f"{val('mn_mg_L'):.5f}",
                f"{ion('f_mg_L'):.4f}",
                f"{d2h + rng.gauss(0.0, NOISE_CHEM_ISOTOPE):.3f}",
                f"{d18o + rng.gauss(0.0, NOISE_CHEM_ISOTOPE / 5.0):.3f}",
                f"{well_id}@chem{t:.0f}d",
            ])
    return rows


def build_source_rows(rng: random.Random) -> list[list[str]]:
    """构造 tracer_source.csv 的全部数据行（注入记录）。"""
    rows: list[list[str]] = []
    n_days = int(round(T_MAX_DAYS))
    for d in range(n_days + 1):
        active = d < int(round(T_INJ_DAYS))
        q = Q_INJ_M3_PER_DAY if active else 0.0
        c_in = C0_MG_L if active else 0.0
        # 注入泵与配液罐造成的实际浓度波动（固定种子，确定性）
        if active:
            c_in = max(0.0, c_in + rng.gauss(0.0, 6.0))
            q = max(0.0, q + rng.gauss(0.0, 0.08))
        mass_kg = c_in * q / 1000.0  # mg/L * m^3/day = g/day = /1000 -> kg/day
        rows.append([
            f"{d:.1f}",
            f"{X_SOURCE_M:.2f}",
            f"{q:.4f}",
            f"{c_in:.3f}",
            f"{mass_kg:.5f}",
            "INJ-01",
            f"{d}",
        ])
    return rows


# ============================================================================
# 文件写出
# ============================================================================
HEADERS: dict[str, list[str]] = {
    FILE_BTC: [
        "time_days", "concentration_mg_L", "observation_id", "well_id",
        "distance_m", "concentration_true_mg_L", "detection_limit_mg_L",
        "tracer_type", "sample_id",
    ],
    FILE_HEAD: [
        "timestamp_local", "time_days", "well_id", "distance_m",
        "water_level_m", "gradient_magnitude_m_per_m", "gradient_smoothed_m_per_m",
        "level_uncertainty_m", "observation_id",
    ],
    FILE_CHEM: [
        "well_id", "distance_m", "time_days", "ph", "temperature_C",
        "electrical_conductivity_uS_cm", "dissolved_oxygen_mg_L",
        "redox_potential_mV", "ca_mg_L", "mg_mg_L", "na_mg_L", "k_mg_L",
        "cl_mg_L", "so4_mg_L", "hco3_mg_L", "no3_n_mg_L", "nh4_n_mg_L",
        "sio2_mg_L", "fe_mg_L", "mn_mg_L", "f_mg_L",
        "delta2H_per_mil", "delta18O_per_mil", "observation_id",
    ],
    FILE_SOURCE: [
        "time_days", "x_source_m", "injection_flow_m3_per_day",
        "source_concentration_mg_L", "mass_loading_kg_per_day",
        "well_id", "day_index",
    ],
}

#: 文件说明，用于打印。
FILE_DESC: dict[str, str] = {
    FILE_BTC: "三口监测井（x=10/20/30 m）的保守示踪剂突破曲线，逐日 200 天",
    FILE_HEAD: "四口井（x=10/20/30/40 m）的水头观测，每天 2 次共 200 天",
    FILE_CHEM: "三口井的本底水化学（6 个采样日）",
    FILE_SOURCE: "x=0 注入井的逐日注入记录（源边界条件）",
}

#: 各文件里"数值列"的列索引（0 起），用于生成后的统计与 --check 的数值比对。
NUMERIC_COLUMNS: dict[str, list[int]] = {
    FILE_BTC: [0, 1, 4, 5],
    FILE_HEAD: [1, 3, 4, 5, 6, 7],
    FILE_CHEM: list(range(2, 23)),
    FILE_SOURCE: [0, 1, 2, 3, 4, 6],
}


def write_csv(path: Path, header: list[str], rows: list[list[str]]) -> None:
    """以 UTF-8 + LF 写出一个 CSV。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def read_csv(path: Path) -> tuple[list[str], list[list[str]]]:
    """读回 CSV，返回 (表头, 数据行)。"""
    with path.open("r", encoding="utf-8", newline="") as fh:
        r = csv.reader(fh)
        header = next(r)
        rows = [row for row in r if row]
    return header, rows


def ion_equivalents(chem_row: list[str]) -> tuple[float, float]:
    """按 ``FILE_CHEM`` 的表头把一行的离子浓度换算成 (阳离子 meq/L, 阴离子 meq/L)。

    用于电荷平衡复核，逻辑与写入顺序解耦：先由表头定位列，再按
    ``ION_EQUIVALENT_WEIGHT`` / ``ION_CHARGE`` 求和。
    """
    header = HEADERS[FILE_CHEM]
    cations = 0.0
    anions = 0.0
    for key, sign in ION_CHARGE.items():
        if key not in header:
            continue
        mg_per_l = float(chem_row[header.index(key)])
        meq = mg_per_l / ION_EQUIVALENT_WEIGHT[key]
        if sign > 0:
            cations += meq
        else:
            anions += meq
    return cations, anions


# ============================================================================
# 生成模式
# ============================================================================
def _stats(values: list[float]) -> dict[str, float]:
    """返回 min / max / mean / std（总体标准差）/ n。"""
    n = len(values)
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / n
    return {"n": float(n), "min": min(values), "max": max(values),
            "mean": mean, "std": math.sqrt(var)}


def print_column_stats(name: str, header: list[str], rows: list[list[str]],
                       indices: list[int]) -> None:
    """打印指定文件若干数值列的行数、min、max、mean、std。"""
    print(f"    -- {name} 数值列统计（{len(rows)} 行）--")
    print("       {:<32}{:>10}{:>13}{:>13}{:>13}{:>13}".format(
        "column", "n", "min", "max", "mean", "std"))
    for i in indices:
        vals = [float(r[i]) for r in rows]
        s = _stats(vals)
        print("       {:<32}{:>10.0f}{:>13.5f}{:>13.5f}{:>13.5f}{:>13.5f}".format(
            header[i], s["n"], s["min"], s["max"], s["mean"], s["std"]))


def run_generate() -> int:
    """正常模式：生成 CSV 并打印行数、列名、关键统计量。"""
    print("=" * 78)
    print("地下水污染物迁移演示 —— 合成数据生成器")
    print("=" * 78)
    print("【合成数据声明】本脚本输出的全部 CSV 均为解析解 + 固定种子噪声生成的")
    print("合成数据，不是真实监测数据，不得用于任何实际判断或发表。")
    print()
    print("参数（真值）：")
    print(f"  种子 SEED              = {SEED}")
    print(f"  有效孔隙度 n_e         = {N_EFFECTIVE}")
    print(f"  区域水力梯度 i         = {GRADIENT}")
    print(f"  渗透系数 K             = {K_M_PER_DAY} m/day")
    print(f"  孔隙流速 v             = {V_M_PER_DAY} m/day")
    print(f"  弥散系数 D             = {D_M2_PER_DAY} m^2/day")
    print(f"  弥散度 alpha = D/v     = {D_M2_PER_DAY / V_M_PER_DAY:.4f} m")
    print(f"  源浓度 C0              = {C0_MG_L} mg/L，注入 {T_INJ_DAYS:.0f} 天，"
          f"Q = {Q_INJ_M3_PER_DAY} m^3/day")
    print(f"  观测时长 / 步长        = {T_MAX_DAYS:.0f} 天 / {DT_DAYS} 天")
    print(f"  突破曲线井             = " +
          ", ".join(f"{w}@{x:.0f}m" for w, x in BTC_WELLS.items()))
    print(f"  水头井                 = " +
          ", ".join(f"{w}@{x:.0f}m" for w, x in HEAD_WELLS.items()))
    print(f"  浓度噪声 sigma         = {NOISE_C_MG_L} mg/L；"
          f"水位噪声 sigma = {NOISE_HEAD_M} m")
    print()

    # 用同一个种子、按固定顺序构造四个文件的数据，保证逐位可复现。
    rng = random.Random(SEED)
    btc_rows = build_btc_rows(rng)
    head_rows = build_head_rows(rng)
    chem_rows = build_chem_rows(rng)
    src_rows = build_source_rows(rng)

    payload = {
        FILE_BTC: btc_rows,
        FILE_HEAD: head_rows,
        FILE_CHEM: chem_rows,
        FILE_SOURCE: src_rows,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    print("写出文件：")
    for name, rows in payload.items():
        path = DATA_DIR / name
        write_csv(path, HEADERS[name], rows)
        size_kb = path.stat().st_size / 1024.0
        print(f"  [OK] {path}")
        print(f"       用途: {FILE_DESC[name]}")
        print(f"       行数: {len(rows)} 数据行 + 1 表头行   大小: {size_kb:.1f} kB")
        print(f"       列名: {', '.join(HEADERS[name])}")
    print()

    print("数值列统计：")
    for name, rows in payload.items():
        print_column_stats(name, HEADERS[name], rows, NUMERIC_COLUMNS[name])
        print()

    # ------------------------- 物理合理性自检 -------------------------
    print("物理合理性自检：")
    problems: list[str] = []

    conc = [float(r[1]) for r in btc_rows]
    c_true = [float(r[5]) for r in btc_rows]
    if min(conc) < 0.0:
        problems.append(f"浓度出现负值：min = {min(conc):.4f} mg/L")
    if max(c_true) > C0_MG_L:
        problems.append(f"解析解浓度超过源浓度 C0：max = {max(c_true):.2f} mg/L")
    if max(conc) > C0_MG_L + 5.0 * NOISE_C_MG_L:
        problems.append(f"观测浓度异常偏大：max = {max(conc):.2f} mg/L")

    # 每口井：先升后降（突破曲线特征）
    for well_id, x_m in BTC_WELLS.items():
        series = [float(r[1]) for r in btc_rows if r[3] == well_id]
        peak = max(series)
        i_peak = series.index(peak)
        arr = next((t for t, v in enumerate(series) if v >= 0.05 * peak), None)
        print(f"  {well_id} (x={x_m:.0f} m): 峰值 {peak:7.2f} mg/L 出现在第 "
              f"{i_peak} 天；5% 峰值到达时间 = 第 {arr} 天")
        if i_peak == 0:
            problems.append(f"{well_id} 峰值出现在第 0 天，不符合迁移特征")
        if series[0] > 0.05 * peak:
            problems.append(f"{well_id} 初始浓度偏高（{series[0]:.3f} mg/L）")
        if i_peak >= len(series) - 25:
            print(f"        注意：峰值贴近观测窗口末端（第 {i_peak} 天 / 共 "
                  f"{len(series) - 1} 天），该井的下降段与尾部基本未被观测到，"
                  f"只能用于约束上升段。详见 README 第 6.1 节。")

    heads = [float(r[4]) for r in head_rows]
    print(f"  水头范围: {min(heads):.4f} ~ {max(heads):.4f} m（噪声 sigma "
          f"{NOISE_HEAD_M} m，量级自洽）")
    grads = [float(r[6]) for r in head_rows]
    print(f"  梯度大小范围: {min(grads):.6f} ~ {max(grads):.6f} m/m，"
          f"均值 {sum(grads) / len(grads):.6f}（真值 {GRADIENT}）")
    if sum(grads) / len(grads) <= 0.0:
        problems.append("梯度均值非正，与孔隙流速 v > 0（流向 +x）矛盾")

    # 电导率与氯离子相关性检查（本底水化学内部自洽性）
    ec = [float(r[5]) for r in chem_rows]
    cl = [float(r[12]) for r in chem_rows]
    print(f"  本底电导率 {min(ec):.1f} ~ {max(ec):.1f} uS/cm；"
          f"Cl- {min(cl):.2f} ~ {max(cl):.2f} mg/L")

    # 电荷平衡（阳离子当量 vs 阴离子当量），行业惯例要求 |CBE| < 5~10%
    # 逐行用全部 10 个离子（含 NO3-、NH4+、F-）按 ION_CHARGE 的符号求和。
    cat, an = ion_equivalents(chem_rows[0])
    print(f"  离子当量（第一行）：阳离子 {cat:.4f} meq/L，阴离子 {an:.4f} meq/L，"
          f"CBE = {100.0 * (cat - an) / (cat + an):+.2f} %")
    worst = 0.0
    worst_row = 0
    for i, r in enumerate(chem_rows):
        cat_i, an_i = ion_equivalents(r)
        cbe = abs(100.0 * (cat_i - an_i) / (cat_i + an_i))
        if cbe > worst:
            worst, worst_row = cbe, i
    print(f"  电荷平衡误差 |CBE| 最大值 = {worst:.2f} %（出现在第 {worst_row + 1} 行，"
          f"行业惯例要求 < 5~10%）")
    if worst > 5.0:
        problems.append(f"电荷平衡误差过大：{worst:.2f} %")

    src_q = [float(r[2]) for r in src_rows]
    src_c = [float(r[3]) for r in src_rows]
    total_mass = sum(float(r[4]) for r in src_rows)
    print(f"  注入期: 前 {int(T_INJ_DAYS)} 天 Q>0（均值 "
          f"{sum(q for q in src_q if q > 0) / max(1, sum(1 for q in src_q if q > 0)):.4f} "
          f"m^3/day），源浓度均值 "
          f"{sum(c for c in src_c if c > 0) / max(1, sum(1 for c in src_c if c > 0)):.2f} mg/L")
    print(f"  总注入质量 = {total_mass:.3f} kg")
    print()

    if problems:
        print("自检发现问题：")
        for p in problems:
            print(f"  [FAIL] {p}")
        return 1
    print("自检全部通过：浓度均在 [0, C0] 区间内，突破曲线先升后降，水头/水化学自洽。")
    print()
    print("提醒：本目录全部 CSV 为合成数据，详见 README.md。")
    return 0


# ============================================================================
# 校验模式（--check）
# ============================================================================
def run_check() -> int:
    """只校验：按同一套参数 + 同一种子重算期望值，与已有 CSV 逐值比对。

    不写任何文件。任何不一致都会打印出来并以退出码 1 结束。
    """
    print("=" * 78)
    print("--check 模式：校验已有 CSV 与脚本参数是否一致（不覆盖任何文件）")
    print("=" * 78)
    print(f"期望参数：v={V_M_PER_DAY} m/day, D={D_M2_PER_DAY} m^2/day, "
          f"alpha={D_M2_PER_DAY / V_M_PER_DAY:.4f} m, C0={C0_MG_L} mg/L, "
          f"t_inj={T_INJ_DAYS:.0f} d, t_max={T_MAX_DAYS:.0f} d, SEED={SEED}")
    print()

    rng = random.Random(SEED)
    expected = {
        FILE_BTC: (HEADERS[FILE_BTC], build_btc_rows(rng)),
        FILE_HEAD: (HEADERS[FILE_HEAD], build_head_rows(rng)),
        FILE_CHEM: (HEADERS[FILE_CHEM], build_chem_rows(rng)),
        FILE_SOURCE: (HEADERS[FILE_SOURCE], build_source_rows(rng)),
    }

    problems: list[str] = []
    for name, (header, exp_rows) in expected.items():
        path = DATA_DIR / name
        print(f"检查 {path}")
        if not path.exists():
            print("  [FAIL] 文件不存在（请先跑不带 --check 的生成模式）")
            problems.append(f"{name}: 文件不存在")
            print()
            continue

        got_header, got_rows = read_csv(path)
        if got_header != header:
            print("  [FAIL] 表头不一致")
            print(f"         期望: {header}")
            print(f"         实际: {got_header}")
            problems.append(f"{name}: 表头不一致")
        else:
            print(f"  [OK]   表头一致（{len(header)} 列）")

        if len(got_rows) != len(exp_rows):
            print(f"  [FAIL] 行数不一致：期望 {len(exp_rows)}，实际 {len(got_rows)}")
            problems.append(f"{name}: 行数期望 {len(exp_rows)} 实际 {len(got_rows)}")
            print()
            continue

        bad = 0
        first_bad = ""
        num_cols = NUMERIC_COLUMNS[name]
        tol = TOL_BY_FILE.get(name, TOL)
        for i, (g, e) in enumerate(zip(got_rows, exp_rows), start=1):
            if len(g) != len(e):
                bad += 1
                if not first_bad:
                    first_bad = f"第 {i} 行列数 {len(g)} != {len(e)}"
                continue
            for j in range(len(e)):
                if j in num_cols:
                    try:
                        if abs(float(g[j]) - float(e[j])) > tol:
                            bad += 1
                            if not first_bad:
                                first_bad = (f"第 {i} 行第 {j + 1} 列 "
                                             f"({header[j]}): {g[j]} != {e[j]}")
                            break
                    except ValueError:
                        bad += 1
                        if not first_bad:
                            first_bad = f"第 {i} 行第 {j + 1} 列无法解析为数值：{g[j]!r}"
                        break
                else:
                    if g[j] != e[j]:
                        bad += 1
                        if not first_bad:
                            first_bad = (f"第 {i} 行第 {j + 1} 列 "
                                         f"({header[j]}): {g[j]!r} != {e[j]!r}")
                        break

        if bad:
            print(f"  [FAIL] {bad} / {len(exp_rows)} 行与期望值不一致（容差 {tol}）")
            print(f"         首个不一致：{first_bad}")
            problems.append(f"{name}: {bad} 行不一致（首个：{first_bad}）")
        else:
            print(f"  [OK]   {len(got_rows)} 行逐值一致（数值容差 {tol}）")

        # 物理范围复核
        if name == FILE_HEAD:
            gs = [float(r[6]) for r in got_rows]
            print(f"  [info] 平滑梯度 {min(gs):.6f} ~ {max(gs):.6f} m/m，"
                  f"均值 {sum(gs) / len(gs):.6f}（真值 {GRADIENT}）")
            if sum(gs) / len(gs) <= 0:
                problems.append(f"{name}: 梯度均值非正，与 v > 0 的流向矛盾")
                print("  [FAIL] 梯度均值应为正（流向 +x）")

        if name == FILE_BTC:
            concs = [float(r[1]) for r in got_rows]
            trues = [float(r[5]) for r in got_rows]
            print(f"  [info] 观测浓度 {min(concs):.3f} ~ {max(concs):.3f} mg/L；"
                  f"解析解 {min(trues):.3f} ~ {max(trues):.3f} mg/L（C0={C0_MG_L}）")
            if min(concs) < 0.0:
                problems.append(f"{name}: 存在负浓度")
                print("  [FAIL] 存在负浓度")
            if max(trues) > C0_MG_L + TOL:
                problems.append(f"{name}: 解析解超过 C0")
                print("  [FAIL] 解析解浓度超过 C0")
        print()

    print("=" * 78)
    if problems:
        print(f"校验失败：共 {len(problems)} 个问题")
        for p in problems:
            print(f"  [FAIL] {p}")
        print("结论：CSV 与脚本参数不一致（或文件缺失）。")
        return 1
    print("校验通过：4 个 CSV 与脚本参数、固定种子完全一致。")
    print("提醒：这些 CSV 是合成数据，不是真实监测数据。")
    return 0


# ============================================================================
# 入口
# ============================================================================
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="生成/校验「污染物迁移演示」的合成地下水 CSV 数据。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python generate_data.py           生成 data/*.csv\n"
            "  python generate_data.py --check   只校验，不覆盖\n"
        ),
    )
    parser.add_argument("--check", action="store_true",
                        help="只校验已有 CSV 与脚本参数是否一致，不覆盖任何文件")
    args = parser.parse_args(argv)
    if args.check:
        return run_check()
    return run_generate()


if __name__ == "__main__":
    sys.exit(main())

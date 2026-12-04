"""报告数值一致性核验：报告里写的数 vs 实际算出来的数。

## 为什么需要它（并且为什么必须是确定性程序）

任务书第 4 节对 Writer 的要求里有一条：

> 报告生成后增加最终数值一致性核验，防止 Writer 在组织文本时引入新的数值错误。

这类错误很典型：计算结果是 ``0.5009``，Writer 在写"流速约为 0.5 m/d，
说明介质中水的实际流速偏快"时**顺手改了一个数**，或者把 RMSE 写成了
``0.66``（少了一个 0）。它们在阅读时几乎看不出来 —— 数值量级合理、
单位正确、结论也说得通。

**用模型去核对模型写出的数字是不行的**：同一个模型既产生也不可靠地复核
自己的输出，而且它"看起来对"正是问题所在。所以：

* 核验口径完全由代码决定（数值 + 单位 + 容差）；
* 已知量（参数表里的每一项）逐个在报告文本里检索，**对不上就是 fail**；
* 单位错配（``0.5009 m2/d``）单独判一类，因为它会让数值看起来仍然正确；
* 报告里出现的其他数值**不判错**，只列入 ``unmatched_numbers`` 供人复核 ——
  报告里本来就有合理的派生值（点数、距离、百分比）。

## 容差与"合法舍入"

报告是文本，数值必然被舍入。匹配规则是：

* 与参考值的相对误差在 ``tol_rel`` 内，或
* 是参考值**舍入到某位小数**的结果（逐位尝试 0–6 位）。

第二条是关键：``0.5009`` 写成 ``0.501`` 是合法舍入；写成 ``0.601``
必须判错。**只做"是否可达"判断，不假装能判断"精度够不够"** ——
后者是人的判断，所以这里把实际舍入位数报出来供人决定。

## 一个真实踩到的坑：``m2/d`` 里的 "2"

第一版的数值扫描器用 ``(?<![\\w.])`` 做前置断言来抓数字，于是
``D = 0.3497 m2/d`` 里的 ``m2`` 被解析成一个**独立的数值 2**。
后果是：

* 该单位与 "m2/d" 的文本比对错位 → 把正确的报告判成"单位写错"；
* 单位索引错位后，真正写错的数值反而检不出来。

所以现在的做法是：数值 + **紧随其后的单位** 作为一个整体 token 扫描，
并且在"数字后面紧跟 ``/d``"（即它其实是单位的一部分）时丢弃它。
扫描器的行为由 ``tests/test_rf_btc_consistency.py`` 逐条钉住。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#: 数值。用于一般的"清点报告里有多少数字"。
_NUMBER = re.compile(r"(?<![\w.])[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][-+]?\d+)?")

#: 标签（量的名字）之后多远以内的数值算"这个量的值"。
#: 取 8 是实测出来的，不是随手定的。窗口太宽会把**别的东西的数**拖进来：
#: 报告写「RMSE = 0.0066；相对误差 0.18%」时，窗口若取 22，
#: ``0.18`` 会被定位成 RMSE 的值，于是一份正确的报告被判出矛盾。
#: 8 能覆盖 ``RMSE = -0.3``、``R² 为 0.9997``、``v = 0.5009``、
#: ``弥散系数 D = 0.3497`` 这几种真实写法（间隔分别是 3、4、3、4 个字符）。
_LABEL_WINDOW = 8

#: 常见量的**变量符号**表：键名 → 报告里可能写成的符号。
#:
#: 只在调用方没给 ``labels`` 时用作兜底（``{"velocity": 0.5009}`` 这种
#: 简写）。给的是符号而不是"从名字里拆字母"—— 拆字母会把
#: ``velocity`` 拆出 ``v``/``e``/``l``… 一堆噪音（见 :func:`_names_of`）。
_SYMBOLS: dict[str, tuple[str, ...]] = {
    "velocity": ("v",),
    "dispersion": ("D",),
    "rmse": (),
    "r2": ("R²", "R2"),
}


#: 单位写法 → 规范形式。
#:
#: **刻意不做通用单位换算**（例如把 m/day 换成 m/s）：换算会引入新的出错面，
#: 而这里要抓的是"单位写错了"这一类问题。别名表只覆盖本项目真实会出现的量。
_UNIT_ALIASES: dict[str, str] = {
    "m/d": "m/d", "m/day": "m/d", "m·d-1": "m/d", "md-1": "m/d", "米/天": "m/d",
    "m2/d": "m2/d", "m^2/d": "m2/d", "m²/d": "m2/d", "m2/day": "m2/d",
    "m2·d-1": "m2/d", "m2d-1": "m2/d", "平方米/天": "m2/d",
    "1": "1", "": "1", "无量纲": "1", "dimensionless": "1", "-": "1",
}

#: 数值后面紧跟的单位写法（含归一化写法与中英文）。
#:
#: 备选按**长到短**排列，否则 ``m2/d`` 会被 ``m2`` 抢先匹配成 "m2"。
_UNIT_AFTER = re.compile(
    r"^\s*(?:\\,)?\s*(m\^2/d|m²/d|m2/day|m2·d-1|m2d-1|m2/d|平方米/天|"
    r"m/day|m·d-1|md-1|m/d|米/天|无量纲|dimensionless)",
    re.IGNORECASE,
)

#: 数字后面若紧跟这些，说明它是单位的一部分（如 ``m2`` 的 2、``d-1`` 的 1）。
_UNIT_TAIL = re.compile(r"^\s*(?:/|·|\^|[dD]\s*[-−]?\s*1|[a-zA-Z²³])")


def normalize_unit(unit: str) -> str:
    """把单位写法归一化。未知写法原样返回（小写去空格），**不猜**。"""
    u = (unit or "").strip()
    key = u.lower().replace(" ", "")
    for alias, canon in _UNIT_ALIASES.items():
        if key == alias.lower().replace(" ", ""):
            return canon
    return key


@dataclass
class NumericToken:
    """报告文本里的一个"数值 + 紧随其后的单位"。"""

    value: float
    raw: str
    start: int
    end: int
    unit: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"value": self.value, "raw": self.raw, "unit": self.unit}


def scan_numeric_tokens(text: str) -> list[NumericToken]:
    """扫描文本里的数值 token，并把**紧邻的单位**附着上去。

    见模块文档"一个真实踩到的坑"：单独扫数字会把单位里的 ``2`` 当数值，
    所以这里一次性把"数字 + 单位"读出来，并用 :data:`_UNIT_TAIL`
    丢弃属于单位的那部分数字。
    """
    out: list[NumericToken] = []
    for m in _NUMBER.finditer(text or ""):
        tail = text[m.end() : m.end() + 20]
        unit_m = _UNIT_AFTER.match(tail)
        # 数字后面紧跟 /d、字母或上标 → 它其实是单位的一部分，不是独立数值
        if unit_m is None and _UNIT_TAIL.match(tail):
            continue
        try:
            value = float(m.group(0).replace(",", ""))
        except ValueError:
            continue
        unit = unit_m.group(0).strip() if unit_m else ""
        out.append(
            NumericToken(
                value=value,
                raw=m.group(0),
                start=m.start(),
                end=m.end(),
                unit=unit,
            )
        )
    return out


@dataclass
class ClaimCheck:
    """一条"报告里的数 vs 参考值"的核对结论。"""

    metric: str
    label: str
    reported: float
    reference: float
    unit: str
    status: str  # grounded | rounded | contradicted | unit_mismatch
    detail: str = ""
    reported_unit: str = ""
    rounded_digits: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "label": self.label,
            "reported": self.reported,
            "reference": self.reference,
            "unit": self.unit,
            "reported_unit": self.reported_unit,
            "status": self.status,
            "detail": self.detail,
            "rounded_digits": self.rounded_digits,
        }


@dataclass
class ConsistencyReport:
    """一次数值一致性核验的完整结论。"""

    ok: bool
    claims: list[ClaimCheck] = field(default_factory=list)
    #: 报告里出现但无法对应到已知量的数值（**不判错**，只列出）。
    unmatched_numbers: list[float] = field(default_factory=list)
    n_numbers_in_report: int = 0
    checked_metrics: list[str] = field(default_factory=list)
    missing_metrics: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def contradicted(self) -> list[ClaimCheck]:
        return [c for c in self.claims if c.status == "contradicted"]

    @property
    def unit_mismatches(self) -> list[ClaimCheck]:
        return [c for c in self.claims if c.status == "unit_mismatch"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "n_numbers_in_report": self.n_numbers_in_report,
            "checked_metrics": list(self.checked_metrics),
            "missing_metrics": list(self.missing_metrics),
            "n_contradicted": len(self.contradicted),
            "n_unit_mismatch": len(self.unit_mismatches),
            "claims": [c.to_dict() for c in self.claims],
            "unmatched_numbers": self.unmatched_numbers[:60],
            "source": "deterministic",
            "note": self.note
            or (
                "核对口径：报告中的数值必须与本次运行的实际计算结果一致"
                "（或为其合法舍入）。未列入 claims 的数值不判错，仅列出供人复核。"
            ),
        }


def _rounding_match(reported: float, reference: float) -> int | None:
    """报告值是否是参考值舍入到 0–6 位小数的结果。返回该位数，否则 None。"""
    for digits in range(0, 7):
        if abs(round(reference, digits) - reported) < 1e-12:
            return digits
    return None


def _close(num: float, value: float, tol_rel: float) -> bool:
    return abs(num - value) <= max(tol_rel * abs(value), 1e-12)


#: 判定的相对误差分档。**这两条边界是刻意选定的，不是随手取的值。**
#:
#: 试过用"是否等于参考值舍入到 N 位"来判，结果是**刀锋边界**：
#: 参考值 0.5009 被写成 0.6012 时，"舍入到 0 位小数"两边都是 1
#: （0.5009→1，0.6012→1），于是错误的数字被判成合格。
#: 实测就是这样漏掉了一个明显写错的流速。
#:
#: 改成直接看相对误差，语义变得可解释且可检查：
#:
#: * ``≤ MATCH``：视为与计算结果一致（覆盖四位小数报告值与浮点误差）
#: * ``MATCH < e ≤ CONTRADICT``：该量写的不是计算值，但**量级接近** ——
#:   判为 ``rounded`` 并记录实际误差，由人判断精度是否够
#: * ``> CONTRADICT``：与计算结果不一致，判为 ``contradicted``
#:
#: 边界值的效果由 ``tests/test_rf_btc_consistency.py`` 逐条钉住。
MATCH_REL = 0.001
CONTRADICT_REL = 0.05


def classify_number(reported: float, reference: float) -> tuple[str, float]:
    """把一个报告数值相对参考值分成 ``grounded`` / ``rounded`` / ``contradicted``。

    返回 ``(档位, 相对误差)``。
    """
    denom = abs(reference) if reference else 1.0
    err = abs(reported - reference) / denom
    if err <= MATCH_REL:
        return "grounded", err
    if err <= CONTRADICT_REL:
        return "rounded", err
    # 归一化到 [0,1] 的量（RMSE、R²）有个额外陷阱：相对误差在 0 附近失真。
    # R²=0.9997 与 0.9995 的相对误差是 2e-4（判一致），绝对差也是 2e-4 ——
    # 对两位有效数字的写法来说这是合理的。所以这里对 0..1 的量再给一条
    # **绝对**误差通道：差值小于 0.005 视为量级接近。
    if 0.0 <= reported <= 1.0 and 0.0 <= reference <= 1.0:
        if abs(reported - reference) <= 0.005:
            return "rounded", err
    return "contradicted", err


def _within_reference_scale(reported: float, reference: float) -> bool:
    """``reported`` 是否落在"值得判错"的范围内（用于矛盾判定）。

    比 :func:`plausibly_about` **紧一档**，而且是按量的尺度算的：

    * 归一化量（参考值在 ``[0,1]``）：绝对差 0.2 以内，
      **或**报告值同样落在 ``[0,1]`` 内（此时它一定是"符号/位置写错"，
      例如 ``RMSE = 0.18`` —— 不可能出现负的 RMSE 或大于 1 的 R²）。
    * 其它量：3 倍相对差以内。

    为什么必须紧：这里已经确认"量名就写在这个数旁边"，所以判定的是
    "作者想写的这个量，值写错了"。范围放松会把"同一句里别的量"
    也判成错（实测把一份完全正确的报告判出 41 处矛盾）。

    三条通道，覆盖三类不同的错误：

    1. 与参考值量级相近（归一化量用绝对差 0.2，其它量用 3 倍相对差）；
    2. 参考量有界（``[0,1]``）而报告值**也**在 ``[0,1]`` 内 —— 这条是为
       ``RMSE = 0.18`` 这类准备的：绝对差 0.17 贴着阈值，判定不该依赖
       边界；而"同一个 [0,1] 里的另一个数"本身是确定的矛盾；
    3. 参考量有界、报告值**越界**、且报告值与该量所在尺度相差不超过
       100 倍 —— 这条是为 ``RMSE = -0.3``、``R² = 1.4`` 准备的。
       没有"100 倍"这个限制，报告里任何一个大数（比如"共 81 个观测点"
       被写在 RMSE 旁边）都会被判成 RMSE 写错。
    """
    if abs(reported - reference) <= (0.2 if 0.0 <= reference <= 1.0 else 3.0 * abs(reference)):
        return True
    if 0.0 <= reference <= 1.0:
        if 0.0 <= reported <= 1.0:
            return True
        if abs(reported) <= max(reference, 0.01) * 100.0:
            return True
    return False


# 兼容旧名：核验主循环用的仍是这道更宽的闸门（见 plausibly_about）。
_magnitude_window = lambda reference: (  # noqa: E731
    0.2 if 0.0 <= reference <= 1.0 else 3.0 * abs(reference)
)


def plausibly_about(reported: float, reference: float) -> bool:
    """``reported`` 是否有资格被当作"本来想写 ``reference``"。

    **这道闸门是为了压误报。** 报告里本来就有一堆合法数字（点数、距离、
    百分比、图表编号），如果把它们都当成"某个量的错误写法"，
    核验会满屏都是问题，然后被整体忽略 —— 那比不检更糟。

    判据（任一成立即认为"是在写这个量"）：

    * 与参考值落在 **3 倍以内**（覆盖 0.5009 写成 0.6、0.3497 写成 0.35
      这类合理的粗写法），或
    * 参考值落在有界区间 [0,1]（RMSE、R² 这类归一化量），且
      ``reported`` **也**落在有界区间内，且绝对差不超过 0.2

    第二条对"同量纲"做了更强约束：把 6.6 当成 RMSE 的错误写法时，
    6.6 与 0.0066 相差 1000 倍，也不在 [0,1] 内，所以**不判错**
    （只留在 ``unmatched_numbers`` 里）。这是刻意的取舍：
    "少了一个小数点"与"写了一个完全不同的数"在核验层无法区分，
    而把它们判成错会让合法的大数值（点数 81）也被抓进来。
    """
    denom = abs(reference) if reference else 1.0
    if abs(reported - reference) / denom <= 3.0:
        return True
    if (
        0.0 <= reference <= 1.0
        and 0.0 <= reported <= 1.0
        and abs(reported - reference) <= 0.2
    ):
        return True
    return False


def out_of_bounded_range(reported: float, reference: float) -> bool:
    """报告值是否超出了参考量所在的有界范围。

    专门抓「RMSE = -0.3」这类**不可能**的写法：参考量在 [0,1] 内，
    报告值却落在了 [0,1] 之外。这类矛盾不需要任何量级推断就能成立，
    所以不走 :func:`plausibly_about` 的宽容闸门。
    """
    return 0.0 <= reference <= 1.0 and not (0.0 <= reported <= 1.0)


def _names_of(ref: Any, metric: str) -> list[str]:
    """某个量在报告里可能出现的**名字写法**。

    名字来源（按优先级）：

    1. ``ref["labels"]`` —— 调用方显式给的名字表（可以给多个写法）；
    2. ``ref["label"]`` —— 单个名字；
    3. ``metric`` —— 键名本身。

    ``ref`` 允许是**裸数值**（``{"velocity": 0.5009}`` 这种简写），
    此时用键名与 ``_SYMBOLS`` 里的符号表。

    **变量符号单独成表是必要的**：``{velocity: 0.5009}`` 这种简写下
    报告里只会写 ``v = 0.5009``，而键名 ``velocity`` 与 ``v`` 在文本上
    毫无重叠 —— 不补一张符号表就定位不到这种写法。
    """
    if not isinstance(ref, dict):
        ref = {}
    names: list[str] = []
    raw_labels = ref.get("labels")
    if isinstance(raw_labels, (list, tuple)):
        names.extend(str(x) for x in raw_labels if str(x).strip())
    single = str(ref.get("label") or "")
    if single.strip():
        names.append(single)
    if metric:
        names.append(metric)
    names.extend(_SYMBOLS.get(metric, ()))
    # 从**标签**里抽变量符号（``弥散系数 D`` → ``D``）。
    #
    # 只从「中文/带空格的标签的最后一个词」里抽，且只抽 1–2 个字符的
    # 拉丁符号。这个限制是踩出来的：早期版本对每个名字做
    # ``re.findall(r"[A-Za-z][0-9]?")``，于是 ``velocity`` 被拆成
    # ``v``/``e``/``l``/``o``/``c``/``i``/``t``/``y`` 八个"名字" ——
    # 其中 ``v`` 还把报告里的 ``D = 0.5009 m2/d`` 认成了流速，
    # 真正的单位错误因此漏判。字母表不是变量表。
    for name in list(names):
        tail = name.split()[-1] if name.split() else ""
        if re.fullmatch(r"[A-Za-z][0-9²³]?|[A-Za-z]{2,3}", tail) and tail != name:
            names.append(tail)
    return list(dict.fromkeys(n for n in names if n))


def _label_ends(text: str, names: list[str]) -> list[int]:
    """找出这些名字在文本里的**结束下标**。

    单字符/双字符的拉丁字母名（``v``、``D``、``R2``）要求两侧不是字母：
    否则 ``v`` 会命中 ``velocity`` 之类的单词内部，把不相干的数字
    "定位"成某个量的值。中文名不受此限制。
    """
    out: list[int] = []
    for name in names:
        if not name:
            continue
        pattern = re.compile(re.escape(name), re.IGNORECASE)
        for m in pattern.finditer(text or ""):
            if (
                len(name) <= 2
                and name.isascii()
                and name.isalpha()
            ):
                before = text[m.start() - 1] if m.start() > 0 else " "
                after = text[m.end()] if m.end() < len(text) else " "
                if before.isalpha() or after.isalpha():
                    continue
            out.append(m.end())
    return sorted(set(out))


def label_positions(
    text: str, metric: str, ref: dict[str, Any]
) -> list[int]:
    """找出某个量在报告里被**命名**的位置（返回各次出现的结束下标）。"""
    return _label_ends(text, _names_of(ref, metric))


def check_report_numbers(
    report_text: str,
    *,
    metrics: dict[str, Any],
    tol_rel: float = 0.001,
) -> ConsistencyReport:
    """核验报告文本里的关键数值是否与 ``metrics`` 一致。

    ``metrics`` 形如::

        {"velocity": {"value": 0.5009, "unit": "m/d", "label": "流速 v"}, ...}

    也接受 ``{"velocity": 0.5009}`` 这种简写：此时无单位可核对，
    单位一致性检查会**被跳过而不是判错**（"没有单位信息"与"单位错了"
    是两件事）。

    判定：

    * 数值一致（或为其合法舍入）→ ``grounded`` / ``rounded``
    * 数值对不上 → ``contradicted``
    * 数值对得上但紧随的单位不符 → ``unit_mismatch``
    * 参考量在报告里一次都没出现 → 计入 ``missing_metrics``
      （漏写与写错严重程度不同，由调用方决定怎么处置）
    """
    text = report_text or ""
    tokens = scan_numeric_tokens(text)
    report = ConsistencyReport(ok=True, n_numbers_in_report=len(tokens))

    used: set[int] = set()
    for metric, ref in (metrics or {}).items():
        if isinstance(ref, dict):
            value = ref.get("value")
            unit = str(ref.get("unit") or "")
            label = str(ref.get("label") or metric)
        else:
            value, unit, label = ref, "", metric
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        value = float(value)
        report.checked_metrics.append(metric)

        chosen: ClaimCheck | None = None
        # 先收集**全部**落在这档以内的候选，再挑一个。
        #
        # 为什么不能"撞上第一个就用"：报告写 ``D = 0.5009 m2/d`` 而 0.5009
        # 恰好也是 v 的计算值时，v 会先认领这个 token，于是 **D 变回
        # "没写"**，而"单位写错"这件事就检不出来了 —— 返工方向会从
        # "报告把单位抄错了"变成"报告漏了 D"，指错地方。
        #
        # 打分规则（**顺序即优先级**，同一档内按报告里出现的先后取）：
        #
        # 1. 量名紧挨在这个数前面（``D = 0.5009``）—— 最强的归属证据；
        # 2. 单位写法吻合；
        # 3. 这个数没写单位。
        #
        # 第 1 条是必须的：只看单位的话，「v = 0.5009 m2/d」（单位抄错）
        # 既不被 v 认领（单位不同）、也不被 D 认领（数值不符），
        # 结果是**单位错误被完整地漏掉**，报告反而判合格。实测踩到过。
        cands: list[tuple[int, NumericToken, str, float]] = []
        for i, tok in enumerate(tokens):
            if i in used:
                continue
            band, err = classify_number(tok.value, value)
            if band == "contradicted":
                continue
            cands.append((i, tok, band, err))
        if cands:
            names = _names_of(ref, metric)
            label_pos = _label_ends(text, names)

            def _label_adjacent(tok: NumericToken) -> bool:
                return any(
                    0 < tok.start - p <= _LABEL_WINDOW for p in label_pos
                )

            def _unit_agrees(tok: NumericToken) -> bool:
                return bool(
                    unit and tok.unit
                    and normalize_unit(tok.unit) == normalize_unit(unit)
                )

            def _score(item):
                tok = item[1]
                return (
                    0 if _label_adjacent(tok) else 1,
                    0 if _unit_agrees(tok) else (1 if not tok.unit else 2),
                )

            # 只有"量名紧邻"或"单位吻合"的候选才有资格被认领。
            #
            # 单单"没写单位"不够：报告里裸数字太多（点数、距离、百分比），
            # 让任一裸数字都能被任一量认领，会把这些合法派生值判成
            # "某个量写错了"。核验宁可少报，也不能满屏误报 ——
            # 误报的代价是这份核验被整体忽略。
            eligible = [
                c for c in cands if _label_adjacent(c[1]) or _unit_agrees(c[1])
            ]
            if eligible:
                pick = min(eligible, key=_score)
                i, tok, band, err = pick
                digits = _rounding_match(tok.value, value)
                chosen = ClaimCheck(
                    metric=metric,
                    label=label,
                    reported=tok.value,
                    reference=value,
                    unit=unit,
                    reported_unit=tok.unit,
                    status=band,
                    detail=(
                        f"报告值 {tok.raw}{(' ' + tok.unit) if tok.unit else ''} "
                        f"与计算结果 {value} 一致（相对误差 {err:.2e}）"
                        if band == "grounded"
                        else f"报告值 {tok.raw} 与计算结果 {value} 的相对误差为 "
                             f"{err:.2%}，量级接近但并非同一数值"
                    ),
                    rounded_digits=digits,
                )
                if unit and tok.unit and normalize_unit(tok.unit) != normalize_unit(unit):
                    chosen.status = "unit_mismatch"
                    chosen.detail += (
                        f"；但紧随其后的单位是 {tok.unit!r}，"
                        f"与计算结果的单位 {unit!r} 不一致"
                    )
                used.add(i)

        if chosen is None:
            report.missing_metrics.append(metric)
        else:
            report.claims.append(chosen)

    # --- (a) 有名字指认、但数值对不上 → contradicted ---------------------
    #
    # 这一段是**按名字定位**的，不是"扫到哪个数就说是哪个量"。
    #
    # ## 为什么必须按名字定位（而不是继续放宽量级判据）
    #
    # 试过两个方向都被否掉了：
    #
    # * **只按单位类 + 量级接近**：报告里合法派生值太多（点数 81、
    #   距离 10、百分比 0.18%），量级判据一放宽它们全被判成"某个量的
    #   错误写法"。实测把一份完全正确的报告判出 41 处矛盾 —— 这种核验
    #   等于没有，因为它会被整体忽略。
    # * **放宽到"超出 [0,1] 就错"**：``RMSE`` 与 R² 都在 [0,1] 内，
    #   于是"共 81 个观测点"里的 81 会被判成 RMSE 写成 81。
    #
    # 真正能确定"这个数是在说这个量"的依据只有一个：**报告里量名就在
    # 它旁边**（``RMSE = -0.3``、``流速 v = 0.6012 m/d``）。所以：
    #
    # * 只在量名之后 ``_LABEL_WINDOW`` 字符内找那个数值；
    # * 单位写法都存在且不同类时排除（``0.6 m/d`` 不可能是在写无量纲的 RMSE）；
    # * 仍然要求量级近（3 倍以内），否则只能进 ``unmatched_numbers``。
    #
    # 没有传 ``metric_labels`` 时这段整体跳过：那时无法判断"这个数属于谁"，
    # 宁可不判，也不制造一批无法解释的告警。
    # 只对**一个数都对不上**的量做这一步。
    #
    # 已经匹配到数的量不必再查：那说明"这个量在报告里写了"，而写法是否
    # 合法已经由主循环判过。反过来做会出事 —— 报告正文里有表格、有前后
    # 引用，量名会出现很多次，每次后面都可能跟一个别的数；对已经匹配好的
    # 量再扫一遍，等于主动去找误报。实测就是这样做一份完全正确的报告
    # 判出了矛盾（把表格里另一行的 0.0066 当成了弥散系数）。
    claimed_metrics = {c.metric for c in report.claims}
    for metric in list(report.missing_metrics):
        ref = (metrics or {}).get(metric)
        if not isinstance(ref, dict):
            continue
        value = ref.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        value = float(value)
        ref_unit = str(ref.get("unit") or "")
        label_hits = label_positions(text, metric, ref)
        if not label_hits:
            continue
        # 收集**所有**量名位置上、窗口内、未被认领的数值，然后逐个判断。
        #
        # 不能"第一个量名位置就收工"：报告写「RMSE = -0.3，R² = 1.4」时，
        # 先遇到的是 RMSE 那一处，若在那里就 break，R² 的错值永远轮不到 ——
        # 而两处都写错了。逐个判断、发现矛盾才收工，才能一次报全。
        cands_by_pos: list[tuple[int, NumericToken]] = []
        seen_tok: set[int] = set()
        for pos in label_hits:
            for i, tok in enumerate(tokens):
                if i in used or i in seen_tok:
                    continue
                if pos < tok.start <= pos + _LABEL_WINDOW:
                    cands_by_pos.append((i, tok))
                    seen_tok.add(i)
        if not cands_by_pos:
            continue
        cands_by_pos.sort(key=lambda it: it[1].start)
        for i, tok in cands_by_pos:
            tok_unit = normalize_unit(tok.unit) if tok.unit else ""
            if ref_unit and tok_unit and normalize_unit(ref_unit) != tok_unit:
                continue
            # 闸门比主循环里的 :func:`plausibly_about` **紧一档**，而且是
            # 按量的尺度算的（见 :func:`_within_reference_scale`）。
            #
            # 这里必须紧：量名在报告里会出现很多次（目录、正文、表格、
            # 证据表都会写"弥散系数"），每次都可能在附近撞上一个别的数。
            # 松一档就会把一份完全正确的报告判出矛盾 —— 实测踩过。
            if not _within_reference_scale(tok.value, value):
                # 量级差得太远：只留 unmatched_numbers，不判错
                continue
            band, err = classify_number(tok.value, value)
            if band != "contradicted":
                continue
            report.claims.append(
                ClaimCheck(
                    metric=metric,
                    label=str(ref.get("label") or metric),
                    reported=tok.value,
                    reference=value,
                    unit=ref_unit,
                    reported_unit=tok.unit,
                    status="contradicted",
                    detail=(
                        f"报告中紧跟在「{ref.get('label') or metric}」之后写的是 "
                        f"{tok.raw}{(' ' + tok.unit) if tok.unit else ''}，"
                        f"而本次运行算出的该量是 {value}"
                        f"{(' ' + ref_unit) if ref_unit else ''}"
                        f"（相对误差 {err:.2%}）"
                    ),
                )
            )
            used.add(i)
            break

    # (b) 报告里**一次都没出现**的关键量。
    if claimed_metrics:
        report.missing_metrics = [
            m for m in report.missing_metrics if m not in claimed_metrics
        ]

    report.unmatched_numbers = [
        t.value for i, t in enumerate(tokens) if i not in used
    ]
    report.claims.sort(key=lambda c: (c.metric, c.status))
    report.ok = not report.contradicted and not report.unit_mismatches
    if report.ok and not report.claims and report.missing_metrics:
        report.ok = False
        report.note = (
            "报告里没有出现任何关键计算结果："
            f"{report.missing_metrics}。可能报告没有引用本次计算产物。"
        )
    return report


__all__ = [
    "ClaimCheck",
    "ConsistencyReport",
    "NumericToken",
    "check_report_numbers",
    "label_positions",
    "normalize_unit",
    "scan_numeric_tokens",
]

"""核对评测报告重跑后是否**只有时间戳**在变。

## 为什么关心这个

`docs/05a_Evaluation_Results.md` 每次跑评测都会重新生成，带一行
"生成时间："。如果每次重跑只变这一行，那么 `git status` 就永远显示
这个文件"被改动" —— 而**一个永远在变的文件会让 git status 失去作用**：
真正需要提交的改动会被这行噪音盖住。

本脚本的做法：把文件里所有"看起来像时间戳"的行抹掉，比对剩余内容。
两次生成的内容一致，就说明变的是时间戳而不是数据。
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, ".")
sys.stdout.reconfigure(encoding="utf-8")

REPO = Path(__file__).resolve().parents[1]
REPORT = REPO / "docs" / "05a_Evaluation_Results.md"

#: 抹掉所有日期时间串。**不**只抹"生成时间"那一行 ——
#: 报告正文里也可能出现日期（样本时间、数据时间），
#: 只抹一行会让这个核对本身不可靠。
TS = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?")


def normalized(text: str) -> str:
    return TS.sub("<时间戳>", text)


def _run_eval(epoch: str | None) -> bytes:
    """跑一次评测，返回刚写出的报告字节。"""
    env = {**os.environ}
    if epoch is None:
        env.pop("SOURCE_DATE_EPOCH", None)
    else:
        env["SOURCE_DATE_EPOCH"] = epoch
    r = subprocess.run(
        [sys.executable, "tools/run_evaluation.py"],
        cwd=str(REPO), capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env,
    )
    if r.returncode != 0:
        raise RuntimeError(f"评测脚本失败（退出码 {r.returncode}）\n{(r.stderr or '')[-800:]}")
    return REPORT.read_bytes()


def main() -> int:
    if not REPORT.is_file():
        print(f"✗ 没有 {REPORT}")
        return 1

    print("=" * 76)
    print("评测可复现性核对")
    print("=" * 76)

    ok = True

    # ---- [1] 固定时间戳下的逐字节可复现 ----
    #
    # **判据必须与真实时钟无关。**
    #
    # 第一版拿"磁盘上那份报告"和"新生成的"比，抹掉时间戳后逐行对照。
    # 它在门禁里**间歇性**失败：磁盘上的报告是上一轮生成的，
    # 只要两次生成跨了一秒，抹掉时间戳的文本就对不上 ——
    # 而失败信息里显示的又是已被抹掉的时间戳行，看起来"没有差异"。
    # 一个时红时绿的检查比没有检查更糟：它教人忽略红灯。
    #
    # 现在两次都在**同一个固定时间戳**下生成，比对就是完全确定的。
    print("\n  [1] 固定 SOURCE_DATE_EPOCH 下两次生成是否逐字节相同")
    try:
        a = _run_eval("1700000000")
        b = _run_eval("1700000000")
    except RuntimeError as exc:
        print(f"      ✗ {exc}")
        return 1
    ha, hb = hashlib.sha256(a).hexdigest(), hashlib.sha256(b).hexdigest()
    print(f"      第一次 {ha[:32]}")
    print(f"      第二次 {hb[:32]}")
    if ha == hb:
        print("      ✓ 逐字节相同 → 评测数据可复现")
    else:
        ok = False
        print("      ✗ 仍然不同 → 除时间戳外还有易变内容")
        for i, (x, y) in enumerate(zip(normalized(a.decode("utf-8")).splitlines(),
                                       normalized(b.decode("utf-8")).splitlines())):
            if x != y:
                print(f"        第 {i + 1} 行  第一次: {x[:88]}")
                print(f"        第 {i + 1} 行  第二次: {y[:88]}")

    # ---- [2] 不设时用真实时间（默认行为不能被破坏）----
    print("\n  [2] 不设 SOURCE_DATE_EPOCH 时应使用真实时间")
    try:
        c = _run_eval(None).decode("utf-8")
    except RuntimeError as exc:
        print(f"      ✗ {exc}")
        return 1
    stamp = TS.findall(c)
    if stamp:
        print(f"      ✓ 报告里有真实时间戳 {stamp[0]}")
    else:
        ok = False
        print("      ✗ 没有时间戳了 —— 不能为了 git 好看而丢掉真实信息")

    # ---- [3] 抹掉时间戳后，两次生成的内容一致 ----
    print("\n  [3] 抹掉时间戳后，两次生成的内容是否一致")
    if normalized(a.decode("utf-8")) == normalized(c):
        print("      ✓ 一致 → 变动的只是时间戳，评测数据稳定")
    else:
        ok = False
        print("      ✗ 有实质差异 → 评测结果不稳定")
        da = normalized(a.decode("utf-8")).splitlines()
        dc = normalized(c).splitlines()
        for i, (x, y) in enumerate(zip(da, dc)):
            if x != y:
                print(f"        第 {i + 1} 行  固定: {x[:88]}")
                print(f"        第 {i + 1} 行  真实: {y[:88]}")
        if len(da) != len(dc):
            print(f"        行数也变了: {len(da)} → {len(dc)}")

    print("\n" + "=" * 76)
    print("  报告已按真实时间重新生成（没把固定 epoch 留在仓库里）。")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

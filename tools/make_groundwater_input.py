"""为地下水示例生成 ``input.md``（给上游与我们的实现共用）。

## 为什么单独一个文件

数据（`examples/groundwater_tidal/data/*.csv`）是合成出来的，真值记在
`TRUTH_do_not_feed_to_pipeline.txt` 里。那份真值**绝不能进 input.md**——
这个示例的意义就在于看流水线能不能**自己**从水位序列里算出潮汐效率与相位滞后。
把答案写进输入等于什么都验证不了。

## 上游的格式要求

上游 `utils.check_file_paths()` 要求数据文件按这个约定写：

    - /absolute/path/to/file.ext

格式不对只会 ``warnings.warn``（不会中断），但会让模型"猜测"数据在哪，
所以这里老老实实写绝对路径。

## 用法

    python tools/make_groundwater_input.py
    python tools/make_groundwater_input.py --check     # 只看现状

输出：``examples/groundwater_tidal/input.md``
"""

from __future__ import annotations

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "groundwater_tidal"
DATA = EXAMPLE / "data"
TARGET = EXAMPLE / "input.md"

TEMPLATE = """# Data description

## Background

We have continuous water-level records from two monitoring wells screened in a
confined coastal aquifer. The wells are located at different distances from the
shoreline, so the tidal signal is expected to be attenuated and delayed
differently at each well. Comparing the two lets us estimate how the aquifer
transmits the tidal forcing.

## Data files

- {mw1}

  Well **MW-1** (closer to the coast). Columns:
  - `timestamp` — sampling time, 15-minute interval, ISO 8601, UTC
  - `water_level_m` — hydraulic head in metres above mean sea level

- {mw2}

  Well **MW-2** (further inland). Same two columns, same time span and interval.

Both series cover 30 consecutive days with no gaps.

## What we want to know

1. How strongly does each well respond to the ocean tide, and how much is the
   response delayed relative to the others?
2. Can the difference between the two wells be explained by a simple model of
   tidal propagation in a confined aquifer?
3. Is there a long-term trend in either well beyond the tidal signal?

The tidal constituents of interest are the semidiurnal ones, dominated by M2.
"""


def build() -> Path:
    mw1 = (DATA / "water_level_mw1.csv").resolve()
    mw2 = (DATA / "water_level_mw2.csv").resolve()
    missing = [p for p in (mw1, mw2) if not p.is_file()]
    if missing:
        raise SystemExit(
            f"  缺数据文件：{missing}\n"
            f"  先运行 python examples/groundwater_tidal/make_data.py"
        )
    EXAMPLE.mkdir(parents=True, exist_ok=True)
    # 用 posix 风格的正斜杠路径：上游的路径正则能认，Windows 反斜杠有时会被
    # 当成转义。数据在本地，两种写法操作系统都接受。
    TARGET.write_text(
        TEMPLATE.format(mw1=mw1.as_posix(), mw2=mw2.as_posix()),
        encoding="utf-8",
    )
    return TARGET


def check() -> int:
    print("地下水示例输入文件状态")
    print("=" * 66)
    print(f"  数据目录 {DATA}：" + ("有" if DATA.is_dir() else "**缺**"))
    for name in ("water_level_mw1.csv", "water_level_mw2.csv"):
        p = DATA / name
        print(f"    {name:<26} " + (f"{p.stat().st_size} 字节" if p.is_file() else "**缺**"))
    print(f"  input.md：" + ("存在" if TARGET.is_file() else "不存在（跑一次生成）"))

    truth = EXAMPLE / "TRUTH_do_not_feed_to_pipeline.txt"
    if TARGET.is_file() and truth.is_file():
        # 检查真值有没有被误写进输入——这个错误一旦发生，示例就失去意义
        t = TARGET.read_text(encoding="utf-8")
        leaks = [tok for tok in ("0.42", "0.71", "18.0", "34.0", "12.4206",
                                 "TRUTH", "tidal efficiency =")
                 if tok in t]
        print("\n  真值泄漏检查：" + ("**有泄漏** " + str(leaks) if leaks
                                     else "没有把真值写进输入 ✓"))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="生成地下水示例的 input.md")
    ap.add_argument("--check", action="store_true", help="只检查，不生成")
    args = ap.parse_args()

    if args.check:
        return check()

    p = build()
    print(f"  已生成 {p}")
    print(f"    {len(p.read_text(encoding='utf-8'))} 字符")
    print()
    return check()


if __name__ == "__main__":
    raise SystemExit(main())

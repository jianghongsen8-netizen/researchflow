"""生成一个可以直接用 mock 后端跑通的演示项目。

用途: 在没有任何 API 密钥、不联网的情况下，验证整条流水线（六个模块、
四个论文版本、PDF、评审）能跑完，并看到完整的产物目录。

这个模块是**自包含**的: 它不依赖 pytest，因此既可以被命令行使用，
也可以被测试套件当作夹具工厂复用。

用法::

    python tools/make_mock_demo.py --project examples/mock_demo
    denario run --project examples/mock_demo --input examples/mock_demo/input.md \
        --provider mock --literature-backend stub
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

#: 演示用输入描述模板。写法参考论文第 III A 节的九条建议:
#: 明确列路径、说明数据结构与单位、写清"不要伪造数据"、给出计算资源约束。
INPUT_TEMPLATE = """# Input description

We analyse two CSV files with time-series measurements from a particle detector.

- File A: {file_a}
- File B: {file_b}

Each file has the columns: time (s), signal (dimensionless amplitude),
temperature (K). The signal spans roughly 0-5.

Please:
- compute per-column descriptive statistics
- produce distribution plots for each numeric column
- report the quantitative findings in full

You have access to 4 CPUs and no GPU.

Do not create dummy data.
"""


def make_dataset(folder: Path, n_rows: int = 80) -> Path:
    """写出两个真实存在的 CSV 文件。"""
    data_dir = folder / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(1234)
    for name, offset in (("sample_a.csv", 0.0), ("sample_b.csv", 1.5)):
        path = data_dir / name
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["time", "signal", "temperature"])
            for i in range(n_rows):
                writer.writerow(
                    [
                        round(i * 0.1, 3),
                        round(2.0 * (i / n_rows) + offset + rng.gauss(0, 0.1), 4),
                        round(300 + 5 * rng.gauss(0, 1), 3),
                    ]
                )
    return data_dir


def build(project: Path) -> Path:
    """生成完整演示项目，返回 input.md 路径。"""
    project.mkdir(parents=True, exist_ok=True)
    data_dir = make_dataset(project)
    input_path = project / "input.md"
    input_path.write_text(
        INPUT_TEMPLATE.format(
            file_a=data_dir / "sample_a.csv",
            file_b=data_dir / "sample_b.csv",
        ),
        encoding="utf-8",
    )
    return input_path


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 mock 演示项目")
    parser.add_argument(
        "--project",
        default=str(ROOT / "examples" / "mock_demo"),
        help="目标项目目录",
    )
    args = parser.parse_args()

    project = Path(args.project).resolve()
    input_path = build(project)
    print(f"已生成演示项目: {project}")
    print(f"  输入描述: {input_path}")
    print(f"  数据文件: {project / 'data'}")
    print()
    print("运行方式:")
    print(
        f'  denario run --project "{project}" --input "{input_path}" '
        "--provider mock --literature-backend stub"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

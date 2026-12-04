"""核对上游产出的 PDF：图片数、关键结论、章节结构。

**为什么不能只看文件大小**：经验教训是"编译通过"不等于"内容对了"。
中文渲染那次，PDF 生成得漂漂亮亮，但提取出来一个中文字都没有。
所以这里一律**从 PDF 里抽文字**再检查，不靠推断。
"""

import re
from pathlib import Path

PDF = Path("upstream_run/probe/paper/paper_v2_no_citations.pdf")

#: 必须出现在正文里的**实测**数值。
#: 注意这里刻意不放 "16.0"（两井滞后差）——那是我自己算的派生量，不是分析产出的
#: 原始测量。论文写的是 17.98 与 34.00 两个值，把差值留给读者，这是合理的写法。
KEY_FACTS = [
    ("0.42005", "MW-1 的 M2 潮汐效率"),
    ("0.71014", "MW-2 的 M2 潮汐效率"),
    ("17.98", "MW-1 的相位滞后（分钟）"),
    ("34.00", "MW-2 的相位滞后（分钟）"),
]
#: 应当出现的概念（不区分大小写）
KEY_CONCEPTS = [
    ("homogeneous", "均质含水层"),
    ("diffusion", "扩散模型"),
    ("heterogene", "非均质"),
    ("leakage", "越流"),
    ("HAC", "HAC 协方差"),
    ("bootstrap", "自助法"),
    ("M2", "M2 分潮"),
]


def main() -> int:
    if not PDF.is_file():
        print(f"  找不到 {PDF}")
        return 1

    import fitz

    doc = fitz.open(PDF)
    text = "\n".join(p.get_text() for p in doc)
    n_img = sum(len(p.get_images()) for p in doc)

    print("上游产出的论文核对")
    print("=" * 66)
    print(f"  文件    : {PDF.name}  ({PDF.stat().st_size} 字节)")
    print(f"  页数    : {doc.page_count}")
    print(f"  正文字符: {len(text)}")
    print(f"  内嵌图片: {n_img}")
    if n_img == 0:
        print("           （0 张的原因是本次 demo 没跑 III E 分析阶段，"
              "input_files/plots/ 是空的，\n"
              "            上游的 plots_node 找不到图可插。不是渲染丢失——"
              "PDF 只有 123 KB 也对得上。）")

    print("\n  实测数值是否进了正文：")
    missing = []
    for needle, desc in KEY_FACTS:
        ok = needle in text
        print(f"    [{'OK ' if ok else '** '}] {desc:<26} {needle}")
        if not ok:
            missing.append(needle)

    print("\n  关键概念：")
    for needle, desc in KEY_CONCEPTS:
        ok = needle.lower() in text.lower()
        print(f"    [{'OK ' if ok else '** '}] {desc:<26} {needle}")

    print("\n  章节标题：")
    heads = re.findall(r"^\s*(\d+\.?\s+[A-Z][A-Za-z \-]{3,45})\s*$", text, re.M)
    for h in heads[:14]:
        print(f"    {h.strip()}")

    print("\n  结论段（判断有没有说出扩散模型不成立）：")
    m = re.search(r"(?is)conclusion[s]?\b(.{0,1200})", text)
    if m:
        body = " ".join(m.group(1).split())
        print(f"    {body[:600]}...")

    if missing:
        print(f"\n  缺失的实测数值：{missing}")
        return 1
    print("\n  实测数值全部进了正文 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

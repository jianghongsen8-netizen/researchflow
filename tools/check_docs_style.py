"""检查 docs/ 自己的文字卫生：编码、禁止词、行尾、表格管道符平衡。

与 tools/check_hygiene.py 不重叠——那个只扫 denario/tools/tests/examples，
不扫 docs/（TARGETS 在 :39）。

用法::

    python tools/check_docs_style.py
"""

from __future__ import annotations

import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

#: 营销/绝对化表述——任务要求文档里不得出现
BANNED = [
    "完美", "100% 可靠", "100%可靠", "绝对可靠", "万无一失", "保证正确",
    "业界领先", "颠覆", "革命性", "史上最强", "无缝", "一键解决",
    "毫无疑问", "必然优于", "显著优于", "碾压",
]

#: 需要被标注"未验证/未实现"的断言词（出现时应伴随标记）
def main() -> int:
    problems: list[str] = []
    files = sorted(DOCS.glob("*.md"))
    if not files:
        print("docs/ 下没有 .md")
        return 1

    total_lines = 0
    for doc in files:
        raw = doc.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            problems.append(f"{doc.name}: 不是合法 UTF-8 ({exc})")
            continue

        lines = text.splitlines()
        total_lines += len(lines)

        # 1) BOM
        if raw.startswith(b"\xef\xbb\xbf"):
            problems.append(f"{doc.name}: 含 UTF-8 BOM")

        # 2) 禁止词
        for word in BANNED:
            for i, ln in enumerate(lines, 1):
                if word in ln:
                    problems.append(f"{doc.name}:{i}: 出现禁止词「{word}」")

        # 3) 行尾空格 / CR
        for i, ln in enumerate(lines, 1):
            if ln != ln.rstrip():
                problems.append(f"{doc.name}:{i}: 行尾有空白")
            if "\r" in ln:
                problems.append(f"{doc.name}:{i}: 含 CR（行尾应为 LF）")

        # 4) 缺 H1
        if not any(line.startswith("# ") for line in lines[:8]):
            problems.append(f"{doc.name}: 前 8 行内没有一级标题")

        # 5) 控制字符
        for i, ln in enumerate(lines, 1):
            for ch in ln:
                if unicodedata.category(ch) == "Cc" and ch != "\t":
                    problems.append(f"{doc.name}:{i}: 含控制字符 U+{ord(ch):04X}")

        # 6) 未闭合的代码围栏
        fences = sum(1 for line in lines if line.strip().startswith("```"))
        if fences % 2:
            problems.append(f"{doc.name}: ``` 围栏数量为奇数（{fences}），有未闭合代码块")

        # 7) 表格对齐：连续的表格行里 `|` 数量应一致
        run: list[tuple[int, int]] = []
        # doc_name 必须**显式绑定成默认参数**：flush 是在 doc 这个循环变量的
        # 作用域里定义的，若直接引用 doc，闭包取的是"循环变量当前值"，
        # 一旦有人把 flush 挪到循环外调用，报出来的文件名就会是最后一个文档。
        # （run=run 已经是同样的写法，这里补上同一处理。）
        def flush(doc_name=doc.name, run=run):
            if len(run) >= 3:
                counts = {c for _, c in run}
                if len(counts) > 1:
                    # 允许单元格内含转义管道 \|
                    problems.append(
                        f"{doc_name}:{run[0][0]}-{run[-1][0]}: 表格行列数不一致 {sorted(counts)}"
                    )
            run.clear()
        for i, ln in enumerate(lines, 1):
            s = ln.strip()
            if s.startswith("|") and s.count("|") >= 2:
                run.append((i, s.replace("\\|", "").count("|")))
            else:
                flush()
        flush()

    if problems:
        print(f"docs/ 文字卫生：{len(problems)} 处问题\n")
        for p in problems:
            print("   ", p)
    else:
        print(f"docs/ 文字卫生：检查 {len(files)} 个文件、{total_lines} 行，全部通过 ✓")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())

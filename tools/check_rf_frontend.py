"""用真实 JS 引擎校验 ResearchFlow 前端的语法。

## 为什么必须有这一步

`tests/test_web_frontend.py` 里有一个基于真实故障的测试（见它的 docstring）：
同一作用域里 `const` 声明两次是**解析期**错误，浏览器会让整段脚本
一行都不执行 —— 表现是"页面能打开但所有按钮都死了"。

而括号平衡、HTML 标签配对这类自写检查**全部会通过**，因为它们检查的
东西确实没问题。只有真正的 JS 引擎能判定。

## 为什么这里没有"顶层声明重复"这条检查

我写了两版都在真实文件上误报：

* 第一版用"行首 0-2 空格"近似顶层作用域 —— 函数体内也是 2 空格缩进，
  报了 18 条假阳性。
* 第二版改用花括号计数 —— 但函数里平级嵌套多个回调时，深度会回到同一层，
  于是两个**不同**回调里的 `const h` 被当成重复，又报了 21 条假阳性。

结论：不写这个检查。**一个会误报的检查比没有检查更糟** —— 它训练人忽略它。
真正要防的那类错误（同作用域重复声明）由 V8 的 `--check` 直接判定，
这正是原测试选择真引擎而不是自写扫描器的原因。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PAGE = REPO / "researchflow" / "web" / "static" / "index.html"


def main() -> int:
    if not PAGE.is_file():
        print(f"找不到 {PAGE}")
        return 1

    html = PAGE.read_text(encoding="utf-8")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
    if not scripts:
        print("页面里没有 <script> 块")
        return 1

    print("=" * 70)
    print(f"ResearchFlow 前端语法检查: {PAGE.name}")
    print("=" * 70)
    print(f"  script 块数: {len(scripts)}")
    print(f"  页面大小: {len(html):,} 字符")

    try:
        sys.path.insert(0, str(REPO / "tools"))
        from check_frontend_syntax import find_node
    except ImportError as exc:
        print(f"  [FAIL] 无法导入 find_node: {exc}")
        return 1

    found = find_node()
    if not found:
        # 没有引擎时**不能假装通过**。这是原测试的立场，这里保持一致：
        # 无法验证就如实报告，而不是打印一个绿色的 OK。
        print("  [FAIL] 找不到 node / Electron，无法做真引擎语法检查")
        print("         未验证 ≠ 通过。请安装 node 或确认 Electron 可用。")
        return 1

    exe, extra = found
    print(f"  JS 引擎: {Path(exe).name} {' '.join(extra)}".rstrip())

    env = dict(os.environ)
    if "DSH Desktop.exe" in exe:
        env["ELECTRON_RUN_AS_NODE"] = "1"

    failures: list[str] = []
    for idx, js in enumerate(scripts, 1):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / f"s{idx}.js"
            f.write_text(js, encoding="utf-8")
            r = subprocess.run(
                [exe, *extra, "--check", str(f)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=90,
            )
        if r.returncode == 0:
            print(f"  [OK]   块 {idx} 语法正确（{len(js):,} 字符）")
        else:
            err = (r.stderr or r.stdout or "").strip()
            print(f"  [FAIL] 块 {idx} 语法错误:")
            for line in err.splitlines()[:25]:
                print(f"         {line}")
            failures.append(f"script#{idx}")

    # 额外做一次"点得动吗"级别的静态检查：所有 data-* 钩子在 bind() 里
    # 都有对应的绑定代码。这是**基于真实故障类别**的检查：
    # 页面渲染出按钮但没有 onclick，表现与语法错误一样（"点不动"）。
    unbound = check_data_hooks(html)
    if unbound:
        for u in unbound:
            print(f"  [WARN] 渲染出的钩子没有绑定处理函数: {u}")
    else:
        print("  [OK]   所有 data-* 交互钩子都有对应绑定")

    print("=" * 70)
    if failures:
        print(f"失败: {failures}")
        return 1
    print("语法检查通过")
    return 0


def check_data_hooks(html: str) -> list[str]:
    """检查产生交互的 ``data-*`` 属性是否都有对应的绑定代码。

    做法：从 JS 里抽出 ``querySelectorAll("[data-xxx]")`` 的选择器名，
    再从 HTML 与 JS 模板字符串里抽出实际使用的 ``data-xxx=`` 属性名，
    两者的差集就是"渲染出来但点不动的元素"。

    这是启发式的：JS 里用字符串拼接生成的属性名可能抽不到。
    所以结果按 WARN 报告而不是 FAIL —— 误报不该让检查失败。
    """
    bound = set(re.findall(r'querySelectorAll\(\s*"\[data-([a-z0-9\-]+)\]"', html))
    if not bound:
        return []
    # 属性出现处：HTML 里、"<button ... data-x=" 这类模板字符串里
    used: set[str] = set()
    for m in re.finditer(r'data-([a-z0-9\-]+)\s*=', html):
        used.add(m.group(1))
    # 只关心"会渲染出可点元素"的那些；data-node / data-art 等都在 bind 里
    return sorted(u for u in used - bound if u not in ("v",))


if __name__ == "__main__":
    raise SystemExit(main())

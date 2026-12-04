"""用真正的 JS 引擎（Electron 内置的 node）检查前端脚本。

为什么要这样：手写的 JS 扫描器已经错了三次（把字符串里的 ``/`` 当正则起点、
不支持嵌套模板串、行号算错）。前端一旦有语法错误，浏览器会**整段脚本都不执行**，
表现成"点按钮毫无反应"，而且我的括号检查器完全看不出来。

这里把页面里的 ``<script>`` 抽出来交给 ``node --check``，这是权威判定。

跑法::

    python tools/check_frontend_syntax.py

## 曾经漏掉一整个页面（已修）

本脚本原本只查 ``PAGE`` 一个路径，而那个路径指向的是**上游的**
``denario/web/static/index.html``。于是产品前端
``researchflow/web/static/index.html``（本次改造新增的、真正在被用的那个页面）
**从来没有被语法检查过** —— 而门禁里 `frontend` 任务报"语法 OK"，
很容易被读成"两个页面都没问题"。

发现方式：改了产品前端之后重跑检查，输出里的字符数**一个字都没变**
（28,417，正好是上游页面的脚本长度）。数字不变本身就是信号。

现在 ``PAGES`` 是**列表**，每个页面单独报告，并且断言至少检查了 2 个页面 ——
防止以后有人把列表删回单个路径，又静默地漏掉一个。
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 要检查的页面。**加页面就往这里加**，不要改成单个路径。
PAGES = [
    ROOT / "denario" / "web" / "static" / "index.html",        # 上游 8770 界面
    ROOT / "researchflow" / "web" / "static" / "index.html",   # 产品 8780 界面
]

#: Electron 可执行文件。把 ELECTRON_RUN_AS_NODE=1 设上后它就是一个纯 node。
ELECTRON_CANDIDATES = [
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "DSH Desktop" / "DSH Desktop.exe",
    Path(r"C:\Program Files\DSH Desktop\DSH Desktop.exe"),
]


def find_node() -> tuple[str, list[str]] | None:
    """返回 (可执行文件, 额外参数)。优先用真 node，否则回退到 Electron。"""
    for name in ("node", "node.exe"):
        for d in os.environ.get("PATH", "").split(os.pathsep):
            cand = Path(d) / name
            if cand.is_file():
                return str(cand), []
    for cand in ELECTRON_CANDIDATES:
        if cand.is_file():
            return str(cand), []
    return None


def main() -> int:
    node = find_node()
    if not node:
        print("找不到 node，也没有可用的 Electron —— 跳过语法检查")
        return 0

    exe, extra = node
    env = dict(os.environ)
    if "DSH Desktop.exe" in exe:
        env["ELECTRON_RUN_AS_NODE"] = "1"

    print(f"JS 引擎: {exe}")
    print(f"待检查页面 {len(PAGES)} 个")

    # 防回归：这个脚本曾经只查一个页面，于是产品前端从未被检查过。
    # 如果哪天列表被改回单项，这里直接失败，而不是安静地少查一个页面。
    if len(PAGES) < 2:
        print(f"✗ 只配了 {len(PAGES)} 个页面 —— 产品前端会漏检，检查本身失效了")
        return 1

    failed = False
    n_blocks = 0
    n_smell = 0
    n_unknown = 0
    n_badkey = 0
    n_esch = 0
    tmpdir = Path(tempfile.mkdtemp(prefix="dsh_fe_"))
    try:
        for page in PAGES:
            rel = page.relative_to(ROOT)
            if not page.is_file():
                failed = True
                print(f"\n{rel}")
                print("  ✗ 页面不存在 —— 路径写错了，等于没检查")
                continue
            print(f"\n{rel}")
            html = page.read_text(encoding="utf-8")
            scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
            if not scripts:
                failed = True
                print("  ✗ 页面里没有 <script> 块")
                continue

            # 防"检查变成装饰品"：键表解析必须真的解析出东西。
            #
            # 我在这条检查上连踩两次同一个坑 —— 解析器的正则写错，
            # 于是 ITEM_KEY 解析成空集（或只解析出一半键），
            # 结果**任何注入都会报"通过"**。它看起来完全正常。
            #
            # 一个永远返回空集的解析器比没有检查更糟：它给的是
            # "已经检查过了"的错觉。所以这里显式断言最少键数。
            lk, ik = _key_table_split("\n".join(scripts))
            if scripts and "<script>" in html:
                has_tables = "const LIST_KEY" in html
                if has_tables and (len(lk) < 5 or len(ik) < 3):
                    failed = True
                    print(f"  ✗ 键表解析不完整（LIST_KEY={sorted(lk)}，"
                          f"ITEM_KEY={sorted(ik)}）")
                    print("      解析器坏了会让后面的键表检查对所有注入都报通过")
                    print("      —— 先修 _key_table_split，不要改这里的最低键数。")
            for idx, js in enumerate(scripts, 1):
                n_blocks += 1
                f = tmpdir / f"{page.parent.parent.name}_{idx}.js"
                f.write_text(js, encoding="utf-8")
                r = subprocess.run(
                    [exe, *extra, "--check", str(f)],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", env=env, timeout=120,
                )
                if r.returncode == 0:
                    print(f"  块 {idx}: 语法 OK ✓  ({len(js):,} 字符)")
                else:
                    failed = True
                    print(f"  块 {idx}: ✗ 语法错误")
                    for line in (r.stderr or "").splitlines():
                        if line.strip():
                            print("      " + line.strip()[:160])

                # 语义残留检查（语法检查抓不到）。
                #
                # ``node --check`` 只保证"这段代码能跑"，不保证"它做的是对的事"。
                # 真实发生过的缺陷：一次正则批量改写把 ``inline(...)`` 的括号
                # 连同引号一起吞掉，于是
                #     out += "<p>" + inline(ln) + "</p>"
                # 变成
                #     out += "<p>" + 'ln' + "</p>"
                # **语法完全合法**，浏览器、node、冒烟测试全都通过，
                # 但报告正文的每一段都渲染成字面量 "ln"。
                # 也就是说：一份完整的研究报告显示出来是满屏 "ln"。
                #
                # 判据：拼接表达式里出现"内容是单个标识符（可带下标）的
                # 字符串字面量"。正常写法不会这样 —— 要拼文字就直接写
                # 中文字符串，要拼变量就不会加引号。
                hits = _literal_call_smells(js)
                n_smell += len(hits)
                if hits:
                    failed = True
                    print(f"  块 {idx}: ✗ 发现 {len(hits)} 处疑似被吞掉函数调用的字面量")
                    for line_no, text in hits:
                        print(f"      第 {line_no} 行: {text!r}")

            # class 名必须真的有样式定义。
            #
            # 反例（我刚犯过）：写 ``<div class="note">`` 而样式表里没有 .note，
            # 元素在、文字在、冒烟测试全绿，但用户看到一段没有任何视觉提示的
            # 裸文字 —— 而那段文字的作用正是提醒"有项目没列出来"。
            unknown = _unknown_css_classes(html)
            n_unknown += len(unknown)
            if unknown:
                failed = True
                seen: set[str] = set()
                print(f"  ✗ 发现 {len(unknown)} 处用了未定义的 class")
                for cls, line_no in unknown:
                    if cls in seen:
                        continue
                    seen.add(cls)
                    print(f"      第 {line_no} 行: class=\"{cls}\" 在样式表里没有定义")

            # 键表归属检查：登记在 LIST_KEY 却当对象读标量字段。
            # 这个缺陷出现过两次（artifacts 的分组表、projects 的内部项目提示），
            # 症状都是"数字对、细节静默丢失"，没有任何异常可抓。
            bad_keys = _list_key_scalar_reads("\n".join(scripts))
            n_badkey += len(bad_keys)
            if bad_keys:
                failed = True
                print(f"  ✗ 发现 {len(bad_keys)} 个键登记错了表")
                for key, fields in bad_keys:
                    print(f"      S.{key} 在 LIST_KEY 里，但代码读了它的 "
                          f"{', '.join(fields)} —— 整份响应被换成裸数组后这些字段会丢")
                    print(f"      → 把 {key} 从 LIST_KEY 挪到 ITEM_KEY")

            # 给 esc 的参数里不许手写 HTML 标签。
            # h1() 的副标题会被 esc，写了 <b> 就字面显示成 "<b>"。
            esc_html = _escaped_arg_html("\n".join(scripts))
            n_esch += len(esc_html)
            if esc_html:
                failed = True
                print(f"  ✗ 发现 {len(esc_html)} 处给 esc 的参数里写了 HTML 标签")
                for line_no, tag, snippet in esc_html:
                    print(f"      第 {line_no} 行: {tag!r} 会被字面显示")
                    print(f"        {snippet}")
                    print("        → 换措辞，不要把 esc 改成 inline（那会关掉整处转义）")
    finally:
        for f in tmpdir.glob("*"):
            f.unlink(missing_ok=True)
        tmpdir.rmdir()

    print()
    if failed:
        if n_smell:
            print(f"前端语法检查失败 —— 另有 {n_smell} 处'语法合法但语义已损坏'的残留")
        if n_unknown:
            print(f"另有 {n_unknown} 处引用了没有定义的 class —— 元素在但样式没了")
        if not n_smell and not n_unknown:
            print("前端语法检查失败 —— 浏览器会让整段脚本不执行")
    else:
        print(f"前端语法全部通过 ✓（{len(PAGES)} 个页面，{n_blocks} 个 <script> 块）")
    return 1 if failed else 0


#: 拼接表达式里的字符串字面量：``+ '...' +``。
#:
#: 正常代码在拼接里写的是**要显示给人的文字**（中文提示、HTML 标签名）
#: 或是变量本身。如果引号里装的是**一段代码的样子**
#: （``ln``、``hm[2]``、``c.trim()``、``m.metric``），
#: 那几乎一定是函数调用被吞掉了 —— 这类内容没有任何理由被写成字面量。
_LITERAL_CALL = re.compile(r"""\+\s*'([^'\n]{1,40})'\s*\+""")

#: 长得像代码的判据：标识符/属性链/下标/调用。
_CODE_SHAPED = re.compile(r"""^(?:[A-Za-z_$][\w$]*)(?:\[\d+\]|\.\w+(?:\(\))?|\(\))*$""")

#: 允许出现在拼接里的字面量。HTML 标签名、分隔符、单位 —— 这些是**内容**。
_LITERAL_OK = {
    "li", "hr", "br", "td", "tr", "th", "p", "b", "i", "ul", "ol", "em", "code",
    "/", " ", "、", ",", "-", "—", "|", "：", ":", "；", ";", "(", ")",
    "类", "个", "条", "次", "%", "px", "ms", "s",
}


def _literal_call_smells(js: str) -> list[tuple[int, str]]:
    """找"疑似函数调用被改写成字符串字面量"的片段。

    这条检查存在的理由是一个真实缺陷：批量正则改写把 ``inline(...)``
    连同括号一起吞掉，留下了 ``'ln'`` / ``'hm[2]'`` / ``'c.trim()'``。
    它们**语法完全合法**，``node --check``、运行时冒烟、甚至浏览器
    都不会报错 —— 代价是整份研究报告渲染成满屏 ``ln``。
    把"能跑"当成"跑对了"是这里最容易犯的错，所以补这一层。
    """
    out: list[tuple[int, str]] = []
    for m in _LITERAL_CALL.finditer(js):
        body = m.group(1)
        if body in _LITERAL_OK:
            continue
        if not _CODE_SHAPED.match(body):
            continue
        # 纯 ASCII 单词才可疑；含中文/空格的是正常文案。
        if not body.isascii():
            continue
        line_no = js.count("\n", 0, m.start()) + 1
        out.append((line_no, m.group(0)))
    return out


def _unknown_css_classes(html: str) -> list[tuple[str, int]]:
    """找"JS 里用了但 CSS 里没定义"的 class 名。

    这条检查存在的理由是我自己刚犯的错：在项目列表里加内部项目提示时
    写了 ``<div class="note">``，而这个类**根本不存在** ——
    样式表里只有 ``.info-box`` / ``.warn-box`` / ``.hint``。

    这类错误的后果很隐蔽：DOM 里元素在、文字在、``--dump-dom`` 也扫得到，
    运行时冒烟测试照样通过（它只查有没有 undefined 与标题），
    但用户看到的是一段**没有任何视觉提示的裸文字** ——
    而它的作用恰恰是提醒"有 3 个项目没列出来"。

    也就是说：功能在、样式没了，而所有自动化检查都是绿的。
    所以判据放在这里：静态提取 ``class="..."`` 里的每个名字，
    必须能在 ``<style>`` 里找到同名选择器。
    """
    # 只看 <script> 之前的部分取样式，避免把 JS 里的字符串当成 CSS
    style_part = html.split("<script", 1)[0]
    css = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", style_part, re.S))
    # 样式表里出现过的类名：.foo 形式（含 .a.b、.a>.b 这类复合写法）
    defined = set(re.findall(r"\.([A-Za-z_][\w-]*)", css))

    out: list[tuple[str, int]] = []
    for m in re.finditer(r"""class\s*=\s*["']([^"']*)["']""", html):
        for cls in m.group(1).split():
            if cls in defined:
                continue
            # 动态拼出来的类名（含 + 或引号）静态判不了，放过
            if any(ch in cls for ch in "+'\""):
                continue
            line_no = html.count("\n", 0, m.start()) + 1
            out.append((cls, line_no))
    return out


def _key_table_split(js: str) -> tuple[set[str], set[str]]:
    """从 JS 里解析出 ``LIST_KEY`` 与 ``ITEM_KEY`` 登记的键名集合。

    ## 两个把自己坑掉的写法（都真实发生过）

    1. 结尾锚点写成 ``\\n\\};``（要求 ``}`` 独占一行），而 ITEM_KEY 的定义
       结尾是 ``};`` —— ITEM_KEY 解析成**空集**。
    2. 只匹配行首键（``^\\s*(\\w+)\\s*:``），而 LIST_KEY 里
       ``runs: ..., agents: ...`` 是**一行多个键** —— 漏掉一半。

    两次的后果都是检查"永远报通过"。**一个解析不全的解析器
    会让检查变成装饰品，而它看起来完全正常。**

    所以：不锚行首，直接在内层文本里找 ``键:`` 形式；
    并且用 ``_KEY_TABLE_MIN`` 断言解析结果不能少到明显不对。
    """
    def keys_of(name: str) -> set[str]:
        m = re.search(rf"const\s+{name}\s*=\s*\{{(.*?)\n\}};", js, re.S)
        if not m:
            return set()
        return set(re.findall(r"(?:^|[,{\s])([A-Za-z_]\w*)\s*:", m.group(1), re.M))

    return keys_of("LIST_KEY"), keys_of("ITEM_KEY")


def _scalar_read_keys(js: str) -> dict[str, set[str]]:
    """找出对 ``S.<键>.<字段>`` 的读取，按键归类。

    这是把代码注释里那句"判定方法不是猜"变成真检查。
    注释原本写的是：
        搜 ``grep -o 'S\\.<键>\\.[A-Za-z_]*'``，只要出现 ``.length``
        以外的字段，就必须留在 ``ITEM_KEY``。
    —— 但一条靠人手执行的 grep 不是防线，它只是建议。
    """
    out: dict[str, set[str]] = {}
    for m in re.finditer(r"\bS\.([A-Za-z_]\w*)\.([A-Za-z_]\w*)", js):
        key, field = m.group(1), m.group(2)
        if field == "length":
            continue          # 数组和对象都有 length，判断不了归属
        out.setdefault(key, set()).add(field)
    return out


def _list_key_scalar_reads(js: str) -> list[tuple[str, list[str]]]:
    """找"登记在 ``LIST_KEY`` 里、却被当对象读了标量字段"的键。

    ## 为什么必须有这条检查

    这个缺陷**出现过两次**，两次的症状一模一样：

    * ``artifacts``：界面显示"全部产物 119 个"，下面**一张分组表都没有**
      （``groups`` 读不到）。数字是对的，所以看不出问题。
    * ``projects``：内部项目的提示**永远不渲染**（``n_internal`` 读不到）。
      不报错、不显示 undefined，就是安静地少一段。

    共同的失效模式是：**整份响应被换成裸数组，于是所有非数组字段丢失，
    而界面只是"少了一块"，不是"报错了"。** 没有异常可抓。

    修法就是把这个键从 ``LIST_KEY`` 挪到 ``ITEM_KEY``。
    检查的判据与那句注释完全一致，只是改成了自动执行。
    """
    list_keys, item_keys = _key_table_split(js)
    if not list_keys:
        return []           # 解析不到就静默放过，避免误报
    bad: list[tuple[str, list[str]]] = []
    for key, fields in sorted(_scalar_read_keys(js).items()):
        if key in list_keys and key not in item_keys:
            bad.append((key, sorted(fields)))
    return bad


def _escaped_arg_html(js: str) -> list[tuple[int, str, str]]:
    """找"传给了会 esc 的参数、却手写了 HTML 标签"的地方。

    ## 为什么需要这条

    ``h1(title, sub)`` 里的 ``sub`` 走 ``esc()``。曾经在副标题里写

        "权限是<b>后端注册表的事实</b>，不是界面上的开关。"

    于是页面上**字面显示** ``<b>`` 和 ``</b>`` ——
    用户看到一串标签，而设计意图是加粗。

    ## 为什么不能靠"改成 inline()"解决

    把副标题改成不过滤 HTML 会**关掉这一整处的转义**，
    而不是解决这一处：``sub`` 是拼接出来的文本，
    其中可能有来自后端的字符串。为了加粗两个字而放弃转义，得不偿失。
    正确做法是换措辞（去掉标签）。

    判据：``h1(...)`` 的**第二个实参**里出现 HTML 标签。
    """
    out: list[tuple[int, str, str]] = []
    tag = re.compile(r"</?(b|i|em|strong|code|span)\b[^>]*>")
    for m in re.finditer(r"\bh1\(([^;]*?)\);", js, re.S):
        body = m.group(1)
        parts = re.split(r",\s*(?=[\"'])", body, maxsplit=1)
        if len(parts) < 2:
            continue
        for t in tag.finditer(parts[1]):
            line_no = js.count("\n", 0, m.start()) + 1
            out.append((line_no, t.group(0), parts[1].strip()[:90].replace("\n", " ")))
    return out


if __name__ == "__main__":
    raise SystemExit(main())

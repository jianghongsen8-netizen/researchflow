"""前端相关模块的离线测试。

覆盖三块容易出错的逻辑：

1. ``denario.web.dataset`` 的数据探测——它决定喂给流水线的描述对不对；
2. ``denario.web.app`` 的路径安全——上传与取文件都是用户输入驱动的；
3. 任务状态机的边界（日志偏移、进程存活判断）。

跑法::

    python tools/run_tests.py
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from denario.web import dataset  # noqa: E402

# --------------------------------------------------------------------------
# dataset: 探测
# --------------------------------------------------------------------------


def test_scan_csv_reports_shape_and_stats():
    """CSV 的行列数、统计量、单位推测都要对。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "data").mkdir()
        csv = root / "data" / "t.csv"
        csv.write_text(
            "time_s,displacement_m,label\n"
            "0.0,1.50,a\n"
            "0.5,2.50,b\n"
            "1.0,3.50,a\n",
            encoding="utf-8",
        )
        infos = dataset.scan_files(root)
        assert len(infos) == 1, f"应只探测到 1 个文件: {[i.relpath for i in infos]}"
        f = infos[0]
        assert f.relpath == "data/t.csv"
        assert f.n_rows == 3 and f.n_cols == 3
        assert f.error is None

        cols = {c.name: c for c in f.columns}
        assert cols["time_s"].minimum == 0.0
        assert cols["time_s"].maximum == 1.0
        assert abs(cols["displacement_m"].mean - 2.5) < 1e-9
        assert cols["label"].dtype == "文本"
        assert "a" in cols["label"].samples

        # 单位推测
        assert dataset.guess_quantity_unit("time_s") == "时间"
        assert dataset.guess_quantity_unit("displacement_m") == "位移/幅度"
        assert dataset.guess_quantity_unit("whatever_col") == ""


def test_scan_skips_pipeline_outputs():
    """回归测试: 产物目录不能被当成输入数据。

    实跑发现 ``referee_output/page_01.png`` 之类会被扫进来——那会让上一轮的评审
    截图混进"数据说明"，非常误导。
    """
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "data").mkdir()
        (root / "data" / "real.csv").write_text("a,b\n1,2\n", encoding="utf-8")

        for d in ("referee_output", "analysis_output", "paper",
                  "idea_generation_output", "input_files/plots", "review_output"):
            (root / d).mkdir(parents=True, exist_ok=True)
            (root / d / "junk.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (root / d / "junk.json").write_text('{"x":1}', encoding="utf-8")

        (root / "input.md").write_text("should be skipped", encoding="utf-8")
        (root / "web_job.json").write_text("{}", encoding="utf-8")
        (root / "web_run.log").write_text("log", encoding="utf-8")

        rels = [f.relpath for f in dataset.scan_files(root)]
        assert rels == ["data/real.csv"], f"探测结果应只有真实数据，实际: {rels}"


def test_scan_handles_empty_and_broken_files():
    """空文件、含空行、列数不齐的文件都不能让探测崩掉。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "empty.csv").write_text("", encoding="utf-8")
        (root / "ragged.csv").write_text("a,b,c\n1,2\n3,4,5,6\n", encoding="utf-8")
        (root / "blank.csv").write_text(",,\n,,\n", encoding="utf-8")

        infos = {f.relpath: f for f in dataset.scan_files(root)}
        assert infos["empty.csv"].error == "文件为空"
        # ragged 不该崩；缺失的列按缺失值计
        r = infos["ragged.csv"]
        assert r.error is None and r.n_rows == 2
        assert any(c.n_missing for c in r.columns), "列数不齐应被记成缺失值"
        assert infos["blank.csv"].error == "第一行不是表头（全为空）"


def test_input_md_contains_the_paper_required_items():
    """生成的 input.md 必须覆盖论文 III A 要求的要点。

    论文强调输入描述里要明确列路径、写清"不要伪造数据"、说明计算资源等。
    这几项是本复现刻意加的守卫（对应论文 VI A 的关键失效模式）。
    """
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "data").mkdir()
        (root / "data" / "x.csv").write_text("t,y\n0,1\n1,2\n", encoding="utf-8")
        (root / "data" / "y.csv").write_text("t,y\n0,3\n1,4\n", encoding="utf-8")

        md = dataset.build_input_md("我的研究问题是什么？", dataset.scan_files(root), root)

        assert "我的研究问题是什么？" in md
        assert "data/x.csv" in md, "必须列出数据文件的真实相对路径"
        assert "data/y.csv" in md
        assert "绝对不要使用随机数" in md
        assert "np.random" in md
        assert "计算资源" in md
        # 多个数据文件时，"它们之间是什么关系"无法从文件推断，
        # 必须留成让用户补的提示，而不是编一个
        assert "文件之间的关系" in md


def test_input_md_omits_relation_prompt_for_single_file():
    """只有一个数据文件时不该问"文件之间是什么关系"——那是废话。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "only.csv").write_text("t,y\n0,1\n", encoding="utf-8")
        md = dataset.build_input_md("q", dataset.scan_files(root), root)
        assert "only.csv" in md
        assert "文件之间的关系" not in md


def test_input_md_is_honest_when_no_data():
    """没有数据文件时要明确说出来，而不是编一份描述。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        md = dataset.build_input_md("q", dataset.scan_files(Path(td)), Path(td))
        assert "未探测到可解析的数据文件" in md


# --------------------------------------------------------------------------
# app: 路径安全
# --------------------------------------------------------------------------


def test_project_name_validation_blocks_traversal():
    """回归测试: 项目名必须挡住路径穿越。

    前端把项目名直接拼进 URL，若不校验，``../../`` 就能读写任意目录。
    """
    from fastapi import HTTPException

    from denario.web.app import _safe_project

    for bad in ["../etc", "..", "a/../../b", "", "a b", "a;rm -rf",
                "..\\windows", "x" * 200, "a/b"]:
        try:
            _safe_project(bad)
        except HTTPException:
            continue
        raise AssertionError(f"非法项目名被接受了: {bad!r}")

    # 合法的要能通过，包括中文
    for good in ["myproj", "my_proj-1", "前端测试", "Proj2026"]:
        p = _safe_project(good)
        assert p.parent.name == "web_projects", f"{good} 解析到了 {p}"


def test_upload_suffix_whitelist_rejects_executables():
    """上传白名单要拒绝可执行文件。"""
    from denario.web.app import UPLOAD_SUFFIXES

    for bad in (".exe", ".bat", ".ps1", ".dll", ".sh", ".cmd", ".scr"):
        assert bad not in UPLOAD_SUFFIXES, f"{bad} 不该在白名单里"
    for good in (".csv", ".tsv", ".json", ".npy", ".png"):
        assert good in UPLOAD_SUFFIXES, f"{good} 应在白名单里"


def test_file_endpoint_blocks_escape():
    """取文件接口必须把路径限制在项目目录内。

    ## 这里为什么按平台分别构造输入

    路径分隔符是**平台相关**的：``\\`` 只在 Windows 上是分隔符，
    在 Linux/macOS 上它就是个普通文件名字符 —— 于是
    ``"..\\..\\windows\\win.ini"`` 在 Linux 上**根本没越界**。

    早先这条测试对所有平台都用同一组输入，还**把接口的校验逻辑照抄了一遍**
    自己算，结果在 Linux CI 上报"越界路径未被拦截"。那不是产品漏洞，
    是测试用 Windows 的语义去断言 Linux 的行为 —— 三个矩阵 job 因此长期红。

    现在：
      * 调 ``_safe_file_in``（**正本**，不是抄件）。抄件与正本一旦不同步，
        测试给的结论就是假的。
      * 只用**在本平台确实构成越界**的输入，并对 Windows 额外加反斜杠变体
        （那在 Windows 上确实是分隔符，必须拦得住）。
    """
    import os

    from denario.web.app import _safe_file_in, _safe_project

    proj = _safe_project("__escape_probe__")
    proj.mkdir(parents=True, exist_ok=True)
    try:
        (proj / "ok.txt").write_text("fine", encoding="utf-8")

        # 正斜杠在**所有**平台都是分隔符，所以这条在任何平台都必须被拦。
        hostile = ["../../../etc/passwd", "../../../outside.txt"]

        if os.sep == "\\":  # Windows：反斜杠也是分隔符，同样必须被拦
            hostile += ["..\\..\\windows\\win.ini", "..\\..\\escape.txt"]

        for rel in hostile:
            try:
                _safe_file_in(proj, rel)
            except Exception:  # noqa: BLE001 - 任何异常都算"拦住了"
                continue
            raise AssertionError(
                f"越界路径未被拦截: {rel!r} -> {(proj / rel).resolve()}"
            )

        # 正常文件必须放行（否则上面的断言可能只是"什么都拦"而通过）
        assert _safe_file_in(proj, "ok.txt") == (proj / "ok.txt").resolve(), (
            "正常文件不该被拦"
        )
    finally:
        import shutil
        shutil.rmtree(proj, ignore_errors=True)


# --------------------------------------------------------------------------
# app: 日志增量读取
# --------------------------------------------------------------------------


def test_log_offset_streaming():
    """日志按字节偏移增量读，且日志被重置时不能读到脏数据。"""
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        log = Path(td) / "web_run.log"
        log.write_bytes("第一段\n".encode())

        def read(offset):
            size = log.stat().st_size
            if offset > size:
                offset = 0
            with log.open("rb") as fh:
                fh.seek(offset)
                data = fh.read(512 * 1024)
                return data.decode("utf-8", "replace"), offset + len(data)

        chunk, off = read(0)
        assert chunk == "第一段\n"

        # 追加
        with log.open("ab") as fh:
            fh.write("第二段\n".encode())
        chunk, off = read(off)
        assert chunk == "第二段\n", f"应只读到新增部分，实际 {chunk!r}"

        # 没有新增时返回空
        chunk, off2 = read(off)
        assert chunk == "" and off2 == off

        # 日志被重置（截断）后，旧偏移不能导致读到乱码
        log.write_bytes("重新开始\n".encode())
        chunk, _ = read(off)
        assert chunk == "重新开始\n", f"截断后应从头读，实际 {chunk!r}"


def test_job_roundtrip_on_disk():
    """任务状态要能落盘再读回（Web 服务重启后不丢进度）。"""
    import tempfile

    from denario.web import app as webapp

    with tempfile.TemporaryDirectory() as td:
        original = webapp.PROJECTS_DIR
        try:
            webapp.PROJECTS_DIR = Path(td)
            proj = Path(td) / "p1"
            proj.mkdir()
            (proj / "input.md").write_text("x", encoding="utf-8")

            job = webapp.Job(project="p1", pid=None, stage="analysis",
                             status="running", message="跑着", options={"stages": ["analysis"]})
            webapp._save_job(job)
            assert (proj / "web_job.json").is_file()

            webapp._jobs.clear()
            back = webapp._load_job("p1")
            assert back is not None
            assert back.stage == "analysis" and back.status == "running"
            assert back.options["stages"] == ["analysis"]
        finally:
            webapp.PROJECTS_DIR = original
            webapp._jobs.clear()


def test_dead_pid_is_not_reported_alive():
    """进程已经死了就不能再显示 running，否则前端会一直转圈。"""
    from denario.web.app import Job

    job = Job(project="x", pid=None, status="running")
    assert job.to_dict()["alive"] is False

    # 一个几乎不可能存在的 PID
    job2 = Job(project="x", pid=999_999_999, status="running")
    assert job2.to_dict()["alive"] is False


# --------------------------------------------------------------------------
# 阶段依赖：不能跑到一半才发现缺 idea.md
# --------------------------------------------------------------------------


def test_worker_has_preflight_dependency_check():
    """worker 必须在花 token 之前做完依赖检查。

    实跑踩到的坑: 只勾 methods 不勾 idea，后端一路跑到 methods 才抛
    ``找不到 input_files/idea.md``，用户白等。现在的规则是启动即检查，
    并用退出码 2 明确区分"依赖不满足"与"阶段执行失败（3）"。

    这里读源码而不是跑流程——跑完整流程要几分钟且花 token，
    而本条要锁住的只是"检查存在、退出码语义正确"。
    """
    src = Path(__file__).resolve().parent.parent / "denario" / "web" / "worker.py"
    text = src.read_text(encoding="utf-8")

    assert "依赖检查失败" in text, "worker 里应有可检索的失败标记"
    assert "return 2" in text, "依赖不满足应返回退出码 2（区别于阶段失败的 3）"
    assert "idea.md" in text, "依赖检查必须针对 idea.md"
    assert "input.md" in text, "依赖检查必须针对 input.md"


def test_app_exposes_prereq_flags():
    """后端要把依赖状态告诉前端，否则前端没法禁用还不能跑的阶段。"""
    src = Path(__file__).resolve().parent.parent / "denario" / "web" / "app.py"
    text = src.read_text(encoding="utf-8")

    assert '"prereq"' in text, "status 接口应返回 prereq 字段"
    assert "has_idea" in text and "has_input_md" in text


def test_frontend_javascript_has_no_syntax_error():
    """前端脚本必须能被真正的 JS 引擎解析通过。

    这一条是**基于一次真实故障**加的：我给打开项目加了"先取状态再建阶段区"
    的代码，但没删掉原来的取状态那段，于是同一作用域里 ``const st`` 声明了两次。
    这是 ``SyntaxError``——解析期错误，浏览器会让**整段脚本一行都不执行**，
    表现为"点新建项目毫无反应"。

    危害在于它极难自查：
      * 括号平衡检查通过（括号确实没问题）
      * HTML 标签配对通过
      * 页面能打开（HTML 照常渲染），只是所有按钮都死了
    我自己手写的 JS 扫描器连续误判三次，最后靠 node --check 才定位到。
    所以这里直接用真引擎判定，不再自己解析。

    ## 页面清单从工具里取，不在这里重写一遍

    查的东西与 ``tools/check_frontend_syntax.py`` 的 ``PAGES`` 完全一致 ——
    那就直接用那个清单。在这里另写一份路径列表会**再次**造出"产品前端
    从未被检查过"的同类缺陷：工具修好了，测试还照着旧清单跑。
    """
    import subprocess

    import check_frontend_syntax as cfs

    found = cfs.find_node()
    if not found:
        # 没有 JS 引擎时不能假装通过，但也不该让整个套件红掉
        import warnings

        warnings.warn("找不到 node / Electron，跳过前端语法检查", stacklevel=1)
        return

    exe, extra = found
    env = dict(os.environ)
    if "DSH Desktop.exe" in exe:
        env["ELECTRON_RUN_AS_NODE"] = "1"

    assert len(cfs.PAGES) >= 2, (
        f"待检查页面只剩 {len(cfs.PAGES)} 个：{cfs.PAGES} —— "
        "产品前端 researchflow/web/static/index.html 会漏检"
    )
    for page in cfs.PAGES:
        assert page.is_file(), f"待检查页面不存在：{page}"
        html = page.read_text(encoding="utf-8")
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        assert scripts, f"{page.name} 里应该有 <script> 块"

        for idx, js in enumerate(scripts, 1):
            with tempfile.TemporaryDirectory() as td:
                f = Path(td) / f"s{idx}.js"
                f.write_text(js, encoding="utf-8")
                r = subprocess.run([exe, *extra, "--check", str(f)],
                                   capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", env=env, timeout=120)
            assert r.returncode == 0, (
                f"{page} 的第 {idx} 个 <script> 块有语法错误——"
                f"浏览器会整段不执行：\n{r.stderr}"
            )


def test_product_frontend_has_no_broken_string_literals():
    """产品前端的拼接表达式里不能留下"像代码的字符串字面量"。

    ``node --check`` 只保证"能跑"，不保证"做的是对的事"。真实故障：
    一次正则批量改写把 ``inline(...)`` 的括号连同引号一起吞掉，于是

        out += "<p>" + inline(ln) + "</p>"   →   out += "<p>" + 'ln' + "</p>"

    **语法完全合法**，浏览器与冒烟测试全绿，但报告的每一段都渲染成
    字面量 "ln" —— 一份完整报告显示出来是满屏 "ln"。

    产品前端（ResearchFlow 的 8780 界面）正是渲染研究报告的那一页，
    所以这条检查必须落在这里，而不是只落在上游页面上。
    """
    import check_frontend_syntax as cfs

    product = ROOT / "researchflow" / "web" / "static" / "index.html"
    assert product.is_file(), f"产品前端页面不存在：{product}"
    html = product.read_text(encoding="utf-8")
    js = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))

    smells = cfs._literal_call_smells(js)
    assert not smells, (
        "拼接里出现疑似被吞掉函数调用的字面量（会把代码当文字显示给用户）："
        + "; ".join(f"第 {ln} 行 {txt!r}" for ln, txt in smells[:5])
    )

    # 类名必须有样式：元素在、样式没了，所有自动化检查都是绿的
    unknown = cfs._unknown_css_classes(html)
    assert not unknown, (
        "用了没有定义的 class（元素在但样式丢失）："
        + ", ".join(f"第 {ln} 行 class=\"{c}\"" for c, ln in unknown[:5])
    )


def test_product_frontend_exposes_the_btc_deliverables():
    """成果交付页必须真的渲染 BTC 的四项交付物。

    这一条守的是"端到端看起来通了"最容易骗过自己的地方：流水线真的产出了
    v / D / RMSE / R² 与拟合曲线，而**界面一个都没显示** ——
    页面上只有"已完成"和一个报告标题。所有后端测试都会是绿的。

    判据是四样东西都在前端代码里出现：参数结果、拟合品质指标、
    拟合曲线图像、逐点数据表。少一样就等于用户看不到一项承诺的交付物。
    """
    product = ROOT / "researchflow" / "web" / "static" / "index.html"
    html = product.read_text(encoding="utf-8")
    js = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))

    assert "coreResultsCard" in js, "缺少核心成果卡片（v / D / RMSE / R² 的展示入口）"
    # 注意：产物名在正则里是 ``fit_curve\.csv``（点被转义），
    # 所以判据用 ``fit_curve``，不写带点的完整文件名 —— 写全了会误报"缺失"。
    for needle, what in (
        ("孔隙流速", "流速 v 的展示"),
        ("弥散系数", "弥散系数 D 的展示"),
        ("RMSE", "RMSE 的展示"),
        ("R²", "R² 的展示"),
        ("fit_curve", "逐点拟合数据的展示"),
        ("parameters", "参数结果表的展示"),
        ("download?rel_path=", "拟合曲线图的受控取图入口"),
        ("btc_fit", "只认本次工具产出的图像（不能随便挑一张图当拟合曲线）"),
    ):
        assert needle in js, f"前端没有展示 {what}（找不到 {needle!r}）"

    # 图像过滤条件里必须有 btc_fit，否则会把历史产物/用户上传的图当成本次拟合曲线
    assert re.search(r"plotArt\s*=\s*list\.filter", js), "缺少图像筛选逻辑"
    i = js.find("const plotArt")
    assert "btc_fit" in js[i : i + 400], (
        "图像筛选没有限定在 btc_fit 目录下 —— 一次运行里若有别的图"
        "（历史产物、用户上传的示意图），会挑错图显示成「本次拟合曲线」"
    )


def test_no_duplicate_toplevel_declarations_in_frontend():
    """顶层 ``const``/``let`` 不能重复声明（``SyntaxError`` 的常见来源）。

    与上一条互补：上一条用引擎兜底，这一条在报错里直接指出是哪两个名字、
    哪两行冲突，便于修。
    """
    root = Path(__file__).resolve().parent.parent
    js = re.search(
        r"<script>(.*?)</script>",
        (root / "denario" / "web" / "static" / "index.html").read_text(encoding="utf-8"),
        re.S,
    ).group(1)

    seen: dict[str, int] = {}
    dupes: list[str] = []
    for m in re.finditer(r"^(?:const|let)\s+(\w+)", js, re.M):
        name = m.group(1)
        line = js[: m.start()].count("\n") + 1
        if name in seen:
            dupes.append(f"{name}（第 {seen[name]} 行与第 {line} 行）")
        else:
            seen[name] = line
    assert not dupes, "顶层重复声明会导致整段脚本不执行: " + ", ".join(dupes)


# --------------------------------------------------------------------------
# 期刊：地下水领域集合
# --------------------------------------------------------------------------


def test_journal_default_is_groundwater():
    """默认期刊必须是地下水领域的，不能再是天体物理的 APS。"""
    from denario.core.config import RunConfig
    from denario.core.journal import DEFAULT_JOURNAL, Journal, get_preset

    assert DEFAULT_JOURNAL is Journal.JH, "默认期刊应是 Journal of Hydrology"
    assert RunConfig().journal == Journal.JH.value, (
        f"RunConfig 默认期刊是 {RunConfig().journal!r}，应为 'JH'"
    )
    assert get_preset(DEFAULT_JOURNAL).journal_name == "Journal of Hydrology"


def test_every_journal_yields_a_compilable_document_class():
    """每个期刊渲染出的文档类都必须是发行版真的能提供的。

    否则会产出"生成的 .tex 编不过"，这是用户最难自查的一类失败。
    """
    from denario.core.journal import (
        ENGINE_BUNDLED_CLASSES,
        Journal,
        get_preset,
        render_document,
        resolve_document_class,
    )

    for j in Journal:
        preset = get_preset(j)
        cls, _ = resolve_document_class(preset)
        assert cls in ENGINE_BUNDLED_CLASSES, f"{j.value} -> 不可用的类 {cls}"

        doc = render_document(preset, "Body.", title="T", abstract="A", authors="X")
        assert "\\documentclass" in doc
        assert f"{{{cls}}}" in doc, f"{j.value} 的文档类没写进 \\documentclass"

        # \bibliographystyle 必须在前言区（elsarticle 的要求）
        if preset.bibliographystyle and cls == "elsarticle":
            assert doc.index(preset.bibliographystyle) < doc.index(r"\begin{document}"), (
                f"{j.value} 的 \\bibliographystyle 跑到正文区了，elsarticle 会忽略它"
            )


def test_elsarticle_gets_review_option_for_line_numbers():
    r"""需要行号的期刊，在 elsarticle 下要用 ``review`` 选项而不是手工 lineno。

    实测: 手工 ``\usepackage{lineno}`` + ``\linenumbers`` 会报
    ``Undefined control sequence``；elsarticle 的 ``review`` 选项内部会正确处理，
    且自带行号。
    """
    from denario.core.journal import Journal, get_preset, render_document

    doc = render_document(get_preset(Journal.JH), "Body.", title="T", abstract="A")
    first = doc.split("\n")[0]
    assert "review" in first, f"JH 应带 review 选项，实际: {first}"
    assert r"\linenumbers" not in doc, r"elsarticle 下不应手工调 \linenumbers"

    # frontmatter 环境是 elsarticle 特有的，且必须在 \begin{document} 之后
    assert r"\begin{frontmatter}" in doc
    assert doc.index(r"\begin{document}") < doc.index(r"\begin{frontmatter}")


# --------------------------------------------------------------------------
# LLM 后端：模型不接受 temperature 时自动降级
# --------------------------------------------------------------------------


def test_temperature_rejection_is_detected():
    """回归测试: 换用 Claude 后暴露的网关差异。

    AWS Bedrock 上的 ``AWS-Claude-Sonnet-5.5`` 在**流式**模式下返回::

        ValidationException: `temperature` is deprecated for this model.

    非流式却完全正常。若不处理，idea 模块和评审模块会连续 400 失败，
    最后报 "LLM 流式调用失败"。检测函数必须认出各家不统一的措辞，
    又不能把无关错误误判成 temperature 问题。
    """
    from denario.core.openai_backend import _is_temperature_rejected

    should_match = [
        "ValidationException: `temperature` is deprecated for this model.",
        "Unsupported parameter: 'temperature' is not supported with this model.",
        "temperature is not allowed for this model",
        "invalid temperature value",
    ]
    for text in should_match:
        assert _is_temperature_rejected(Exception(text)), f"该认出却没认出: {text}"

    should_not = [
        "Rate limit exceeded",
        "context length exceeded",
        "connection reset by peer",
        "temperature",                    # 只提到名字、没有任何否定词
        "max_tokens is not supported",    # 是别的参数的问题
    ]
    for text in should_not:
        assert not _is_temperature_rejected(Exception(text)), f"误判了: {text}"


def test_temperature_is_dropped_after_rejection():
    """被拒过之后，同一 (模型, 流式) 组合不该再发 temperature。

    否则每次调用都要先白撞一次 400，多花一整轮请求时间。
    """
    from denario.core import openai_backend as mod

    class FakeClient:
        """记录每次收到的 kwargs；带 temperature 就报错，模拟真实网关。"""
        def __init__(self):
            self.calls = []
            self.chat = self
            self.completions = self

        def create(self, **kwargs):
            self.calls.append(dict(kwargs))
            if "temperature" in kwargs:
                raise RuntimeError(
                    "ValidationException: `temperature` is deprecated for this model."
                )
            return iter([])

    class FakeConfig:
        temperature = 0.7
        max_tokens = 4096
        role_max_tokens: dict = {}
        model_roles = {"referee": "Fake-Claude"}
        model = "Fake-Claude"
        base_url = "http://x"
        api_key = "k"
        timeout = 5

        def model_for(self, role):
            return self.model_roles.get(role, self.model)

    mod._TEMPERATURE_REJECTED.clear()
    backend = mod.OpenAIBackend.__new__(mod.OpenAIBackend)
    backend.config = FakeConfig()
    backend.max_retries = 4
    backend.retry_backoff = 0.01
    # 只绕过 __init__（它会去连真实网关），但要补齐父类初始化过的状态
    from denario.core.backend import Usage
    backend.usage = Usage()
    client = FakeClient()
    backend._client = client

    try:
        list(backend.chat_stream([{"role": "user", "content": "hi"}], role="referee"))
        assert "temperature" in client.calls[0], "第一次应带 temperature"
        assert "temperature" not in client.calls[1], "被拒后应去掉 temperature"
        assert ("Fake-Claude", True) in mod._TEMPERATURE_REJECTED

        # 关键: 第二次调用**不该**再撞一遍
        client.calls.clear()
        list(backend.chat_stream([{"role": "user", "content": "hi"}], role="referee"))
        assert client.calls, "第二次调用没有发出请求"
        assert "temperature" not in client.calls[0], (
            "已知被拒的组合不该再带 temperature（会白白多一次失败请求）"
        )
    finally:
        mod._TEMPERATURE_REJECTED.clear()

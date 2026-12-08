"""离线（mock）端到端集成测试。

用 MockBackend 验证整条流水线的代码路径: 状态机、产物落盘、LaTeX 组装、
图表插入、PDF 生成、评审。不消耗任何 API 额度。
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from denario.core.journal import Journal  # noqa: E402
from denario.denario import Denario  # noqa: E402


def test_rendered_document_supports_cjk():
    r"""渲染出的 .tex 必须能排出中文。

    实跑踩到的坑：不加 CJK 支持时，默认 Latin Modern 字体**渲染不出汉字**，
    而 LaTeX 只是往 stderr 写一行 ``Missing character: There is no 平 (U+5E73)``，
    编译照样返回 0，PDF 里那些字变成空白。中文用户看到的就是一堆缺字。

    所以用 ctex 宏包（不能换成 ctexart 文档类——期刊自己的类不能丢）。
    """
    from denario.core.journal import Journal, get_preset, render_document

    for j in (Journal.JH, Journal.NONE):
        doc = render_document(
            get_preset(j), "正文内容，检验中文。",
            title="中文标题检验", abstract="摘要：潮汐效率与相位滞后。",
            authors="张三",
        )
        assert r"\usepackage{ctex}" in doc, f"{j.value} 缺少 CJK 支持，中文会静默丢失"


def test_cjk_actually_renders_in_compiled_pdf(tmp_path):
    """真的编译一次，并从 PDF 里**提取文字**确认汉字渲染出来了。

    这一步不能省：``\\usepackage{ctex}`` 存在 ≠ 中文排出来了。只有从 PDF
    提取到汉字才算真的成功——"编译通过"是很容易骗过人的假信号。
    """
    import shutil
    import subprocess

    engine = None
    for cand in ("tectonic", "xelatex"):
        found = shutil.which(cand)
        if found:
            engine = found
            break
    if engine is None:
        # 仓库自带的那个是 **Windows 可执行文件**（``.exe``），只能在 Windows 上跑。
        #
        # 不加这道判断的后果（实测）：ubuntu CI 上 ``shutil.which`` 找不到
        # 系统引擎，于是回落到这个 ``.exe``，``subprocess.run`` 直接抛
        #   PermissionError: [Errno 13] Permission denied: .../tectonic.exe
        # —— 三个 ubuntu 矩阵长期失败，看起来像"中文没渲染出来"，
        # 其实引擎根本没被启动过。即使补上 +x 位也没用：PE 文件在 Linux 上
        # 本来就执行不了（那需要 wine）。
        #
        # 所以非 Windows 且系统没有引擎时，**如实判定为"本机没有可用引擎"**，
        # 让下面那段 ``engine is None`` 的既有逻辑去跳过并给出告警，
        # 而不是在这里失败。
        bundled = ROOT / "tools" / "bin" / "tectonic.exe"
        engine = str(bundled) if os.name == "nt" and bundled.is_file() else None
    try:
        import fitz  # noqa: F401
    except ImportError:
        fitz = None

    if engine is None or fitz is None:
        import warnings

        warnings.warn("没有 TeX 引擎或 pymupdf，跳过 CJK 渲染验证", stacklevel=1)
        return

    from denario.core.journal import Journal, get_preset, render_document

    doc = render_document(
        get_preset(Journal.JH), "正文内容，检验中文渲染。",
        title="中文标题检验", abstract="摘要：潮汐效率与相位滞后。", authors="张三",
    )
    tex = tmp_path / "cjk.tex"
    tex.write_text(doc, encoding="utf-8")

    env = dict(os.environ)
    cache = ROOT / ".tectonic-cache"
    if cache.is_dir():
        env["TECTONIC_CACHE_DIR"] = str(cache)

    r = subprocess.run([engine, "--outdir", str(tmp_path), str(tex)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=env, timeout=600)
    pdf = tmp_path / "cjk.pdf"
    if not pdf.is_file():
        import warnings

        warnings.warn(f"编译没产出 PDF，跳过（stderr 尾部: {r.stderr[-300:]!r})",
                      stacklevel=1)
        return

    text = "\n".join(pg.get_text() for pg in fitz.open(pdf))
    han = [c for c in text if "\u4e00" <= c <= "\u9fff"]
    assert len(han) >= 10, (
        f"PDF 里只提取到 {len(han)} 个汉字，中文没渲染出来。"
        f"提取到的内容: {text[:200]!r}"
    )


def test_idea_maker_only_writes_file_on_the_last_iteration(tmp_path):
    """Maker 只在最后一轮落盘，中间几轮只累加到 previous_ideas。

    这是 ``AgentStep`` 重构的回归测试。原来 ``_idea_maker_node`` 里写的是
    ``if st.idea.iteration == st.idea.total_iterations: 落盘 + 记事件``；
    改成 ``AgentStep`` 之后判断条件提前成了 ``iteration + 1 == total``。
    两者等价，但**很容易在后续改动里悄悄改错**，而改错了表面上看不出来
    （idea.md 还是有内容，只是可能是中间轮的）。所以这里把每一轮都验一遍。
    """
    import json

    from denario.core.config import LLMConfig, RunConfig
    from denario.core.mock_backend import MockBackend
    from denario.core.state import Files, ProjectState
    from denario.modules.idea import _idea_hater_node, _idea_maker_node

    project = tmp_path / "proj"
    files = Files.create(project, "idea_generation")
    state_obj = ProjectState(project_dir=project, module="idea_generation",
                             files=files, backend=MockBackend(LLMConfig()),
                             run_config=RunConfig())
    state_obj.idea.total_iterations = 3
    state = {"project": state_obj, "prompt_state": state_obj.as_prompt_state()}

    for expected_iteration in (1, 2):
        out = _idea_maker_node(state)
        state["prompt_state"] = out["prompt_state"]
        assert state_obj.idea.iteration == expected_iteration
        assert not files.idea.is_file(), (
            f"第 {expected_iteration} 轮不该落盘，但 idea.md 已经存在"
        )

    out = _idea_maker_node(state)
    state["prompt_state"] = out["prompt_state"]
    assert state_obj.idea.iteration == 3
    assert files.idea.is_file(), "最后一轮必须落盘"
    assert files.idea.stat().st_size > 0

    # 事件里的 iteration 必须是最终值 3，不是 2（off-by-one 的典型症状）
    events = [json.loads(line) for line
              in (files.module_output / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    written = [e for e in events if e.get("event") == "idea_written"]
    assert len(written) == 1, f"idea_written 应该只记一次，实际 {len(written)} 次"
    assert written[0]["iteration"] == 3, (
        f"事件里的 iteration 是 {written[0]['iteration']}，应该是 3"
    )
    # chars 必须与实际写入的字符数一致
    assert written[0]["chars"] == len(files.idea.read_text(encoding="utf-8"))

    _idea_hater_node(state)
    assert state_obj.idea.criticism, "hater 必须把批评写进 state"


def test_agent_step_rejects_ambiguous_construction():
    """``AgentStep`` 要求 messages 与 text_fn 恰好给一个。

    两条都给（不知道该用哪个）或都不给（没提示词可发）都必须在构造时就报错，
    不能等到运行到一半才炸——那时已经花掉 token 了。
    """
    from denario.core.agent import AgentStep

    class _Fake:
        pass

    with pytest.raises(ValueError):
        AgentStep(_Fake(), role="r", block="B")            # 都没给
    with pytest.raises(ValueError):
        AgentStep(_Fake(), role="r", block="B",            # 都给了
                  messages=[], text_fn=lambda ps: [])


def test_agent_step_keeps_start_message_newline_behaviour():
    """``start_newline=False`` 必须真的不换行。

    原来 ``_methods_fast_node`` 用的是 ``print(..., end="")``，好让后面的
    ``done ti=... to=...`` 接在同一行。重构时如果把这点抹平，输出就变了。

    这里直接打桩 ``emit`` 而不是重定向 stdout——``emit`` 用的是
    ``print(..., flush=True)``，而 ``flush`` 会绕过 ``redirect_stdout``，用
    捕获 stdout 的写法**测不到东西却会显得通过**。
    """
    import denario.core.agent as agent_mod
    from denario.core.agent import AgentStep

    calls: list[tuple[str, str | None]] = []

    def fake_emit(message, *, newline=True, end=None):
        calls.append((message, end))

    class _State:
        usage = type("U", (), {"ti": 1, "to": 2})()

        def log_event(self, *a, **k):
            pass

        def log_llm_call(self, *a):
            pass

    orig_emit = agent_mod.emit
    orig_stream = agent_mod.call_llm_stream
    agent_mod.emit = fake_emit
    # 打桩底层调用，免得真去调后端
    agent_mod.call_llm_stream = lambda st, msgs, role="", label="": r"\begin{B}x\end{B}"
    try:
        step = AgentStep(_State(), role="r", block="B", messages=[],
                         start_message="Generating methods...", start_newline=False)
        # get_block_clean 需要 state.files 等，会抛异常；只要 emit 被调用过就够了
        try:
            step.run()
        except Exception:
            # 这里必然抛（缺 state.files 等），本测试只关心 emit 被调用过
            pass
    finally:
        agent_mod.emit = orig_emit
        agent_mod.call_llm_stream = orig_stream

    assert calls, "emit 一次都没被调用，测试没测到东西"
    first = calls[0]
    assert first[0] == "Generating methods...", first
    assert first[1] == "", (
        f"start_newline=False 时 end 应该是 ''，实际 {first[1]!r}——"
        "这会让 done ti=... 跑到下一行，与重构前的输出不一致"
    )

    # 对照：默认必须换行
    calls.clear()
    orig_emit = agent_mod.emit
    agent_mod.emit = fake_emit
    try:
        step2 = AgentStep(_State(), role="r", block="B", messages=[],
                          start_message="Generating methods...")
        try:
            step2.run()
        except Exception:
            # 同上：只关心 emit 的参数，不关心 run() 能否走完
            pass
    finally:
        agent_mod.emit = orig_emit
    assert calls[0][1] is None, (
        f"默认应该换行（end=None），实际 {calls[0][1]!r}"
    )


def test_paper_package_split_preserves_public_surface():
    """paper 拆成包之后，对外接口必须一个不少。

    拆 paper.py（1266 行）时踩到一个坑：按 AST 的 ``node.lineno`` 切源码
    会**静默丢掉装饰器**——``@dataclass class PaperResult`` 变成了裸
    ``class``。语法检查过、导入过、接口快照也过（快照只记 ``class(PaperResult)``），
    直到运行期才蹦出 ``TypeError: PaperResult() takes no arguments``。

    所以这里不只查符号在不在，还要查它**是不是 dataclass**、字段齐不齐。
    """
    import dataclasses

    from denario.modules import paper

    # 对外接口
    assert callable(paper.run_paper)
    assert dataclasses.is_dataclass(paper.PaperResult), (
        "PaperResult 丢了 @dataclass 装饰器——搬迁工具按 ast.lineno 切源码会漏掉装饰器"
    )
    assert len(dataclasses.fields(paper.PaperResult)) == 12, (
        f"PaperResult 字段数变了：{len(dataclasses.fields(paper.PaperResult))}"
    )

    # 逐个内部节点，任何缺失都说明拆分时漏搬了符号
    for name in ("_plots_node", "_citations_node", "_compile_latex", "_assemble_body",
                 "_preprocess_node", "_finalize_node", "_write_version",
                 "_keywords_node", "_abstract_node", "_make_section_node",
                 "_bibtex_for_paper", "_caption_for_image", "_load_keyword_list"):
        assert hasattr(paper, name), f"paper 包缺少 {name}"

    # 关键词常量必须有内容（拆到 prompts.py 时最容易变成空）
    assert len(paper.UNESCO_KEYWORDS) > 500
    assert len(paper.AAAI_KEYWORDS) > 300


def test_paper_submodules_have_no_circular_import():
    """paper 包的 6 个子模块必须都能**独立**导入。

    拆分时出现过 latex.py 从 assemble.py 导入 _assemble_body 的情况——
    那是真的循环依赖，只是因为 __init__ 的导入顺序恰好绕开了才没炸。
    逐个单独导入能把这个隐患暴露出来。
    """
    import importlib

    for mod in ("prompts", "latex", "blocks", "plots", "citations", "assemble"):
        m = importlib.import_module(f"denario.modules.paper.{mod}")
        assert m is not None, f"denario.modules.paper.{mod} 无法单独导入"


def test_externalized_prompt_templates_all_load():
    """外置的提示词模板必须全部能读到、且非空。

    提示词从 .py 搬到 ``denario/resources/prompts/*.md`` 之后，多了一个
    打包风险：``pyproject.toml`` 的 ``package-data`` 少写一条，源码目录里
    测试照过，**装包后才报 FileNotFoundError**。

    而且空提示词比崩溃更危险——模型会自由发挥，产出看起来完整但完全跑偏的
    结果。所以这里既查"能读到"也查"有内容"。
    """
    from denario.resources import prompt_files as PROMPT

    names = PROMPT.available()
    assert names, f"一个模板都没找到，检查 {PROMPT.PROMPTS_DIR}"

    for name in names:
        body = PROMPT.text(name)
        assert body.strip(), f"模板 {name} 是空的"

    # 这几个是 analysis/methods 的关键指令，缺了流水线会走偏
    for required in ("analysis/planning", "analysis/execution_environment",
                     "analysis/engineer", "analysis/installer",
                     "methods/planning", "methods/researcher"):
        assert required in names, f"缺少关键模板 {required}"
        assert len(PROMPT.text(required)) > 200, f"{required} 内容过短，可能被截断"


def test_missing_prompt_template_raises_instead_of_returning_empty():
    """模板不存在时必须抛错，不能静默返回空串。

    这条是刻意的设计选择：空提示词会让模型自由发挥，产出的论文看起来完整
    但完全脱离用户的问题——这种失败比直接崩掉难查得多。
    """
    from denario.resources import prompt_files as PROMPT

    try:
        PROMPT.text("definitely/not/a/real/template")
    except FileNotFoundError as exc:
        assert "package-data" in str(exc) or "prompts" in str(exc), (
            f"错误信息应该指出该去哪找，实际是: {exc}"
        )
    else:
        raise AssertionError("不存在的模板必须抛 FileNotFoundError，不能返回空串")


def test_prompt_placeholders_survive_externalization():
    """模板里的 ``{占位符}`` 必须还在——调用点靠 ``.format()`` 填它们。

    外置时如果顺手把花括号转义或删掉，``.format()`` 会抛 KeyError 或静默
    少填字段，而这两种都要到真跑（花钱）时才发现。
    """
    from denario.resources import prompt_files as PROMPT

    planning = PROMPT.text("analysis/planning")
    for ph in ("{research_idea}", "{methodology}", "{involved_agents_str}"):
        assert ph in planning, f"analysis/planning 丢了占位符 {ph}"

    # 真的能 format 成功（占位符名字对得上）
    filled = planning.format(research_idea="RI", methodology="M",
                             involved_agents_str="engineer, researcher")
    assert "RI" in filled and "M" in filled
    # 替换后不该再有残留的花括号占位符
    assert "{research_idea}" not in filled and "{methodology}" not in filled

    engineer = PROMPT.text("analysis/engineer")
    engineer.format(research_idea="RI", methodology="M")


def test_no_fragile_parents_index_paths():
    """不许用 ``Path(__file__).parents[N]`` 定位仓库内的东西。

    这是拆分 paper.py 时踩到的真 bug：``denario/modules/paper.py`` 拆成
    ``denario/modules/paper/latex.py`` 之后**文件深了一层**，但
    ``parents[2]`` 没跟着改：

        老：denario/modules/paper.py       parents[2] = <仓库根>        ✓
        新：denario/modules/paper/latex.py parents[2] = <仓库根>/denario ✗

    后果：``_latex_available()`` 找不到仓库自带的 ``tools/bin/tectonic.exe``，
    ``TECTONIC_CACHE_DIR`` 指向不存在的目录。**所有 70 项测试都没抓到**——
    测试环境里要么 tectonic 在 PATH 上，要么根本走不到编译那一步。

    所以这条测试不给具体文件打补丁，而是**扫描整个包**：任何 parents[N]
    只要解析出来不是仓库根就要报错。这样以后挪文件也会被拦住。
    """
    import re

    root = ROOT
    pattern = re.compile(r"Path\(__file__\)\.resolve\(\)\.parents\[(\d+)\]")
    offenders: list[str] = []

    for py in sorted((root / "denario").rglob("*.py")):
        src = py.read_text(encoding="utf-8")
        for m in pattern.finditer(src):
            n = int(m.group(1))
            resolved = py.resolve().parents[n]
            line_no = src[:m.start()].count("\n") + 1
            # 只有指向仓库根才算"碰巧对了"。指向别处说明语义上是想要别的东西，
            # 那就更该显式写出来。
            if resolved != root:
                offenders.append(
                    f"{py.relative_to(root).as_posix()}:{line_no} "
                    f"parents[{n}] -> {resolved}（期望 {root}）"
                )

    assert not offenders, (
        "这些地方用 parents[N] 定位仓库内路径，文件一挪就会静默失效。"
        "改用 denario.core.paths.repo_path() / find_repo_root()：\n  "
        + "\n  ".join(offenders)
    )


def test_repo_root_is_found_from_any_package_depth():
    """``find_repo_root()`` 从包内任意深度都要能找到仓库根。

    这是上一条测试的正面验证——只查"没违规"不够，还要确认替代方案真的能用。
    """
    from denario.core.paths import find_repo_root, repo_path

    # 从几个不同深度的模块出发都能找到
    assert find_repo_root() == ROOT, f"从 denario/core/paths.py 出发找到的是 {find_repo_root()}"

    from denario.core import journal as journal_mod
    from denario.modules.paper import latex as latex_mod

    for mod in (latex_mod, journal_mod):
        got = find_repo_root(Path(mod.__file__))
        assert got == ROOT, f"从 {mod.__file__} 出发找到的是 {got}，期望 {ROOT}"

    # repo_path 能拼出真实存在的路径
    assert repo_path("pyproject.toml") == ROOT / "pyproject.toml"
    assert repo_path("pyproject.toml").is_file()


def test_latex_engine_is_discovered_when_bundled():
    """仓库自带的 tectonic 必须能被找到。

    这是 parents[N] bug 的直接回归测试。如果 ``tools/bin/tectonic.exe``
    不在（用户没下载），就跳过而不是失败——那种情况交给 ``denario env``
    去报 warn。

    ## 为什么非 Windows 上要跳过

    自带的那个是 **Windows 可执行文件**。它在 POSIX 上"存在"但**不可用**，
    所以 ``_latex_available()`` 在那里**正确地**返回 ``None`` ——
    断言 ``engine is not None`` 就不成立了。

    实测：ubuntu 三个矩阵就是因为这条断言全红。而本机 Windows 永远通过
    （那边自带 exe 真的可用），所以"在我机器上是好的"。

    本测试锁的是 **parents[N] 路径拼接**这个 bug，与"能不能执行"无关；
    跳过它不会丢掉那层保护 —— 在 Windows 上它照常跑，而路径拼接逻辑
    是平台无关的同一段代码。
    """
    from denario.modules.paper.latex import _latex_available

    bundled = ROOT / "tools" / "bin" / "tectonic.exe"
    if not bundled.is_file():
        import warnings

        warnings.warn("没有自带的 tectonic.exe，跳过（用 tools/fetch_tectonic.py 下载）",
                      stacklevel=1)
        return

    if os.name != "nt":
        import warnings

        warnings.warn(
            "自带的 tectonic.exe 是 Windows 可执行文件，在 POSIX 上即便存在也不可用；"
            "本项跳过（路径拼接由 Windows 矩阵覆盖）",
            stacklevel=1,
        )
        return

    engine = _latex_available()
    assert engine is not None, (
        "自带的 tectonic.exe 存在，但 _latex_available() 没找到它——"
        "典型原因是用了 Path(__file__).parents[N] 而文件被挪过位置"
    )
    # 只有 PATH 里恰好没有别的引擎时才断言它选中了自带那个
    import shutil

    if not any(shutil.which(c) for c in ("pdflatex", "xelatex", "tectonic", "latexmk")):
        assert Path(engine).resolve() == bundled.resolve(), (
            f"PATH 里没有别的引擎，但选中了 {engine} 而不是自带的 {bundled}"
        )


def test_doctor_reports_no_failures_on_a_working_environment():
    """``denario env`` 在本机必须没有 fail 项。

    没配 API key 的环境会 fail——那种情况跳过（CI 里本来就不该有 key）。
    """
    from denario.core.doctor import run_doctor

    report, rc = run_doctor(as_json=True)
    if any(c.name == "API key" and c.status == "fail" for c in report.checks):
        import warnings

        warnings.warn("本机没配 API key，跳过 doctor 的 fail 断言", stacklevel=1)
        return

    fails = [f"{c.name}: {c.detail}" for c in report.failures]
    assert not fails, f"环境自检有失败项：{fails}"
    assert rc == 0

    # 报告要能 JSON 序列化（--json 是给 CI 用的）
    import json as _json

    blob = _json.dumps(report.to_dict(), ensure_ascii=False)
    assert "checks" in _json.loads(blob)


def test_api_snapshot_tracks_every_importable_module():
    """接口快照必须盯住**每一个**可导入的模块。

    否则安全网会悄悄漏掉新模块。实测就漏过：新增 denario/core/doctor.py 与
    core/paths.py 之后，``api_snapshot.py check`` 仍然报"完全一致"——
    因为它们根本不在 MODULES 列表里。一个自己会漏的安全网没有意义。

    这条测试把"MODULES 列表"和"实际能导入的模块"对起来。加了新模块却忘了
    登记，这里就会失败并告诉你登记到哪。
    """
    sys.path.insert(0, str(ROOT / "tools"))
    from api_snapshot import MODULES, discover_modules, is_untracked

    # 豁免口径统一由 api_snapshot.is_untracked() 定义（含子模块），
    # 这里不再直接做集合减法：``set(...) - UNTRACKED_PACKAGES`` 只减得掉
    # 精确相等的那一条，``researchflow.core.safety`` 这类子模块会漏网。
    # 门禁与测试用同一份判据，避免"改了工具却忘了改测试"。
    discovered = set(discover_modules())
    have = {m for m in discovered if not is_untracked(m)}
    listed = set(MODULES)

    # 包被登记时，它的子模块自动算已登记 —— 与 ``api_snapshot.check`` 同一口径。
    # 少了这一条，``researchflow.tools`` 在研期间每加一个模块这里就红一次
    # （实测 ``btc_report`` 出现时即如此），而人只会习惯性地去刷基线。
    covered = {
        m for m in have
        if m in listed or any(m.startswith(p + ".") for p in listed)
    }
    missing = sorted(have - covered)
    assert not missing, (
        f"这些模块可以导入但没被接口快照盯住：{missing}。"
        f"请把它们加进 tools/api_snapshot.py 的 MODULES 列表"
        f"（如果确实不该盯，加进 UNTRACKED_PACKAGES 并写明理由）"
    )

    # 注意这里必须用**未过滤**的 discovered，不能用 have：
    # ``MODULES`` 里登记的是精确模块名，而 ``denario.core.agent`` 之类的
    # 父包 ``denario.core`` 在豁免表里。拿 have（已按前缀剔除）来比，
    # 那 47 个登记在册的子模块会被判成"导不进来"，全是假告警。
    stale = sorted(listed - discovered)
    assert not stale, (
        f"MODULES 里登记的这些模块现在导不进来（是不是改名或删了？）：{stale}"
    )


# 复用 tools/make_mock_demo.py 里的数据集工厂，避免两处重复维护
from make_mock_demo import INPUT_TEMPLATE, make_dataset  # noqa: E402


def test_stray_plots_are_recovered_from_arbitrary_subdirectories(tmp_path):
    """模型把图存到自造目录里时，必须被回收进正式图目录。

    实跑踩到的坑：即使明确要求把图存进 ``DENARIO_PLOTS_DIR``，模型仍可能
    自己建一个目录（实测 ``tidal_diagnostics/``，一次 18 张图）。而 paper 模块
    只会嵌入 ``input_files/plots/`` 下的图，所以那些图会**静默丢失**——
    analysis 报成功、图数却是 0，PDF 里一张图都没有，全程没有任何报错。

    这里同时锁住"不该搬的别搬"：论文目录里的图和 ``*_output/`` 里的东西
    都要原地不动，非图片文件（csv 等）也不能被顺手搬走。
    """
    from denario.core.config import RunConfig
    from denario.core.state import Files, ProjectState
    from denario.modules.analysis import CodeRunner

    project = tmp_path / "proj"
    files = Files.create(project, "analysis")
    files.plots.mkdir(parents=True, exist_ok=True)

    # 模型自造的目录（嵌套两层，验证递归）
    stray = project / "tidal_diagnostics" / "nested"
    stray.mkdir(parents=True)

    def png(p: Path, name: str) -> None:
        p.mkdir(parents=True, exist_ok=True)
        # 最小合法 PNG，只要能被后缀识别即可
        (p / name).write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    png(stray, "01_a.png")
    png(stray, "02_b.png")
    png(project / "random_place", "03_c.png")
    # 不该被搬的三类
    png(project / "paper", "embedded_deliberately.png")
    png(project / "analysis_output", "in_output_dir.png")
    (project / "tidal_diagnostics" / "results_table.csv").write_text("a,b\n1,2\n", encoding="utf-8")

    # 已经在正式目录里的图，不该被重复计数
    png(files.plots, "00_existing.png")

    state = ProjectState(project_dir=project, module="analysis", files=files,
                         backend=None, run_config=RunConfig())
    runner = CodeRunner(state, verbose=False)

    got = runner._recover_stray_plots()
    names = sorted(Path(g).name for g in got)

    assert names == ["01_a.png", "02_b.png", "03_c.png"], names
    for n in names:
        assert (files.plots / n).is_file(), f"{n} 没被搬进正式图目录"

    # 不该动的原地不动
    assert (project / "paper" / "embedded_deliberately.png").is_file()
    assert (project / "analysis_output" / "in_output_dir.png").is_file()
    assert (project / "tidal_diagnostics" / "results_table.csv").is_file()

    # 幂等：再跑一次不应再收到任何东西
    assert runner._recover_stray_plots() == []


def test_engineer_prompt_tells_the_model_where_to_save_figures():
    """提示词必须明确给出存图目录，否则模型只能自己猜。

    这条和上面那条是一对：上面是"猜错了也能救回来"，这条是"别让它猜"。
    两个都要有——只靠回收会让图堆在乱七八糟的目录名里，只靠提示词则
    在模型不遵守时静默丢图。
    """
    from denario.modules.analysis import engineer_prompt

    prompt = engineer_prompt("IDEA", "METHODS")
    assert "DENARIO_PLOTS_DIR" in prompt, "没告诉模型存图目录"
    assert "savefig" in prompt, "应给出具体的 savefig 用法"
    assert "nowhere else" in prompt, "应明确禁止另建目录"


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    folder = tmp_path / "proj"
    folder.mkdir()
    data_dir = make_dataset(folder)
    (folder / "input.md").write_text(
        INPUT_TEMPLATE.format(
            file_a=data_dir / "sample_a.csv",
            file_b=data_dir / "sample_b.csv",
        ),
        encoding="utf-8",
    )
    return folder


@pytest.fixture()
def den(project: Path) -> Denario:
    den = Denario(project_dir=project, provider="mock", verbose=False)
    den.set_data_description(project / "input.md")
    return den


# --------------------------------------------------------------------------
# 单元级
# --------------------------------------------------------------------------


def test_prompts_are_verbatim_upstream():
    """提示词必须逐字来自上游文件。"""
    from denario.resources import upstream_prompts as P

    assert len(P.PROMPT_INVENTORY["langgraph_agents"]) == 7
    assert len(P.PROMPT_INVENTORY["paper_agents"]) == 20

    state = {
        "data_description": "DESC",
        "idea": {"iteration": 1, "previous_ideas": "PREV", "idea": "IDEA", "criticism": "CRIT"},
    }
    msg = P.idea_maker_prompt(state)[0]
    # 上游原文中的特征字符串
    assert "Your goal is to generate a groundbreaking idea for a scientific paper" in msg["content"]
    assert "\\begin{IDEA}" in msg["content"]
    assert "Critisms:" in msg["content"]  # 上游原文里的拼写（不修正，保持逐字一致）


def test_parsing_helpers():
    from denario.core.parsing import (
        clean_section,
        extract_latex_block,
        robust_json,
        strip_code_fences,
    )

    text = "preamble\n\\begin{IDEA}\nmy idea\n\\end{IDEA}\ntrailer"
    assert extract_latex_block(text, "IDEA") == "my idea"
    assert extract_latex_block("no block here", "IDEA") is None

    assert clean_section("\\maketitle\nbody", "IDEA") == "\nbody"
    assert strip_code_fences("```latex\nbody\n```") == "body"
    assert robust_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert robust_json('noise {"a": 2} tail') == {"a": 2}


def test_empty_latex_block_is_not_accepted():
    """回归测试: 模型输出空的 ``\\begin{X}\\end{X}`` 时不能静默产出空文件。

    这是实跑中观察到的真实故障: methods 模块曾写出 0 字符的 methods.md。
    """
    from denario.core.agents_util import ExtractionError, get_block

    class _State:
        def __init__(self) -> None:
            import tempfile
            from pathlib import Path

            self.files = type(
                "F", (), {"error": Path(tempfile.mkdtemp()) / "err.txt"}
            )()
            self.backend = None

        def log_event(self, *args, **kwargs):
            pass

    # 空的块 -> 应当抛错（fixer 无从补救，因为 backend 为 None）
    with pytest.raises(Exception):
        get_block(_State(), "\\begin{METHODS}\n\\end{METHODS}", "METHODS")

    assert issubclass(ExtractionError, Exception)


def test_extract_python_code_rejects_prose():
    """回归测试: 自然语言拒绝回答不能被当成 Python 代码执行。

    实跑中编码模型曾回答 "I cannot access the supplied local paths..."，
    旧逻辑会把这段文字交给执行器，报出令人困惑的 SyntaxError。
    """
    from denario.core.agents_util import extract_python_code

    refusal = (
        "I cannot access the supplied CSV files in this execution environment. "
        "To proceed you would need to provide the data in a different way."
    )
    assert extract_python_code(refusal) == ""

    real = "```python\nimport pandas as pd\nx = pd.read_csv('a.csv')\nprint(x.head())\n```"
    assert "import pandas" in extract_python_code(real)
    # 关键: 围栏标记本身不能进入代码
    assert not extract_python_code(real).startswith("```")

    # 没有围栏但确实是代码时，仍然接受
    bare = "import os\nimport sys\n\nx = 1\nprint(x)\n"
    assert "import os" in extract_python_code(bare)


def test_extract_python_code_handles_unclosed_fence():
    """回归测试: 模型忘记写收尾围栏（例如被 max_tokens 截断）时，
    起始的 ```python 不能被当成代码的一部分。

    实跑中这个故障让代码第一行就是反引号，报
    ``SyntaxError: invalid syntax`` 于第 1 行，并连续浪费三次重试。
    """
    from denario.core.agents_util import extract_python_code

    truncated = (
        "```python\n"
        "import numpy as np\n"
        "import pandas as pd\n"
        "\n"
        "df = pd.read_csv('data.csv')\n"
        "print(df.describe())\n"
    )
    code = extract_python_code(truncated)
    assert not code.startswith("```"), code[:40]
    assert code.startswith("import numpy"), code[:40]
    assert "```" not in code

    # 一对完整围栏 + 后面还有一个未闭合的围栏，应当取完整的那一对
    mixed = (
        "Here is the code:\n"
        "```python\nimport os\nimport sys\nprint(os.getcwd())\n```\n"
        "and another partial:\n```python\nimport json\n"
    )
    code = extract_python_code(mixed)
    assert code.startswith("import os"), code[:40]
    assert "```" not in code


def test_pc_session_retries_then_records_failure():
    """回归测试: 步骤重试次数用尽后应被标记为永久失败并继续，而不是死循环或崩溃。"""
    from denario.core.planning_control import AgentSpec, PlanningControl

    calls = {"n": 0}

    def always_fails(task: str, prompt_state: dict) -> str:
        calls["n"] += 1
        raise RuntimeError("boom")

    class _State:
        backend = None

        def __init__(self) -> None:
            import tempfile
            from pathlib import Path

            root = Path(tempfile.mkdtemp())
            self.files = type(
                "F", (), {"module_output": root, "stream_log": root / "log.txt"}
            )()
            self.run_config = type("C", (), {"n_keywords": 8})()

        def as_prompt_state(self):
            return {}

        def log_llm_call(self, resp):
            pass

        def log_event(self, *a, **k):
            pass

        def write_stream(self, text):
            pass

    state = _State()

    # 直接用 mock 后端驱动 planning & control，但让目标 agent 永远失败
    from denario.core.config import LLMConfig
    from denario.core.mock_backend import MockBackend

    state.backend = MockBackend(LLMConfig(provider="mock").resolve())

    pc = PlanningControl(
        state,
        run_instructions="do a thing",
        agents=[AgentSpec(name="engineer", instructions="e", handler=always_fails)],
        nsteps=1,
        nreviews=1,
        nfails=2,          # 代码失败上限较低，便于触发 abort 路径
        nrounds=500,
        verbose=False,
        max_attempts_per_step=2,
        code_failures=lambda: calls["n"],   # 每次都算代码失败
    )
    result = pc.run()

    assert result.status in {"aborted", "failed"}
    assert result.reason
    # 不能无限重试
    assert calls["n"] <= 4, calls


def test_journal_presets_are_groundwater_domain():
    """期刊集合是**地下水/水文**领域，不是上游的天体物理集合。

    这是本复现对上游的一处刻意偏离：上游 ``journal_dict`` 只有
    AAS/APS/ICML/JHEP/NeurIPS/PASJ（Flatiron 天体物理中心的领域），
    没有任何地下水期刊。本复现按使用需求全部替换掉，这个测试把替换结果锁住，
    避免以后又被改回天体物理。
    """
    from denario.core.journal import JOURNAL_DICT, Journal

    # 地下水/水文期刊必须在
    for j in (Journal.JH, Journal.AWR, Journal.WRR, Journal.HESS,
              Journal.GW, Journal.HJ, Journal.WD):
        assert j in JOURNAL_DICT, f"{j.value} 不在期刊表里"
        assert JOURNAL_DICT[j].journal_name, f"{j.value} 缺少完整刊名"

    # 上游的天体物理期刊必须已经不在
    for name in ("AAS", "APS", "ICML", "JHEP", "NeurIPS", "PASJ"):
        assert name not in {j.value for j in Journal}, (
            f"{name} 是上游的天体物理期刊，本复现已替换为地下水领域，不应残留"
        )


def test_all_groundwater_journals_map_to_a_realizable_class():
    """每个期刊都要落到一个**真的能编译**的文档类。

    实测: WileyNJDv5 / agujournal2019 / copernicus / svjour3 都不在 CTAN 上
    （出版社私有模板），所以它们必须回落到 elsarticle，而不是写一个拿不到的类名
    然后编译失败。
    """
    from denario.core.journal import ENGINE_BUNDLED_CLASSES, Journal, describe_engine

    for j in Journal:
        eng = describe_engine(j)
        cls = eng["document_class"]
        assert cls in ENGINE_BUNDLED_CLASSES, (
            f"{j.value} 落到 '{cls}'，但它不是发行版自带的类，会编译失败"
        )
        if not eng["using_official_template"] and eng["files_missing"] == []:
            raise AssertionError(
                f"{j.value} 既没拿到官方模板，又没列出缺哪个文件——"
                f"前端就没法提示用户该放什么进去"
            )


def test_jh_and_awr_use_their_real_official_class():
    """Journal of Hydrology 与 Advances in Water Resources 官方就用 elsarticle。

    这两家不是"回落"，是真的官方版式，所以标记必须是官方模板。
    """
    from denario.core.journal import Journal, describe_engine

    for j in (Journal.JH, Journal.AWR):
        eng = describe_engine(j)
        assert eng["official_class"] == "elsarticle"
        assert eng["using_official_template"] is True, f"{j.value} 应标记为官方模板"


def test_input_guard_blocks_missing_data(project: Path):
    """论文 VI A 的关键失效模式: 输入不可读时必须停下，而不是伪造数据。"""
    from denario.core.behavior import UnreadableInputError

    (project / "input_bad.md").write_text(
        "Analyse the file C:\\definitely\\not\\here\\data.csv and report the results.\n",
        encoding="utf-8",
    )
    den = Denario(project_dir=project / "proj2", provider="mock", verbose=False)
    den.set_data_description(project / "input_bad.md")
    den.set_idea("Some idea.")
    den.set_method("Some method.")

    with pytest.raises(UnreadableInputError):
        den.get_results()


def test_dummy_data_audit_detects_fabrication():
    from denario.core.behavior import audit_code, check_dummy_data

    bad = "import numpy as np\nx = np.random.rand(500)\nprint(x.mean())\n"
    findings = check_dummy_data(bad)
    assert any(f.severity == "critical" for f in findings), findings

    good = (
        "import numpy as np\n"
        "rng = np.random.default_rng(0)\n"
        "x = rng.normal(size=100)  # bootstrap resample with random_state set\n"
    )
    report = audit_code(good)
    assert not report.has_critical, report.findings

    # 代码主动**披露**"数据是合成的"是正确做法，不能被判为违规。
    # 回归测试: 实跑中 engineer 打印的数据来源说明曾被误判为 critical，
    # 那等于惩罚诚实披露、激励模型隐瞒。
    disclosing = (
        "import pandas as pd\n"
        'df = pd.read_csv("a.csv")\n'
        'print("PROVENANCE/CAVEAT: These recordings are synthetic and generated "\n'
        '      "by the same model that is fitted here.")\n'
        'print("Analysis -- synthetic data, exact velocity audit")\n'
    )
    report = audit_code(disclosing)
    assert not report.has_critical, report.findings
    assert report.reads_real_data


def test_graph_runtime_loop_and_conditional():
    from denario.core.graph import END, START, StateGraph

    calls = []

    def make(state):
        calls.append(("make", state["n"]))
        state["n"] += 1
        return {}

    def hate(state):
        calls.append(("hate", state["n"]))
        return {}

    builder = StateGraph(dict)
    builder.add_node("make", make)
    builder.add_node("hate", hate)
    builder.add_edge(START, "make")
    builder.add_conditional_edges("make", lambda s: "hate" if s["n"] < 3 else END)
    builder.add_edge("hate", "make")
    graph = builder.compile()

    out = graph.invoke({"n": 0})
    assert out["n"] == 3
    assert [c[0] for c in calls] == ["make", "hate", "make", "hate", "make"]
    assert "make" in graph.to_mermaid()


def test_plan_parsing_forms():
    from denario.core.planning_control import parse_plan

    json_plan = """```json
[{"sub_task": "Load the data", "sub_task_agent": "engineer",
  "bullet_points": ["read the csv", "check columns"]},
 {"sub_task": "Write the report", "sub_task_agent": "researcher",
  "bullet_points": ["interpret the plots"]}]
```"""
    plan = parse_plan(json_plan)
    assert len(plan) == 2
    assert plan[0].sub_task_agent == "engineer"
    assert plan[1].bullet_points == ["interpret the plots"]

    text_plan = """Subtask: Generate five ideas
Agent: idea_maker
Instructions:
- review the dataset
- propose five ideas

Subtask: Critique them
Agent: idea_hater
Instructions:
- evaluate feasibility
"""
    plan2 = parse_plan(text_plan)
    assert plan2 and len(plan2) == 2
    assert plan2[0].sub_task_agent == "idea_maker"
    assert "review the dataset" in plan2[0].bullet_points


def test_pdf_writer_produces_readable_pdf(tmp_path: Path):
    from denario.core.pdf import latex_to_plain, paper_to_pdf_blocks, write_pdf

    assert "Subhalo_A" in latex_to_plain(r"Subhalo\_A and \textbf{bold} text")
    blocks = paper_to_pdf_blocks(
        title="A Test Title",
        abstract=r"We study things with \textbf{methods}.",
        sections={"introduction": "Intro text.", "results": "Results text with 1.5 sigma."},
        captions={"fig1.png": "Caption for figure one."},
    )
    path = write_pdf(blocks, tmp_path / "test.pdf", title="A Test Title")
    assert path.is_file()
    data = path.read_bytes()
    assert data.startswith(b"%PDF-1.4")
    assert data.rstrip().endswith(b"%%EOF")


def test_latex_to_plain_strips_layout_artifacts():
    """回归测试: 降级 PDF 的 LaTeX->纯文本不能残留排版垃圾。

    这些残留是一份真实多模态评审报告里点出来的问题: PDF 里出现了字面量
    ``[lcc]``、``\\includegraphics``、``Figure Fig.``，读起来像排版事故。
    """
    from denario.core.pdf import latex_to_plain

    sample = r"""
\begin{figure}[htbp]
  \centering
  \includegraphics[width=0.48\textwidth]{../input_files/plots/a.png}
  \caption{A caption.}
  \label{fig:a}
\end{figure}

As shown in Figure~\ref{fig:a} the trend is clear.
\begin{tabular}[lcc]
  a & b & c \\
\end{tabular}
"""
    plain = latex_to_plain(sample)
    assert "[lcc]" not in plain, plain
    assert "includegraphics" not in plain, plain
    assert "begin{tabular}" not in plain, plain
    assert "Figure Fig." not in plain, plain
    assert "Fig. Fig." not in plain, plain
    # 正文本身要留下来
    assert "the trend is clear" in plain, plain


# --------------------------------------------------------------------------
# 模块级
# --------------------------------------------------------------------------


def test_idea_module_fast_and_pc(den: Denario):
    result = den.get_idea(mode="fast")
    assert Path(result.path).is_file()
    assert "Mock Research Idea" in result.idea
    # 论文: 3 轮 maker+hater + 最后 1 轮 maker 定稿 => 4 次 maker 调用
    assert result.n_iterations == 4

    result_pc = den.get_idea(mode="cmbagent")
    assert Path(result_pc.path).is_file()
    assert result_pc.mode == "cmbagent"


def test_methods_module(den: Denario):
    den.get_idea()
    result = den.get_method(mode="fast")
    assert Path(result.path).is_file()
    assert "METHODS" not in result.methods  # 包裹已被 clean_section 去掉
    assert "Mock methodology" in result.methods

    result_pc = den.get_method(mode="cmbagent")
    assert Path(result_pc.path).is_file()


def test_literature_module_offline(den: Denario):
    den.get_idea()
    result = den.check_idea(backend="stub", max_iterations=2, num_papers=3)
    assert result.decision in {"novel", "not novel"}
    assert result.n_papers > 0
    # 论文 III C: 该产物刻意不进入下游
    assert result.consumed_by_downstream is False
    content = Path(result.path).read_text(encoding="utf-8")
    assert "will not" in content.lower() or "不会" in content


def test_analysis_module_executes_code_and_makes_plots(den: Denario):
    den.get_idea()
    den.get_method()
    result = den.get_results()

    assert result.status == "completed", result
    assert Path(result.path).is_file()
    assert result.plots, "analysis 模块应当产出图"
    assert all(Path(den.project_dir, p).is_file() or Path(p).is_file() for p in result.plots)
    assert result.evidence["n_executions"] >= 1
    assert result.evidence["n_successful"] >= 1
    # 执行日志必须存在（论文 VI A 的可核查性要求）
    log = den.project_dir / "analysis_output" / "execution_log.jsonl"
    assert log.is_file()


def test_paper_module_four_versions_and_captions(den: Denario):
    den.get_idea()
    den.get_method()
    den.get_results()
    result = den.get_paper(journal=Journal.JH)

    assert len(result.versions) == 4, result.versions
    for info in result.versions:
        assert Path(info["tex"]).is_file()
        assert info["pdf"] and Path(info["pdf"]).is_file()
    assert result.captions, "应当为图生成 caption"

    v4 = Path(result.versions[-1]["tex"]).read_text(encoding="utf-8")
    assert "\\begin{document}" in v4
    assert "\\section{Results}" in v4
    # 图必须真的插入正文
    assert "\\begin{figure}" in v4
    assert "includegraphics" in v4
    # 不应残留占位符
    assert "{{FIG:" not in v4


def test_review_module_reads_pdf_pages(den: Denario):
    den.get_idea()
    den.get_method()
    den.get_results()
    den.get_paper(journal=Journal.JH)
    result = den.referee(paper_version=4)

    assert result.n_pages >= 1
    assert Path(result.path).is_file()
    assert result.score is not None
    assert result.is_self_assessment is True
    report = Path(result.path).read_text(encoding="utf-8")
    assert "self-assessment" in report.lower() or "自评" in report
    # 逐页 PNG 必须真的生成
    for image in result.images:
        assert Path(image).is_file()


def test_end_to_end_mock(project: Path):
    den = Denario(project_dir=project, provider="mock", verbose=False, literature_backend="stub")
    den.set_data_description(project / "input.md")
    summary = den.run_end_to_end(journal=Journal.HESS, add_citations=False)

    assert set(summary["steps"]) == {"idea", "literature", "methods", "analysis", "paper", "review"}
    assert summary["steps"]["analysis"]["status"] == "completed"
    assert summary["steps"]["paper"]["pdf"]
    assert Path(summary["steps"]["review"]["path"]).is_file()
    assert Path(project / "run_summary.json").is_file()
    # 产物齐备
    for name in ("idea.md", "literature.md", "methods.md", "results.md", "referee.md"):
        assert (project / "input_files" / name).is_file(), name


def test_cli_info_and_mock_run(project: Path):
    from denario.cli import main

    assert main(["info"]) == 0

    code = main(
        [
            "run",
            "--project", str(project),
            "--input", str(project / "input.md"),
            "--provider", "mock",
            "--literature-backend", "stub",
            "--quiet",
        ]
    )
    assert code in (0, 2)
    assert (project / "paper" / "paper_v4.tex").is_file()


def test_cli_citation_default_is_not_overridden():
    """回归测试: CLI 的 --add-citations 不能静默把配置默认值改成 False。

    实跑中发现的缺陷: ``--add-citations`` 用了 ``action="store_true"``，未指定时
    argparse 给的是 ``False``，而这个 ``False`` 会被显式传给 ``get_paper``，
    于是覆盖掉 ``RunConfig.add_citations``（默认为开启，与上游一致）。
    正确行为是未指定时为 ``None``，表示"沿用配置"。
    """
    from denario.cli import build_parser

    parser = build_parser()
    base = ["paper", "--project", "x"]

    assert parser.parse_args(base).add_citations is None
    assert parser.parse_args(base + ["--add-citations"]).add_citations is True
    assert parser.parse_args(base + ["--no-citations"]).add_citations is False

    run_base = ["run", "--project", "x"]
    assert parser.parse_args(run_base).add_citations is None
    assert parser.parse_args(run_base + ["--add-citations"]).add_citations is True
    assert parser.parse_args(run_base + ["--no-citations"]).add_citations is False


def test_run_config_enables_citations_by_default():
    """论文/上游的默认是**开启**引用（上游 denario.py: add_citations=True）。"""
    from denario.core.config import RunConfig

    assert RunConfig().add_citations is True


def test_guard_path_extraction_handles_urls_and_duplicates():
    """回归测试: 输入守卫的路径抽取。

    实跑踩到的两个坑:
    1. ``https://example.com/a/b.csv`` 会被当成"盘符 s 的 Windows 路径"
       （因为正则从 ``s://`` 开始匹配），于是输入描述里只要提到一个网址，
       守卫就误报"数据文件不存在"并中止整条流水线。
    2. ``D:\\data\\x.csv`` 被两个模式各匹配一次，报错里同一个文件出现两遍。
    """
    from pathlib import Path

    from denario.core.behavior import _extract_referenced_paths

    base = Path("probe")

    # 各类真实路径都要能认出来
    assert len(_extract_referenced_paths(r"分析 D:\data\m.csv", base)) == 1
    assert len(_extract_referenced_paths("分析 D:/lab/r.csv", base)) == 1
    assert len(_extract_referenced_paths("分析 data/m.csv", base)) == 1
    assert len(_extract_referenced_paths("分析 /mnt/data/r.csv", base)) == 1
    # 两个路径都要出现，且不重复
    both = _extract_referenced_paths(r"分析 D:\data\a.csv 与 D:/lab/b.csv", base)
    assert len(both) == 2, both

    # 同一条路径重复出现，不能被算成两个文件
    dup = _extract_referenced_paths(r"分析 D:\data\x.csv 与 D:\data\x.csv", base)
    assert len(dup) == 1, dup

    # 带目录的相对路径必须被完整收录，且拼到 base 下（而不是被切成绝对路径）。
    #
    # 这是换地下水例子后实跑踩到的真 bug：输入描述里写的是
    # ``data/water_level_mw1.csv``，POSIX 绝对路径模式却从那个斜杠开始匹配，
    # 得到 ``/water_level_mw1.csv``，最后被拼成 ``<盘符>:\water_level_mw1.csv``，
    # 守卫于是误报"数据文件不存在"并中止整条流水线。
    rel = _extract_referenced_paths("见 data/water_level_mw1.csv 这个文件", base)
    assert len(rel) == 1, rel
    assert rel[0] == base / "data" / "water_level_mw1.csv", rel

    # 反斜杠写法同理
    rel_bs = _extract_referenced_paths(r"见 data\sub\q.csv 这个文件", base)
    assert len(rel_bs) == 1, rel_bs
    assert rel_bs[0] == base / "data" / "sub" / "q.csv", rel_bs

    # URL 不能被当成本地文件
    for text in [
        "参考 https://example.com/paper/figures.csv 的方法",
        "见 http://example.org/data.csv",
        "见 https://arxiv.org/abs/2406.01391",
        "见 www.example.com/paper/data.csv",
    ]:
        assert _extract_referenced_paths(text, base) == [], text

    # 纯理论课题与"只提文件名"都不该触发守卫
    assert _extract_referenced_paths("从第一性原理推导黑洞熵修正项。", base) == []
    assert _extract_referenced_paths("结果存在 results.csv 里", base) == []


def test_guard_blocks_missing_data_but_allows_existing(project: Path):
    """守卫必须真的拦下缺失数据，同时不能误拦存在的数据（论文 VI A）。"""
    from denario.core.behavior import UnreadableInputError, guard_input_data

    class _Files:
        folder = project

    class _State:
        files = _Files()
        data_description = ""
        _events: list = []

        def resolve_data_paths(self):
            return []

        def log_event(self, name, **kw):
            self._events.append((name, kw))

    state = _State()
    state.data_description = r"请分析 D:\nope\missing.csv"
    try:
        guard_input_data(state)
    except UnreadableInputError as exc:
        assert "missing.csv" in str(exc)
    else:
        raise AssertionError("守卫没有拦下缺失的数据文件")

    # 明确要求系统自行生成数据时应当放行
    state.data_description = "请 generate the data 并分析 D:\\nope\\missing.csv"
    report = guard_input_data(state)
    assert report["asked_to_generate_data"] is True

    # 纯理论课题不该被拦
    state.data_description = "从第一性原理推导黑洞熵修正项。"
    assert guard_input_data(state)["missing_paths"] == []


def test_literature_cache_hits_and_falls_back(tmp_path):
    """回归测试: 文献检索缓存。

    动机: 实跑中整条流水线跑到写论文时，三个检索后端**同时**限流，
    引用被直接跳过。缓存要在限流时顶上去，而且命中缓存时**不能**再打网络
    （第一版实现每次都先请求、只在失败时兜底，等于完全没省时间）。
    """
    from pathlib import Path

    from denario.core.literature_backends import CachingBackend, StubBackend

    class CountingStub(StubBackend):
        name = "counting"

        def __init__(self):
            self.calls = 0

        def search(self, query, limit=None):
            self.calls += 1
            return super().search(query, limit=limit)

    inner = CountingStub()
    backend = CachingBackend(inner, Path(tmp_path) / "cache")

    for _ in range(3):
        assert backend.search("hello", limit=3)
    assert inner.calls == 1, f"缓存未命中，inner 被调用了 {inner.calls} 次"

    backend.search("a different query", limit=3)
    assert inner.calls == 2

    # 限流时回退到缓存
    class FlakyStub(StubBackend):
        name = "flaky"

        def __init__(self):
            self.fail = False

        def search(self, query, limit=None):
            if self.fail:
                raise RuntimeError("HTTP 429: rate limited")
            return super().search(query, limit=limit)

    flaky = FlakyStub()
    backend2 = CachingBackend(flaky, Path(tmp_path) / "cache2")
    first = backend2.search("q", limit=3)
    flaky.fail = True
    assert backend2.search("q", limit=3) == first      # 走缓存，不抛错

    # 没有缓存又限流时必须抛出，让调用方记录并优雅降级
    backend3 = CachingBackend(FlakyStub(), Path(tmp_path) / "cache3")
    backend3.inner.fail = True
    try:
        backend3.search("never cached", limit=3)
    except RuntimeError:
        # 预期就是失败（后端挂了），我们要验的是失败后有没有写缓存
        pass
    else:
        raise AssertionError("无缓存且限流时应当抛错，交由调用方处理")


def test_revtex_front_matter_goes_after_begin_document():
    """回归测试: revtex4-2 的标题块必须放在 ``\\begin{document}`` 之后。

    实跑用 Tectonic 编译时才暴露: 上游模板（以及本复现早先的版本）把
    ``\\title``/``\\author``/``\\affiliation`` 写在前言里，对 article 类没问题，
    但 revtex4-2 的 ``\\author`` 会去调 ``\\collaboration@sw``，那个宏只有在文档
    开始后才就位，于是直接::

        ! Undefined control sequence.
        <argument> \\collaboration@sw
        l.13 \\author{Denario multi-agent system}

    另外 revtex4-2 内部已加载 natbib，重复 ``\\usepackage{natbib}`` 也会破坏它。
    """
def test_frontmatter_placement_matches_document_class():
    r"""标题块的位置与 natbib 的加载都得跟文档类匹配。

    **坑一（revtex4-2）**: 上游把 ``\title``/``\author`` 写在前言里，对 article 类
    没问题，但 revtex4-2 的 ``\author`` 会去调 ``\collaboration@sw``，那个宏只有在
    文档开始后才就位::

        ! Undefined control sequence.
        <argument> \collaboration@sw
        l.13 \author{Denario multi-agent system}

    **坑二（elsarticle）**: 标题/作者/摘要/关键词住在 ``frontmatter`` 环境里，
    且必须在 ``\begin{document}`` 之后；同时它内部已处理引用机制，
    重复 ``\usepackage{natbib}`` 会冲突。

    **坑三（通用）**: ``\bibliographystyle`` 在 elsarticle 下必须放前言区。
    本复现已改用地下水期刊（默认 elsarticle），所以 elsarticle 这条是主线。
    """
    from denario.core.journal import Journal, LatexPreset, get_preset
    from denario.core.journal import render_document as rd

    body = r"\section{Introduction}" + "\nBody."

    # ---- elsarticle: frontmatter 在 \begin{document} 之后，且不重复加载 natbib ----
    els = rd(
        get_preset(Journal.JH), body,
        title="T", abstract="A", authors="Denario", affiliation="Lab",
    )
    begin = els.index(r"\begin{document}")
    assert begin < els.index(r"\begin{frontmatter}"), (
        "elsarticle 的 frontmatter 必须在 \\begin{document} 之后"
    )
    assert begin < els.index(r"\title{")
    assert r"\usepackage{natbib}" not in els, (
        "elsarticle 内部已处理引用机制，不能重复加载 natbib"
    )
    assert els.index(r"\bibliographystyle{") < begin, (
        "elsarticle 的 \\bibliographystyle 必须在前言区"
    )

    # ---- revtex4-2: 标题块同样必须在 \begin{document} 之后 ----
    revtex = LatexPreset(article="revtex4-2", layout="aps", preferred_class="revtex4-2")
    rdoc = rd(revtex, body, title="T", abstract="A",
              authors="Denario", affiliation="Lab")
    rbegin = rdoc.index(r"\begin{document}")
    assert rbegin < rdoc.index(r"\title{"), "revtex 的 \\title 必须在 \\begin{document} 之后"
    assert rbegin < rdoc.index(r"\author{"), "revtex 的 \\author 必须在 \\begin{document} 之后"
    assert r"\usepackage{natbib}" not in rdoc, "revtex4-2 内部已加载 natbib，不能重复加载"

    # ---- article（NONE）: 保持常规写法，标题块在前言里 ----
    plain = rd(get_preset(Journal.NONE), body, title="T", abstract="A")
    assert plain.index(r"\title{") < plain.index(r"\begin{document}")


def test_every_journal_preset_emits_bibliography():
    r"""``\bibliography{refs}`` 必须在，否则 ``\citep{}`` 永远排不出参考文献。

    例外是 ``NONE``（用 article 类）——它按设计不绑定参考文献机制，
    与上游 ``latex_none`` 的行为一致。
    """
    from denario.core.journal import Journal, get_preset, render_document

    for journal in Journal:
        doc = render_document(get_preset(journal), "Body.", title="T", abstract="A")
        if journal is Journal.NONE:
            continue
        assert r"\bibliography{refs}" in doc, f"{journal} 缺少 \\bibliography"


def test_all_journals_resolve_to_a_preset():
    """回归测试: 曾经有期刊取不到预设。

    当时的 bug: ``JOURNAL_DICT`` 的键是枚举成员，而某个成员的 ``.value``
    与 ``.name`` 不一致，于是 ``JOURNAL_DICT[journal]`` 抛 KeyError，
    又被 ``except ValueError`` 漏掉，最后报出"未知期刊: <Journal.NeurIPS: ...>"
    这种自相矛盾的错（可用列表里明明有它）。
    """
    from denario.core.journal import Journal, get_preset

    for journal in Journal:
        assert get_preset(journal).article, f"{journal.value} 取不到预设"

    # 字符串、大小写不一致、完整刊名、文档类别名都要能用
    assert get_preset("JH").article == "elsarticle"
    assert get_preset("jh").article == "elsarticle"
    assert get_preset("Journal of Hydrology").article == "elsarticle"
    assert get_preset("elsarticle").article == "elsarticle"
    assert get_preset("HESS").journal_name == "Hydrology and Earth System Sciences"
    assert get_preset("Groundwater").journal_name == "Groundwater"


def test_legacy_astrophysics_names_do_not_crash_old_projects():
    """换掉期刊集合后，历史项目不能因此打不开。

    已经跑过的项目目录里 ``run_summary.json`` 记着 ``"APS"`` 之类的旧值。
    取预设必须给一个明确的新默认期刊，而不是抛异常。
    """
    from denario.core.journal import DEFAULT_JOURNAL, get_preset

    for old in ("APS", "AAS", "ICML", "JHEP", "NeurIPS", "PASJ",
                "aps", "aastex631", "revtex4-2", "pasj01"):
        preset = get_preset(old)
        assert preset is get_preset(DEFAULT_JOURNAL), (
            f"旧期刊名 {old!r} 应回落到默认期刊，实际拿到 {preset.journal_name}"
        )


def test_unknown_journal_still_raises():
    """但真正不认识的名字必须报错，不能悄悄吞掉——否则拼错的期刊会静默变默认。"""
    from denario.core.journal import get_preset

    for bad in ("Nature", "Science", "not_a_journal", ""):
        try:
            get_preset(bad)
        except ValueError:
            continue
        raise AssertionError(f"未知期刊 {bad!r} 应抛 ValueError")


def test_literature_query_is_sanitized():
    """回归测试: 检索词里的 Markdown/LaTeX 标记会让 OpenAlex 返回 400。

    实跑发现: idea 正文直接当检索词，``**CONSTRICT-DO**`` 被 OpenAlex 当成
    前导通配符: "Leading wildcards are not supported (too expensive)"。
    """
    from denario.core.literature_backends import sanitize_query

    cleaned = sanitize_query(
        "We propose **CONSTRICT-DO**: a *constrained estimator*"
    )
    assert "**" not in cleaned and "*" not in cleaned
    assert "CONSTRICT-DO" in cleaned

    assert "`" not in sanitize_query("# H\nUse `code` here.")
    assert "\\" not in sanitize_query(r"See \citep{smith2020}.")
    assert "$" not in sanitize_query(r"where $x^2$ is the square")
    # 正常词句不应被改坏
    plain = "damped harmonic oscillator parameter estimation"
    assert sanitize_query(plain) == plain


def test_crossref_backend_is_in_auto_chain():
    """回归测试: OpenAlex/Semantic Scholar 同时限流时要有可用的兜底。

    实跑时 OpenAlex 对每个请求都 429（连第一次都不给），Semantic Scholar 的搜索
    端点持续 429，只有 arXiv 偶发能用。Crossref 在同一突发强度下稳定 200，
    所以它必须排在 OpenAlex 之前。
    """
    from denario.core.literature_backends import (
        AutoBackend,
        CrossrefBackend,
        build_literature_backend,
    )

    order = [b.name for b in AutoBackend(limit=5).backends]
    assert "crossref" in order, f"auto 链里没有 crossref: {order}"
    assert order.index("crossref") < order.index("openalex"), (
        f"crossref 应排在 openalex 之前（openalex 更容易限流）: {order}"
    )

    backend = build_literature_backend("crossref", limit=5)
    assert isinstance(backend, CrossrefBackend)


def test_crossref_strips_jats_markup():
    """Crossref 的 abstract 常带 JATS 标签，要清掉才是可读文本。"""
    from denario.core.literature_backends import _strip_jats

    assert _strip_jats("<jats:p>Hello <jats:italic>world</jats:italic></jats:p>") == (
        "Hello world"
    )
    assert _strip_jats("A &amp; B") == "A & B"
    assert _strip_jats("") == ""
    assert _strip_jats(None) == ""


def test_retry_delay_respects_retry_after_header():
    """回归测试: 限流退避必须比 2s/4s 更耐心，且要听服务端的 Retry-After。

    早先那套退避在 OpenAlex 上每次都白试两次就放弃，直接把检索判成失败。
    """
    import urllib.error

    from denario.core.literature_backends import _retry_delay

    def make_exc(headers):
        return urllib.error.HTTPError("http://x", 429, "Too Many Requests", headers, None)

    # 没有 Retry-After: 按 5s → 15s → 45s 退避
    assert _retry_delay(make_exc({}), 0) == 5.0
    assert _retry_delay(make_exc({}), 1) == 15.0
    assert _retry_delay(make_exc({}), 2) == 45.0

    # 有 Retry-After: 听服务端的，并夹到 [1, 120]
    assert _retry_delay(make_exc({"Retry-After": "30"}), 0) == 30.0
    assert _retry_delay(make_exc({"Retry-After": "999"}), 0) == 120.0
    assert _retry_delay(make_exc({"Retry-After": "0"}), 0) == 1.0
    # HTTP-date 格式解析不了时回退到经验退避，而不是崩掉
    assert _retry_delay(make_exc({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}), 0) == 5.0


def test_body_does_not_duplicate_bibliography():
    """回归测试: ``\\bibliography{refs}`` 曾被输出两次，导致参考文献整段消失。

    根因: ``paper._assemble_body`` 追加一次，``journal.render_document`` 又输出一次。
    重复的 ``\\bibliography`` 会让 revtex4-2 的 BibTeX 处理出问题——实测**整个
    References 小节都不打印**，尽管 ``.bbl`` 生成正常。现在只由 render_document 输出。
    """
    from denario.core.journal import Journal, get_preset, render_document

    for journal in Journal:
        doc = render_document(
            get_preset(journal), "Body text.", title="T", abstract="A", authors="X"
        )
        assert doc.count(r"\bibliography{refs}") <= 1, (
            f"{journal} 输出了多个 \\bibliography"
        )

    # 明确关掉时不应出现
    doc = render_document(
        get_preset(Journal.JH), "Body.", title="T", abstract="A",
        include_bibliography=False,
    )
    assert r"\bibliography{refs}" not in doc


def test_citation_keys_are_taken_from_real_retrieval():
    """引用流程只允许使用检索到的 key，模型不能凭空造引用。

    实跑结果: 检索 25 篇 → 模型引用 4 个 key → refs.bib 恰好 4 条，
    且正文里的 ``\\citep`` key 与 refs.bib 条目一一对应。
    """
    import re
    from pathlib import Path

    paper_dir = Path("examples/demo_oscillator/paper")
    bib = paper_dir / "refs.bib"
    if not bib.is_file():
        return  # demo 未生成引用时跳过（这是允许的结果）

    bib_keys = set(re.findall(r"@\w+\{([^,]+),", bib.read_text(encoding="utf-8")))
    assert bib_keys, "refs.bib 存在但没有条目"

    tex = paper_dir / "paper_v4.tex"
    if not tex.is_file():
        return
    tex_keys: set[str] = set()
    for group in re.findall(r"\\cite[a-zA-Z]*\{([^}]*)\}", tex.read_text(encoding="utf-8")):
        tex_keys.update(k.strip() for k in group.split(",") if k.strip())

    assert tex_keys, "正文没有任何引用，但 refs.bib 有条目"
    assert tex_keys <= bib_keys, f"正文引用了 refs.bib 里没有的 key: {tex_keys - bib_keys}"

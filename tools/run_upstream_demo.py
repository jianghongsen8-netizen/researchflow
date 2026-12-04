"""用**上游官方代码**跑一遍流水线，但换成我们的模型（走自建网关）。

## 这个脚本存在的意义

`denario/`（我们自己复现的实现）与 `vendor/Denario-upstream/`（官方代码）是两套
东西。这个脚本跑的是**后者**——真正执行上游 `denario.denario.Denario` 的
langgraph 图，只是把每个阶段的模型换成我们网关上的。

要做到这一点，必须先给上游打补丁（上游没有任何 `base_url` 配置点，
详见 `tools/patch_upstream_gateway.py` 的模块文档）：

    python tools/patch_upstream_gateway.py --apply

## 与论文的对应

跑的是论文 III B~III G 的**fast** 变体（langgraph 后端）：

    get_idea    -> III B  构想生成（idea maker / idea hater 两轮交替）
    check_idea  -> III C  新颖性检索
    get_method  -> III D  研究方案
    get_results -> III E  分析（论文用 cmbagent 的 Planning & Control）
    get_paper   -> III F  论文撰写
    referee     -> III G  多模态评审

**为什么用 fast 而不是 cmbagent**：`cmbagent` 声明 `requires-python >=3.12`，
且依赖 camb / cobaya / healpy / astropy / xgboost / streamlit 等一大票宇宙学与
重型科学栈，在 Windows 上装机成本很高。上游自己把 fast 描述为
"faster but less reliable"，两者的图结构（谁调谁）是一致的，差别在规划-控制的
深度。论文 III E 的分析阶段用 cmbagent，这一点我们跑不到，**如实标注**。

## 用法

    # 最小验证：只跑构想阶段（约 1-2 分钟，花几次调用）
    .\\.python312\\python.exe tools/run_upstream_demo.py --stage idea

    # 跑到方法阶段
    .\\.python312\\python.exe tools/run_upstream_demo.py --stage method

    # 全流程（论文四版 + 评审，会比较久）
    .\\.python312\\python.exe tools/run_upstream_demo.py --stage all

    # 指定某个阶段用哪个模型
    .\\.python312\\python.exe tools/run_upstream_demo.py --stage idea --idea-model AWS-Claude-Sonnet-5.5
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM = ROOT / "vendor" / "Denario-upstream"
PY312 = ROOT / ".python312" / "python.exe"

STAGES = ["idea", "novel", "method", "results", "paper", "referee", "all"]


def banner(msg: str) -> None:
    print()
    print("=" * 74)
    print(f"  {msg}")
    print("=" * 74)


def load_env() -> None:
    """把仓库根的 .env 读进环境变量。

    上游用 `dotenv.load_dotenv()`，它从**当前工作目录**找 .env。这个脚本可能
    从任何目录被调用，所以这里显式读仓库根的 .env，保证两件事到位：
      * API key（我们的叫 ASD_API_KEY，补丁后的 key_manager 会读它）
      * DENARIO_BASE_URL（网关地址，补丁后的 gateway 会读它）
    """
    env_path = ROOT / ".env"
    if not env_path.is_file():
        print(f"  警告：找不到 {env_path}，API key 与网关地址可能读不到")
        return
    n = 0
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if k and k not in os.environ:      # 不覆盖已有的系统环境变量
            os.environ[k] = v
            n += 1
    print(f"  已从 .env 载入 {n} 个变量")


def preflight(up_root: Path) -> int:
    """跑之前的硬检查。宁可现在报错，也别跑到一半才炸。"""
    ok = True

    # 1. 必须用 3.12（上游要求 >=3.12,<3.14）
    if sys.version_info < (3, 12):
        print(f"  [失败] 当前 Python {sys.version.split()[0]}，上游要求 >=3.12")
        print(f"         请用：{PY312}")
        ok = False
    else:
        print(f"  [OK] Python {sys.version.split()[0]}")

    # 2. 上游代码在不在
    if not (up_root / "denario.py").is_file():
        print(f"  [失败] 找不到上游代码 {up_root}")
        ok = False
    else:
        print(f"  [OK] 上游代码就位（{up_root.name}）")

    # 3. 补丁打了吗
    gw = up_root / "gateway.py"
    if not gw.is_file():
        print("  [失败] 网关补丁没打——上游没有任何 base_url 配置点，不补丁就连不上我们的网关")
        print("         运行：python tools/patch_upstream_gateway.py --apply")
        ok = False
    else:
        print("  [OK] 网关补丁已打")

    # 4. 依赖
    missing = []
    for mod in ("langgraph", "langchain_openai", "langchain_core"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        print(f"  [失败] 缺依赖 {missing}")
        print(f'         运行："{PY312}" -m pip install langgraph langchain-openai')
        ok = False
    else:
        print("  [OK] langgraph / langchain 依赖齐全")

    # 5. key 与网关地址
    key = os.environ.get("DENARIO_API_KEY") or os.environ.get("ASD_API_KEY") \
        or os.environ.get("OPENAI_API_KEY")
    if not key:
        print("  [失败] 没有 API key（DENARIO_API_KEY / ASD_API_KEY / OPENAI_API_KEY 都没有）")
        ok = False
    else:
        print(f"  [OK] API key {key[:7]}…{key[-4:]}")
    print(f"  [OK] 网关 {os.environ.get('DENARIO_BASE_URL', '(内置默认)')}")

    # 6. LaTeX 引擎。上游硬调用 ["xelatex", ...] / ["bibtex", ...]，本机没有
    #    TeX Live，所以用 Python 转发器把 Tectonic 当成 xelatex。
    #
    #    注：早期曾用"生成假 xelatex.cmd 丢进 PATH"的做法（tools/install_latex_shims.py），
    #    那条路在 Windows 上**不通**——subprocess.run(shell=False) 不会执行 .cmd，
    #    CreateProcess 只认 .exe/.com。所以那个脚本连同它的 shims 目录已被删除，
    #    现在的做法是 tools/tectonic_xelatex.py（.py 转发器）。
    tec = ROOT / "tools" / "bin" / "tectonic.exe"
    fwd = ROOT / "tools" / "tectonic_xelatex.py"
    if tec.is_file() and fwd.is_file():
        print(f"  [OK] LaTeX 用 Tectonic 转发（{tec.name} + {fwd.name}）")
    else:
        print("  [警告] 找不到 Tectonic 或转发器，论文阶段会因没有 LaTeX 引擎失败")
        print('         检查：python -c "from denario.modules.paper import _latex_available; print(_latex_available())"')

    return 0 if ok else 1


def pick_models(args, pkg: str):
    """从上游的 gateway_models 取模型对象。

    Parameters
    ----------
    pkg:
        上游包的**实际包名**。vendor 原样是 ``denario``；可运行副本被复制成
        ``upstream_run/denario_runtime``，包名就变成 ``denario_runtime``。
        写死包名会在副本上 ModuleNotFoundError（第一版就是这么坏的）。
    """
    import importlib

    gm = importlib.import_module(f"{pkg}.gateway_models")
    by_name = {m.name: m for m in (gm.terra, gm.sonnet, gm.flash)}

    def choose(explicit: str | None, role: str):
        if explicit:
            if explicit not in by_name:
                raise SystemExit(
                    f"  未知模型 {explicit!r}。可用：{sorted(by_name)}"
                )
            return by_name[explicit]
        return by_name[gm.ROLE_SUGGESTIONS[role]]

    print("  各阶段用的模型：")
    out = {
        "idea": choose(args.idea_model, "llm"),
        "method": choose(args.method_model, "llm"),
        "paper": choose(args.paper_model, "llm"),
        "referee": choose(args.paper_model, "llm"),
    }
    for k, v in out.items():
        print(f"    {k:<10} {v.name}  (temp={v.temperature})")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(
        description="用上游官方代码 + 我们的模型跑流水线",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--project", "-p", default=str(ROOT / "upstream_run"),
                    help="项目目录（上游会在里面建 input_files/ 等）")
    ap.add_argument("--input", "-i", default=None,
                    help="数据描述 .md（默认用 examples/groundwater_tidal 的输入）")
    ap.add_argument("--stage", default="idea", choices=STAGES,
                    help="跑到哪个阶段为止（默认 idea，最小验证）")
    ap.add_argument("--runtime", default=None,
                    help="用可运行副本（去 cmbagent）而不是 vendor 原样。"
                         "传 tools/make_upstream_runtime.py 生成的目录，"
                         "例如 upstream_run/denario_runtime")
    ap.add_argument("--idea-model", default=None, help="构想阶段用哪个模型")
    ap.add_argument("--method-model", default=None, help="方法阶段用哪个模型")
    ap.add_argument("--paper-model", default=None, help="论文/评审阶段用哪个模型")
    ap.add_argument("--clear", action="store_true", help="清空项目目录重跑")
    args = ap.parse_args()

    banner("上游 Denario 官方代码 + 我们的模型")
    load_env()

    # 所有路径在 chdir 之前解析成绝对值。
    # 踩过的坑：下面会 os.chdir(up_root.parent)（= upstream_run/），如果 project
    # 还是相对路径 "upstream_run/probe"，叠上去就成了
    # upstream_run/upstream_run/probe，而那个父目录不存在 -> FileNotFoundError。
    project = Path(args.project)
    if not project.is_absolute():
        project = (ROOT / project).resolve()
    input_arg = Path(args.input) if args.input else \
        (ROOT / "examples" / "groundwater_tidal" / "input.md")
    input_md = input_arg if input_arg.is_absolute() else (ROOT / input_arg).resolve()

    # 选哪份上游代码：vendor 原样（需要 cmbagent），还是去 cmbagent 的副本。
    # 副本的父目录要进 sys.path，因为 import 的是 `denario_runtime` 这个包名。
    up_root = UPSTREAM
    if args.runtime:
        rt = Path(args.runtime)
        if not rt.is_absolute():
            rt = (ROOT / rt).resolve()
        if not (rt / "denario.py").is_file():
            print(f"  [失败] {rt} 里没有 denario.py")
            print("         先运行 python tools/make_upstream_runtime.py")
            return 1
        up_root = rt
        print(f"  用可运行副本：{rt}")
        print("    （cmbagent 已替换为报错替身；III E 分析阶段跑不了，详见 README）")

    print("\n  预检：")
    if preflight(up_root) != 0:
        print("\n  预检未通过，先修上面的问题。")
        return 1

    # 上游模块在 vendor 里，得手动加 import 路径。
    # **必须在 pick_models() 之前**——它要 import <pkg>.gateway_models。
    sys.path.insert(0, str(up_root.parent))
    os.chdir(up_root.parent)     # 上游内部有些相对路径假设，切过去最稳
    pkg = up_root.name           # denario 或 denario_runtime

    # **故意不把 tools/bin/shims 加进 PATH。**
    #
    # 踩过的坑：一开始把假 xelatex.cmd 放进 PATH，结果 wincompat.xelatex_argv()
    # 里的 shutil.which("xelatex") 找到了那个 .CMD，于是返回 ["xelatex"]；
    # 但上游是 subprocess.run(["xelatex"], shell=False)，而 Windows 的
    # CreateProcess 不执行 .CMD，于是 FileNotFoundError: [WinError 2]。
    # 代价是打了两个补丁才定位到。
    #
    # 现在统一走 wincompat.xelatex_argv() 的 Python 转发器，PATH 里**必须没有**
    # xelatex，which() 才会返回 None 并走转发器分支。

    models_by_stage = pick_models(args, pkg)

    _main = importlib.import_module(f"{pkg}.denario")
    _journal = importlib.import_module(f"{pkg}.paper_agents.journal")
    Denario = _main.Denario
    Journal = _journal.Journal

    banner(f"初始化项目 {project}")
    if args.clear and project.is_dir():
        import shutil

        shutil.rmtree(project)
        print("  已清空旧项目目录")
    if not project.parent.is_dir():
        project.parent.mkdir(parents=True, exist_ok=True)
    den = Denario(project_dir=str(project))
    den.set_data_description(str(input_md))
    print(f"  数据描述已写入（来自 {input_md.name}）")

    results: dict[str, float] = {}
    stop = args.stage

    # 阶段顺序。注意 novel 排第 2 位——第一版把它漏在这个列表外，
    # 于是一旦 --stage 不是 all，novel 就永远不跑。
    ORDER = ["idea", "novel", "method", "results", "paper", "referee"]

    def should_run(stage: str) -> bool:
        """累积语义：--stage method 表示"跑到 method 为止"，即 idea+novel+method。

        第一版写反了（用 order.index(stage) <= order.index(stop)），结果
        --stage method 会每次都从 idea 重跑，白花模型调用。
        """
        if stop == "all":
            return True
        return ORDER.index(stage) <= ORDER.index(stop)

    # 已经存在的产物直接复用，避免重复调用模型。
    # 上游把各阶段产物写进 input_files/，所以"文件在"就说明那阶段跑过了。
    def already_done(stage: str) -> bool:
        f = project / "input_files"
        return {
            "idea": (f / "idea.md").is_file(),
            "method": (f / "methods.md").is_file(),
            "results": (f / "results.md").is_file(),
        }.get(stage, False)

    # --- III B 构想 ------------------------------------------------------
    if should_run("idea") and already_done("idea") and not args.clear:
        print("\n  III B 已跑过（input_files/idea.md 存在），跳过。加 --clear 强制重跑。")
    elif should_run("idea"):
        banner("III B  构想生成（idea maker / idea hater 交替）")
        t0 = time.time()
        den.get_idea(mode="fast", llm=models_by_stage["idea"])
        results["idea"] = time.time() - t0
        den.show_idea()
        print(f"\n  耗时 {results['idea']:.0f}s")

    # --- III C 新颖性 ----------------------------------------------------
    if should_run("novel"):
        banner("III C  新颖性检索")
        t0 = time.time()
        try:
            # 注意 mode 只接受 'futurehouse' 或 'semantic_scholar'，不是 'fast'
            # （第一版传了 "fast"，直接 ValueError）
            den.check_idea(mode="semantic_scholar", llm=models_by_stage["idea"])
            results["novel"] = time.time() - t0
            print(f"\n  耗时 {results['novel']:.0f}s")
        except Exception as exc:  # noqa: BLE001
            print(f"  检索失败（不阻塞后续）：{type(exc).__name__}: {exc}")

    # --- III D 方法 ------------------------------------------------------
    if should_run("method") and already_done("method") and not args.clear:
        print("\n  III D 已跑过（input_files/methods.md 存在），跳过。")
    elif should_run("method"):
        banner("III D  研究方案生成")
        t0 = time.time()
        den.get_method(mode="fast", llm=models_by_stage["method"])
        results["method"] = time.time() - t0
        den.show_method()
        print(f"\n  耗时 {results['method']:.0f}s")

    # --- III E 分析 ------------------------------------------------------
    if should_run("results"):
        banner("III E  分析（上游此处用 cmbagent 的 Planning & Control）")
        print("  注意：本脚本用 fast 变体，不是论文的 cmbagent 深度规划-控制。")
        t0 = time.time()
        try:
            den.get_results()
            results["results"] = time.time() - t0
            print(f"\n  耗时 {results['results']:.0f}s")
        except Exception as exc:  # noqa: BLE001
            print(f"  分析阶段失败：{type(exc).__name__}: {exc}")
            print("  （这一阶段是上游唯一真正执行代码的部分，失败往往是依赖缺失）")

    # --- III F 论文 ------------------------------------------------------
    if should_run("paper"):
        banner("III F  论文撰写（产出多版 .tex + PDF）")
        t0 = time.time()
        # add_citations=False 是**上游自带的开关**，因为它的引用功能依赖
        # Perplexity 专有的 `search_domain_filter` 与 `citations` 字段：
        #   paper_agents/literature.py  perplexity() -> perplexity_response["citations"]
        # 我们的 OpenAI 兼容网关（以及任何非 Perplexity 端点）都没有这两样，
        # 开着会在 citations_node 里 KeyError: 'choices' 中断整个论文阶段。
        # 走上游自己提供的降级路径，而不是绕过去。
        den.get_paper(journal=Journal.NONE, llm=models_by_stage["paper"],
                      add_citations=False)
        results["paper"] = time.time() - t0
        print(f"\n  耗时 {results['paper']:.0f}s")

    # --- III G 评审 ------------------------------------------------------
    if should_run("referee"):
        banner("III G  多模态评审")
        t0 = time.time()
        try:
            den.referee(llm=models_by_stage["referee"], verbose=False)
            results["referee"] = time.time() - t0
            print(f"\n  耗时 {results['referee']:.0f}s")
        except Exception as exc:  # noqa: BLE001
            print(f"  评审失败：{type(exc).__name__}: {exc}")

    banner("完成")
    for k, v in results.items():
        print(f"  {k:<10} {v:>7.1f}s")
    print(f"\n  产物目录：{project}")
    if project.is_dir():
        for p in sorted(project.rglob("*")):
            if p.is_file() and p.suffix in (".md", ".tex", ".pdf", ".png"):
                print(f"    {p.relative_to(project)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

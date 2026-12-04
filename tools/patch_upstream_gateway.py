"""让上游 Denario 官方代码跑在我们的 OpenAI 兼容网关上。

## 为什么需要打补丁

上游代码把它支持的每个模型都写死成了"官方厂商"，换成自建网关时处处不通。
三处硬约束（都有实证）：

1. **`reader.py` 按模型名分支选客户端，且全都不传 `base_url`**
   （`paper_agents/reader.py` 与 `langgraph_agents/reader.py`，两处重复）

       if 'gemini' in model:   ChatGoogleGenerativeAI(... google_api_key=...)
       elif 'gpt'/'o3':        ChatOpenAI(... openai_api_key=...)   # 打 api.openai.com
       elif 'claude':          ChatAnthropic(... anthropic_api_key=...)

   全仓库**零处** `base_url` 配置点。于是：
   * 我们的模型名 `AWS-GPT-5.6-Terra` 三个分支都不命中（上游是小写 `'gpt'` 匹配，
     我们的名字里是大写 `GPT`），`state['llm']['llm']` 根本不会被赋值；
   * 就算命中，也会打到 `api.openai.com`，而不是我们的网关。

2. **`key_manager.py` 只认厂商官方环境变量名**（`OPENAI_API_KEY` 等），
   而我们的 key 叫 `ASD_API_KEY` / `DENARIO_API_KEY`，读不到 → 客户端以
   `api_key=None` 构造，要到第一次调用才炸。

3. **模型表 `llm.py::models` 是硬编码的 14 个官方模型**，而 `denario.py` 里
   十几处函数默认值（如 `models["gpt-4o"]`）在**定义时**就求值了。

## 改动清单（5 个文件，其中 2 个是新增）

| 文件 | 改动 |
|---|---|
| `denario/gateway.py` | **新增** —— 统一走 ChatOpenAI + base_url |
| `denario/gateway_models.py` | **新增** —— 注册我们的 3 个模型 |
| `denario/paper_agents/reader.py` | if/elif 链 → 一行 `build_chat_model(...)` |
| `denario/langgraph_agents/reader.py` | 同上（两处重复代码） |
| `denario/key_manager.py` | `OPENAI` 也读 `DENARIO_API_KEY` / `ASD_API_KEY` |
| `denario/llm.py` | 末尾 `models.update(GATEWAY_MODELS)` |

**刻意不改 `denario.py`**：那里十几处硬编码默认值，逐个改会让补丁膨胀且易漏。
上游的模型本来就是函数参数，显式传参即可覆盖，而且能按角色分别指定——
这正是论文 II A 说的"不同任务用不同模型"。见 `gateway_models.ROLE_SUGGESTIONS`。

## 为什么补丁要可重复执行

`vendor/Denario-upstream/` 被 `.gitignore` 排除了（上游代码是下载来的，不进主库）。
所以**手改 vendor 里的文件不会有任何版本记录，重下一次就全丢**。补丁必须能
随时重新施加，且是幂等的。

## 用法

    python tools/patch_upstream_gateway.py --apply     # 打补丁（幂等）
    python tools/patch_upstream_gateway.py --revert    # 还原成上游原样
    python tools/patch_upstream_gateway.py --check     # 查看当前状态

模板文件在 `tools/upstream_templates/`，要改生成的代码就改那里。
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UP = ROOT / "vendor" / "Denario-upstream" / "denario"
TEMPLATES = Path(__file__).resolve().parent / "upstream_templates"

#: 打进上游文件的标记，用于幂等检测与精确还原
MARK = "[gateway-patch]"

#: 上游原文件备份后缀
BAK = ".upstream-orig"


# ---------------------------------------------------------------------------
# 要写进上游的代码片段
# ---------------------------------------------------------------------------

#: 替换 reader.py 里 if/elif 链的新代码。
#:
#: 两个 reader.py 都在 `denario/` 包下的子包里，所以到 `denario/gateway.py`
#: 的相对导入都是 `from ..gateway`（上两级）。
READER_NEW = """    # [gateway-patch] 上游代码按模型名分支选厂商客户端且不传 base_url，
    # 于是自建网关既选不中分支、也会打到 api.openai.com。改成统一走网关。
    # 原代码保存于 __BAK__
    from ..gateway import build_chat_model as _build_gateway_model

    state['llm']['llm'] = _build_gateway_model(
        state['llm']['model'],
        temperature=state['llm']['temperature'],
    )
"""

#: 要替换的上游原代码。两个文件的空白不同，分别给出（末尾空行数量也不同）。
READER_OLD_PAPER = """    if 'gemini' in state['llm']['model']:
        state['llm']['llm'] = ChatGoogleGenerativeAI(model=state['llm']['model'],
                                                temperature=state['llm']['temperature'],
                                                google_api_key=state["keys"].GEMINI)

    elif any(key in state['llm']['model'] for key in ['gpt', 'o3']):
        state['llm']['llm'] = ChatOpenAI(model=state['llm']['model'],
                                         temperature=state['llm']['temperature'],
                                         openai_api_key=state["keys"].OPENAI)
                    
    elif 'claude' in state['llm']['model']  or 'anthropic' in state['llm']['model'] :
        state['llm']['llm'] = ChatAnthropic(model=state['llm']['model'],
                                            temperature=state['llm']['temperature'],
                                            anthropic_api_key=state["keys"].ANTHROPIC)
"""

# langgraph_agents/reader.py 的同一段（内容逐字相同，保留独立常量以便将来上游
# 只改一处时能分别适配）
READER_OLD_LG = READER_OLD_PAPER

#: key_manager.py 里要被替换的那一行
KEY_OLD = '        self.OPENAI           = os.getenv("OPENAI_API_KEY")'

KEY_NEW = """        # [gateway-patch] 上游只认厂商官方变量名。补上我们自己的，否则网关 key
        # （写在 ASD_API_KEY / DENARIO_API_KEY 里）读不到，客户端会以
        # api_key=None 构造，然后在第一次调用时才炸——很难查。
        self.OPENAI           = (os.getenv("OPENAI_API_KEY")
                                 or os.getenv("DENARIO_API_KEY")
                                 or os.getenv("ASD_API_KEY"))"""

#: 追加到 llm.py 末尾的注册代码
LLM_APPEND = '''

# [gateway-patch] 把本网关可用的模型注册进同一个 models 表。
# 这样调用方可以直接 models["AWS-GPT-5.6-Terra"]，不必自己构造 LLM 对象。
# 上游 denario.py 里那些 models["gpt-4o"] 之类的默认值不受影响，照旧指向官方模型
# ——要换模型请显式传参，理由见 gateway_models.py 的模块文档。
try:
    from .gateway_models import GATEWAY_MODELS

    models.update(GATEWAY_MODELS)
except Exception:  # noqa: BLE001
    # gateway_models 依赖 .llm，极端情况下循环导入会失败。这是可接受的降级：
    # 上游本身仍然可用，只是多出来的模型名查不到。
    pass
'''

#: 要安装的新增文件：模板名 -> 上游目标名
NEW_FILES = {
    "gateway.py": "gateway.py",
    "gateway_models.py": "gateway_models.py",
    "wincompat.py": "wincompat.py",
}

# ---------------------------------------------------------------------------
# Windows 兼容补丁（详见 tools/upstream_templates/wincompat.py）
# ---------------------------------------------------------------------------

#: 在 reader.py 顶部插入的导入。
#: 注意是 `..`：reader.py 在 paper_agents/ 子包里，而 wincompat.py 在包根。
#: 第一版写成 `from .wincompat`，实测 ModuleNotFoundError:
#: No module named 'denario_runtime.paper_agents.wincompat'。
WIN_IMPORT = (
    "from ..wincompat import safe_symlink_dir, copy_file"
    "  # [gateway-patch] Windows 兼容\n"
)

WIN_SYMLINK_OLD = """        link_dst.symlink_to(link_src, target_is_directory=True)"""

WIN_SYMLINK_NEW = """        # [gateway-patch] Windows 上 symlink_to 需要特权，普通用户直接抛
        # OSError WinError 1314。safe_symlink_dir 会退化成 junction 或复制。
        safe_symlink_dir(link_src, link_dst)"""

WIN_CP_PAIRS = [
    (
        """            os.system(f"cp {LaTeX_DIR}/{f} {state['files']['Paper_folder']}")""",
        """            copy_file(f"{LaTeX_DIR}/{f}", f"{state['files']['Paper_folder']}/{f}")"""
        """  # [gateway-patch] cp 在 Windows 上不存在""",
    ),
    (
        """            os.system(f"cp {LaTeX_DIR}/{f} {state['files']['Temp']}")""",
        """            copy_file(f"{LaTeX_DIR}/{f}", f"{state['files']['Temp']}/{f}")"""
        """  # [gateway-patch] cp 在 Windows 上不存在""",
    ),
]

#: latex.py 里的 LaTeX 引擎调用点。
#:
#: 关键点：**不能靠给 PATH 放一个 `xelatex.cmd` 解决**。Windows 的 CreateProcess
#: 只认 .exe/.com，而上游是 `subprocess.run(["xelatex", ...], shell=False)`，
#: 实测照样 FileNotFoundError。所以改成 `[sys.executable, <转发器>, <tectonic>]`。
LATEX_CALL_PAIRS = [
    (
        """        result = subprocess.run(["xelatex", doc_name], cwd=doc_folder,
                                input="\\n", capture_output=True, text=True)""",
        """        # [gateway-patch] Tectonic 转发 + 失败日志。
        # 这里显式打日志而不是交给上游：上游失败时只打印一个 ❌，把原因写进它自己的
        # LaTeX_log，排查时那串 ❌ 不带任何线索。而 Tectonic 的失败原因（缺宏包、
        # 哪一行出错）只在 stderr 里，必须自己捞出来。
        try:
            result = subprocess.run([*xelatex_argv(), doc_name], cwd=doc_folder,
                                    input="\\n", capture_output=True, text=True,
                                    env=xelatex_env())
        except OSError as _e:
            _log_spawn_failure(_e, doc_folder, doc_name)
            return False
        if result.returncode != 0:
            _log_latex_failure(result, doc_folder, doc_name)""",
    ),
    (
        """        return subprocess.run(["xelatex", "-interaction=nonstopmode", "-file-line-error", paper_name],
                              cwd=state['files']['Paper_folder'],
                              input="\\n", capture_output=True,
                              text=True, check=True)""",
        """        return subprocess.run(  # [gateway-patch] Tectonic 转发
            [*xelatex_argv(), "-interaction=nonstopmode", "-file-line-error", paper_name],
            cwd=state['files']['Paper_folder'],
            input="\\n", capture_output=True,
            text=True, check=True, env=xelatex_env())""",
    ),
]

#: bibtex 调用点 -> 空操作
LATEX_BIB_PAIRS = [
    (
        """        result = subprocess.run(["bibtex", doc_stem], cwd=doc_folder,
                                capture_output=True, text=True)""",
        """        result = bibtex_noop()  # [gateway-patch] Tectonic 内置处理文献""",
    ),
    (
        """        subprocess.run(["bibtex", paper_stem],
                       cwd=state['files']['Paper_folder'],
                       capture_output=True, text=True)""",
        """        bibtex_noop()  # [gateway-patch] Tectonic 内置处理文献""",
    ),
]

#: 在 latex.py 顶部插入的导入。
#: 写成**单行**是有意的：之前写成带续行的多行形式，结果补丁脚本里的字符串常量与
#: 文件里的实际缩进对不上，revert 时永远匹配不成功，留下一个没被清掉的 import。
#: 单行没有缩进歧义。（latex.py 里没有名为 sys 的变量，加 import sys 是安全的。）
LATEX_IMPORT = (
    "import sys  # [gateway-patch]\n"
    "from ..wincompat import (_log_latex_failure, _log_spawn_failure,"
    " bibtex_noop, xelatex_argv, xelatex_env)  # [gateway-patch] LaTeX 引擎转发\n"
)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def backup_once(p: Path) -> Path:
    """第一次打补丁前把上游原文件存一份；之后不覆盖（否则备份会变成"已打补丁版"）。"""
    bak = p.with_name(p.name + BAK)
    if not bak.is_file():
        shutil.copy2(p, bak)
    return bak


def install_new_file(tpl_name: str, dst: Path) -> bool:
    """从模板安装一个新文件。已存在返回 False（幂等）。"""
    tpl = TEMPLATES / tpl_name
    if not tpl.is_file():
        raise SystemExit(f"  找不到模板 {tpl}——tools/upstream_templates/ 不完整")
    if dst.is_file() and dst.read_text(encoding="utf-8") == tpl.read_text(encoding="utf-8"):
        return False
    shutil.copy2(tpl, dst)
    return True


# ---------------------------------------------------------------------------
# apply
# ---------------------------------------------------------------------------


def apply() -> int:
    if not UP.is_dir():
        print(f"  找不到上游目录：{UP}")
        print("  先确认 vendor/Denario-upstream/ 已就位")
        return 1

    changed: list[str] = []
    skipped: list[str] = []
    problems: list[str] = []

    # --- 1. 安装两个新增文件 ---------------------------------------------
    for tpl_name, dst_name in NEW_FILES.items():
        dst = UP / dst_name
        existed = dst.is_file()
        if install_new_file(tpl_name, dst):
            changed.append(f"{'覆盖' if existed else '新增'} denario/{dst_name}")
        else:
            skipped.append(f"denario/{dst_name} 已是最新")

    # --- 2. 两个 reader.py 的客户端构造 ----------------------------------
    for rel, old in [("paper_agents/reader.py", READER_OLD_PAPER),
                     ("langgraph_agents/reader.py", READER_OLD_LG)]:
        p = UP / rel
        if not p.is_file():
            problems.append(f"找不到 {rel}")
            continue
        t = p.read_text(encoding="utf-8")
        if MARK in t:
            skipped.append(f"{rel} 已打过补丁")
            continue
        if old not in t:
            problems.append(
                f"{rel} 里找不到预期的原代码块 —— 上游版本可能变了，"
                f"需要人工核对后更新本脚本的 READER_OLD_* 常量"
            )
            continue
        bak = backup_once(p)
        t = t.replace(old, READER_NEW.replace("__BAK__", bak.name), 1)
        p.write_text(t, encoding="utf-8")
        changed.append(f"{rel}：客户端构造改为走网关")

    # --- 3. key_manager.py 支持我们的环境变量名 ---------------------------
    km = UP / "key_manager.py"
    if not km.is_file():
        problems.append("找不到 key_manager.py")
    else:
        t = km.read_text(encoding="utf-8")
        if MARK in t:
            skipped.append("key_manager.py 已打过补丁")
        elif KEY_OLD not in t:
            problems.append("key_manager.py 里找不到 OPENAI 那一行，需人工核对")
        else:
            backup_once(km)
            km.write_text(t.replace(KEY_OLD, KEY_NEW, 1), encoding="utf-8")
            changed.append("key_manager.py：OPENAI 也读 DENARIO_API_KEY / ASD_API_KEY")

    # --- 4. 把模型注册进上游模型表 ----------------------------------------
    lm = UP / "llm.py"
    if not lm.is_file():
        problems.append("找不到 llm.py")
    else:
        t = lm.read_text(encoding="utf-8")
        if MARK in t:
            skipped.append("llm.py 已打过补丁")
        elif "models : Dict[str, LLM]" not in t:
            problems.append("llm.py 里找不到 models 表，需人工核对")
        else:
            backup_once(lm)
            lm.write_text(t.rstrip("\n") + "\n" + LLM_APPEND, encoding="utf-8")
            changed.append("llm.py：注册网关模型到 models 表")

    # --- 5. Windows 兼容：符号链接特权 + os.system("cp") -------------------
    # 上游这两处在 Windows 上要么抛异常要么静默失败，详见 wincompat.py 文档。
    pr = UP / "paper_agents" / "reader.py"
    if not pr.is_file():
        problems.append("找不到 paper_agents/reader.py")
    else:
        t = pr.read_text(encoding="utf-8")
        did: list[str] = []

        if WIN_SYMLINK_OLD in t:
            t = t.replace(WIN_SYMLINK_OLD, WIN_SYMLINK_NEW, 1)
            did.append("symlink_to → safe_symlink_dir")
        elif "safe_symlink_dir" not in t:
            problems.append("paper_agents/reader.py 里找不到 symlink_to 那一行，需人工核对")

        for old_cp, new_cp in WIN_CP_PAIRS:
            if old_cp in t:
                t = t.replace(old_cp, new_cp, 1)
                did.append("os.system(cp) → copy_file")

        if did:
            if WIN_IMPORT not in t:
                t = WIN_IMPORT + t
            pr.write_text(t, encoding="utf-8")
            changed.append("paper_agents/reader.py：Windows 兼容（" + "、".join(did) + "）")
        else:
            skipped.append("paper_agents/reader.py 的 Windows 兼容已就位")

    # --- 6. LaTeX 引擎调用点：xelatex/bibtex → Tectonic --------------------
    lx = UP / "paper_agents" / "latex.py"
    if not lx.is_file():
        problems.append("找不到 paper_agents/latex.py")
    else:
        t = lx.read_text(encoding="utf-8")
        did = []

        for old_call, new_call in LATEX_CALL_PAIRS:
            if old_call in t:
                t = t.replace(old_call, new_call, 1)
                did.append("xelatex → Tectonic")
        for old_call, new_call in LATEX_BIB_PAIRS:
            if old_call in t:
                t = t.replace(old_call, new_call, 1)
                did.append("bibtex → 空操作")

        if did:
            if LATEX_IMPORT not in t:
                t = LATEX_IMPORT + t
            backup_once(lx)
            lx.write_text(t, encoding="utf-8")
            changed.append("paper_agents/latex.py：LaTeX 引擎（" + "、".join(did) + "）")
        elif "xelatex_argv" in t:
            skipped.append("paper_agents/latex.py 的引擎转发已就位")
        else:
            problems.append(
                "paper_agents/latex.py 里找不到 xelatex/bibtex 调用点，需人工核对"
            )

    # --- 报告 -------------------------------------------------------------
    print("上游网关补丁")
    print("=" * 68)
    for c in changed:
        print(f"  [改]   {c}")
    for s in skipped:
        print(f"  [保持] {s}")
    for pb in problems:
        print(f"  [问题] {pb}")
    print()
    if problems:
        print(f"  有 {len(problems)} 处问题，补丁未完全施加。")
        return 1
    if not changed:
        print("  无需改动——补丁已经是最新状态。")
    else:
        print(f"  完成，共改动 {len(changed)} 处。")
    print("\n  下一步：确认环境后跑 tools/run_upstream_demo.py")
    return 0


# ---------------------------------------------------------------------------
# revert / check
# ---------------------------------------------------------------------------


def revert() -> int:
    if not UP.is_dir():
        print(f"  找不到上游目录：{UP}")
        return 1
    n = 0
    for bak in sorted(UP.rglob("*" + BAK)):
        orig = bak.with_name(bak.name[: -len(BAK)])
        shutil.copy2(bak, orig)
        bak.unlink()
        print(f"  [还原] {orig.relative_to(UP)}")
        n += 1
    for dst_name in NEW_FILES.values():
        p = UP / dst_name
        if p.is_file():
            p.unlink()
            print(f"  [删除] {p.relative_to(UP)}")
            n += 1
    if not n:
        print("  没有发现补丁痕迹——本来就没打过。")
    else:
        print(f"\n  已还原 {n} 处，上游代码回到原样。")
    return 0


def check() -> int:
    print("上游网关补丁状态")
    print("=" * 68)
    if not UP.is_dir():
        print(f"  找不到上游目录：{UP}")
        return 1

    for rel in ["gateway.py", "gateway_models.py", "llm.py", "key_manager.py",
                "paper_agents/reader.py", "langgraph_agents/reader.py"]:
        p = UP / rel
        if not p.is_file():
            state = "**缺失**"
        elif rel in NEW_FILES.values():
            tpl_ok = install_new_file(rel, p)  # 顺带比对模板差异
            state = "与模板一致" if not tpl_ok else "**与模板不一致（重跑 --apply）**"
        else:
            state = "已打补丁" if MARK in p.read_text(encoding="utf-8") else "上游原样"
        print(f"  {rel:<32} {state}")

    baks = sorted(UP.rglob("*" + BAK))
    print(f"\n  备份文件 {len(baks)} 个"
          + (f"：{[b.name for b in baks]}" if baks else "（没有备份 = 没打过补丁）"))
    print(f"  模板目录 {TEMPLATES}" + ("（存在）" if TEMPLATES.is_dir() else "（**缺失**）"))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(
        description="让上游 Denario 跑在自建 OpenAI 兼容网关上",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="三个动作都幂等，可以反复执行。",
    )
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--apply", action="store_true", help="打补丁（幂等）")
    g.add_argument("--revert", action="store_true", help="还原成上游原样")
    g.add_argument("--check", action="store_true", help="查看当前状态")
    args = ap.parse_args()
    if args.apply:
        return apply()
    if args.revert:
        return revert()
    return check()


if __name__ == "__main__":
    raise SystemExit(main())

"""给 cmbagent 注入 base_url 支持，让它能走我们的 OpenAI 兼容网关。

## 为什么必须打这个补丁

cmbagent 和上游 denario 有**同一个毛病**：客户端全写死成官方端点。它的
`utils.py::get_model_config()` 返回：

    {"model": ..., "api_key": ..., "api_type": ...}

**没有 `base_url`**。于是 autogen 会用 OpenAI SDK 的默认端点
`https://api.openai.com/v1`，拿我们的网关密钥去请求，必然是 401。

`api_type` 分四档（`o3` → openai，`gemini` → google，`claude` → anthropic，
其余 → openai）。我们的模型名 `AWS-GPT-5.6-Terra` / `DeepSeek-V4-Flash-0731`
会落到最后的 else，拿 `api_type="openai"` 加 `api_keys["OPENAI"]`——
方向是对的，只是缺 base_url。

## 好消息：autogen 这一侧本来就支持

不需要改 autogen。实测它的 `LLMConfigEntry` **有 `base_url` 字段**
（`autogen/llm_config.py:294`），而且 `base_url` 在
`autogen/oai/client.py` 的 `OPENAI_FALLBACK_KWARGS` 白名单里，会被透传给
`OpenAI(base_url=...)`。所以只要把值填进那个 dict，整条链就通了。

（`LLMConfigEntry` 的 `model_config` 是 `extra="forbid"`，所以注入的键必须是
它真的声明过的字段——`base_url` 是，安全。）

## 打在哪、为什么

只改一个函数：`cmbagent/utils.py::get_model_config()`。它是**所有**模型配置的
唯一出口——`cmbagent.py` 里 12 处调用（158、257、260、775、1029-1030、
1109-1113……）都走它，而且 `restart` 路径也会重新调用。所以打在这里，
不存在漏网的分支。

## 环境变量

* `DENARIO_LLM_BASE_URL` —— 网关地址。设了才生效。
* `DENARIO_LLM_TEMPERATURE` —— 可选，给模型加 temperature。

没设 `DENARIO_LLM_BASE_URL` 时函数行为与原版**逐字一致**，所以这个补丁是
纯增量的，不影响用官方密钥的场景。

## 用法

    python tools/patch_cmbagent_gateway.py --apply
    python tools/patch_cmbagent_gateway.py --check
    python tools/patch_cmbagent_gateway.py --revert
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 补丁目标。cmbagent 装在专用 venv 里，所以先从 venv 找；
#: 找不到再退回解释器自己的 site-packages（谁跑这个脚本就用谁的）。
def _target() -> Path:
    for cand in (
        ROOT / ".venv-upstream" / "Lib" / "site-packages" / "cmbagent" / "utils.py",
        Path(sys.prefix) / "Lib" / "site-packages" / "cmbagent" / "utils.py",
    ):
        if cand.is_file():
            return cand
    # 让调用方看到我们找了哪里，而不是抛一句无信息量的 FileNotFoundError
    raise SystemExit(
        "找不到 cmbagent/utils.py。先确认 cmbagent 已装进 .venv-upstream：\n"
        "  .venv-upstream\\Scripts\\python.exe -m pip install --no-deps cmbagent"
    )


MARK = "  # [gateway-patch]"

#: 第二个补丁的标记，和上面分开，这样两个补丁各自可以独立判断是否已打
MARK_MODELS = "# [gateway-patch-models]"

#: 原始的三处模型默认值赋值。逐字取自 cmbagent 0.0.1.post63。
ORIG_MODEL_DEFAULTS = """default_llm_model = 'gpt-4.1-2025-04-14'
# default_llm_model = 'gpt-4o-mini'
# default_llm_model = "gemini-2.0-flash"
default_formatter_model = 'o3-mini-2025-01-31'"""

#: 改后：同样的三行，但值从环境变量取。
#:
#: 为什么要改**这两个变量本身**而不只是替换 agent 表：它们在别处也被直接引用
#: （`default_agents_llm_model` 里的 'summarizer'，以及 L257 的
#: `default_llm_config_list = [get_model_config(default_llm_model, ...)]`）。
#: 只改表会漏掉 `default_llm_config_list`，而它正是 `CMBAgent.solve()`
#: 没显式传模型时用的那份配置——也就是我们踩到的那个坑。
MODEL_DEFAULTS_NEW = f"""# [gateway-patch-models] Model defaults made overridable.
#
# Why: cmbagent hardcodes OpenAI model names (gpt-4.1-2025-04-14,
# o3-mini-2025-01-31). Code paths that do NOT pass a model explicitly fall back
# to these, and send the request to the gateway asking for a model it does not
# serve, which fails with "model not found". Observed on
# cmbagent.get_keywords() -> get_keywords_from_string() -> CMBAgent(...), where
# no model is passed at all.
#
# When DENARIO_LLM_MODEL_FORMATTER is unset, the values are unchanged.
default_llm_model = os.environ.get("DENARIO_LLM_MODEL_LLM", "").strip() or 'gpt-4.1-2025-04-14'  {MARK_MODELS}
# default_llm_model = 'gpt-4o-mini'
# default_llm_model = "gemini-2.0-flash"
default_formatter_model = os.environ.get("DENARIO_LLM_MODEL_FORMATTER", "").strip() or 'o3-mini-2025-01-31'  {MARK_MODELS}"""


def _patch_model_defaults(p: Path, text: str) -> tuple[str, bool]:
    """把默认模型改成可被环境变量覆盖。返回 (新文本, 是否有改动)。"""
    changed = False

    # 1) 两个模块级默认变量
    if MARK_MODELS not in text:
        if ORIG_MODEL_DEFAULTS not in text:
            raise SystemExit(
                f"** 在 {p} 里找不到原版模型默认值三行，无法替换。\n"
                "   上游可能改过这段。请人工比对后再打补丁。"
            )
        text = text.replace(ORIG_MODEL_DEFAULTS, MODEL_DEFAULTS_NEW, 1)
        changed = True

    # 2) default_agents_llm_model 的每个 agent 都套一层环境覆盖。
    #    用 ast 定位字典的字面量终点（也就是收尾的那个 } ），比数括号可靠：
    #    表里有嵌套的 {} 和字符串，手写匹配很容易切错位置。
    if f"{MARK_MODELS} agent override" not in text:
        import ast

        tree = ast.parse(text)
        end_lineno = None
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "default_agents_llm_model"
                for t in node.targets
            ):
                end_lineno = node.end_lineno
                break
        if end_lineno is None:
            raise SystemExit(f"** 在 {p} 里找不到 default_agents_llm_model 的赋值")

        lines = text.splitlines(keepends=True)
        indent = " " * (
            len(lines[end_lineno - 1]) - len(lines[end_lineno - 1].lstrip())
        )
        inject = (
            f"\n{indent}# {MARK_MODELS} agent override\n"
            f"{indent}# Every agent takes the gateway model when one is configured. The\n"
            f"{indent}# table above stores literal OpenAI names, and agents that are\n"
            f"{indent}# constructed without an explicit model would otherwise request a model\n"
            f"{indent}# the gateway does not serve.\n"
            f"{indent}_gw_model = os.environ.get(\"DENARIO_LLM_MODEL_LLM\", \"\").strip()\n"
            f"{indent}_gw_fmt = os.environ.get(\"DENARIO_LLM_MODEL_FORMATTER\", \"\").strip()\n"
            f"{indent}if _gw_model or _gw_fmt:\n"
            f"{indent}    for _a in list(default_agents_llm_model):\n"
            f"{indent}        _m = default_agents_llm_model[_a]\n"
            f"{indent}        _use_fmt = (_gw_fmt and _m in (default_formatter_model, 'o3-mini-2025-01-31'))\n"
            f"{indent}        default_agents_llm_model[_a] = (\n"
            f"{indent}            _gw_fmt if _use_fmt else (_gw_model or _m)\n"
            f"{indent}        )\n"
        )
        text = "".join(lines[:end_lineno]) + inject + "".join(lines[end_lineno:])
        changed = True

    return text, changed


#: cmbagent.py L199 的 work_dir 类型容错。
#:
#: 上游这里是 `work_dir.resolve()`，但 `work_dir` 的文档字符串（L146）写的是
#: `(str)`。实测传 str 会炸：
#:
#:     AttributeError: 'str' object has no attribute 'resolve'
#:
#: 而 `planning_and_control_context_carryover` 之类的入口内部传的是
#: `Path(work_dir).expanduser().resolve()`（L1030），所以走那些入口不会暴露这个
#: 问题——只有直接构造 CMBAgent 才踩得到。既然文档承诺 str 可用，这里就让它
#: 对两种类型都对。
ORIG_WORKDIR_RESOLVE = "            if not work_dir_default.resolve() in work_dir.resolve().parents:"

WORKDIR_RESOLVE_NEW = f"""            # {MARK_MODELS} accept both str and Path: the docstring promises str
            # (cmbagent.py L146) but this line calls .resolve() unconditionally.
            _wd = work_dir if hasattr(work_dir, "resolve") else Path(os.path.expanduser(str(work_dir)))
            if not work_dir_default.resolve() in _wd.resolve().parents:"""


def _patch_workdir_type(cp: Path) -> bool:
    """让 CMBAgent.__init__ 同时接受 str 与 Path 的 work_dir。返回是否有改动。"""
    t = cp.read_text(encoding="utf-8")
    if MARK_MODELS in t and "_wd = work_dir if hasattr" in t:
        return False
    if ORIG_WORKDIR_RESOLVE not in t:
        print("  [补丁3] cmbagent.py 里没找到 work_dir.resolve() 那行（上游可能改了），跳过")
        return False
    if not cp.with_name(cp.name + ".cmbagent-orig").is_file():
        _backup(cp)
    cp.write_text(t.replace(ORIG_WORKDIR_RESOLVE, WORKDIR_RESOLVE_NEW, 1), encoding="utf-8")
    print("  [补丁3/3 work_dir 类型] 已注入：cmbagent.py")
    return True


#: cmbagent.py 里两个函数参数的默认模型。它们不带环境变量时行为不变。
#:
#: 注意缩进是**9 个空格**，不是 8。这是上游的原始排版（函数参数续行对齐到
#: `work_dir` 后面），我第一版按 8 个空格写，替换直接失配、静默跳过。
#: 所以替换锚点必须逐字复制，不能凭"看起来对齐了"去写。
ORIG_CMB_MODELS = """         engineer_model = 'gpt-4o-2024-11-20',
         researcher_model = 'gpt-4o-2024-11-20',"""

CMB_MODELS_NEW = f"""         engineer_model = os.environ.get("DENARIO_LLM_MODEL_LLM", "").strip() or 'gpt-4o-2024-11-20',  {MARK_MODELS}
         researcher_model = os.environ.get("DENARIO_LLM_MODEL_LLM", "").strip() or 'gpt-4o-2024-11-20',  {MARK_MODELS}"""

#: 原版函数体。逐字取自 cmbagent 0.0.1.post63 的 utils.py，用作替换锚点。
#: 一旦上游改了这段，替换会失配——这是**故意的**，因为静默不匹配比报错更危险。
ORIG = '''def get_model_config(model, api_keys):
    config = {
        "model": model,
        "api_key": None,
        "api_type": None
    }
    
    if 'o3' in model:
        config.update({
            "reasoning_effort": "medium",
            "api_key": api_keys["OPENAI"],
            "api_type": "openai"
        })
    elif "gemini" in model:
        config.update({
            "api_key": api_keys["GEMINI"],
            "api_type": "google"
        })
    elif "claude" in model:
        config.update({
            "api_key": api_keys["ANTHROPIC"],
            "api_type": "anthropic"
        })
    else:
        config.update({
            "api_key": api_keys["OPENAI"],
            "api_type": "openai"
        })
    return config'''

#: 打完补丁后的版本。
#:
#: 三处刻意的设计，都是为了**没设环境变量时行为与原版一致**：
#:   1. base_url 只在 DENARIO_LLM_BASE_URL 非空时才写入
#:   2. 只有 model 是真正的官方名（gemini/claude）才保持原 api_type；其他一律
#:      走 openai 兼容路径。原来的 else 分支本来就落到 openai，这里只是把
#:      gemini/claude 也纳入，因为我们网关上没有它们，落到 google/anthropic
#:      分支会去请求 googleapis 并以 401 结束——报错点离真因很远
#:   3. GEMINI / ANTHROPIC 键做 .get() 兜底，避免 api_keys 里没这两个键时
#:      KeyError（我们的密钥管理器只认 OPENAI 那一个变量名）
PATCHED = '''def get_model_config(model, api_keys):
    """Return the LLM config dict for `model`.

    [gateway-patch] This version is patched by tools/patch_cmbagent_gateway.py to
    support an OpenAI-compatible gateway. When DENARIO_LLM_BASE_URL is unset the
    returned dict is identical to the original implementation.
    """
    config = {
        "model": model,
        "api_key": None,
        "api_type": None
    }

    import os as _os  # [gateway-patch]

    # [gateway-patch] The gateway address, when one is configured.
    _gateway = _os.environ.get("DENARIO_LLM_BASE_URL", "").strip() or None

    # [gateway-patch] Only genuine provider model names keep their original
    # api_type. Everything else (including this project's gateway model names)
    # uses the OpenAI-compatible path, because the gateway exposes no
    # Google/Anthropic endpoints.
    _is_gemini = "gemini" in model
    _is_claude = "claude" in model and not _gateway

    if 'o3' in model:
        config.update({
            "reasoning_effort": "medium",
            "api_key": api_keys["OPENAI"],
            "api_type": "openai"
        })
    elif _is_gemini:
        config.update({
            "api_key": (_gateway and api_keys.get("GEMINI")) or api_keys.get("GEMINI"),
            "api_type": "google"
        })
    elif _is_claude:
        config.update({
            "api_key": api_keys.get("ANTHROPIC"),
            "api_type": "anthropic"
        })
    else:
        config.update({
            "api_key": api_keys.get("OPENAI"),
            "api_type": "openai"
        })

    # [gateway-patch] Inject the gateway. autogen's LLMConfigEntry declares a
    # `base_url` field and OpenAILLMConfigEntry forwards it to OpenAI(base_url=),
    # so this one key is all that is needed for providers to reach the gateway.
    if _gateway:
        config["base_url"] = _gateway
        _temp = _os.environ.get("DENARIO_LLM_TEMPERATURE", "").strip()
        if _temp:
            try:
                config["temperature"] = float(_temp)
            except ValueError:
                pass

    return config'''


def _backup(p: Path) -> Path:
    bak = p.with_name(p.name + ".cmbagent-orig")
    if not bak.is_file():
        shutil.copy2(p, bak)
        print(f"  备份 {bak.name}")
    return bak


def _cmbagent_py() -> Path:
    return _target().with_name("cmbagent.py")


def apply() -> int:
    p = _target()
    t = p.read_text(encoding="utf-8")

    if MARK in t:
        print(f"  [补丁1/2 base_url] 已打过，跳过")
    elif ORIG not in t:
        print("  ** 找不到原版 get_model_config 的原文，无法替换")
        print(f"     目标 {p}")
        print("     上游可能改过这个函数。请人工比对后再打补丁——")
        print("     静默跳过比报错更危险，所以这里直接失败。")
        return 1
    else:
        _backup(p)
        t = t.replace(ORIG, PATCHED, 1)
        p.write_text(t, encoding="utf-8")
        print(f"  [补丁1/2 base_url] 已注入：{p.name}")

    # 补丁2 需要 os，utils.py 顶部本来就 import 了 os（get_api_keys_from_env 在用），
    # 但保险起见确认一下，缺了就补。
    t = p.read_text(encoding="utf-8")
    if "\nimport os\n" not in t.split("def ")[0]:
        lines = t.splitlines(keepends=True)
        for i, line in enumerate(lines):
            if line.startswith(("import ", "from ")):
                lines.insert(i, f"import os  {MARK_MODELS}\n")
                break
        t = "".join(lines)
        p.write_text(t, encoding="utf-8")
        print("  [补丁2] 补上 import os")

    t2, changed = _patch_model_defaults(p, p.read_text(encoding="utf-8"))
    if changed:
        if not p.with_name(p.name + ".cmbagent-orig").is_file():
            _backup(p)
        p.write_text(t2, encoding="utf-8")
        print("  [补丁2/2 模型默认值] 已注入：utils.py")
    else:
        print("  [补丁2/2 模型默认值] 已打过，跳过")

    # cmbagent.py 里的两个函数参数默认值
    cp = _cmbagent_py()
    ct = cp.read_text(encoding="utf-8")
    if MARK_MODELS in ct:
        print("  [补丁2/2 模型默认值] cmbagent.py 已打过，跳过")
    elif ORIG_CMB_MODELS in ct:
        _backup(cp)
        cp.write_text(ct.replace(ORIG_CMB_MODELS, CMB_MODELS_NEW, 1), encoding="utf-8")
        print("  [补丁2/2 模型默认值] 已注入：cmbagent.py")
    else:
        print("  [补丁2/2] cmbagent.py 里没找到那两个参数默认值（上游可能改了），跳过")

    # 补丁3：work_dir 类型容错
    _patch_workdir_type(cp)

    return 0


def revert() -> int:
    n = 0
    for p in (_target(), _cmbagent_py()):
        bak = p.with_name(p.name + ".cmbagent-orig")
        if bak.is_file():
            shutil.copy2(bak, p)
            print(f"  已恢复原版：{p.name}")
            n += 1
        else:
            print(f"  没有备份可恢复：{p.name}")
    return 0 if n else 1


def check() -> int:
    p = _target()
    cp = _cmbagent_py()
    t = p.read_text(encoding="utf-8")
    ct = cp.read_text(encoding="utf-8")

    print("cmbagent 网关补丁状态")
    print("=" * 66)
    print(f"  目标 {p.parent}")

    p1 = MARK in t
    p2 = MARK_MODELS in t
    print(f"  [补丁1 base_url    ] {'已打' if p1 else '** 未打'}")
    print(f"  [补丁2 模型默认值  ] {'已打' if p2 else '** 未打'}"
          f"  (utils.py) + {'已打' if MARK_MODELS in ct else '** 未打'} (cmbagent.py)")
    print(f"  备份：utils.py={'有' if p.with_name(p.name + '.cmbagent-orig').is_file() else '无'}"
          f"  cmbagent.py={'有' if cp.with_name(cp.name + '.cmbagent-orig').is_file() else '无'}")

    base = os.environ.get("DENARIO_LLM_BASE_URL", "").strip()
    model = os.environ.get("DENARIO_LLM_MODEL_LLM", "").strip()
    fmt = os.environ.get("DENARIO_LLM_MODEL_FORMATTER", "").strip()
    print(f"  DENARIO_LLM_BASE_URL        = {base or '(未设，补丁1不生效)'}")
    print(f"  DENARIO_LLM_MODEL_LLM       = {model or '(未设，用 cmbagent 原默认)'}")
    print(f"  DENARIO_LLM_MODEL_FORMATTER = {fmt or '(未设，用 cmbagent 原默认)'}")

    if not (p1 and p2):
        return 1

    # 真的 import 一下并调用，确认语法与运行时都对——只看字符串标记是不够的
    try:
        sp = str(p.parent.parent)
        if sp not in sys.path:
            sys.path.insert(0, sp)
        import importlib

        import cmbagent.utils as cu  # noqa: PLC0415

        importlib.reload(cu)
        keys = {"OPENAI": "sk-test", "GEMINI": None, "ANTHROPIC": None}
        cfg = cu.get_model_config("AWS-GPT-5.6-Terra", keys)
        print("\n  实测 get_model_config('AWS-GPT-5.6-Terra') ->")
        for k, v in cfg.items():
            print(f"      {k} = {'***' if k == 'api_key' else v}")
        if base and cfg.get("base_url") != base:
            print("  ** base_url 没注入")
            return 1

        print(f"\n  实测生效的默认模型：")
        print(f"      default_llm_model       = {cu.default_llm_model}")
        print(f"      default_formatter_model = {cu.default_formatter_model}")
        if model and cu.default_llm_model != model:
            print("  ** DENARIO_LLM_MODEL_LLM 设了但 default_llm_model 没跟着变")
            return 1

        # agent 表里还有没有残留的官方模型名？残留就意味着某条路径仍会 404
        leftovers = sorted({
            m for m in cu.default_agents_llm_model.values()
            if m in ("gpt-4.1-2025-04-14", "o3-mini-2025-01-31",
                     "gpt-4o-2024-11-20", "gpt-4o-mini")
        })
        if model and leftovers:
            print(f"  ** agent 表里仍有官方模型名残留：{leftovers}")
            return 1
        print(f"      agent 表共 {len(cu.default_agents_llm_model)} 个 agent，"
              f"官方名残留 {len(leftovers)} 个")
    except Exception as exc:  # noqa: BLE001
        import traceback

        print(f"  ** import/调用失败：{type(exc).__name__}: {exc}")
        for line in traceback.format_exc().splitlines()[-4:]:
            print(f"     {line}")
        return 1

    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="给 cmbagent 注入网关 base_url")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--apply", action="store_true")
    g.add_argument("--check", action="store_true")
    g.add_argument("--revert", action="store_true")
    args = ap.parse_args()

    if args.apply:
        return apply()
    if args.revert:
        return revert()
    return check()


if __name__ == "__main__":
    raise SystemExit(main())

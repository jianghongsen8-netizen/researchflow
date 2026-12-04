"""按网关实际可用性，为被封禁的模型角色写入后备模型。

## 背景（这是真实发生的事，不是假设）

复现目标的论文把 ``planner`` / ``plan_reviewer`` / ``referee`` 等角色分配给
Claude 系模型。我们的网关（``llmapi.paratera.com``）上
``AWS-Claude-Sonnet-5.5`` 当前返回：

```
403 PermissionDeniedError
AnthropicException - {"error":{"message":"User has been banned"}}
```

这是**网关侧的账号级封禁**，不是代码问题、不是 key 配错、重试无效，
并且只影响映射到该模型的角色（``AWS-GPT-5.6-Terra`` 与
``DeepSeek-V4-Flash-0731`` 实测都正常）。

上游 config 已经提供了按角色的覆盖机制（``DENARIO_MODEL_<ROLE>``，
优先级最高，见 `denario/core/config.py:184`），所以处置方式是
**重映射到可用模型**，而不是改上游代码。

## 诚实性要求

重映射意味着**我们的运行与论文的模型配置不完全一致**。
这一点必须写进 `IMPLEMENTATION_STATUS.md` 与贡献报告，
不能说成"完整复现了论文配置"。本脚本把这些偏离显式打印出来，
并把说明一并写进 `.env` 注释，避免以后有人看到
``DENARIO_MODEL_PLANNER`` 却不知道它为什么存在。

用法::

    python tools\\remap_banned_models.py --check    # 只探测，不改文件
    python tools\\remap_banned_models.py            # 探测并写入 .env
    python tools\\remap_banned_models.py --revert   # 移除本脚本写入的行
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

from denario.core.config import DEFAULT_MODEL_ROLES, LLMConfig, load_env  # noqa: E402

ENV_PATH = REPO / ".env"
MARKER = "# --- 由 tools/remap_banned_models.py 写入 —— 网关模型可用性重映射 ---"

#: 候选后备模型，按偏好排序。第一个可用者中标。
FALLBACKS = ["AWS-GPT-5.6-Terra", "DeepSeek-V4-Flash-0731"]
#: 需要探测的模型集合 = 默认角色映射里出现的全部模型。
CANDIDATES = sorted(set(DEFAULT_MODEL_ROLES.values()))


def probe(models: list[str], *, timeout: float = 60.0) -> dict[str, bool]:
    """逐模型发一次最小请求，返回 ``{模型: 是否可用}``。

    ``max_tokens=8`` 只为确认鉴权与路由通不通，不关心回答质量。
    """
    from openai import OpenAI

    cfg = LLMConfig().resolve()
    client = OpenAI(api_key=cfg.api_key, base_url=cfg.base_url, timeout=timeout)

    result: dict[str, bool] = {}
    for model in models:
        t0 = time.time()
        try:
            client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": "好"}],
                max_tokens=8,
            )
            result[model] = True
            print(f"  [可用] {model:26s} {time.time() - t0:5.1f}s")
        except Exception as exc:
            result[model] = False
            # 把网关的原始错误原样带出来，不做加工 —— 它是诊断依据
            first = str(exc).splitlines()[0][:150]
            print(f"  [不可用] {model:24s} {time.time() - t0:5.1f}s  {type(exc).__name__}: {first}")
    return result


def build_overrides(available: dict[str, bool]) -> dict[str, str]:
    """算出"哪些角色需要改到哪个模型"。

    只改动**当前指向不可用模型**的角色，其余一个都不碰 ——
    覆盖得越少，与论文配置的偏离就越小。
    """
    usable = [m for m in FALLBACKS if available.get(m)]
    if not usable:
        return {}
    target = usable[0]
    out: dict[str, str] = {}
    for role, model in DEFAULT_MODEL_ROLES.items():
        if not available.get(model, False):
            out[role] = target
    return out


def read_env_lines() -> list[str]:
    return ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.is_file() else []


def strip_previous(lines: list[str]) -> list[str]:
    """删掉本脚本上次写入的整段（含标记行与随后的覆盖行）。"""
    out: list[str] = []
    skipping = False
    for line in lines:
        if line.strip() == MARKER:
            skipping = True
            continue
        if skipping:
            if line.strip().startswith("DENARIO_MODEL_") or not line.strip():
                continue
            skipping = False
        out.append(line)
    return out


def write_overrides(overrides: dict[str, str], unavailable_models: list[str]) -> None:
    lines = strip_previous(read_env_lines())
    # 去掉尾部空行，保证格式整洁
    while lines and not lines[-1].strip():
        lines.pop()

    lines.append("")
    lines.append(MARKER)
    lines.append("#")
    lines.append("# 原因：以下模型在当前网关上返回 403（账号级封禁），非代码问题：")
    for m in unavailable_models:
        lines.append(f"#   - {m}")
    lines.append("#")
    lines.append("# 上游 config.py:184 支持 DENARIO_MODEL_<ROLE> 按角色覆盖，")
    lines.append("# 优先级高于 DEFAULT_MODEL_ROLES。这里只覆盖受影响的角色。")
    lines.append("#")
    lines.append("# ⚠️ 这意味着我们的模型配置与论文不完全一致，已在")
    lines.append("#    IMPLEMENTATION_STATUS.md 中如实记录。")
    for role, model in sorted(overrides.items()):
        lines.append(f"DENARIO_MODEL_{role.upper()}={model}")
    lines.append("")

    ENV_PATH.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="只探测，不修改 .env")
    ap.add_argument("--revert", action="store_true", help="移除本脚本写入的覆盖行")
    args = ap.parse_args()

    if args.revert:
        before = read_env_lines()
        after = strip_previous(before)
        ENV_PATH.write_text("\n".join(after) + "\n", encoding="utf-8")
        print(f"已移除 {len(before) - len(after)} 行覆盖配置")
        return 0

    load_env(REPO)
    key = os.environ.get("ASD_API_KEY", "")
    if len(key) < 12:
        print(f"ASD_API_KEY 未加载（长度 {len(key)}）—— 请检查 .env 是否存在且含该键")
        return 1

    print("=" * 72)
    print("探测网关模型可用性")
    print("=" * 72)
    available = probe(CANDIDATES)

    unavailable = [m for m in CANDIDATES if not available[m]]
    ok_models = [m for m in CANDIDATES if available[m]]
    print()
    print(f"可用 {len(ok_models)} 个，不可用 {len(unavailable)} 个")

    if not unavailable:
        print("\n所有默认模型都可用，无需重映射。")
        if not args.check and any(l.strip() == MARKER for l in read_env_lines()):
            write_overrides({}, [])
            print("（已清除历史遗留的覆盖配置）")
        return 0

    overrides = build_overrides(available)
    print()
    print("=" * 72)
    print("需要重映射的角色（只改指向不可用模型的）")
    print("=" * 72)
    for role, model in sorted(overrides.items()):
        print(f"  {role:24s} {DEFAULT_MODEL_ROLES[role]:26s} -> {model}")
    print()
    print(f"  受影响的角色共 {len(overrides)} 个 / 全部 {len(DEFAULT_MODEL_ROLES)} 个")
    untouched = len(DEFAULT_MODEL_ROLES) - len(overrides)
    print(f"  保持论文原配置的角色 {untouched} 个")

    if args.check:
        print("\n--check：未修改 .env")
        return 0

    if not overrides:
        print("\n没有可用后备模型，未修改 .env —— 真实 LLM 运行无法进行")
        return 1

    write_overrides(overrides, unavailable)
    print(f"\n已写入 {ENV_PATH.name}（{len(overrides)} 条覆盖）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

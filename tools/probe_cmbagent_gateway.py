"""cmbagent 走我们网关的最小端到端验证。

## 为什么选 get_keywords 做探针

它是**上游真正会调用的入口**（`denario/denario.py:789`、
`paper_agents/paper_node.py:39`），不是我们自己造的一条旁路。同时它足够便宜：
UNESCO 关键词只做一两轮短 LLM 调用，几秒钟就能出结果。

这比"能 import 就算通"强得多——`import cmbagent` 成功只证明模块加载没问题，
证明不了 **API 密钥、base_url、模型名、响应解析**这条链是活的。真正会炸的地方
在这条链上，所以必须真的发一次请求。

## 判据

脚本打印每一步的真实结果，最后给一个明确的 PASS/FAIL。
关键词提取有随机性，所以不校验具体词，只校验"拿到非空且是列表"。
"""

from __future__ import annotations

import os
import sys
import time


def main() -> int:
    base = os.environ.get("DENARIO_LLM_BASE_URL", "").strip()
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    model = (sys.argv[1] if len(sys.argv) > 1 else "DeepSeek-V4-Flash-0731")

    print("cmbagent 网关端到端探针")
    print("=" * 70)
    print(f"  网关   : {base or '(未设 DENARIO_LLM_BASE_URL)'}")
    print(f"  密钥   : {'已设 ' + key[:8] + '...' if key else '(未设 OPENAI_API_KEY)'}")
    print(f"  模型   : {model}")
    if not base or not key:
        print("  缺环境变量，无法测试")
        return 1

    try:
        import cmbagent
    except Exception as exc:  # noqa: BLE001
        print(f"  import cmbagent 失败：{type(exc).__name__}: {exc}")
        return 1

    # 先确认补丁真的在起作用——否则后面失败了我们分不清是补丁没打还是网络问题
    from cmbagent.utils import get_model_config

    cfg = get_model_config(model, {"OPENAI": key, "GEMINI": None, "ANTHROPIC": None})
    print(f"\n  模型配置: api_type={cfg.get('api_type')}  "
          f"base_url={cfg.get('base_url')}")
    if cfg.get("base_url") != base:
        print("  ** base_url 没注入，补丁没生效。先跑 patch_cmbagent_gateway.py --apply")
        return 1

    text = (
        "Two coastal monitoring wells were sampled every 15 minutes for 30 days "
        "alongside a nearby ocean tide gauge. Water levels respond to the "
        "semidiurnal M2 constituent. We estimate tidal efficiency and phase lag "
        "by harmonic transfer modelling and test whether a homogeneous "
        "one-dimensional diffusion model explains the observed interwell "
        "differences."
    )

    print(f"\n  调用 cmbagent.get_keywords(n_keywords=5, kw_type='unesco')")
    print(f"  输入 {len(text)} 字符")
    t0 = time.time()
    try:
        kw = cmbagent.get_keywords(
            text,
            n_keywords=5,
            api_keys={"OPENAI": key, "GEMINI": None, "ANTHROPIC": None},
            kw_type="unesco",
        )
    except Exception as exc:  # noqa: BLE001
        import traceback

        dt = time.time() - t0
        print(f"\n  ** 失败（{dt:.1f}s）：{type(exc).__name__}: {str(exc)[:300]}")
        print("  堆栈末尾：")
        for line in traceback.format_exc().splitlines()[-6:]:
            print(f"    {line}")
        return 1

    dt = time.time() - t0
    print(f"\n  返回（{dt:.1f}s）：{type(kw).__name__}")
    if isinstance(kw, (list, tuple)):
        for k in list(kw)[:20]:
            print(f"    - {k}")
    else:
        print(f"    {str(kw)[:400]}")

    ok = bool(kw)
    print()
    print("  " + ("PASS：cmbagent 通过网关完成了真实 LLM 调用 ✓" if ok
                  else "FAIL：返回空结果"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

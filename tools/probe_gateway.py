"""探测网关当前是否可用（三个候选模型各自打一次极小的请求）。

## 为什么要单独探测

实跑里我见过两种截然不同的失败，必须分开：

* **403 User has been banned** —— 网关侧把 key 封了。这不是代码问题，
  重试多少次都没用，且所有模型一起挂。
* **401 AuthenticationError** —— key 根本没带上（例如 ``.env`` 不在
  搜索路径的父链上）。这是配置/路径问题。

两者在编排层都会表现为"Agent 执行失败"，但处置方式完全相反。
这个脚本把二者区分开，并如实报告每个模型的状态。
"""

import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

from denario.core.config import LLMConfig, load_env  # noqa: E402

load_env(REPO)
key = os.environ.get("ASD_API_KEY", "")
print(f"ASD_API_KEY: {key[:6]}…{key[-4:]}  (长度 {len(key)})" if len(key) > 12 else f"ASD_API_KEY 长度 {len(key)}")
print(f"DENARIO_BASE_URL: {os.environ.get('DENARIO_BASE_URL')}")
print()

cfg = LLMConfig().resolve()
print(f"解析后: base_url={cfg.base_url} api_key 长度={len(cfg.api_key or '')}")
print()

MODELS = ["AWS-GPT-5.6-Terra", "AWS-Claude-Sonnet-5.5", "DeepSeek-V4-Flash-0731"]

from openai import OpenAI  # noqa: E402

client = OpenAI(api_key=cfg.api_key, base_url=cfg.base_url, timeout=60.0)

print("=" * 70)
print("逐模型探测（最小请求）")
print("=" * 70)
any_ok = False
for model in MODELS:
    t0 = time.time()
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "回复一个字：好"}],
            max_tokens=8,
        )
        text = (resp.choices[0].message.content or "").strip()
        usage = resp.usage
        dt = time.time() - t0
        print(f"  [OK]   {model:26s} {dt:5.1f}s  返回={text!r}  "
              f"tokens in/out={usage.prompt_tokens if usage else '?'}/{usage.completion_tokens if usage else '?'}")
        any_ok = True
    except Exception as exc:
        dt = time.time() - t0
        msg = str(exc)
        # 把网关的原始错误尽量原样带出来，不加工
        print(f"  [FAIL] {model:26s} {dt:5.1f}s  {type(exc).__name__}")
        for line in msg.splitlines()[:6]:
            print(f"         {line[:200]}")

print("=" * 70)
print("结论：至少一个模型可用" if any_ok else "结论：三个模型全部不可用 —— 真实 LLM 端到端运行无法进行")

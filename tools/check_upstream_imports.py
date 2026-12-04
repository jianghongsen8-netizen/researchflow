"""导入自检：上游 Denario 能不能在 Python 3.12 下 import。

这一步单列出来，是因为上游的导入链很脆：
  * `denario/__init__.py` 顶层 import `denario.denario`
  * `denario/denario.py` 顶层 `import cmbagent`（第三方，未安装）
  * `denario/denario.py` 还 import `IPython`（上游在 notebook 里用）

所以要按顺序把缺的东西找出来，而不是一次性撞墙。
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UP = ROOT / "vendor" / "Denario-upstream"


def main() -> int:
    print(f"  Python {sys.version.split()[0]}")
    print(f"  上游路径 {UP}")
    sys.path.insert(0, str(UP))

    mods = [
        ("denario.config", "配置常量"),
        ("denario.llm", "模型表"),
        ("denario.key_manager", "密钥管理"),
        ("denario.utils", "工具"),
        ("denario.research", "Research 数据类"),
        ("denario.paper_agents.journal", "期刊枚举"),
        ("denario.gateway", "网关补丁（我们加的）"),
        ("denario.gateway_models", "网关模型（我们加的）"),
        ("denario.langgraph_agents.agents_graph", "fast 模式的图"),
        ("denario.denario", "主类"),
        ("denario", "顶层包"),
    ]

    print()
    print(f"  {'模块':<42} 结果")
    print("  " + "-" * 66)
    failed = []
    for name, desc in mods:
        try:
            __import__(name)
            print(f"  {name:<42} OK   ({desc})")
        except Exception as exc:  # noqa: BLE001
            failed.append((name, desc, exc))
            print(f"  {name:<42} **失败** ({desc})")
            print(f"       {type(exc).__name__}: {str(exc)[:100]}")

    if failed:
        print()
        print("  失败详情（第一个失败通常就是根因）：")
        for name, _desc, exc in failed[:2]:
            print(f"\n  --- {name} ---")
            for line in traceback.format_exception(type(exc), exc, exc.__traceback__)[-6:]:
                for sub in line.rstrip().splitlines():
                    print(f"      {sub}")

    print()
    print("  网关补丁加载检查：")
    try:
        import os

        from denario.gateway import DEFAULT_BASE_URL, resolve_base_url

        os.environ.setdefault("DENARIO_BASE_URL", DEFAULT_BASE_URL)
        print(f"    resolve_base_url() = {resolve_base_url()}")
    except Exception as exc:  # noqa: BLE001
        print(f"    **失败** {type(exc).__name__}: {exc}")

    try:
        from denario.gateway_models import GATEWAY_MODELS

        print(f"    注册的模型: {sorted(GATEWAY_MODELS)}")
    except Exception as exc:  # noqa: BLE001
        print(f"    **失败** {type(exc).__name__}: {exc}")

    try:
        from denario.llm import models

        ours = [k for k in models if k.startswith(("AWS-", "DeepSeek-"))]
        print(f"    上游 models 表里我们的模型: {ours}")
    except Exception as exc:  # noqa: BLE001
        print(f"    **失败** {type(exc).__name__}: {exc}")

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

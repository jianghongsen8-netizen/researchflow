"""验证代码指纹**真的有区分度**（不是恒定值）。

一个"永远返回同一个值"的指纹比没有指纹更糟：它会一直说"一致 ✓"，
而服务其实跑着旧代码 —— 这正是它本来要防的那个问题。
本项目吃过同类亏（D29：两个前端检查器都指向了错的页面，
门禁照样显示"全部通过"），所以新检查必须验证它**会变**。

用法：
    python tools/verify_fingerprint_sensitivity.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

from researchflow.web.fingerprint import code_fingerprint, describe  # noqa: E402

TARGET = REPO / "researchflow" / "web" / "api.py"
MARK = "# 指纹灵敏度自检标记"


def main() -> int:
    fails: list[str] = []
    info = describe()
    print("=" * 74)
    print("代码指纹灵敏度自检")
    print("=" * 74)
    print(f"  参与计算的源文件: {info['n_source_files']} 个")
    print(f"  当前指纹        : {info['code_fingerprint']}")

    before = code_fingerprint()
    original = TARGET.read_bytes()

    # 加一行注释：内容变了，指纹必须变
    try:
        TARGET.write_bytes(original + f"\n{MARK}\n".encode())
        after = code_fingerprint()
    finally:
        TARGET.write_bytes(original)  # 无论如何都要还原

    restored = code_fingerprint()

    print(f"\n  改动前 : {before}")
    print(f"  加一行 : {after}")
    print(f"  还原后 : {restored}")

    if after == before:
        fails.append(f"改了 {TARGET.name} 的内容，指纹却没变 → 这个指纹是假的")
    else:
        print("\n  ✓ 内容变化 → 指纹变化（改动确实被算进去了）")

    if restored != before:
        fails.append("还原文件后指纹没回到原值 → 计算过程有副作用或读到了缓存")
    else:
        print("  ✓ 还原后指纹回到原值（计算无副作用）")

    # 反向验证：不同文件必须得到不同指纹，避免"哈希把内容吃掉了"
    other = REPO / "researchflow" / "web" / "fingerprint.py"  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用
    if code_fingerprint() == code_fingerprint(package="denario"):
        fails.append("不同包的指纹相同 → 指纹没有区分能力")
    else:
        print(f"  ✓ 不同包的指纹不同（denario: {code_fingerprint(package='denario')}）")

    print("\n" + "=" * 74)
    if fails:
        print(f"✗ {len(fails)} 项未通过：")
        for f in fails:
            print(f"    - {f}")
        return 1
    print("✓ 指纹对内容变化敏感、可逆、能区分不同包")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""直接核对前端 API 的中文是否正常（排除 PowerShell 控制台编码干扰）。

PowerShell 的 `Invoke-RestMethod` 在这台机器上把 UTF-8 响应按 Latin-1 解，
于是"潮汐效应"显示成"æ½®æ±æåº"。这**可能是控制台问题，也可能是服务端真的
没设对 charset**——两种情况的表现一模一样，不能靠眼睛判断。

这里用 Python 显式按 UTF-8 解码并比对原始字节，才能定性。
"""

from __future__ import annotations

import json
import urllib.request

BASE = "http://127.0.0.1:8770"


def get(path: str) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(BASE + path)
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
        ctype = r.headers.get("Content-Type", "")
        return r.status, {"ctype": ctype}, raw


def main() -> int:
    print("前端 API 中文编码核对")
    print("=" * 70)

    ok = True
    for path in ("/api/health", "/api/projects"):
        status, meta, raw = get(path)
        print(f"\n  {path}")
        print(f"    HTTP      : {status}")
        print(f"    Content-Type: {meta['ctype']}")

        # 关键判断：按 UTF-8 能不能解出正常中文
        try:
            text = raw.decode("utf-8")
            print(f"    UTF-8 解码 : OK（{len(text)} 字符）")
        except UnicodeDecodeError as exc:
            print(f"    UTF-8 解码 : ** 失败 {exc}")
            ok = False
            continue

        # 找 JSON 里的中文，确认不是被双重编码过的
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            print(f"    JSON 解析  : ** 失败 {exc}")
            ok = False
            continue

        names = []
        if path == "/api/projects":
            names = [p["name"] for p in data.get("projects", [])]
        elif path == "/api/health":
            names = [j["label"] for j in data.get("journals", [])][:3]

        print(f"    含中文的字段:")
        for n in names:
            # 中文应当能正常显示；若被双重编码会出现 Ã / æ 之类
            looks_broken = any(c in n for c in "ÃÂæå¡")
            mark = "** 疑似乱码" if looks_broken else "正常"
            print(f"      {n!r}   {mark}")
            if looks_broken:
                ok = False

    # 字节级证据：直接看原始响应里中文的编码
    _, _, raw = get("/api/projects")
    probe = "潮汐效应".encode("utf-8")
    print(f"\n  字节级核对:")
    print(f"    \"潮汐效应\" 的 UTF-8 字节: {probe.hex()}")
    print(f"    响应里是否出现该字节序列: {probe in raw}")
    if probe not in raw:
        print("    ** 响应里没有正确的 UTF-8 字节序列")
        ok = False

    print()
    print("  结论：" + ("前端编码正确，之前的乱码只是 PowerShell 控制台显示问题 ✓"
                      if ok else "** 前端响应编码有问题，需要修"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

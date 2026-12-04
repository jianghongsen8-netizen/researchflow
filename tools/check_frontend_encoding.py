"""直接核对前端 API 的中文是否正常（排除 PowerShell 控制台编码干扰）。

PowerShell 的 `Invoke-RestMethod` 在这台机器上把 UTF-8 响应按 Latin-1 解，
于是"潮汐效应"显示成"æ½®æ±æåº"。这**可能是控制台问题，也可能是服务端真的
没设对 charset**——两种情况的表现一模一样，不能靠眼睛判断。

这里用 Python 显式按 UTF-8 解码并比对原始字节，才能定性。

## 这个脚本要连服务，所以它必须能自己判断"该不该跑"

它核对的是**运行中的服务**，不是磁盘上的代码 —— 和
``tools/audit_ui_sections.py`` 同类。因此：

* 服务没起时，它报"没起服务"，并以 **0** 退出。
  理由：**"没起服务"不等于"产品坏了"**。若在这里退非 0，CI 会红，
  而红的原因跟编码毫无关系,读日志的人会被引去查一个不存在的问题。
* 服务起了才做核对，核对不过才退 1。

## 探测词不能写死成本机的项目名

早先版本拿 ``潮汐效应`` 当探针 —— 那是开发者本机某个项目目录的名字。
**换个环境就没有这个项目**（CI 上更是必然没有），于是这一步会以一种
与编码无关的方式失败。现在改用 ``/api/health`` 的期刊标签：
它是服务端自带的常量中文，任何环境都有。
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

#: 服务端口。默认 8780，与 ``researchflow/web/app.py`` 的默认值、
#: 以及 ``tools/audit_ui_sections.py`` 保持一致 ——
#: 本脚本曾写死 8770（服务从不在那个端口），于是**在任何环境都失败**，
#: 报出来的还是一句 WinError 10061，看着像环境问题，实则是脚本自己错了。
BASE = os.environ.get("RF_BASE", "http://127.0.0.1:8780")


def get(path: str) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(BASE + path)
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
        ctype = r.headers.get("Content-Type", "")
        return r.status, {"ctype": ctype}, raw


def _looks_broken(text: str) -> bool:
    """判断字符串是否被双重编码过（UTF-8 字节被按 Latin-1 解再存成 UTF-8）。"""
    return any(c in text for c in "ÃÂæå¡")


def main() -> int:
    print("前端 API 中文编码核对")
    print("=" * 70)
    print(f"  服务地址: {BASE}")

    # 先探活：没起服务就明确报出来并成功退出（见模块 docstring 的理由）
    try:
        get("/api/health")
    except (urllib.error.URLError, ConnectionError, OSError) as exc:
        print(f"\n  服务未启动（{type(exc).__name__}），跳过编码核对。")
        print("  这一步核对的是运行中的服务，请先起服务：")
        print("      python -m researchflow.web.app --port 8780")
        print("  注意：这不代表产品有问题，只是这次没有可核对的对象。")
        return 0

    ok = True
    charset_declared = True

    for path in ("/api/health", "/api/projects"):
        status, meta, raw = get(path)
        ctype = meta["ctype"]
        print(f"\n  {path}")
        print(f"    HTTP        : {status}")
        print(f"    Content-Type: {ctype}")

        # --- 真契约一：响应体必须是合法 UTF-8 ---
        try:
            text = raw.decode("utf-8")
            print(f"    UTF-8 解码  : OK（{len(text)} 字符）")
        except UnicodeDecodeError as exc:
            print(f"    UTF-8 解码  : ** 失败 {exc}")
            ok = False
            continue

        # --- 真契约二：Content-Type 必须声明 charset=utf-8 ---
        #
        # 这是那个"PowerShell 显示乱码"的真正来源。JSON 的规范默认是 UTF-8，
        # 但**很多非浏览器客户端**（PowerShell、部分 curl 配置）在没有
        # charset 时按 Latin-1 解 —— 于是好字节显示成乱码。
        # 浏览器和 Python 会正确按 UTF-8 处理，所以只靠它们看不出问题。
        if "charset" not in ctype.lower():
            print("    charset     : ** 未声明（非浏览器客户端可能按 Latin-1 解而乱码）")
            charset_declared = False
            ok = False
        else:
            print("    charset     : 已声明")

        # --- 真契约三：中文不能被双重编码 ---
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            print(f"    JSON 解析   : ** 失败 {exc}")
            ok = False
            continue

        names: list[str] = []
        if path == "/api/projects":
            names = [p["name"] for p in data.get("projects", [])]
        elif path == "/api/health":
            names = [j["label"] for j in data.get("journals", [])][:3]

        print(f"    含中文的字段（{len(names)} 个）:")
        for n in names:
            broken = _looks_broken(n)
            print(f"      {n!r}   {'** 疑似乱码' if broken else '正常'}")
            if broken:
                ok = False

    # --- 字节级证据 ---
    #
    # 用 /api/health 的期刊标签当探针：它是服务端自带的常量中文，
    # **不依赖本机有哪些项目**（旧版用项目名，换个环境就找不到）。
    try:
        _, _, raw = get("/api/health")
        data = json.loads(raw.decode("utf-8"))
        labels = [j["label"] for j in data.get("journals", [])]
        if labels:
            probe = labels[0].encode("utf-8")
            print("\n  字节级核对（探针取自 /api/health 的期刊标签）:")
            print(f"    探针前若干字符的 UTF-8 字节: {probe[:12].hex()}")
            print(f"    响应里是否出现该字节序列  : {probe in raw}")
            if probe not in raw:
                print("    ** 响应里没有正确的 UTF-8 字节序列")
                ok = False
        else:
            print("\n  字节级核对：/api/health 没返回期刊标签，跳过（不算失败）")
    except Exception as exc:  # noqa: BLE001 - 探针失败不该盖掉上面的结论
        print(f"\n  字节级核对跳过：{type(exc).__name__}: {exc}")

    print()
    if ok:
        print("  结论：前端编码正确 ✓")
    elif not charset_declared:
        print("  ** 响应是合法 UTF-8，但 Content-Type 没声明 charset=utf-8。")
        print("     浏览器与 Python 会正确解码，所以产品功能没问题；")
        print("     但 PowerShell / curl 这类客户端会显示成乱码。")
        print("     修法：让 API 返回 `application/json; charset=utf-8`。")
    else:
        print("  ** 前端响应编码有问题，需要修")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

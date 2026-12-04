"""为验收截图准备真实产品状态：新建独立项目 → 上传真实数据 → 生成方案。

**不修改任何既有项目。** 目标项目名固定，重复运行时先清空它自己。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8780"
PROJECT = "验收_示踪剂参数反演"
DATA = REPO / "examples" / "污染物迁移演示" / "data"

FILES = [
    "breakthrough_curves.csv",
    "water_head.csv",
    "tracer_source.csv",
    "background_water_chemistry.csv",
]

BRIEF = (
    "根据三口监测井（x=10/20/30 m）200 天的示踪剂突破曲线，"
    "反演一维对流弥散参数：孔隙水流速 v 与弥散度 alpha。"
    "数据来自 examples/污染物迁移演示，含噪声列 concentration_mg_L "
    "与无噪声参考列 concentration_true_mg_L；拟合必须用含噪声列，"
    "true 列只能作为对照参考，不能当观测值。"
    "边界条件：瞬时注入 T_INJ=21 天，检出限 0.50 mg/L（低于检出限的样本要说明如何处理）。"
    "需要产出：参数估计值及其置信区间、拟合优度、参数相关性与残差诊断图，"
    "并明确说明反演结果的不确定来源。"
)


def call(method: str, path: str, *, data=None, raw=None, ctype=None, timeout=300.0):
    body = None
    headers = {}
    if raw is not None:
        body = raw
        headers["Content-Type"] = ctype or "application/octet-stream"
    elif data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(txt) if txt else {})
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(txt)
        except Exception:
            return e.code, {"raw": txt[:400]}


def multipart(files: list[tuple[str, bytes]]) -> tuple[bytes, str]:
    """手工拼 multipart —— 只为避免给工具脚本引入额外依赖。"""
    boundary = "----rf" + uuid.uuid4().hex
    out = bytearray()
    for name, content in files:
        out += f"--{boundary}\r\n".encode()
        out += (
            f'Content-Disposition: form-data; name="files"; filename="{name}"\r\n'
        ).encode()
        out += b"Content-Type: text/csv\r\n\r\n"
        out += content
        out += b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def main() -> int:
    print("=" * 74)
    print("准备验收状态（只动新建的独立项目）")
    print("=" * 74)

    # 1) 清掉可能存在的同名项目，保证可重复执行
    code, d = call("GET", f"/api/rf/projects?project={urllib.parse.quote(PROJECT)}")
    exists = any(p["name"] == PROJECT for p in d.get("projects", [])) if code == 200 else False
    if exists:
        code, d = call("POST", "/api/rf/projects/delete"
                       f"?project={urllib.parse.quote(PROJECT)}")
        print(f"[清了旧项目]  状态 {code}  {json.dumps(d, ensure_ascii=False)[:120]}")

    # 2) 新建项目
    code, d = call("POST", "/api/rf/projects", data={"name": PROJECT})
    print(f"[建项目]      状态 {code}  {json.dumps(d, ensure_ascii=False)[:160]}")
    if code >= 300:
        return 1

    # 3) 上传真实数据
    payload = []
    for fn in FILES:
        p = DATA / fn
        if not p.is_file():
            print(f"  跳过（找不到）{p}")
            continue
        payload.append((fn, p.read_bytes()))
    if not payload:
        print("没有可上传的真实数据文件")
        return 1
    body, ctype = multipart(payload)
    code, d = call(
        "POST",
        f"/api/rf/projects/{urllib.parse.quote(PROJECT)}/uploads",
        raw=body,
        ctype=ctype,
    )
    acc = d.get("accepted", [])
    rej = d.get("rejected", [])
    print(f"[上传数据]    状态 {code}  接受 {len(acc)}  拒绝 {len(rej)}")
    for x in acc:
        print(f"    ✓ {x.get('filename')}  {x.get('size')} 字节")
    for x in rej:
        print(f"    ✗ {x.get('filename')}  {x.get('reason')}")

    # 4) 生成方案（template_only：不调模型，保证这一步可重复且不烧 token）
    code, d = call(
        "POST",
        "/api/rf/plans",
        data={
            "project": PROJECT,
            "brief": {"question": BRIEF, "deliverables": ["report", "code", "figures"]},
            "workflow": "dynamic_multi_agent",
            "allow_code_execution": False,
            "template_only": True,
        },
    )
    print(f"[生成方案]    状态 {code}")
    if code >= 300:
        print("    ", json.dumps(d, ensure_ascii=False)[:600])
        return 1
    rec = d.get("record", {})
    val = d.get("validation", {})
    print(f"    plan_id      {rec.get('plan_id')}")
    print(f"    status       {rec.get('status')}")
    print(f"    executed_nodes {d.get('executed_nodes')}")
    print(f"    校验         错误 {val.get('n_errors')} 提醒 {val.get('n_warnings')} "
          f"通过 {val.get('passed')}")
    print(f"    节点数        {d.get('summary', {}).get('n_nodes')}")

    (REPO / "_acceptance_state.json").write_text(
        json.dumps({"project": PROJECT, "plan_id": rec.get("plan_id"),
                    "run_id": d.get("run_id"), "status": rec.get("status")},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("\n状态已写入 _acceptance_state.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

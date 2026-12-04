"""BTC 案例的**真实端到端**驱动脚本。

任务书第 5 节要求前端按四个步骤走完一个 BTC 项目，且第 2 节要求
"所有运行日志、计算结果和模型调用统计必须来自实际执行"。
所以这份脚本直接打真实 HTTP 接口（而不是调内部函数），按前端同样的顺序：

  1. 新建研究      POST /projects            → 建项目
                   POST /projects/{n}/cases/btc → 载入演示数据与需求（真读 rf_case/btc_input.csv）
  2. 研究方案确认  POST /plans               → 真实 Planner（**真调模型**）
                   GET  /plans/{id}          → 轮询到待确认
  3. 任务执行      POST /plans/{id}/approve  → 授权代码执行 + 风险确认，真的跑
                   GET  /runs/{rid}/phases + GET /projects/{n}/artifacts
  4. 成果交付      GET  /projects/{n}/report, /download, /runs/{rid}/evidence

用法::

    python tools/btc_live_e2e.py --project RF_BTC_实测 [--yes]

``--yes`` 会在提交前跳过交互确认（无人值守用）。默认会打印将要发生的事
并等待回车 —— 因为这个脚本**会真的调用模型、真的执行代码**。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE = "http://127.0.0.1:8780/api/rf"
BASE = DEFAULT_BASE

REQUIREMENT = (
    "用一维对流—弥散方程（ADE）拟合本项目的 BTC 突破曲线实测数据，"
    "反演孔隙流速 v 与弥散系数 D 两个参数；已知柱长 L=10 m、"
    "进水浓度按阶跃输入（C/C0 归一化）、介质均质各向同性、"
    "水流为稳态一维流，边界为半无限域。"
    "需要交付：参数结果表、拟合曲线图、可复现代码、研究分析报告，"
    "并给出 RMSE 与 R² 作为拟合优度指标。"
)


class ApiError(RuntimeError):
    def __init__(self, method: str, path: str, status: int, body: str) -> None:
        super().__init__(f"{method} {path} → HTTP {status}: {body[:600]}")
        self.status = status
        self.body = body


def call(method: str, path: str, payload: dict | None = None, *, timeout: float = 300.0):
    url = f"{BASE}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise ApiError(method, path, e.code, body) from None


def proj(name: str) -> str:
    """把项目名编进 URL 的路径段。

    项目名可以是中文（``RF_BTC_实测``），而 URL 只能带 ASCII ——
    不编码会在**发送请求之前**就抛 ``UnicodeEncodeError``，
    看起来像"接口不通"，其实是自己的请求没构造好。
    """
    return urllib.parse.quote(name, safe="")


def step(n: int, title: str) -> None:
    print()
    print("=" * 78)
    print(f"  第 {n} 步  {title}")
    print("=" * 78)


def main() -> int:
    global BASE

    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default="RF_BTC_实测")
    ap.add_argument("--base", default=DEFAULT_BASE, help="API 前缀")
    ap.add_argument("--yes", action="store_true", help="跳过交互确认")
    ap.add_argument("--max-wait", type=float, default=1800.0, help="执行最长等待秒数")
    args = ap.parse_args()

    BASE = args.base
    project = args.project

    info = call("GET", "/info", timeout=10)
    print(f"服务: v{info.get('version')} 指纹 {info.get('code_fingerprint')} "
          f"Agent {info.get('agents')} 个")

    if not args.yes:
        print()
        print("这个脚本会**真实调用模型**并**真实执行代码**（会写文件）。")
        print(f"项目名：{project}")
        if input("继续？[y/N] ").strip().lower() not in ("y", "yes"):
            print("已取消。")
            return 1

    # ---------------------------------------------------------------- 步骤 1
    step(1, "新建研究：建项目 + 载入 BTC 演示数据与需求")
    try:
        created = call("POST", "/projects", {"name": project, "note": "BTC 端到端实测"})
        print(f"项目已创建：{created.get('name')}")
    except ApiError as e:
        if e.status == 409:
            print(f"项目已存在，沿用：{project}")
        else:
            raise

    case_meta = call("GET", "/cases/btc", timeout=10)
    print(f"演示案例目录：{case_meta.get('case_dir')}")
    print(f"  输入 CSV : {case_meta.get('csv_name')} "
          f"({case_meta.get('csv_rows')} 行, {case_meta.get('csv_bytes')} 字节, "
          f"列={case_meta.get('csv_columns')})")
    print(f"  合成数据 : {case_meta.get('synthetic')}")
    if case_meta.get("truth"):
        print(f"  真值(仅供事后核验，工具不读它): {case_meta['truth']}")

    seeded = call("POST", f"/projects/{proj(project)}/cases/btc", {}, timeout=60)
    print("演示数据已写入项目：")
    print(json.dumps(seeded, ensure_ascii=False, indent=2)[:600])

    # 用案例自带的权威需求文本（来自 README 与案例说明），
    # 保证"给 Agent 的约束"与案例本身声明的一致，而不是脚本另写一份。
    seeded_requirement = str(seeded.get("requirement") or case_meta.get("requirement") or "")

    brief = {
        "question": seeded_requirement or REQUIREMENT,
        "data_source": "本项目上传的 btc_input.csv（一维柱实验贯通曲线，81 个时间点）",
        "expected": [
            "参数结果表（孔隙流速 v、弥散系数 D）",
            "拟合曲线图（观测散点 + 拟合 ADE 曲线）",
            "可复现代码与运行记录",
            "研究分析报告（含 RMSE、R² 与适用范围讨论）",
        ],
        "constraints": [
            "一维、稳态流、半无限域、阶跃进水",
            "介质均质各向同性，D 视为常数",
            "本次仅使用合成数据",
        ],
    }

    # ---------------------------------------------------------------- 步骤 2
    step(2, "研究方案确认：真实 Planner 生成计划（此步不执行）")
    t0 = time.time()
    plan_rec = call(
        "POST",
        "/plans",
        {
            "project": project,
            "brief": brief,
            "workflow": "dynamic_multi_agent",
            "allow_code_execution": True,
            "limits": {"max_rounds": 40},
            # 字段名必须与 ``Budget`` 一致（``max_cost_usd``，不是 ``max_usd``）。
            # 这条是实测踩出来的：早期写 ``max_usd``，接口给的是 HTTP 500
            # 且响应体里没有任何原因，排查靠把端点的调用搬到进程内重跑一遍。
            # 现在接口会返回 400 并列出可配置字段（见 web/runs.py 的
            # ``_build_dataclass``）。
            "budget": {"max_tokens": 300000, "max_cost_usd": 3.0},
        },
        timeout=600,
    )
    plan_id = plan_rec.get("plan_id") or plan_rec.get("meta", {}).get("plan_id")
    print(f"方案已生成：{plan_id}（耗时 {time.time() - t0:.1f}s）")

    detail = call("GET", f"/plans/{plan_id}?project={proj(project)}", timeout=60)
    plan = detail.get("plan") or {}
    nodes = plan.get("nodes") or []
    print(f"计划来源：{plan.get('source')}  节点 {len(nodes)} 个")
    for n in nodes:
        extra = ""
        if n.get("tools"):
            extra = f"  tools={n['tools']}"
        print(f"  - {n.get('id'):<16} {n.get('agent_id') or n.get('kind'):<11}"
              f" deps={n.get('depends_on')}{extra}")
    print(f"返工规则：{plan.get('feedback')}")
    executed = (detail.get("run") or {}).get("n_steps_run")
    print(f"本步已执行节点数：{executed}（必须是 0 —— 方案确认前不得执行）")
    if executed not in (0, None):
        print("✗ 方案生成阶段竟然执行了节点，违反任务书第 7 节")
        return 1

    # ---------------------------------------------------------------- 步骤 3
    step(3, "任务执行：确认授权并真的运行")
    started = call(
        "POST",
        f"/plans/{plan_id}/approve",
        {
            "project": project,
            "allow_code_execution": True,
            "risk_acknowledged": True,
            "note": "端到端实测：允许本机代码执行",
        },
        timeout=300,
    )
    run_id = started.get("run_id") or (started.get("run") or {}).get("run_id")
    print(f"已启动运行：{run_id}")

    deadline = time.time() + args.max_wait
    last = ""
    while time.time() < deadline:
        ph = call("GET", f"/runs/{run_id}/phases?project={proj(project)}", timeout=60)
        status = (ph.get("run") or {}).get("status") or ph.get("status") or "?"
        line = (f"  状态 {status:<12} 节点 "
                f"{sum(1 for s in (ph.get('steps') or []) if s.get('status') == 'completed')}"
                f"/{len(ph.get('steps') or [])}")
        if line != last:
            print(line)
            last = line
        if status not in ("pending", "running", "retrying", "paused"):
            break
        time.sleep(5)
    else:
        print("✗ 等待超时")
        return 1

    run = ph.get("run") or {}
    print(f"最终状态：{run.get('status')}  理由：{run.get('reason')}")
    for s in ph.get("steps") or []:
        tcs = s.get("tool_calls") or []
        print(f"  - {s.get('step_id'):<16} {s.get('status'):<10}"
              f" {round(s.get('duration_ms', 0) / 1000, 2):>7}s"
              f"  tokens={s.get('tokens_used')}"
              f"{'  tools=' + str(tcs) if tcs else ''}")
    qg = run.get("quality_gate")
    if qg:
        print(f"质量闸门：passed={qg.get('passed')} rounds={qg.get('rounds')} "
              f"reason={qg.get('reason')}")

    arts = call("GET", f"/projects/{proj(project)}/artifacts", timeout=120)
    btc = [a for a in (arts.get("artifacts") or []) if "btc_fit" in (a.get("rel_path") or "")]
    print(f"产物 {arts.get('n_artifacts')} 个，其中 btc_fit 产物 {len(btc)} 个：")
    for a in btc:
        print(f"  - {a.get('rel_path')}  ({a.get('size')} 字节, run={a.get('run_id')})")

    # ---------------------------------------------------------------- 步骤 4
    step(4, "成果交付：报告、指标与证据")
    rep = call("GET", f"/projects/{proj(project)}/report", timeout=60)
    print(f"报告：{rep.get('rel_path')}（{rep.get('chars')} 字符）")
    ev = call("GET", f"/runs/{run_id}/evidence?project={proj(project)}", timeout=120)
    print("证据摘要：")
    print(json.dumps(
        {k: v for k, v in ev.items() if k not in ("report", "text")},
        ensure_ascii=False, indent=2)[:2200])

    out = ROOT / "tools" / "_btc_live_e2e_last.json"
    out.write_text(json.dumps(
        {"project": project, "plan_id": plan_id, "run_id": run_id,
         "run": run, "steps": ph.get("steps"), "evidence": ev,
         "btc_artifacts": btc},
        ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n本次实测记录已写出：{out.relative_to(ROOT)}")
    return 0 if run.get("status") == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())

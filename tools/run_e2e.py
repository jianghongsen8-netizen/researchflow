"""完整编排流程的实跑验证（真实 LLM + 真实数据）。

与 `verify_rf_api.py` 的分工：

* `verify_rf_api.py` 验证**接口契约**（路由、状态码、增量读取、落盘），
  它跑得快，适合反复执行。
* 本脚本验证**真实端到端**：真的调 LLM、真的跑模块、真的产出论文。

因为一次完整运行要几十分钟并消耗真实 token，本脚本：

* 用 ``--workflow`` 选择编排模式；
* 用 ``--max-steps`` 限制最多执行多少个节点（默认不限），
  便于先小范围验证再看全程；
* 把结果**如实打印**，不粉饰 —— 失败就报失败原因。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.stdout.reconfigure(encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--project", default="污染物迁移_E2E", help="web_projects 下的项目名")
    ap.add_argument(
        "--workflow",
        default="dynamic_multi_agent",
        choices=["dynamic_multi_agent", "static_multi_agent", "single_agent"],
    )
    ap.add_argument("--allow-code", action="store_true", help="允许自动执行代码（本机执行，非沙箱）")
    ap.add_argument("--template-only", action="store_true", help="计划直接用模板，不调 Planner")
    ap.add_argument("--max-minutes", type=float, default=90.0, help="墙钟上限，到点停止")
    ap.add_argument("--poll", type=float, default=15.0, help="轮询间隔秒")
    args = ap.parse_args()

    import urllib.error
    import urllib.parse
    import urllib.request

    BASE = "http://127.0.0.1:8780"

    def call(method: str, path: str, data: dict | None = None, timeout: float = 120.0):
        body = None
        headers = {}
        if data is not None:
            body = urllib.parse.urlencode(data).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(BASE + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"detail": raw[:500]}

    project = args.project

    # --- 先核对服务是不是"旧"的 ---
    #
    # researchflow.web.app 是长驻进程，而 researchflow/ 的代码会一直改。
    # 忘记重启就会**静默地跑到旧代码上**：请求正常、日志正常，
    # 只有"结果和预期不符"这一个症状——很容易被误判成逻辑缺陷。
    # 真实踩过：修好阶段顺序约束后重跑仍失败，最后发现服务是修改前启动的。
    #
    # 所以这里主动比一次指纹，不一致就把话说明白，而不是让人去猜。
    import sys as _sys
    from pathlib import Path as _Path

    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
    from researchflow.web.fingerprint import code_fingerprint

    code, d = call("GET", "/api/rf/info")
    if code == 200:
        disk_fp = code_fingerprint()
        server_fp = d.get("code_fingerprint") or "（服务未提供）"
        if server_fp != disk_fp:
            print("=" * 74)
            print("拒绝运行：8780 端口上的服务跑的不是当前代码。")
            print("=" * 74)
            print(f"  磁盘上的代码指纹 : {disk_fp}")
            print(f"  服务的代码指纹   : {server_fp}")
            print()
            print("  服务是长驻进程，改了 researchflow/ 之后必须重启它，")
            print("  否则这里会跑到旧代码上，结果无法解释。重启命令：")
            print()
            print("    # 先停掉占用 8780 的进程，再启动")
            print("    Get-NetTCPConnection -LocalPort 8780 -State Listen |")
            print("      ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }")
            print("    python -m researchflow.web.app --port 8780")
            print("=" * 74)
            return 2
        print(f"服务代码指纹 {disk_fp}（与磁盘一致 ✓）")
        print()
    else:
        print(f"警告：无法读取 /api/rf/info（HTTP {code}），跳过代码新鲜度核对")

    # 项目必须已存在（本脚本不代建，避免悄悄改动用户的目录结构）
    code, d = call("GET", "/api/projects")
    if code != 200:
        print(f"无法列出项目: HTTP {code}")
        return 1
    names = [p["name"] for p in d.get("projects", [])]
    if project not in names:
        print(f"项目 {project!r} 不存在。现有项目：{names}")
        return 1

    print("=" * 74)
    print(f"提交端到端运行：项目={project}  编排={args.workflow}")
    print(f"  允许代码执行={args.allow_code}  仅用模板计划={args.template_only}")
    print("=" * 74)

    code, d = call(
        "POST",
        "/api/rf/runs",
        {
            "project": project,
            "requirement": "",
            "workflow": args.workflow,
            "template_only": "true" if args.template_only else "false",
            "max_parallel": "2",
            "options": json.dumps(
                {"allow_code_execution": bool(args.allow_code), "has_uploads": True}
            ),
        },
    )
    if code != 200:
        print(f"提交失败 HTTP {code}: {d}")
        return 1
    run_id = d["run_id"]
    print(f"run_id = {run_id}")
    print()

    quoted = urllib.parse.quote(project)
    deadline = time.time() + args.max_minutes * 60
    seen = 0
    last_status = None
    #: 用「服务是否被重启过」来识别"运行已经死了"，见下面 STALL 那段注释
    server_started_at = None
    stall_since: float | None = None

    while time.time() < deadline:
        code, d = call("GET", f"/api/rf/runs/{run_id}?project={quoted}")
        if code != 200:
            print(f"读取运行状态失败 HTTP {code}: {d}")
            return 1

        # 增量打印事件，避免刷屏也避免漏事件
        for e in (d.get("events") or []):
            if e["seq"] <= seen:
                continue
            seen = e["seq"]
            msg = (e.get("message") or "")[:150]
            print(f"  [{e['seq']:4d}] {e['kind']:20s} {msg}")

        last_status = d.get("status")
        if not d.get("alive") and d.get("result"):
            break

        # ------------------------------------------------------------------
        # STALL：区分「运行很慢」与「运行已经死了」
        #
        # 曾经这里只轮询 status，而一次被打断的运行会让 status **永远停在
        # running** —— 于是一次已经死掉的运行，表现成"跑了十几分钟一条事件
        # 都没有"。我实打实地等了 11 分钟才靠人工核对进程发现。
        #
        # 判据不能用"事件数不变"：Planner 是**单次大模型调用**，
        # 中间本来就一条事件都没有，正常也要好几分钟。所以需要的是一条
        # 能区分"在做长任务"与"执行者已经不在"的信号 ——
        # 服务进程自己的启动时间就是这条信号：
        #   * 服务在运行期间被重启过 → 承载运行的线程随之消失
        #   * 服务的 started_at 变了     → 之前那个执行者已经不在了
        # ------------------------------------------------------------------
        code, info = call("GET", "/info")
        if code == 200:
            now_started = info.get("started_at")
            if server_started_at is None:
                server_started_at = now_started
            elif now_started != server_started_at:
                print()
                print("=" * 74)
                print("运行已中断：承载它的服务进程被重启了")
                print("=" * 74)
                print(f"  提交时的服务启动时间 : {server_started_at}")
                print(f"  当前服务启动时间     : {now_started}")
                print(f"  运行状态仍写着       : {d.get('status')}")
                print(f"  但线程已经不存在     : alive={d.get('alive')}")
                print()
                print("  这不是「运行很慢」：执行它的线程随进程一起没了，")
                print("  status 停在 running 只是因为没人再去更新它。")
                print()
                print("  run_e2e 本身会把运行提交给服务执行（POST /api/rf/runs），")
                print("  所以**运行期间重启服务 = 打断这次运行**。")
                print("  要续跑：")
                print(f"    GET /api/rf/runs/{run_id}/resume?project={quoted}")
                print()
                print("  根因提醒：改了 researchflow/ 必须重启服务，")
                print("  但重启会杀掉在跑的运行 —— 先等运行结束，或者事后 resume。")
                print("=" * 74)
                return 3

        # 兜底：即使服务没被重启，也可能出现"事件长时间不增且状态不再是
        # running"的异常组合。给一个宽松的窗口（默认 40 分钟），
        # 避免把正常的长任务误判成卡死。
        if d.get("status") == "running" and not d.get("alive"):
            stall_since = stall_since or time.time()
            if time.time() - stall_since > 2400:
                print()
                print("运行疑似失联：状态是 running，但 alive=False 已超过 40 分钟。")
                print("请检查服务进程是否还在，以及是否被重启过。")
                return 3
        else:
            stall_since = None

        time.sleep(args.poll)

    if last_status is None:
        print("没有拿到状态")
        return 1

    code, d = call("GET", f"/api/rf/runs/{run_id}?project={quoted}")
    res = d.get("result") or {}
    plan = d.get("plan") or {}
    budget = d.get("budget") or {}

    print()
    print("=" * 74)
    print("运行结果")
    print("=" * 74)
    print(f"  状态        : {d.get('status')}")
    print(f"  结束原因    : {res.get('reason')}")
    print(f"  计划来源    : {plan.get('source')}")
    print(f"  完成/失败/跳过: {res.get('n_steps_run')} / {res.get('n_steps_failed')} / {res.get('n_steps_skipped')}")
    print(f"  代码执行失败: {res.get('code_failures')}")
    print(f"  执行轮次    : {res.get('rounds')}")
    print(f"  Token 用量  : {budget.get('tokens_used')}")
    print(f"  成本        : {'未知' if budget.get('cost_complete') is False else budget.get('cost_used_usd')}"
          f"（未计价调用 {budget.get('unpriced_calls')}）")
    print(f"  耗时        : {budget.get('elapsed_seconds')} 秒")
    print(f"  事件数      : {d.get('n_events')}")
    print(f"  模型调用数  : {d.get('n_llm_calls')}")

    print()
    print("  节点状态:")
    for n in plan.get("nodes", []):
        flag = "←" if n["status"] in ("failed", "skipped") else " "
        extra = n.get("skip_reason") or ""
        print(f"    {flag} {n['id']:14s} {n['status']:12s} attempts={n['attempts']}  {extra[:70]}")

    arts = d.get("artifacts_summary") or {}
    if arts:
        print()
        print(f"  产物 {len(arts)} 项:")
        for k in sorted(arts):
            v = arts[k]
            size = f"{v} 字符" if isinstance(v, int) else str(v)[:60]
            print(f"    {k:28s} {size}")

    errs = d.get("errors") or []
    if errs:
        print()
        print(f"  错误 {len(errs)} 条（前 6 条摘要）:")
        for e in errs[:6]:
            print(f"    [{e.get('where')}] {(e.get('error') or '')[:220]}")

    print()
    print(f"  查看详情: {BASE}/rf#detail   （run_id={run_id}）")
    return 0 if d.get("status") == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())

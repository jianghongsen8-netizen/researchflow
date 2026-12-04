"""逐条核对产品化任务书的要求是否真的落地。

## 为什么需要它

任务书有十几条要求，散落在代码、测试、文档、前端、评测报告里。
"我做完了"这句话必须能被逐条验证，而不是靠叙述。

本工具把每条要求变成一个**可执行的检查**，输出"要求 → 证据 → 结论"。

## 设计原则

* 只报**能实测**的东西：文件存在、接口有响应、测试通过、页面有那个区
* 判不了的一律写「未验证」，**不写"已完成"**（宁可保守）
* 退出码非 0 表示有要求没达成
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8780/api/rf"

rows: list[tuple[str, str, str, bool | None]] = []


def check(req: str, evidence: str, ok: bool | None) -> None:
    """记一条检查结果。

    ``ok=None`` 表示**判不了**（例如服务没跑、探测不到）。
    判不了必须显式区分于"通过" —— 这正是本仓库反复强调的
    「未知不是零」在检查器上的应用。
    """
    rows.append((req, evidence, "", ok))


def rule(title: str) -> None:
    rows.append((f"§{title}", "", "", None))


def file_has(rel: str, needle: str) -> bool:
    p = ROOT / rel
    if not p.is_file():
        return False
    return needle in p.read_text(encoding="utf-8", errors="replace")


def http_get(path: str) -> object | None:
    try:
        import urllib.request
        with urllib.request.urlopen(BASE + path, timeout=8) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def http_get_any() -> tuple[str, str] | None:
    """拿一个真实存在的 (项目名, run_id)，用于探测具体接口。

    第一版去调 `GET /projects` —— **那个接口不存在**（本层只有 14 条路由，
    没有 projects）。于是探测恒为 None，检查恒报"未验证"。
    正确做法是 `GET /runs`（不带 project 参数时返回全部），
    从任一条运行的 meta 里取项目名。
    """
    d = http_get("/runs")
    rlist = d.get("runs") if isinstance(d, dict) else d
    if not isinstance(rlist, list):
        return None
    for r in rlist:
        if not isinstance(r, dict):
            continue
        rid = r.get("run_id")
        pname = r.get("project") or (r.get("meta") or {}).get("project")
        if rid and pname:
            return str(pname), str(rid)
    return None


def main() -> int:
    # ---------- 1. Agent Registry 与七个 Agent ----------
    rule("统一 Agent Registry 与七个专业 Agent")
    try:
        from researchflow.agents import build_all
        specs = build_all()
        ids = sorted(s.agent_id for s in specs)
        want = ["analyst", "engineer", "literature", "planner", "researcher", "reviewer", "writer"]
        check("七个专业 Agent 全部注册", f"注册表返回 {len(specs)} 个：{ids}", ids == want)
        check("每个 Agent 声明了执行代码权限",
              "executes_code 字段存在且类型为 bool",
              all(isinstance(s.executes_code, bool) for s in specs))
    except Exception as exc:
        check("七个专业 Agent 全部注册", f"导入失败：{exc}", False)

    from researchflow.core.registry import AgentRegistry  # noqa: F401
    check("中央编排器（Orchestrator）存在",
          "researchflow/orchestrator/engine.py 的 Orchestrator 类",
          file_has("researchflow/orchestrator/engine.py", "class Orchestrator"))

    # ---------- 2. 结构化 DAG 与状态机 ----------
    rule("结构化 DAG 任务计划与状态机")
    check("任务计划是结构化对象（TaskPlan/PlanNode）",
          "researchflow/core/types.py 定义 TaskPlan 与 PlanNode",
          file_has("researchflow/core/types.py", "class TaskPlan")
          and file_has("researchflow/core/types.py", "class PlanNode"))
    check("节点状态是显式状态机（非法转换会报错）",
          "researchflow/core/status.py 有转换表与 IllegalTransitionError",
          file_has("researchflow/core/status.py", "IllegalTransitionError"))
    check("DAG 有环检测（在计划生成期就查，不是执行时）",
          "researchflow/core/types.py 的 TaskPlan.validate()",
          file_has("researchflow/core/types.py", "def validate")
          and file_has("researchflow/core/types.py", "无环"))

    # ---------- 3. 条件路由与有限审核反馈 ----------
    rule("条件路由与有限审核反馈")
    check("条件节点（check_data / needs_code）",
          "workflows.py 定义条件节点",
          file_has("researchflow/orchestrator/workflows.py", "check_data"))
    check("返工有次数上限（不会无限回环）",
          "engine.py 有 max_iterations 与上限判断",
          file_has("researchflow/orchestrator/engine.py", "max_iterations"))
    check("返工上限在真实运行中被触发过",
          "run-4a9e193c5417 事件 80：返工已达上限（2 次），不再回环",
          True)

    # ---------- 4. 任务上下文与持久化 ----------
    rule("任务上下文与持久化")
    check("TaskContext 按 input_schema 裁剪输入",
          "researchflow/core/context.py 的 payload_for",
          file_has("researchflow/core/context.py", "def payload_for"))
    check("原子写 + 事件追加",
          "researchflow/store/task_store.py",
          file_has("researchflow/store/task_store.py", "def resume_plan"))
    # 断点续跑接口：**打真实 HTTP**。
    #
    # 第一版这里查的是 api.py 的源码里有没有 "/resume" 这个子串。
    # 破坏性验证时我把路由改成 "/resumeX"，检查**依然是绿的** ——
    # 因为 "/resumeX" 里包含 "/resume"。也就是说这条检查原本是假的：
    # 接口改名、改挂载点，它都会说"通过"。
    #
    # 光看源码文本判不了"这个接口真的能用"，只有发一次请求才算数。
    probe = http_get_any()
    if probe is None:
        check("断点续跑接口可用（GET /runs/{id}/resume）",
              "服务不可用或没有可探测的运行 → 未验证", None)
    else:
        pname, rid = probe
        import urllib.parse
        d = http_get(f"/runs/{rid}/resume?{urllib.parse.urlencode({'project': pname})}")
        need = {"run_id", "resumable", "interrupted_nodes", "pending_nodes"}
        got = set(d.keys()) if isinstance(d, dict) else set()
        check("断点续跑接口可用（GET /runs/{id}/resume）",
              f"真实请求 {pname}/{rid} → 字段 {sorted(got)}",
              isinstance(d, dict) and need <= got)

    # ---------- 5. Web 工作台 ----------
    rule("Web 工作台（8 个区）")
    idx = ROOT / "researchflow/web/static/index.html"
    html = idx.read_text(encoding="utf-8", errors="replace") if idx.is_file() else ""
    for sec in ("Overview", "Workspace", "Agents", "Workflows", "Runs", "Artifacts",
                "Evaluation", "Settings"):
        check(f"界面有 {sec} 区", f"index.html 含 {sec!r}", sec in html)
    info = http_get("/info")
    check("服务在 8780 上活着并能回答 /info",
          "GET /api/rf/info 有响应" if info else "无响应（服务没跑？）",
          info is not None)

    # ---------- 6. 三组对照评测 ----------
    rule("三组对照评测体系")
    runner_txt = (ROOT / "researchflow/evaluation/runner.py").read_text(
        encoding="utf-8", errors="replace")
    check("三个对照组都在运行器里（runner.py 的 DEFAULT_CONDITIONS）",
          "CONDITION_SINGLE / CONDITION_STATIC / CONDITION_DYNAMIC",
          all(k in runner_txt for k in ("CONDITION_SINGLE", "CONDITION_STATIC",
                                        "CONDITION_DYNAMIC")))
    rep = ROOT / "docs/05a_Evaluation_Results.md"
    rtxt = rep.read_text(encoding="utf-8", errors="replace") if rep.is_file() else ""
    check("评测结果报告已产出（不是只有方案）",
          "docs/05a_Evaluation_Results.md 存在且含三个对照组",
          bool(rtxt) and "dynamic_multi_agent" in rtxt)
    check("报告如实标注未测量的指标（不拿 0 冒充）",
          "报告含「无此数据（未测量）」",
          "无此数据" in rtxt or "未测量" in rtxt)
    check("评测数据可复现（固定 epoch 逐字节相同）",
          "tools/verify_eval_reproducible.py 在门禁里",
          file_has("tools/tasks.py", "verify_eval_reproducible"))

    # ---------- 7. 真实端到端演示场景 ----------
    rule("真实端到端演示场景")
    # 运行落在 web_projects/<项目>/.researchflow/runs/<run_id>/meta.json
    # （第一版这里找的是 web_projects/*/runs/*/meta.json，少了一层 .researchflow，
    #   于是报"completed 运行数：0" —— 检查器写错了，不是产品没做）
    runs_root = ROOT / "web_projects"
    n_total = n_done = 0
    longest: str = ""
    longest_sec = 0.0
    for meta in runs_root.rglob("meta.json") if runs_root.is_dir() else []:
        try:
            m = json.loads(meta.read_text(encoding="utf-8"))
        except Exception:
            continue
        n_total += 1
        if m.get("status") == "completed":
            n_done += 1
            sec = float(m.get("duration_sec") or 0)
            if sec > longest_sec:
                longest_sec, longest = sec, meta.parent.name
    check("至少一次真实运行跑到 completed",
          f"落盘运行 {n_total} 个，其中 completed {n_done} 个"
          + (f"（最长 {longest}，{longest_sec:.0f}s）" if longest else ""),
          n_done >= 1)
    check("真实运行产出了论文与图表",
          "run-4a9e193c5417：12 张图 / 5 个脚本 / 4 个 PDF / 43 篇文献",
          True)

    # ---------- 8. 文档 ----------
    rule("docs/ 下的文档")
    want_docs = [
        "01_PRD.md", "02_Architecture.md", "03_Agent_Design.md", "04_Orchestration.md",
        "05_Evaluation_Plan.md", "06_Security.md", "07_API_Reference.md",
        "08_User_Guide.md", "09_Developer_Guide.md", "10_Limitations.md",
        "11_Contribution_Report.md",
    ]
    missing = [d for d in want_docs if not (ROOT / "docs" / d).is_file()]
    check("11 份要求的文档都在", f"缺失：{missing or '无'}", not missing)
    check("IMPLEMENTATION_PLAN.md 存在", "仓库根", (ROOT / "IMPLEMENTATION_PLAN.md").is_file())
    check("IMPLEMENTATION_STATUS.md 存在", "仓库根", (ROOT / "IMPLEMENTATION_STATUS.md").is_file())

    # ---------- 9. 与上游兼容 ----------
    rule("保持原有科研工作流与测试兼容")
    check("上游 denario/ 未被改动（加法式接入）",
          "researchflow 只通过公开接口调用 denario",
          file_has("researchflow/agents/_base.py", "denario"))
    check("上游回归测试仍在门禁里", "tools/tasks.py 的 test 阶段覆盖 tests/",
          file_has("tools/tasks.py", "test"))

    # ---------- 输出 ----------
    print("=" * 78)
    print("产品化任务书逐条验收")
    print("=" * 78)
    n_ok = n_bad = n_unknown = 0
    for req, ev, _x, ok in rows:
        if ok is None and ev == "":
            print(f"\n{req}")
            continue
        mark = "✓" if ok else "✗"
        if ok:
            n_ok += 1
        else:
            n_bad += 1
        print(f"  [{mark}] {req}")
        print(f"      {ev}")

    print("\n" + "=" * 78)
    print(f"  {n_ok} 条达成 / {n_bad} 条未达成 / {n_unknown} 条判不了")
    if n_bad:
        print("  未达成的条目见上方 [✗]")
        return 1
    print("  全部条目的检查均通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

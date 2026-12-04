"""对运行中的 ResearchFlow 服务做端到端 HTTP 验证。

用 Python 的 urllib 而不是 PowerShell 的 Invoke-RestMethod：
后者会把 UTF-8 显示成乱码，让人误判"中文坏了"（这个坑本项目踩过）。
这里直接按字节校验，避免把控制台的编码问题当成服务的问题。

## 这个脚本**不**负责验证编排逻辑

写这一节是因为它曾经把职责搞混，导致 5 项假失败。

脚本早期提交的是 ``template_only=true`` 的运行，并假设"不调 LLM
所以会很快失败"（当时 ``template_only`` 确实是个空开关，D1）。
``template_only`` 修好之后，模板计划会**真的执行**：
``researcher`` 节点照样调模型，一次 run 是十分钟量级而不是 90 秒。
于是"等待运行完成 + 4 项依赖它结果的检查"全部超时失败 ——
**失败原因是指令过时，不是服务坏了。**

现在职责划清：

* **这个脚本**：接口契约 —— 路由、状态码、错误码、字段形状、
  UTF-8 字节、404/400 语义、落盘文件名。这些都能在 run 结束前或
  失败后照样检查（计划快照在规划阶段就写盘了）。
* **编排逻辑**：由 ``tests/test_researchflow_orchestrator.py`` 用桩 Agent
  离线验证 —— 34 个用例覆盖顺序、并行、条件、重试、返工、终止、
  事件流、预算，**毫秒级且确定性**，
  含"默认 10 节点模板离线全跑通"。
* **真实 LLM 全流程**：由 ``tools/run_e2e.py`` 负责，见 IMPLEMENTATION_STATUS §5.6。

所以这里**不要求 run 成功**：``failed`` 只要原因清楚，也是合法终态。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "http://127.0.0.1:8780"
results: list[tuple[str, bool, str]] = []


def call(method: str, path: str, data: dict | None = None, raw: bytes | None = None,
         ctype: str | None = None, timeout: float = 60.0):
    url = BASE + path
    body = raw
    headers = {}
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        ctype = "application/x-www-form-urlencoded"
    if ctype:
        headers["Content-Type"] = ctype
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
            return resp.status, payload
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def js(payload: bytes):
    return json.loads(payload.decode("utf-8"))


def check(name: str, fn):
    try:
        detail = fn()
        results.append((name, True, str(detail or "")))
    except Exception as exc:
        import traceback

        results.append((name, False, f"{type(exc).__name__}: {exc}"))
        print(f"\n!!! {name}")
        traceback.print_exc()


# ---------------------------------------------------------------- 基础

def t_info():
    code, body = call("GET", "/api/rf/info")
    assert code == 200, f"HTTP {code}: {body[:300]}"
    d = js(body)
    assert d["agents"] == 7, f"应注册 7 个 Agent，实际 {d['agents']}"
    assert "has_data" in d["conditions"], d["conditions"]
    assert d["execution"]["is_sandbox"] is False, "必须如实声明不是沙箱"
    assert d["honesty"]["cost_unknown_is_none"] is True
    return f"agents={d['agents']} 条件={len(d['conditions'])} 沙箱={d['execution']['is_sandbox']}"


def t_index():
    code, body = call("GET", "/rf")
    assert code == 200, f"HTTP {code}"
    text = body.decode("utf-8")
    assert "ResearchFlow" in text, "页面里没有品牌名"
    assert "多智能体科研协同平台" in text, "中文丢失（编码问题）"
    assert "/api/rf" in text, "页面没有指向 RF API"
    return f"{len(body):,} 字节，中文完好"


def t_cjk_bytes():
    """字节级校验中文：'多智能体科研协同平台' 的 UTF-8 编码。"""
    code, body = call("GET", "/rf")
    expected = "多智能体科研协同平台".encode("utf-8")
    assert expected in body, "页面字节流里找不到期望的中文序列"
    return f"UTF-8 序列 {expected.hex()[:24]}… 存在"


def t_agents():
    code, body = call("GET", "/api/rf/agents")
    assert code == 200, f"HTTP {code}"
    d = js(body)
    ids = sorted(a["agent_id"] for a in d["agents"])
    want = sorted(["planner", "literature", "researcher", "engineer", "analyst", "reviewer", "writer"])
    assert ids == want, f"Agent 列表不符: {ids}"
    # catalog 不该泄露 system_prompt
    for a in d["agents"]:
        assert "system_prompt" not in a, f"{a.get('agent_id')} 泄露了 system_prompt"
    return "、".join(ids)


def t_agent_detail():
    code, body = call("GET", "/api/rf/agents/engineer")
    assert code == 200, f"HTTP {code}"
    d = js(body)
    assert d["executes_code"] is True
    assert "code_execution" in d["allowed_tools"]
    assert d["system_prompt"], "system_prompt 为空"
    assert d["system_prompt_effective"] is True
    assert d["input_schema"], "input_schema 为空"
    # 其他 Agent 不该有代码执行权限
    code2, body2 = call("GET", "/api/rf/agents/writer")
    d2 = js(body2)
    assert d2["executes_code"] is False, "writer 不该有代码执行权限"
    assert "code_execution" not in d2["allowed_tools"]
    return f"engineer 有 code_execution；writer 没有。提示词 {len(d['system_prompt'])} 字符"


def t_unknown_agent():
    code, _ = call("GET", "/api/rf/agents/no_such_agent")
    assert code == 404, f"未知 Agent 应返回 404，实际 {code}"
    return "未知 Agent → 404"


# ---------------------------------------------------------------- 运行

STATE: dict = {}


def t_create_project():
    name = "RF演示_污染物迁移"
    code, body = call("POST", "/api/projects", {"name": name, "question": "测试用"})
    # 已存在时也会返回非 200，这里容忍
    if code != 200:
        code2, body2 = call("GET", "/api/projects")
        names = [p["name"] for p in js(body2)["projects"]]
        assert name in names, f"项目创建失败且不存在: {code} {body[:200]}"
    STATE["project"] = name
    return name


def t_submit_template_run():
    """提交一次 ``template_only`` 运行。

    ``template_only`` 的语义是"**跳过 Planner**，直接用默认模板"——
    不是"跳过所有模型调用"。节点本身该调模型还是照调（这是对的行为：
    模板只替代规划，不替代执行）。

    所以这里刻意把 ``allow_code_execution`` 设为 False，
    让运行在 Engineer 节点因"未授权执行代码"而停下 —— 这是**快速路径**，
    能验证到编排、条件、事件、落盘，而不必等完整十分钟。
    """
    code, body = call(
        "POST",
        "/api/rf/runs",
        {
            "project": STATE["project"],
            "requirement": "验证编排链路：合成数据上的污染物迁移分析。",
            "workflow": "dynamic_multi_agent",
            "template_only": "true",
            "options": json.dumps({"allow_code_execution": False, "has_uploads": False}),
            "max_parallel": "2",
        },
    )
    assert code == 200, f"HTTP {code}: {body[:400]}"
    d = js(body)
    STATE["run_id"] = d["run_id"]
    return d["run_id"]


def t_wait_run():
    """等 run 进入**终态**并拿到落盘状态。

    这里刻意**不要求成功**。验证项目没有真实数据也没有配好的模型调用，
    所以 run 走到某个节点失败是**预期**结果 —— 那恰好能验证
    "失败被如实记录，且依赖被阻断的下游不会硬跑"。

    窗口给 600 秒：调度器与真实节点（researcher 会真的调模型）
    比早期"不调模型所以很快"的假设慢得多。
    """
    rid = STATE["run_id"]
    deadline = time.time() + 600
    last = None
    while time.time() < deadline:
        code, body = call("GET", f"/api/rf/runs/{rid}?project=" + urllib.parse.quote(STATE["project"]))
        assert code == 200, f"HTTP {code}"
        last = js(body)
        # 终态判据：没有存活线程、且已落盘结果
        if not last.get("alive") and last.get("result"):
            break
        time.sleep(2.0)
    assert last is not None, "一次状态都没取到"
    STATE["run"] = last
    assert last.get("result") is not None, (
        f"运行未在 600 秒内进入终态；状态={last.get('status')} 事件={last.get('n_events')}"
    )
    # 无论成功失败，结果里必须有非空的结束原因 —— 不能只给一个状态码
    reason = last["result"].get("reason") or ""
    assert reason, f"终态必须带结束原因，实际 result={last['result']}"
    return f"status={last['status']} 原因={reason[:60]}"


def t_run_structure():
    d = STATE["run"]
    plan = d["plan"]
    assert plan is not None, "没有计划快照"
    assert len(plan["nodes"]) == 10, f"默认模板应有 10 个节点，实际 {len(plan['nodes'])}"
    assert plan["source"] == "template", f"template_only 时计划来源应为 template，实际 {plan['source']}"
    assert d["n_events"] > 0, "没有任何事件"
    # plan 节点不该被重复执行（这是我修过的一个真实缺陷）
    plan_node = [n for n in plan["nodes"] if n["id"] == "plan"][0]
    assert plan_node["status"] == "completed", f"plan 节点状态应为 completed，实际 {plan_node['status']}"
    assert plan_node["attempts"] <= 1, f"plan 节点被执行了 {plan_node['attempts']} 次（应最多 1 次）"
    return f"10 节点，plan 节点 attempts={plan_node['attempts']}，事件 {d['n_events']} 条"


def t_stage_payload_reaches_handler():
    """节点级 payload 必须出现在计划快照里。

    这是"同一个 Agent 承担两个阶段"的实现基础。若没传到位，
    Researcher 的两个节点会拿到同一个默认 stage，methods 阶段就会静默做错事。
    """
    d = STATE["run"]
    nodes = {n["id"]: n for n in d["plan"]["nodes"]}
    assert nodes["researcher"]["agent_id"] == "researcher"
    assert nodes["methods"]["agent_id"] == "researcher"
    assert nodes["researcher"]["payload"].get("stage") == "idea", (
        f"researcher 节点的 stage 应为 idea，实际 {nodes['researcher']['payload']}"
    )
    assert nodes["methods"]["payload"].get("stage") == "methods", (
        f"methods 节点的 stage 应为 methods，实际 {nodes['methods']['payload']}"
    )
    return "researcher→idea、methods→methods 的节点载荷已进计划快照"


def t_literature_after_idea():
    """literature 必须排在 idea 阶段之后（上游硬性约束）。

    ``run_literature`` 第一行就调 ``state.read_idea()``，
    idea.md 不存在时抛 FileNotFoundError。所以依赖方向必须是
    researcher(idea) → literature → methods。排错时实跑会直接失败。
    """
    d = STATE["run"]
    nodes = {n["id"]: n for n in d["plan"]["nodes"]}
    assert "researcher" in nodes["literature"]["depends_on"], (
        f"literature 应依赖 researcher(idea)，实际依赖 {nodes['literature']['depends_on']}"
    )
    assert "literature" in nodes["methods"]["depends_on"], (
        f"methods 应依赖 literature，实际依赖 {nodes['methods']['depends_on']}"
    )
    return "researcher → literature → methods 的依赖方向正确"


def t_skip_by_condition():
    """条件节点的判定与"取不到数据就跳过"的语义。

    分两种情况断言，都不预设 run 成功：

    * 条件节点**执行过** → 必须有确定结论（不能悬着）；
    * 条件为假导致下游跳过 → 被跳过的节点必须带**原因**，
      不允许"悄悄跳过"。

    这样即使 run 因为别的节点失败，条件路由的正确性照样被验证 ——
    因为它发生在失败节点之前。

    ## 关于 check_data 的已知缺口（D39）—— 读这段，否则会高估本检查

    ``check_data`` 目前**恒为真**且**没有任何下游**，所以下面
    "条件节点必须有确定结论"那一条对它而言是**恒真**的：它永远
    ``completed``，也永远跳不了任何人。

    也就是说，本函数对 ``check_data`` **不具备证伪能力**。
    真正有证伪能力的是 ``needs_code``（它一旦为假，
    engineer/analyst/reviewer/writer 会被级联跳过，且必须带 skip_reason）。

    这里的诚实做法是**把这件事写出来**，而不是让读者以为
    "check_data 这一项通过了 = 数据可用性路由是对的"。
    "缺口未被静默改变"由 ``tools/verify_agents.py`` 的
    「已知路由缺口」检查单独钉住。
    """
    d = STATE["run"]
    nodes = {n["id"]: n for n in d["plan"]["nodes"]}
    cond = nodes.get("check_data")
    assert cond is not None, f"模板里应有 check_data 条件节点，现有 {sorted(nodes)}"

    if cond["status"] == "pending":
        # 条件节点还没轮到（被上游失败阻断）—— 这是合法情况，如实说明
        return "check_data 未执行（status=pending），本次未验证条件路由"

    assert cond["status"] in ("completed", "skipped", "failed"), (
        f"条件节点状态异常: {cond['status']}"
    )
    skipped = [n["id"] for n in d["plan"]["nodes"] if n["status"] == "skipped"]
    # 每一个被跳过的节点都必须能解释为什么被跳过
    for n in d["plan"]["nodes"]:
        if n["status"] == "skipped":
            assert n.get("skip_reason"), (
                f"节点 {n['id']} 被跳过但没有 skip_reason —— 用户无法知道为什么"
            )

    # 具名条件如果也在计划里，它的证伪能力比 check_data 强，一并核对
    has_needs_code = "needs_code" in nodes
    if has_needs_code:
        nc = nodes["needs_code"]
        down_skipped = [
            nid for nid in ("engineer", "analyst", "reviewer", "writer")
            if nid in nodes and nodes[nid]["status"] == "skipped"
        ]
        if nc["status"] == "completed" and down_skipped:
            # needs_code 为假时下游必须带原因 —— 这条才是真的在测条件路由
            for nid in down_skipped:
                assert nodes[nid].get("skip_reason"), (
                    f"needs_code 导致 {nid} 被跳过，但没有 skip_reason"
                )
            return (
                f"needs_code 生效：级联跳过 {down_skipped}（均带原因）；"
                f"check_data={cond['status']}（恒真且无下游，见 D39）"
            )

    return (
        f"check_data={cond['status']}；被跳过节点 {skipped}"
        "（注意：check_data 恒为真且无下游，本条不构成对条件路由的验证，见 D39）"
    )


def t_budget_honesty():
    """成本未配置价格时必须标记为不完整，而不是显示 0。"""
    b = STATE["run"]["budget"]
    assert b is not None, "没有预算信息"
    assert "cost_complete" in b, f"预算里缺少 cost_complete: {b}"
    if b.get("unpriced_calls", 0) > 0:
        assert b["cost_complete"] is False, "有未计价调用时 cost_complete 必须为 False"
    return f"tokens={b.get('tokens_used')} cost_complete={b.get('cost_complete')} unpriced={b.get('unpriced_calls')}"


def t_events_incremental():
    """增量事件拉取：after_seq 之后只返回更新的。"""
    rid = STATE["run_id"]
    proj = urllib.parse.quote(STATE["project"])
    code, body = call("GET", f"/api/rf/runs/{rid}/events?project={proj}&after_seq=0")
    assert code == 200
    all_ev = js(body)["events"]
    assert all_ev, "没有事件"
    seqs = [e["seq"] for e in all_ev]
    assert seqs == sorted(seqs), "事件 seq 不是单调递增"

    mid = seqs[len(seqs) // 2]
    code2, body2 = call("GET", f"/api/rf/runs/{rid}/events?project={proj}&after_seq={mid}")
    later = js(body2)["events"]
    assert all(e["seq"] > mid for e in later), f"增量拉取返回了 seq <= {mid} 的事件"
    return f"共 {len(all_ev)} 条；after_seq={mid} 返回 {len(later)} 条，全部更大"


def t_persistence_on_disk():
    """运行必须落盘，且磁盘上的文件名与接口说的是同一套。

    这里**只要求规划阶段就该写好的三个文件**（meta/plan/events），
    因为 ``context.json`` 与 ``result.json`` 是 run 结束时才写的 ——
    run 中途或失败时它们可能还不存在。早期版本一律要求 5 个文件，
    于是"run 没跑完"会被误报成"落盘不完整"。
    """
    from pathlib import Path

    root = Path("web_projects") / STATE["project"] / ".researchflow" / "runs" / STATE["run_id"]
    assert root.is_dir(), f"没有落盘目录: {root}"

    # 规划阶段必定写盘的
    for f in ("meta.json", "plan.json", "events.jsonl"):
        assert (root / f).is_file(), f"缺少 {f}（规划阶段就该有）"

    n_disk = sum(
        1
        for line in (root / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    )
    assert n_disk > 0, "events.jsonl 是空的 —— 过程无法追溯"

    # 终态之后这两个也必须存在
    extra = []
    if not STATE["run"].get("alive") and STATE["run"].get("result"):
        for f in ("context.json", "result.json"):
            assert (root / f).is_file(), f"run 已进终态，但缺少 {f}"
            extra.append(f)
    return f"落盘 meta/plan/events 齐备（events {n_disk} 行）" + (
        f"；终态文件 {'、'.join(extra)} 也在" if extra else "；run 未进终态，终态文件暂不要求"
    )


def t_list_runs():
    code, body = call("GET", "/api/rf/runs?project=" + urllib.parse.quote(STATE["project"]))
    assert code == 200
    runs = js(body)["runs"]
    assert any(r["run_id"] == STATE["run_id"] for r in runs), "列表里找不到刚提交的运行"
    return f"{len(runs)} 个运行"


def t_resume_check():
    code, body = call(
        "GET",
        f"/api/rf/runs/{STATE['run_id']}/resume?project=" + urllib.parse.quote(STATE["project"]),
    )
    assert code == 200, f"HTTP {code}: {body[:300]}"
    d = js(body)
    assert "resumable" in d
    assert "interrupted_nodes" in d
    return f"resumable={d['resumable']} 中断节点={d['interrupted_nodes']} 待处理={len(d['pending_nodes'])}"


def t_artifact():
    """产物接口：列表能列出来、单个能取到、类型对。

    这里用 ``plan_nodes`` 做样本 —— 它在**规划阶段**就写进产物库了，
    所以 run 失败或被阻断时它依然在。早期版本对一个"跑完的 run"
    取产物，于是 run 没跑完就全项失败。
    """
    rid = STATE["run_id"]
    proj = urllib.parse.quote(STATE["project"])
    code, body = call("GET", f"/api/rf/runs/{rid}?project={proj}")
    d = js(body)
    arts = d.get("artifacts_summary") or {}
    assert arts, "没有产物"

    # plan_nodes 一定存在（规划阶段写入，与 run 是否成功无关）
    assert "plan_nodes" in arts, f"缺少 plan_nodes，现有: {sorted(arts)[:20]}"
    code2, body2 = call(
        "GET", f"/api/rf/runs/{rid}/artifact?project={proj}&name=plan_nodes"
    )
    assert code2 == 200, f"HTTP {code2}: {body2[:300]}"
    a = js(body2)
    assert a["type"] == "json", f"plan_nodes 应是 json，实际 {a['type']}"
    # 节点数要跟计划快照一致 —— 两边不一致说明产物库与计划脱节
    n_plan = len(d["plan"]["nodes"])
    assert len(a["value"]) == n_plan, (
        f"plan_nodes 有 {len(a['value'])} 项，而计划快照有 {n_plan} 个节点"
    )
    return f"{len(arts)} 个产物；plan_nodes {len(a['value'])} 项与计划快照一致"


def t_artifact_404():
    rid = STATE["run_id"]
    proj = urllib.parse.quote(STATE["project"])
    code, body = call("GET", f"/api/rf/runs/{rid}/artifact?project={proj}&name=no_such_artifact")
    assert code == 404, f"不存在的产物应 404，实际 {code}"
    d = js(body)
    assert "现有" in d["detail"], "404 信息里应提示有哪些可用产物"
    return "未知产物 → 404 且提示可选值"


def t_delete_needs_confirm():
    code, body = call(
        "DELETE",
        f"/api/rf/runs/{STATE['run_id']}?project=" + urllib.parse.quote(STATE["project"]),
    )
    assert code == 400, f"缺少 confirm 时应 400，实际 {code}"
    return "缺 confirm → 400（防误删）"


def t_bad_options():
    code, body = call(
        "POST",
        "/api/rf/runs",
        {
            "project": STATE["project"],
            "requirement": "x",
            "options": "{不是合法 json",
            "template_only": "true",
        },
    )
    assert code == 400, f"非法 options 应 400，实际 {code}"
    return "非法 options → 400"


def t_empty_requirement():
    """需求为空且项目里没有 input.md 时应拒绝，而不是拿空需求去跑。"""
    code, body = call(
        "POST",
        "/api/rf/runs",
        {"project": STATE["project"], "requirement": "   ", "template_only": "true"},
    )
    # 项目里可能有 input.md（前面的测试没写），所以两种结果都算对，
    # 但若返回 200 则必须证明它真的读到了 input.md
    if code == 200:
        rid = js(body)["run_id"]
        code2, body2 = call("GET", f"/api/rf/runs/{rid}?project=" + urllib.parse.quote(STATE["project"]))
        meta = js(body2).get("meta") or {}
        assert (meta.get("requirement") or "").strip(), (
            "接受了空需求却没有从 input.md 读到内容 —— 会用空需求去跑"
        )
        return f"回退到 input.md（{len(meta['requirement'])} 字符）"
    assert code == 400, f"空需求应 400，实际 {code}"
    return "空需求 → 400"


def t_unknown_condition_is_error():
    """未知条件名必须报错，不能静默当 False。这是编排层的行为，这里做接口层核对。"""
    from researchflow.orchestrator.engine import UnknownConditionError, resolve_condition

    try:
        resolve_condition("typo_cond", {}, {})
    except UnknownConditionError:
        return "未知条件名抛 UnknownConditionError"
    raise AssertionError("未知条件名没有抛错")


def main() -> int:
    print("=" * 74)
    print("ResearchFlow API 端到端验证")
    print("=" * 74)

    check("服务信息 /info", t_info)
    check("产品前端页 /rf", t_index)
    check("中文 UTF-8 字节级校验", t_cjk_bytes)
    check("Agent 目录", t_agents)
    check("Agent 详情与权限", t_agent_detail)
    check("未知 Agent → 404", t_unknown_agent)
    check("创建项目", t_create_project)
    check("提交任务（template_only）", t_submit_template_run)
    check("等待运行完成", t_wait_run)
    check("运行结构（10 节点 / plan 不重复执行）", t_run_structure)
    check("节点载荷区分 Researcher 两阶段", t_stage_payload_reaches_handler)
    check("literature 排在 idea 之后", t_literature_after_idea)
    check("条件跳过生效", t_skip_by_condition)
    check("成本统计的诚实性", t_budget_honesty)
    check("事件增量拉取", t_events_incremental)
    check("磁盘落盘完整", t_persistence_on_disk)
    check("运行列表", t_list_runs)
    check("断点续跑检查", t_resume_check)
    check("产物读取", t_artifact)
    check("未知产物 → 404", t_artifact_404)
    check("删除需 confirm", t_delete_needs_confirm)
    check("非法 options → 400", t_bad_options)
    check("空需求的处理", t_empty_requirement)
    check("未知条件名报错", t_unknown_condition_is_error)

    print("=" * 74)
    width = max(len(n) for n, _, _ in results) + 2
    ok = 0
    for name, passed, detail in results:
        print(f"  {'[OK]  ' if passed else '[FAIL]'} {name:<{width}} {detail}")
        ok += passed
    print("=" * 74)
    print(f"通过 {ok}/{len(results)}")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.path.insert(0, ".")
    raise SystemExit(main())

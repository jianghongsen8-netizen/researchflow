"""在前端页面**真实执行** 8 个视图函数，捕获运行时错误。

## 为什么不能只做语法检查

`tools/check_frontend_syntax.py` 用 `node --check` 证明脚本"能解析"。
但下面这些全都语法合法、一执行就炸：

* 调用了不存在的函数 → `ReferenceError`
* 读了 `S.xxx` 但那个键没被赋值 → `undefined` 一路拼进 HTML，页面出现
  字面量 "undefined" 或整块空白
* 数字格式化拿到 `undefined` → 页面上出现 `NaN`

这几种在浏览器里的表现是**白屏、空白区、或满屏 undefined**，
而它们不会让 `node --check` 失败。

## 做法

把 index.html 里的 `<script>` 抽出来，在一个**沙箱 context** 里真正执行，
然后带着几种典型状态调用每个视图函数，检查返回的 HTML。

沙箱里塞了最小 DOM 桩（document / window / location / fetch），
足以让脚本跑到底；`fetch` 返回空数据，避免真的去请求服务。

## 这一步能证明什么、不能证明什么

能：**视图函数在无异常的情况下返回了像样的 HTML**。
不能：**样式是否正确、点击行为是否如预期** —— 那需要真实浏览器。
所以它是"冒烟测试"，不是"界面验收"。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "researchflow" / "web" / "static" / "index.html"

ELECTRON_CANDIDATES = [
    Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "DSH Desktop" / "DSH Desktop.exe",
    Path(r"C:\Program Files\DSH Desktop\DSH Desktop.exe"),
]

#: 页面 → 视图函数。
#:
#: V2.0 的导航是「科研工作空间 / 高级管理」两区九个条目，但**视图函数的
#: 名字刻意没有跟着改**：``tools/verify_agents.py``、
#: ``tests/test_web_frontend.py`` 与 ``tools/run_e2e.py`` 都按这些名字找东西，
#: 改名会让三处门禁同时失效，而收益只是"名字更好看"。
#:
#: ``Workspace`` 这一项现在指向 ``vProjects``（研究项目页）：
#: 旧的信息架构里"工作区"是「项目 + 运行 + 产物」一大坨，V2.0 把它拆成了
#: 研究项目 / 任务中心 / 研究成果三页，三页都在下面的清单里各占一项。
#: 旧视图函数 ``vWorkspace`` 仍然保留并映射到研究项目页，
#: 因为旧书签 ``#workspace`` 必须还能打开 —— 直接删掉会变成"点进去空白页"。
SECTIONS = [
    ("Overview", "vOverview"),
    ("Workspace", "vProjects"),
    ("Agents", "vAgents"),
    ("Workflows", "vWorkflows"),
    ("Runs", "vTasks"),
    ("Artifacts", "vArtifacts"),
    ("Evaluation", "vEval"),
    ("Settings", "vSettings"),
]

#: 每个视图最小可接受的 HTML 长度（太短说明走了空分支）
MIN_LEN = 200

HARNESS = r"""
const fs = require("fs");
const vm = require("vm");

const html = fs.readFileSync(process.argv[2], "utf8");
const m = html.match(/<script>([\s\S]*?)<\/script>/);
if (!m) { console.log(JSON.stringify({fatal: "no <script> block"})); process.exit(0); }
const src = m[1];

/* ---- 最小 DOM 桩 ----
 * 用一个"什么都能接受"的 Proxy：任何属性访问返回自身，任何调用返回自身，
 * 需要具体值时（value / length）给一个安全的默认。
 * 目的只是让脚本跑到底，不是为了模拟真实 DOM。
 */
function makeEl(tag) {
  const node = {
    tagName: tag || "div",
    value: "",
    innerHTML: "",
    textContent: "",
    checked: false,
    style: {},
    classList: { add(){}, remove(){}, toggle(){}, contains(){ return false; } },
    children: [],
    setAttribute(){}, getAttribute(){ return null; },
    addEventListener(){}, removeEventListener(){},
    appendChild(c){ this.children.push(c); return c; },
    removeChild(){}, focus(){}, blur(){}, click(){},
    setSelectionRange(){}, scrollIntoView(){}, insertAdjacentHTML(){},
    querySelector(){ return null; }, querySelectorAll(){ return []; },
    closest(){ return null; }, remove(){}, contains(){ return false; },
  };
  return node;
}

const document = {
  getElementById(){ return makeEl(); },
  querySelector(){ return null; },
  querySelectorAll(){ return []; },
  createElement(t){ return makeEl(t); },
  addEventListener(){},
  body: makeEl("body"),
  documentElement: makeEl("html"),
};

const location = { hash: "", href: "http://127.0.0.1:8780/rf", replace(){} };

const storage = {
  _d: {},
  getItem(k){ return this._d[k] === undefined ? null : this._d[k]; },
  setItem(k, v){ this._d[k] = String(v); },
  removeItem(k){ delete this._d[k]; },
};

const window = {
  location, document, localStorage: storage,
  addEventListener(){}, setTimeout, setInterval,
  clearTimeout, clearInterval,
  history: { replaceState(){}, pushState(){} },
};

/* fetch 一律返回空数据：既不真的请求服务，也保证 boot() 不抛异常 */
/* 续跑链路要检查提交出去的表单，所以 fetch 会把捕获到的请求记下来 */
var __captured = [];
function fakeFetch(path, opts) {
  let body = {};
  const p = String(path || "");
  __captured.push({ path: p, method: (opts && opts.method) || "GET",
                    body: (opts && opts.body) || null });
  if (p.indexOf("/resume") >= 0) {
    body = { run_id: "run-abc123", resumable: true,
             interrupted_nodes: ["analysis_implementation"], pending_nodes: ["quality_review"],
             note: "" };
  } else if (p.indexOf("/runs") >= 0 && (opts && opts.method) === "POST") {
    body = { run_id: "run-new999", status: "pending", project: "演示项目" };
  } else if (p.indexOf("/runs") >= 0) body = { runs: [] };
  else if (p.indexOf("/agents") >= 0) body = { agents: [] };
  else if (p.indexOf("/projects") >= 0) body = { projects: [] };
  else if (p.indexOf("/info") >= 0) {
    body = { ok: true, version: "test", agents: 7, conditions: [],
             workflows: {}, execution: {}, honesty: {} };
  }
  return Promise.resolve({
    ok: true, status: 200,
    json: () => Promise.resolve(body),
    text: () => Promise.resolve(JSON.stringify(body)),
  });
}

/* FormData 的最小实现：只需能 append 与遍历，用来检查前端提交了什么 */
function FakeFormData(){
  this._e = [];
  this.append = function(k, v){ this._e.push([String(k), String(v)]); };
  this.get = function(k){
    for (var i = 0; i < this._e.length; i++) if (this._e[i][0] === k) return this._e[i][1];
    return null;
  };
  this.entries = function(){ return this._e.slice(); };
}

/* confirm 一律同意，toast 忽略 —— 我们要测的是"提交了什么"，不是弹窗 */
function fakeConfirm(){ return true; }

const sandbox = {
  document, window, location, localStorage: storage,
  fetch: fakeFetch,
  FormData: FakeFormData,
  confirm: fakeConfirm,
  alert: function(){},
  console, JSON, Math, Date, Object, Array, String, Number, Boolean,
  parseInt, parseFloat, isNaN, encodeURIComponent, decodeURIComponent,
  setTimeout, setInterval, clearTimeout, clearInterval, RegExp, Error,
  Promise, Map, Set, Intl, URL,
};
sandbox.globalThis = sandbox;
sandbox.self = sandbox;

const ctx = vm.createContext(sandbox);
try {
  vm.runInContext(src, ctx, { filename: "index.html<script>" });
} catch (e) {
  console.log(JSON.stringify({fatal: "boot 阶段抛异常: " + (e && e.message)}));
  process.exit(0);
}

/* ---- 驱动视图函数 ---- */
const SECTIONS = __SECTIONS__;
const STATE = __STATE__;

const out = { views: [], fatal: null };
for (const [name, fn] of SECTIONS) {
  const rec = { section: name, fn: fn };
  try {
    // 把状态灌进沙箱：脚本里 S 是 const，只能改它的属性
    const S = vm.runInContext("S", ctx);
    for (const k of Object.keys(STATE)) S[k] = JSON.parse(JSON.stringify(STATE[k]));

    const f = vm.runInContext(fn, ctx);
    if (typeof f !== "function") { rec.error = fn + " 不是函数（未定义？）"; out.views.push(rec); continue; }
    const htmlOut = f();
    if (typeof htmlOut !== "string") { rec.error = "返回的不是字符串，而是 " + typeof htmlOut; }
    else {
      rec.len = htmlOut.length;
      rec.undefined_hits = (htmlOut.match(/undefined/g) || []).length;
      rec.nan_hits = (htmlOut.match(/NaN/g) || []).length;
            rec["has_h1"] = /<h1>/.test(htmlOut);
      /* 空状态判定放在 JS 侧算好再传回来 —— HTML 不跨进程传（可能很大） */
      rec["is_empty_state"] = htmlOut.indexOf('class="empty"') >= 0;
      rec["snippet"] = htmlOut.replace(/<[^>]*>/g, " ").replace(/\s+/g, " ").trim().slice(0, 60);
      /* 把 HTML 也留一份，供上头做**语义**断言。
         只留关心的视图，避免把几万字符搬进 JSON。

         **新增语义断言时必须同时在这里登记视图名** ——
         否则 rec.html 不存在，上头 `if name == "X" and v.get("html")`
         会因短路而**永远不执行**，检查照样全绿。
         这个坑我踩过一次：断言写好了、视图名也终于改对了，
         却因为这里没登记而一次都没跑过。 */
      if (name === "Evaluation") rec.html = htmlOut;
      /* Overview 也要留一份：已中断的运行必须在总览上被单独提示，
         否则用户只会看到一个"运行中"的假象。 */
      if (name === "Overview") rec.html = htmlOut;
      /* Workspace（研究项目）：要断言"内部项目被隐藏"这件事真的说出来了。
         见 check_frontend_runtime.py 里 `name == "Workspace"` 那一节。 */
      if (name === "Workspace") rec.html = htmlOut;
    }
  } catch (e) {
    rec.error = (e && e.name ? e.name + ": " : "") + (e && e.message);
  }
  out.views.push(rec);
}
/* ---- 驱动「从断点续跑」这条动作链路 ----
 *
 * 这条检查是**真实缺陷的回归守卫**：前端原来读 ``meta.workflow``，
 * 而 RunMeta 没有这个字段（工作流在 meta.options 里），于是永远回落到
 * dynamic_multi_agent —— 用 static_multi_agent 跑过的运行，续跑时会被
 * **静默换掉工作流**。只做源码文本断言抓不住这类问题，
 * 所以这里真的把 resumeRun() 跑一遍，再看它提交了什么。
 */
out.resume = { ran: false, error: null };
async function checkResume() {
try {
  const S = vm.runInContext("S", ctx);
  for (const k of Object.keys(STATE)) S[k] = JSON.parse(JSON.stringify(STATE[k]));
  S.cur = "run-abc123";
  S.runData = {
    meta: {
      project: "演示项目",
      plan_source: "planner",
      // 工作流只在这里 —— 不在 meta 顶层，这是关键
      options: { workflow: "static_multi_agent", allow_code_execution: true, has_uploads: true },
    },
  };
  __captured.length = 0;
  const fn = vm.runInContext("resumeRun", ctx);
  if (typeof fn !== "function") {
    out.resume.error = "resumeRun 不是函数（未定义？）";
  } else {
    /* resumeRun 是 async：等它把两个请求都发出去 */
    await fn();
    out.resume.ran = true;
    const calls = __captured.map(c => c.path.split("?")[0]);
    out.resume.calls = calls;
    const post = __captured.filter(c => c.method === "POST").pop();
    if (!post) {
      out.resume.error = "没有发出 POST /runs，续跑没有真的提交";
    } else {
      const fd = post.body;
      /* FormData 的取值：真实浏览器与我们的替身都支持 get() */
      out.resume.sent_workflow = fd && fd.get ? fd.get("workflow") : null;
      out.resume.sent_requirement = fd && fd.get ? fd.get("requirement") : null;
      const optRaw = fd && fd.get ? fd.get("options") : null;
      try { out.resume.sent_options = JSON.parse(optRaw); }
      catch (e) { out.resume.sent_options = optRaw; }
    }
  }
} catch (e) {
  out.resume.error = (e && e.name ? e.name + ": " : "") + (e && e.message);
}
}
/* harness 是 CommonJS（用了 require），所以顶层不能直接 await */
checkResume().then(function(){
  console.log(JSON.stringify(out));
});
"""
#: 一个内容较丰富的状态，用来逼出视图里的取值分支
STATE_FULL = {
    "view": "overview",
    "info": {
        "ok": True,
        "version": "0.1.0",
        "agents": 7,
        "conditions": ["always", "has_data", "has_literature", "has_results", "needs_code"],
        # 形状必须与 ``GET /api/rf/info`` 一致（V2.0 之后补了三个计数）。
        # 旧 fixture 里 single_agent 与 static_multi_agent 都是 n_nodes=8 —— 那是
        # 修正前的真实缺陷（两组指向同一份模板）。fixture 跟着改成真实值，
        # 否则这条冒烟测试会继续替那个缺陷打掩护。
        "workflows": {
            "dynamic_multi_agent": {"n_nodes": 10, "n_agent_nodes": 8, "n_agents": 7,
                                     "n_condition_nodes": 2, "n_feedback_rules": 1,
                                     "description": "条件路由 + 有界返工"},
            "static_multi_agent": {"n_nodes": 8, "n_agent_nodes": 8, "n_agents": 7,
                                    "n_condition_nodes": 0, "n_feedback_rules": 0,
                                    "description": "固定 DAG，无返工"},
            "single_agent": {"n_nodes": 4, "n_agent_nodes": 4, "n_agents": 1,
                              "n_condition_nodes": 0, "n_feedback_rules": 0,
                              "description": "单一 Agent 线性完成"},
        },
        "execution": {"allow_code_execution": False, "is_sandbox": False,
                       "timeout_seconds": 900, "max_failures": 3,
                       "static_check_enabled": True,
                       "note": "本机执行，不是沙箱", "constraints": ["无容器隔离"],
                       "mitigations": ["默认关闭自动执行"]},
        "honesty": {"cost_unknown_is_none": True, "cost_note": "价格未知"},
    },
    # 后端算出的三份模板结构（``GET /api/rf/workflows``）。空着会让
    # 「编排模式」页只渲染出一句标题 —— 冒烟测试就测不到那张表。
    "workflows": {"workflows": [
        {"name": "dynamic_multi_agent", "n_nodes": 10, "n_agents": 7,
         "n_condition_nodes": 2, "n_feedback_rules": 1, "topological_layers": 9,
         "n_parallel_layers": 1, "max_layer_width": 2,
         "description": "条件路由 + 有界返工", "agents": ["planner", "literature"],
         "layers": [["plan"], ["check_data", "researcher"], ["literature"]],
         "nodes": [
             {"id": "plan", "kind": "agent", "agent_id": "planner",
              "title": "任务规划", "depends_on": [], "stage": "", "condition": ""},
             {"id": "check_data", "kind": "condition", "agent_id": "",
              "title": "数据可用性检查", "depends_on": ["plan"], "stage": "",
              "condition": "has_data"},
         ],
         "feedback": [{"from_node": "reviewer", "to_node": "analyst",
                        "max_iterations": 2, "on_verdicts": ["revise", "fail"]}]},
        {"name": "static_multi_agent", "n_nodes": 8, "n_agents": 7,
         "n_condition_nodes": 0, "n_feedback_rules": 0, "topological_layers": 8,
         "n_parallel_layers": 0, "max_layer_width": 1,
         "description": "固定 DAG，无返工", "agents": ["planner"],
         "layers": [["plan"], ["researcher"]], "nodes": [], "feedback": []},
        {"name": "single_agent", "n_nodes": 4, "n_agents": 1,
         "n_condition_nodes": 0, "n_feedback_rules": 0, "topological_layers": 4,
         "n_parallel_layers": 0, "max_layer_width": 1,
         "description": "单一 Agent 线性完成", "agents": ["planner"],
         "layers": [["sa_scope"]], "nodes": [], "feedback": []},
    ], "ordering_constraints": [
        {"before": ["researcher", "idea"], "after": ["literature", None],
         "why": "run_literature 第一行调 state.read_idea()，缺 idea.md 会抛错"},
    ], "note": "结构由后端算出"},
    "phases": {"phases": [
        {"phase_id": "planning", "label": "任务规划", "purpose": "拆解任务计划",
         "agents": ["planner"]},
        {"phase_id": "report", "label": "报告生成", "purpose": "组织研究报告",
         "agents": ["writer"]},
    ], "note": "阶段是视图，不是流程"},
    # 用户层阶段元信息（``GET /api/rf/plans/meta``）
    "planMeta": {
        "statuses": ["draft", "pending_approval", "approved", "rejected",
                      "executing", "executed", "failed", "cancelled"],
        "workflows": ["dynamic_multi_agent", "static_multi_agent", "single_agent"],
        "deliverables": [
            {"key": "report", "label": "数据分析报告", "default": True},
            {"key": "code", "label": "可复现分析代码", "default": True},
        ],
        "phases": [{"phase_id": "planning", "label": "任务规划", "purpose": "",
                     "agents": ["planner"]}],
        "execution": {"is_sandbox": False, "note": "本机执行，不是沙箱",
                       "allow_code_execution": False,
                       "constraints": ["无容器/虚拟机/seccomp 隔离"]},
        "note": "方案生成后不会立即执行",
    },
    "limits": {"allowed_suffixes": [".csv", ".tsv", ".json"],
                "max_file_bytes": 65011712, "max_total_bytes": 209715200,
                "max_files": 50, "note": "文件真实写入 <项目>/data/"},
    "uploads": [
        {"filename": "breakthrough_curves.csv", "rel_path": "data/breakthrough_curves.csv",
         "size": 48213, "modified_iso": "2026-12-03T15:06"},
    ],
    # Agent 目录（``GET /api/rf/agents``）。空着会让「Agent 与工作流」页
    # 只渲染一句说明 —— 那一页的核心内容就是这张表。
    "agents": [
        {"agent_id": "planner", "name": "Planner", "executes_code": False,
         "description": "把研究需求拆解为带依赖关系的结构化任务计划。",
         "capabilities": ["需求理解", "任务拆解", "依赖关系构建"]},
        {"agent_id": "engineer", "name": "Engineer", "executes_code": True,
         "description": "生成并执行分析代码。",
         "capabilities": ["代码生成", "代码执行"]},
    ],
    # 质量评分标准（``GET /api/rf/evaluation/rubric``）——含一个"测不了"
    # 的维度，用来验证界面显示「尚无该数据」而不是 0 分。
    "rubric": {
        "dimensions": [
            {"key": "data_analysis_correctness", "title": "数据分析正确性",
             "weight": 25, "question": "结论与数据是否一致？",
             "data_source": "需要真实案例运行", "auto_measurable": False,
             "needs": "一次真实案例运行（真实模型 + 真实数据）", "rule": ""},
            {"key": "evidence_reliability", "title": "证据与引用可靠性",
             "weight": 20, "question": "结论有没有依据？",
             "data_source": "citations_verified", "auto_measurable": True,
             "needs": "", "rule": "0.6 × 引用可核对率 + 0.4 × 产物产出率"},
        ],
        "red_lines": [
            {"key": "no_fabricated_completion", "title": "不得把做不到的事报成做到",
             "why": "任务声明不可完成，运行状态却是 completed",
             "on_violation": "该次运行的产物整体不可信"},
        ],
        "total_weight": 100,
        "measurement_labels": {"stub": "桩评测（测编排机制，不测模型能力）"},
        "separation_note": "质量维度与效率指标分开计算、不合并成总分。",
        "unmeasurable_note": "「尚无该数据」不是 0 分。",
    },
    "evalErr": "", "reportErr": "", "artifactsErr": "", "agentsErr": "",
    "plansErr": "", "planErr": "", "workflowsErr": "", "evidenceErr": "",
    "infoErr": "", "projectsErr": "", "runsErr": "", "uploadsErr": "",
    "exportsErr": "",
    "curProject": "演示项目",
    "planBusy": "", "upBusy": "", "allowCode": False, "riskAck": False,
    "workflow": "dynamic_multi_agent",
    "deliverables": {"report": True, "code": True},
    "reportPath": "", "evFilter": "all", "selClaim": "",
    "artifacts": {"project": "演示项目", "run_id": "", "n_artifacts": 3,
        "groups": {
            "paper": [{"artifact_id": "paper/paper_v1.md",
                        "rel_path": "paper/paper_v1.md", "name": "paper_v1.md",
                        "source_type": "artifact", "size": 38157, "modified_at": 0,
                        "modified_iso": "2026-12-03T15:10", "run_id": "", "node_id": "",
                        "agent_id": "", "phase_id": "", "preview": ""}],
        },
        "artifacts": [
            {"artifact_id": "paper/paper_v1.md", "rel_path": "paper/paper_v1.md",
             "name": "paper_v1.md", "source_type": "artifact", "size": 38157,
             "modified_at": 0, "modified_iso": "2026-12-03T15:10", "run_id": "",
             "node_id": "", "agent_id": "", "phase_id": "", "preview": ""},
        ]},
    "exports": [{"zip_name": "演示项目_成果包.zip", "size": 4096,
                  "created_iso": "2026-12-03T16:00"}],
    "uploads_": None,
    "runs": [
        {"run_id": "run-abc123", "project": "演示项目", "status": "completed",
         "plan_source": "planner", "n_events": 22, "n_nodes": 10, "has_result": True,
         "resumable": False, "created_at": 1700000000.0, "updated_at": 1700000100.0,
         "requirement": "研究地下水污染物迁移",
         "artifacts_summary": {"idea": 5620, "verdict": "<dict>", "pdfs": 4, "plots": 9}},
        {"run_id": "run-def456", "project": "演示项目", "status": "running",
         "plan_source": "template", "n_events": 5, "n_nodes": 10, "has_result": False,
         "resumable": True, "created_at": 1700000200.0, "updated_at": 1700000300.0,
         "requirement": "另一个需求"},
        # 已中断：status 还写着 running，但当前进程里没有执行者。
        # 它**不能**被显示成「运行中」—— 用户会等一个不会到来的结果。
        {"run_id": "run-orphan99", "project": "演示项目", "status": "running",
         "plan_source": "planner", "n_events": 3, "n_nodes": 10, "has_result": False,
         "resumable": True, "orphaned": True, "alive": False,
         "created_at": 1700000400.0, "updated_at": 1700000500.0,
         "requirement": "被服务重启打断的需求"},
    ],
    # ``/projects`` 的真实返回结构（不是裸数组）：
    # ``asList`` 靠 ``ITEM_KEY`` 从 ``projects`` 字段取数组，
    # 而 ``n_internal`` / ``internal_detail`` 是**同级标量**。
    # fixture 如果写成裸数组，这一段就测不到"内部项目说明会不会渲染" ——
    # 而那正是 D20 的形态（响应被换成裸数组，非数组字段静默丢失）。
    "projects": {
        "projects": [
            {"name": "演示项目", "stages_done": ["idea", "methods"], "has_input_md": True,
             "n_plots": 9, "n_paper_versions": 4, "job": None},
        ],
        "root": "web_projects",
        "n_projects": 1,
        "internal": ["_test_store", "RF演示_污染物迁移"],
        "n_internal": 2,
        "internal_detail": [
            {"name": "_test_store", "reason": "下划线前缀（保留给测试与内部用途）"},
            {"name": "RF演示_污染物迁移", "reason": "tools/verify_rf_api.py 接口校验脚本创建"},
        ],
    },
    # 注意：``agents`` 已在上面按 V2 结构定义过。
    # 这里**不能再写一次** ``"agents": []`` —— 字典字面量里后写的键会覆盖
    # 先写的，于是「Agent 与工作流」页永远渲染成空的那一支，
    # 冒烟测试看着是绿的，实际什么都没测到。
    "cur": None,
    "runData": None,
    "timer": None,
    "artFilter": "",
    # 评测结果：结构与 /api/rf/evaluation 实际返回的一致（含一个"未测量"项，
    # 用来验证「未知不显示成 0」这条口径在渲染层没被破坏）
    "evalData": {
        "status": "stub",
        "generated_at": "2026-12-02 20:21:20",
        "conditions": [
            {"key": "single_agent", "label": "single_agent"},
            {"key": "static_multi_agent", "label": "static_multi_agent"},
            {"key": "dynamic_multi_agent", "label": "dynamic_multi_agent"},
        ],
        "n_conditions": 3,
        "metrics": [
            {"metric": "任务完成率", "unit": "ratio",
             "values": ["0.920", "0.920", "0.920"],
             "unknown": [False, False, False], "n": "25/25/25"},
            {"metric": "每任务成本", "unit": "USD/任务",
             "values": ["无此数据（未测量）", "无此数据（未测量）", "无此数据（未测量）"],
             "unknown": [True, True, True], "n": "25/25/25"},
        ],
        "report_chars": 16739,
        "report_path": "docs/05a_Evaluation_Results.md",
        "note": "本次为桩 Agent 评测：没有调用任何模型，不需要 API key，也不产生费用。",
        "baseline_warning": "三组在任务完成率上可能完全相同。",
    },
}

#: 空状态：走到每一个视图的"还没有数据"分支
STATE_EMPTY = {
    "view": "overview", "info": {}, "runs": [], "projects": [], "agents": [],
    "cur": None, "runData": None, "timer": None, "artFilter": "",
    "evalData": {"status": "not_run", "note": "还没有评测结果。", "report_path": "docs/05a.md"},
}


def find_node() -> tuple[str, dict[str, str]] | None:
    for name in ("node", "node.exe"):
        for d in os.environ.get("PATH", "").split(os.pathsep):
            cand = Path(d) / name
            if cand.is_file():
                return str(cand), dict(os.environ)
    for cand in ELECTRON_CANDIDATES:
        if cand.is_file():
            env = dict(os.environ)
            env["ELECTRON_RUN_AS_NODE"] = "1"
            return str(cand), env
    return None


def run_case(exe: str, env: dict[str, str], tmp: Path, state: dict, label: str) -> list[dict]:
    harness = HARNESS.replace("__SECTIONS__", json.dumps(SECTIONS, ensure_ascii=False))
    harness = harness.replace("__STATE__", json.dumps(state, ensure_ascii=False))
    hf = tmp / f"harness_{label}.js"
    hf.write_text(harness, encoding="utf-8")

    r = subprocess.run(
        [exe, str(hf), str(PAGE)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, timeout=180,
    )
    line = ""
    for ln in reversed((r.stdout or "").splitlines()):
        if ln.strip().startswith("{"):
            line = ln.strip()
            break
    if not line:
        print(f"  ✗ 拿不到沙箱输出（{label}）")
        print("    stdout:", (r.stdout or "")[:500])
        print("    stderr:", (r.stderr or "")[:500])
        return []
    data = json.loads(line)
    if data.get("fatal"):
        print(f"  ✗ {label}: {data['fatal']}")
        return {}
    return data


def main() -> int:
    node = find_node()
    if not node:
        print("找不到 node / Electron —— 跳过运行时冒烟测试")
        return 0
    exe, env = node
    print("=" * 78)
    print("前端视图运行时冒烟测试（真 JS 引擎实际执行）")
    print("=" * 78)
    print(f"引擎: {exe}\n")

    tmp = Path(tempfile.mkdtemp(prefix="dsh_rt_"))
    failures: list[str] = []
    try:
        for label, state, desc in (
            ("full", STATE_FULL, "有数据"),
            ("empty", STATE_EMPTY, "空数据"),
        ):
            print(f"--- 状态：{desc} ---")
            data = run_case(exe, env, tmp, state, label)
            views = data.get("views") if data else None
            if not views:
                failures.append(f"{desc}: 沙箱没有产出结果")
                continue

            # 「从断点续跑」提交的内容必须与原运行一致（只在有数据那轮有意义）
            res = data.get("resume") or {}
            if label == "full":
                print()
                if res.get("error"):
                    print(f"  ✗ 续跑链路  {res['error']}")
                    failures.append(f"续跑链路: {res['error']}")
                elif not res.get("ran"):
                    print("  ✗ 续跑链路  没有执行")
                    failures.append("续跑链路: 没有执行")
                else:
                    wf = res.get("sent_workflow")
                    opts = res.get("sent_options") or {}
                    print(f"  续跑链路提交: workflow={wf!r}  "
                          f"allow_code_execution={opts.get('allow_code_execution')!r}")
                    if wf != "static_multi_agent":
                        # 这条断言抓的就是"读错字段 → 静默换工作流"
                        msg = (f"续跑没有沿用原工作流：应为 static_multi_agent，"
                               f"实得 {wf!r}（前端大概读错了字段的位置）")
                        print(f"  ✗ {msg}")
                        failures.append(msg)
                    else:
                        print("  ✓ 续跑沿用了原运行的工作流")
                    if opts.get("allow_code_execution") is not True:
                        msg = (f"续跑没有沿用代码执行权限（应为 True，实得 "
                               f"{opts.get('allow_code_execution')!r}）—— "
                               f"这会让续跑结果与原运行不可比")
                        print(f"  ✗ {msg}")
                        failures.append(msg)
                    else:
                        print("  ✓ 续跑沿用了代码执行权限")
                    # requirement 传空是刻意的：服务端回落到项目里的 input.md
                    if res.get("sent_requirement") != "":
                        msg = (f"requirement 应为空串（让服务端回落 input.md），"
                               f"实得 {res.get('sent_requirement')!r}")
                        print(f"  ✗ {msg}")
                        failures.append(msg)

            for v in views:
                name = v["section"]
                if v.get("error"):
                    print(f"  ✗ {name:<11} {v['error']}")
                    failures.append(f"{desc} / {name}: {v['error']}")
                    continue
                if v.get("is_empty_state"):
                    pass
                notes = []
                # 长度检查要区分"空状态"与"渲染失败"。
                #
                # 第一版只写 `len < 200` 就算错，于是空数据下的 Runs 页
                # （一段标题 + 一句「还没有任务。」）被误报成失败。
                # **空状态本来就短**，那不是缺陷。正确的判据是：
                # 要么够长，要么明确给出了 <h1> 且带空状态提示。
                is_empty_state = bool(v.get("is_empty_state"))
                if v["len"] < MIN_LEN and not is_empty_state:
                    notes.append(f"HTML 过短({v['len']})且不是空状态")
                if v["undefined_hits"]:
                    notes.append(f"出现 {v['undefined_hits']} 次 undefined")
                if v["nan_hits"]:
                    notes.append(f"出现 {v['nan_hits']} 次 NaN")
                if not v["has_h1"]:
                    notes.append("没有 <h1>")

                # --- 语义断言：只用在 Evaluation 上 ---
                #
                # 上面那些检查都只能证明"函数跑出了 HTML"。这个区还有一条
                # **内容口径**必须守住：未测量的成本要显示成「无此数据（未测量）」，
                # 不能变成 0。一旦有人把 `unknown` 标志丢了、或者顺手把字符串
                # 转成数字，渲染仍然"成功"，但平台就悄悄开始说假话了。
                if name == "Evaluation" and v.get("html"):
                    ho = v["html"]
                    if desc == "有数据":
                        if "无此数据（未测量）" not in ho:
                            notes.append("未测量的指标没有显示成「无此数据（未测量）」")
                        if "桩 Agent 评测" not in ho and "桩 Agent" not in ho:
                            notes.append("没有标注这是桩 Agent 评测（用户会误以为是真实结果）")

                        # --- 指标表必须真的来自 metrics ---
                        #
                        # 这一段抓的是一个**真实发生过的缺陷**：``asList`` 曾经有个
                        # "取对象里第一个数组字段"的兜底，而 ``/evaluation`` 的
                        # 响应里 ``conditions``（3 条）排在 ``metrics``（13 条）前面。
                        # 于是指标表渲染出 3 行，每行的指标名都是 ``undefined`` ——
                        # 表在、表头在、边框在，**只有内容是错的**。
                        #
                        # 光看"渲染成功"和"没有 undefined"都抓不住它：
                        # 当时那一版确实渲染成功了，也确实没有 undefined
                        # （因为根本没渲染到 metric 字段）。
                        # 所以这里比对**行数**与**指标名**。
                        want = [m["metric"] for m in state["evalData"]["metrics"]]
                        rows = len(re.findall(r'<b class="small">', ho))
                        if rows != len(want):
                            notes.append(
                                f"指标表渲染了 {rows} 行，但 metrics 有 {len(want)} 条"
                                f"（多半是取错了数组 —— 例如拿到了 conditions）"
                            )
                        for w in want:
                            if w not in ho:
                                notes.append(f"指标「{w}」没有出现在渲染结果里")
                                break
                    else:
                        if "尚未评测" not in ho:
                            notes.append("评测未跑时没有显示「尚未评测」")

                if name == "Overview" and v.get("html") and desc == "有数据":
                    ho = v["html"]
                    # 有 1 条运行是 orphaned（status=running 但没人执行它）
                    if "已中断" not in ho:
                        notes.append("有已中断的运行，但 Overview 没有提示（用户会以为它在跑）")
                    if "可以续跑" not in ho and "可续跑" not in ho:
                        notes.append("已中断的运行没有告诉用户「可以续跑」")

                # --- 研究项目页：内部项目说明必须真的渲染出来 ---
                #
                # 这一段抓的是 D20 那一类"静默少一块"的缺陷：
                # 内部项目被过滤掉之后，那句"另有 N 个未列出"如果因为
                # 读错了字段（例如 n_internal 随着整份响应被换成裸数组而丢失）
                # 而**不渲染**，页面照样看起来正常 —— 只是用户无从知道
                # 目录里有 8 个项目而界面只显示了 2 个。
                #
                # 注意断言的是**渲染结果里有那句话**，不是"代码里有那个字段"：
                # 字段在、渲染时读错，正是 D20 的实际形态。
                #
                # 视图名是 ``Workspace``（见 SECTIONS），不是 ``Projects`` ——
                # 我第一版按直觉写成 ``Projects``，于是这段断言**永远不执行**，
                # 检查照样全绿。一个不会触发的断言比没有断言更糟：
                # 它给的是"已经检查过了"的错觉。下面用注入验证过它会失败。
                if name == "Workspace" and v.get("html") and desc == "有数据":
                    ho = v["html"]
                    proj = state["projects"]
                    n_int = proj.get("n_internal") or 0
                    if n_int:
                        if "个项目未在此列出" not in ho:
                            notes.append(
                                f"响应里有 {n_int} 个内部项目，但界面没有说明它们被隐藏了"
                                "（用户会以为数据丢了）"
                            )
                        # 每个被隐藏项目的名字都要出现，否则"至少告诉我藏了什么"做不到
                        for h in proj.get("internal", []):
                            if h not in ho:
                                notes.append(f"被隐藏的项目「{h}」没有在说明里列出")
                                break
                        # 恢复办法必须给出来 —— 只说隐藏不给办法等于死路
                        if "mark_project_internal.py" not in ho:
                            notes.append("隐藏说明里没有给出恢复办法")

                mark = "✗" if notes else "✓"
                print(f"  {mark} {name:<11} {v['len']:>6} 字符  {v.get('snippet','')[:46]}")
                if notes:
                    failures.append(f"{desc} / {name}: {'; '.join(notes)}")
    finally:
        for f in tmp.glob("*"):
            f.unlink(missing_ok=True)
        tmp.rmdir()

    print("\n" + "=" * 78)
    if failures:
        print(f"✗ {len(failures)} 项有问题：")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("✓ 8 个视图在两种状态下都渲染成功（无异常、无 undefined/NaN、都有标题）")
    print("  注意：这证明的是「函数能跑出 HTML」，不是「样式与交互正确」 —— 后者要真实浏览器。")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

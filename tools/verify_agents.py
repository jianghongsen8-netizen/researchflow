"""七个 Agent 的注册验证。

只做**不需要 API key、不需要网络**的部分：
构建、校验、注册、目录输出、计划校验、编排器装配。

每个 Agent 的 handler 真实执行需要模型，那部分由
``tools/verify_agents_live.py`` 单独跑（会花钱，所以分开）。
"""

from __future__ import annotations

import sys
import traceback


def main() -> int:
    sys.path.insert(0, ".")
    failures: list[str] = []

    def check(name: str, fn) -> None:
        try:
            detail = fn()
            print(f"  [OK]   {name}" + (f" — {detail}" if detail else ""))
        except Exception as exc:
            print(f"  [FAIL] {name} — {type(exc).__name__}: {exc}")
            traceback.print_exc()
            failures.append(name)

    print("=" * 72)
    print("ResearchFlow Agents 注册验证")
    print("=" * 72)

    # --- 1. 七个 Agent 都能构建并通过 AgentSpec.validate() ---
    from researchflow.agents import BUILDERS, build_all

    specs = {}

    def build():
        nonlocal specs
        all_specs = build_all()
        assert len(all_specs) == 7, f"应有 7 个 Agent，实际 {len(all_specs)}"
        for s in all_specs:
            specs[s.agent_id] = s

        # BUILDERS 是"显式写出的 (agent_id, builder) 对"，build_all() 由它驱动。
        # 断言两者一致，防的是"加了新 Agent 却忘了写进 BUILDERS"——
        # 那种情况下 build_all() 会安静地少返回一个，而这里会立刻失败。
        assert len(BUILDERS) == 7, f"BUILDERS 应有 7 项，实际 {len(BUILDERS)}"
        declared = [aid for aid, _fn in BUILDERS]
        assert len(set(declared)) == len(declared), f"BUILDERS 里有重复的 agent_id: {declared}"
        assert sorted(declared) == sorted(specs), (
            f"BUILDERS 声明的 id 与 build_all() 实际构建的不一致：\n"
            f"  BUILDERS: {sorted(declared)}\n"
            f"  build_all: {sorted(specs)}"
        )
        return "、".join(s.agent_id for s in all_specs) + f"（BUILDERS {len(BUILDERS)} 项一致）"

    check("构建 7 个 AgentSpec", build)

    # --- 2. 每个 Agent 的 12 个必备属性都非空 ---
    def attrs():
        missing = []
        for aid, s in specs.items():
            for field in (
                "agent_id",
                "name",
                "description",
                "capabilities",
                "system_prompt",
                "model_config",
                "input_schema",
                "output_schema",
                "allowed_tools",
                "timeout",
                "max_retries",
                "execution_handler",
            ):
                v = getattr(s, field, None)
                if v is None or (isinstance(v, (str, list, dict)) and len(v) == 0 and field not in ("allowed_tools",)):
                    missing.append(f"{aid}.{field}")
        assert not missing, f"缺失字段: {missing}"
        return "12 个属性全部非空"

    check("AgentSpec 的 12 个属性完整", attrs)

    # --- 3. 只有 Engineer 有 code_execution ---
    def tools():
        for aid, s in specs.items():
            has = "code_execution" in s.allowed_tools
            assert has == (aid == "engineer"), (
                f"{aid} 的 code_execution = {has}，应为 {aid == 'engineer'}"
            )
            assert has == s.executes_code, (
                f"{aid} 的 executes_code={s.executes_code} 与 allowed_tools 不一致"
            )
        n = sum(1 for s in specs.values() if s.executes_code)
        assert n == 1, f"应恰好 1 个 Agent 执行代码，实际 {n}"
        return "仅 engineer 具备代码执行权限"

    check("工具权限最小化", tools)

    # --- 4. system_prompt 真的会被注入（机制自检）---
    def prompt_mechanism():
        """验证角色指令能写进模块会读的输入文件，并且**可替换**。

        这是"prompt 不是装饰"的机制保证。如果不做这一步，
        system_prompt 完全可能写得很漂亮却从不生效。
        """
        import tempfile
        from pathlib import Path

        from researchflow.agents._base import (
            ROLE_BEGIN,
            ROLE_END,
            compose_agent_input,
        )

        class FakeRuntime:
            def __init__(self, d):
                self.project_dir = d
                self.policy = None
                self.notes = {}

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "input.md").write_text("用户的真实需求：研究污染物迁移。", encoding="utf-8")
            rt = FakeRuntime(d)

            compose_agent_input(rt, "engineer", "你是 Engineer，请写可执行的代码。")
            text1 = (d / "input.md").read_text(encoding="utf-8")
            assert "用户的真实需求" in text1, "基础需求被覆盖了"
            assert "你是 Engineer" in text1, "角色指令没写进去"
            assert ROLE_BEGIN in text1 and ROLE_END in text1

            # 第二个 Agent 注入后，第一个的角色指令必须消失
            compose_agent_input(rt, "reviewer", "你是 Reviewer，请审核逻辑。")
            text2 = (d / "input.md").read_text(encoding="utf-8")
            assert "你是 Reviewer" in text2, "第二个角色指令没写进去"
            assert "你是 Engineer" not in text2, (
                "上一个 Agent 的角色指令残留了——这会让模块看到互相冲突的指示"
            )
            assert "用户的真实需求" in text2, "基础需求在第二轮丢失了"
            assert text2.count(ROLE_BEGIN) == 1, "角色指令块重复了"

        return "角色指令注入生效且可替换，基础需求不丢失"

    check("system_prompt 真实注入机制", prompt_mechanism)

    # --- 5. 注册表登记与目录输出 ---
    from researchflow.core.registry import get_registry

    def registry():
        reg = get_registry()
        for s in specs.values():
            reg.register(s, replace=True)
        ids = sorted(reg.ids())
        assert len(ids) == 7, f"注册表里有 {len(ids)} 个: {ids}"
        catalog = reg.catalog(enabled_only=True)
        assert len(catalog) == 7
        for entry in catalog:
            # Planner 只应看到描述性字段，不该看到 system_prompt
            assert "system_prompt" not in entry, (
                f"catalog() 泄露了 system_prompt：{entry.keys()}"
            )
            assert entry.get("capabilities"), f"{entry.get('agent_id')} 没有 capabilities"
        return f"catalog 输出 {len(catalog)} 项且不泄露 system_prompt"

    check("注册表登记与 catalog 输出", registry)

    # --- 6. 默认模板能通过校验，且 agent_id 都在注册表里 ---
    from researchflow.core.registry import get_registry as _gr
    from researchflow.orchestrator.workflows import (
        default_research_workflow,
        single_agent_baseline_workflow,
    )

    def template():
        reg = _gr()
        for name, plan in (
            ("default_research_workflow", default_research_workflow()),
            ("single_agent_baseline_workflow", single_agent_baseline_workflow()),
        ):
            # name 只用于失败时的定位：validate() 的签名是 -> None，
            # 校验不通过靠**抛异常**而不是返回值，所以这里包一层，
            # 让异常里带上是哪个模板，否则只知道"有个模板坏了"。
            try:
                plan.validate()
            except Exception as exc:
                raise AssertionError(f"模板 {name} 校验失败: {exc}") from exc
            ids = [n.agent_id for n in plan.nodes if n.kind == "agent" and n.agent_id]
            reg.validate_agent_ids(ids)
        d = default_research_workflow()
        b = single_agent_baseline_workflow()
        # 10 个节点 = plan + check_data + researcher + literature + methods
        #              + needs_code + engineer + analyst + reviewer + writer
        # 注意 researcher 出现两次（idea 阶段与 methods 阶段）：
        # 上游 literature 与 methods 都要求 idea.md 已存在，
        # 所以 idea 必须独立成一个节点，文献检索夹在中间。
        assert len(d.nodes) == 10, f"默认模板应有 10 个节点，实际 {len(d.nodes)}"
        assert len(d.feedback) == 1, "默认模板应有 1 条返工规则"
        assert len(b.feedback) == 0, "基线模板不应有返工规则（这是它与默认模板的关键差别）"

        # --- 对照公平性：V2.0 修正 ---
        #
        # 旧断言要求"两组覆盖同一批 Agent、同一批阶段"。**那是错的**，
        # 与任务书第 11 节对 A 组的定义直接冲突：
        #
        #   > 由**单一 Agent** 控制完整研究任务……不能由多个专业 Agent
        #   > 顺序执行来冒充单 Agent。
        #
        # 早先的"基线"其实是七个专业 Agent 首尾相连，于是它和默认模板
        # 的差别只有"线性 vs 有分叉"。而"线性 vs 有分叉"恰好是静态组与
        # 动态组要测的东西 —— 三组对照因此全都测错对象。
        #
        # 现在 A 组是真的单 Agent（4 个节点全部同一个 agent_id），
        # 所以这里该断言的是那些**本来就该成立**的性质：
        #
        # 1. A 组只有一个 agent_id（否则"单 Agent"不成立）；
        # 2. A 组的节点数是自变量的**结果**，不要求与 B/C 对齐
        #    （对齐的是任务输入、工具、基础模型、资源预算、评价口径）；
        # 3. B 与 C 必须覆盖同一批 Agent 与阶段 —— 它们之间唯一的
        #    变量才是"有没有条件路由与返工"；
        # 4. 条件节点只出现在会做条件路由的那一组。
        baseline_agents = {n.agent_id for n in b.nodes if n.kind == "agent" and n.agent_id}
        assert len(baseline_agents) == 1, (
            f"基线必须是**单一 Agent**，实际用了 {sorted(baseline_agents)}。"
            "「多 Agent 顺序执行冒充单 Agent」是任务书明文禁止的，"
            "而且会让 A/B 对照的自变量从'Agent 数量'变成'图拓扑'。"
        )
        assert baseline_agents <= {n.agent_id for n in d.nodes if n.agent_id}, (
            f"基线用的 Agent {sorted(baseline_agents)} 必须也在默认模板里，"
            "否则两组面对的不是同一批可用能力"
        )

        # B（静态）与 C（默认/动态）必须同批 Agent、同批阶段
        from researchflow.evaluation.runner import static_multi_agent_workflow

        s = static_multi_agent_workflow()

        def agent_stages(plan):
            out = set()
            for n in plan.nodes:
                if n.kind != "agent" or not n.agent_id:
                    continue
                stage = n.payload.get("stage")
                out.add((n.agent_id, stage) if stage else (n.agent_id, None))
            return out

        assert agent_stages(s) == agent_stages(d), (
            "静态组与动态组的 Agent/阶段集合必须一致，否则这两组的变量"
            "不止'有没有条件路由与返工'。\n"
            f"  静态: {sorted(agent_stages(s), key=str)}\n"
            f"  动态: {sorted(agent_stages(d), key=str)}"
        )
        assert not s.feedback and not any(n.kind == "condition" for n in s.nodes), (
            "静态组不能有条件节点与返工规则 —— 那正是它与动态组的差别"
        )
        # 条件节点只应出现在会做条件路由的那一组
        assert any(n.kind == "condition" for n in d.nodes), "默认流程应有条件节点"
        assert not any(n.kind == "condition" for n in b.nodes), (
            "基线不应有条件节点——条件路由正是它要对照掉的能力之一"
        )

        # 两阶段的 Researcher 必须靠节点载荷区分，不能靠节点 id 猜
        stages = {
            n.id: n.payload.get("stage")
            for n in d.nodes
            if n.agent_id == "researcher"
        }
        assert stages == {"researcher": "idea", "methods": "methods"}, (
            f"Researcher 两个节点必须用 payload.stage 区分，实际 {stages}"
        )
        # literature 必须在 idea 之后，否则 run_literature 找不到 idea.md
        lit = d.node("literature")
        assert "researcher" in lit.depends_on, (
            "literature 必须依赖 researcher(idea)，"
            "因为 run_literature 第一行就调 state.read_idea()"
        )
        # methods 必须在 literature 之后，这样方案才能依据文献调整
        assert "literature" in d.node("methods").depends_on
        return (
            f"默认 {len(d.nodes)} 节点/1 返工/2 条件；"
            f"基线 {len(b.nodes)} 节点/0 返工/0 条件；"
            f"两组 Agent+阶段集合一致；Researcher 两阶段用 payload 区分"
        )

    check("工作流模板校验", template)

    # --- 6b. 已知路由缺口：check_data 不控制任何节点（D39） ---
    #
    # 这个检查的**目的不是"通过"，而是把事实钉住**。
    #
    # 背景：模板里有两个条件节点，但只有 needs_code 真的在控制流程。
    # check_data 只依赖 plan，而**没有任何节点依赖它**，所以它求值为假时
    # 级联什么也跳不了。此前 workflows.py 的注释声称
    # "check_data 为假 → engineer/analyst 被跳过"，那是错的（D39）。
    #
    # 为什么不直接接线把它"修好"：因为 has_data 的谓词是
    # `bool(inputs) or options.get("has_uploads")`，对"数据由代码自己生成"
    # 的任务（has_uploads=False 但 needs_code=True）会是假；一旦接线，
    # 这类任务的 engineer 会被**误跳**，整条流程再也产不出结果。
    # "误跳"的代价远高于"多跑一个节点"。
    #
    # 所以这里断言的是**当前已知状态**，并且两个方向都会红：
    #   * 有人把 check_data 接上了依赖 → 红，提醒他必须同时改掉
    #     下面那五处（提示里会逐条列出）
    #   * 有人让 engineer 不再执行 → 红，说明 needs_code 那条路由被改坏了
    def known_routing_gap():
        import dataclasses
        import tempfile
        from pathlib import Path

        from researchflow.agents import build_all
        from researchflow.agents._base import AgentInput, AgentOutput
        from researchflow.core.context import TaskContext
        from researchflow.core.registry import AgentRegistry
        from researchflow.core.runtime import AgentRuntime
        from researchflow.core.safety import ExecutionPolicy
        from researchflow.orchestrator.engine import Orchestrator, RunLimits
        from researchflow.orchestrator.workflows import default_research_workflow

        plan = default_research_workflow()

        # ① 结构事实：没有任何节点依赖 check_data
        dependents = [n.id for n in plan.nodes if "check_data" in n.depends_on]
        assert dependents == [], (
            f"check_data 现在有了下游 {dependents}。\n"
            "  这意味着数据可用性**开始**影响流程了 —— 这可能是你有意做的改动。\n"
            "  如果是有意的，必须同步更新下面五处，否则文档会说谎：\n"
            "    1. tools/verify_agents.py 本函数的说明（这一项本身也要改）\n"
            "    2. researchflow/orchestrator/workflows.py 开头「关于 check_data」一节\n"
            "    3. docs/12_Agent_Pattern.md 的 §1.3 与架构图\n"
            "    4. docs/10_Limitations.md §4.10\n"
            "    5. IMPLEMENTATION_STATUS.md 的 D39\n"
            "  并且要确认没有把「数据由代码自己生成」的任务误跳（见 D39）。\n"
            "  另外 tools/make_agent_diagram.py 的 assert_matches_code() 也会拦住出图。"
        )

        # ② 行为事实：check_data 恒为真，且 engineer 仍然执行
        called: list[str] = []

        def stub(agent_id: str):
            def _h(inp: AgentInput, _rt: object) -> AgentOutput:
                called.append(agent_id)
                return AgentOutput(ok=True, summary=f"{agent_id} 桩", artifacts={})
            return _h

        reg = AgentRegistry()
        for s in build_all():
            reg.register(dataclasses.replace(s, execution_handler=stub(s.agent_id)))

        with tempfile.TemporaryDirectory() as td:
            ctx = TaskContext(run_id="gap-001", requirement="缺口验证")
            rt = AgentRuntime(
                denario=None, project_dir=Path(td), policy=ExecutionPolicy()
            )
            rt.notes["__ctx__"] = ctx
            orch = Orchestrator(
                registry=reg, context=ctx, runtime=rt, limits=RunLimits()
            )
            p = orch.generate_plan(template=plan)
            # 明确声明"没有上传数据"——如果谓词正常，check_data 应当为假
            ctx.options.update(
                {"enable_code_execution": True, "has_uploads": False}
            )
            orch.run(p, approve_all=True)

            got = ctx.artifacts.get("__condition__check_data")
            # 这一条才是真相：即使声明 has_uploads=False，check_data 仍为 True。
            # 原因是 _cond_has_data 读的是整个 ctx.artifacts，
            # 而 _mark_planning_done 在主循环之前就写进了 plan_nodes 等键。
            assert got is True, (
                "check_data 的求值结果变了。\n"
                f"  期望 True（已知缺口 D39：谓词读整个 ctx.artifacts，恒为真），"
                f"实际 {got!r}。\n"
                "  如果它真的变成 False 了，说明有人修好了谓词 —— 那是好事，\n"
                "  但必须同步更新三处，否则文档会与代码相反：\n"
                "    1. tools/verify_agents.py 本函数\n"
                "    2. researchflow/orchestrator/workflows.py 开头「关于 check_data」一节\n"
                "    3. researchflow/orchestrator/engine.py 的 _cond_has_data 说明\n"
                "  并且要重新确认「数据由代码自己生成」的任务不会被误跳。"
            )
            assert "engineer" in called, (
                "check_data 恒为真、且没有下游，engineer 本应仍然执行。\n"
                "  它现在没执行 —— 说明 needs_code 那条路由变了或被改坏了。"
            )
            return (
                "check_data 无下游且恒为真（已知缺口 D39，非缺陷）；"
                "声明 has_uploads=False 时它仍为 True；engineer 照常执行"
            )

    check("已知路由缺口：check_data 不控制任何节点（D39）", known_routing_gap)

    # --- 7. 编排器能装配起来，并且计划节点被正确标记 ---
    def orchestrator():
        import tempfile
        from pathlib import Path

        from researchflow.core.context import TaskContext
        from researchflow.core.runtime import AgentRuntime
        from researchflow.core.safety import ExecutionPolicy
        from researchflow.orchestrator.engine import Budget, Orchestrator, RunLimits

        with tempfile.TemporaryDirectory() as td:
            ctx = TaskContext(run_id="verify-001", requirement="验证用需求")
            rt = AgentRuntime(
                denario=None,  # 只装配，不执行，所以不需要真 backend
                project_dir=Path(td),
                policy=ExecutionPolicy(),
            )
            orch = Orchestrator(
                registry=get_registry(),
                context=ctx,
                runtime=rt,
                limits=RunLimits(),
                budget=Budget(),
            )
            # 走正规入口：registry 里已注册 planner，但它的 handler 需要真 backend。
            # 这里显式给模板，避开 LLM（模板路径不调模型）。
            template = default_research_workflow()
            # 先只验证"没走 generate_plan 时要报错"这道防线
            orch.plan = template
            try:
                orch.run()
            except ValueError as exc:
                assert "generate_plan" in str(exc), str(exc)
            else:
                raise AssertionError(
                    "把未标记 plan 节点的计划直接交给 run() 时没有报错——"
                    "这会导致 Planner 被重复执行"
                )

            # 再走正规路径
            orch2 = Orchestrator(
                registry=get_registry(),
                context=TaskContext(run_id="verify-002", requirement="验证用需求"),
                runtime=rt,
                limits=RunLimits(),
                budget=Budget(),
            )
            plan = orch2.generate_plan(template=default_research_workflow())
            from researchflow.core import dag

            ready = sorted(n.id for n in dag.ready_nodes(plan))
            # check_data 与 researcher 是 plan 的直接下游；两者互不依赖，
            # 因此它们构成第一批可并行的节点。
            # literature 不在其中：它依赖 researcher(idea)。
            assert ready == ["check_data", "researcher"], f"初始就绪节点: {ready}"
            assert plan.node("plan").status == "completed"
            assert plan.source == "template", (
                f"给了模板却把来源标成 {plan.source!r} —— 来源必须如实反映"
            )
        return f"装配成功；初始就绪节点 {ready}（plan 已标记完成）"

    check("编排器装配与初始就绪节点", orchestrator)

    # --- 8. 条件求值：未知条件名必须报错而不是静默 False ---
    def conditions():
        from researchflow.orchestrator.engine import (
            UnknownConditionError,
            resolve_condition,
        )

        assert resolve_condition("always", {}, {}) is True
        assert resolve_condition("has_data", {"x": 1}, {}) is True
        assert resolve_condition("has_data", {}, {}) is False
        try:
            resolve_condition("no_such_condition", {}, {})
        except UnknownConditionError:
            return "已注册条件可用；未知条件名正确抛错"
        raise AssertionError("未知条件名没有抛错——会导致节点被静默跳过")

    check("条件求值的严格性", conditions)

    # --- 9. 预算：未知价格不得计为 0 成本 ---
    def budget():
        from researchflow.orchestrator.engine import Budget

        b = Budget(max_tokens=1000)
        b.add_call(model="unknown-model-xyz", input_tokens=500, output_tokens=500)
        assert b.tokens_used == 1000, b.tokens_used
        assert b.cost_used == 0.0
        assert b.unpriced_calls == 1, "未计价调用没有被记下来"
        assert b.to_dict()["cost_complete"] is False, (
            "有未计价调用时 cost_complete 必须为 False，否则界面上会显示成'成本已准确统计'"
        )
        assert b.exceeded() == "budget_tokens"

        b2 = Budget(max_cost_usd=1.0)
        b2.set_price("known", 1.0, 1.0)
        b2.add_call(model="known", input_tokens=1_000_000, output_tokens=0)
        assert abs(b2.cost_used - 1.0) < 1e-9, b2.cost_used
        assert b2.to_dict()["cost_complete"] is True
        return "未计价调用被如实标记；已配置价格时成本可算"

    check("成本统计的诚实性", budget)

    # --- 10. 给了模板就绝不该再调 Planner ---
    def template_skips_llm():
        """``generate_plan(template=...)`` 必须完全不碰模型。

        这条来自一次真实故障：早期实现忽略了这个参数，于是
        ``template_only=True`` 的离线运行**仍然真的去调了模型**，
        在无 key 或 key 被封的环境下白等四次重试（每次约 40 秒）后
        才回退模板。用户看到的是一次莫名其妙的失败和 80 秒空转。

        验证方式是给一个**一被调用就抛异常**的假 backend：
        如果 Planner 被调用了，异常会冒出来；没被调用就说明语义正确。
        """
        import tempfile
        from pathlib import Path
        from typing import Any

        from researchflow.core.context import TaskContext
        from researchflow.core.runtime import AgentRuntime
        from researchflow.core.safety import ExecutionPolicy
        from researchflow.orchestrator.engine import Budget, Orchestrator, RunLimits
        from researchflow.orchestrator.workflows import default_research_workflow

        called = {"n": 0}

        class ExplodingBackend:
            def chat(self, *a: Any, **kw: Any):
                called["n"] += 1
                raise AssertionError(
                    "generate_plan(template=...) 不应该调用模型，但它调了"
                )

        class FakeDenario:
            backend = ExplodingBackend()

            def _make_state(self, module: str):
                raise AssertionError("模板路径不应该构造模块 state")

        with tempfile.TemporaryDirectory() as td:
            reg = get_registry()
            orch = Orchestrator(
                registry=reg,
                context=TaskContext(run_id="verify-tpl", requirement="验证模板短路"),
                runtime=AgentRuntime(
                    denario=FakeDenario(),
                    project_dir=Path(td),
                    policy=ExecutionPolicy(),
                ),
                limits=RunLimits(),
                budget=Budget(),
            )
            plan = orch.generate_plan(template=default_research_workflow())

        assert called["n"] == 0, f"模型被调用了 {called['n']} 次"
        assert plan.source == "template", plan.source
        return "给模板时不调用模型（用会抛异常的假 backend 证明）"

    check("模板短路：不调用 Planner", template_skips_llm)

    print("=" * 72)
    if failures:
        print(f"失败 {len(failures)} 项: {failures}")
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

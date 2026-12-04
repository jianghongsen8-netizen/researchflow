"""预置工作流模板。

## 为什么需要模板

Planner 是 LLM，它会失败：输出的 JSON 解析不了、指了不存在的 Agent、
造了循环依赖。这些情况下**不能让任务直接崩掉**——用户点了"开始研究"，
得到"Planner 输出格式错误"是很差的体验。

但也不能假装规划成功了。做法是回退到这个**静态定义**的模板，
并在事件流与结果里标明 ``plan_source="template"``。

## 模板同时也是评测的对照组之一

任务书第 7.2 节的三个对照组里，**Single-Agent** 组的基线就是这个模板
按线性顺序执行。所以它不是"临时兜底代码"，而是评测中的一个正式条件——
这也意味着它必须稳定、可复现，不能依赖任何 LLM。

## 模板里的条件与跳过

模板有两个 condition 节点，但**当前只有一个是有效的**（实测结论，见下）：

* ``needs_code`` —— **真的在控制流程**。它为假时，
  ``_cascade_conditional_skips`` 因为 ``engineer`` 的**全部上游都是假条件**
  而把 ``engineer`` 跳过，再级联到 ``analyst`` / ``reviewer`` / ``writer``。
* ``check_data`` —— **既不控制任何节点，自身也永远求值为真**。
  它只依赖 ``plan``，而**没有任何节点依赖它**（``engineer`` 依赖 ``needs_code``）。

### 关于 ``check_data``：两处错误，都在这里记清楚（D39）

**第一处：文档说错了。** 本文档早先声称
"``check_data`` 为假 → 依赖它的 engineer/analyst 被跳过"。**那是错的**，
用真实引擎跑一遍即可证伪（``python tools/verify_agents.py`` 里有断言钉住）。

**第二处：它连"为假"都做不到。** ``_cond_has_data`` 的实现是

    bool(inputs) or bool(options.get("has_uploads"))

而 ``inputs`` 传进来的是**整个** ``ctx.artifacts``（见 ``engine.py``
``_run_condition``）。关键在于 ``_mark_planning_done`` 会在**主循环开始之前**
就往 ``ctx.artifacts`` 里写 ``plan_nodes`` / ``plan_rationale`` / ``plan_source``。
于是条件求值那一刻 ``bool(inputs)`` 已经恒为真，
``has_uploads`` 这个回退分支**永远走不到**。

也就是说：``check_data`` 这个节点在任何真实运行里都只会输出
"数据可用性检查 = 是"，无论用户有没有上传数据。

### 为什么**不**直接接线把它"修好"

直觉上应该让 ``engineer`` 同时依赖 ``needs_code`` 和 ``check_data``，
再让谓词只读"上传的数据"。**但这两步都不能轻率做。**

1. 谓词一旦改成只看 ``has_uploads``，那么"数据由代码自己生成"的任务
   （``has_uploads=False`` 但 ``needs_code=True``，例如"生成合成数据再反演"）
   会判为"无数据"。
2. 此时若已把 ``check_data`` 接到 ``engineer`` 上，这类任务的 engineer
   就会被**误跳**，整条流程再也产不出结果。

"误跳（该跑的不跑）"的代价远高于"多跑一个节点"——
这正是 ``_cascade_conditional_skips`` 自己声明要保守的原因。
所以这里**保留** ``check_data``，把事实如实写出来，
而不是让它看起来像一道已经生效的守卫，也不是匆忙接线换个地方出错。

**当前状态：它是一个可观测但不生效的节点。**
求值结果落在 ``ctx.artifacts["__condition__check_data"]``，
UI 与事件流里能看到这条记录。这是可观测性价值，不是路由价值。

"数据不足"这件事实际由 **analyst + reviewer 在 Agent 层**发现，
而不是靠路由跳过（见 ``researchflow/evaluation/stubs.py`` 里
``insufficient_data`` 的前提说明）。分层上是合理的：
路由决定"要不要做这一步"，Agent 决定"做完发现输入不够"。
"""

from __future__ import annotations

from researchflow.core.types import FeedbackRule, PlanNode, TaskPlan

#: 上游模块强制的**阶段顺序约束**：(前置, 后置, 原因)。
#:
#: 每项的两端是 ``(agent_id, stage)`` 形式的**语义键**：
#: ``stage`` 为 ``None`` 表示不区分阶段。这样约束与流程节点 id 解耦 ——
#: Planner 可以自由命名节点，约束仍然可被检查。
#:
#: ## 这个常量为什么必须存在
#:
#: 它不是设计偏好，是上游模块的输入守卫决定的硬事实：
#:
#: * `denario/modules/literature.py::run_literature` 第一行就调
#:   ``state.read_idea()``，idea.md 不存在时直接 ``FileNotFoundError``。
#: * `denario/modules/methods.py::run_methods` 同样要求 idea.md 已存在。
#:
#: 这意味着"先有想法、再查文献、最后定方案"是**唯一可行顺序**。
#:
#: ## 为什么不能只写在模板里
#:
#: 因为模板只是兜底 —— 真正干活的是 Planner。**实跑时 Planner 生成了
#: 把 ``research_idea`` 与 ``literature_search`` 并行的计划**，
#: 于是 literature 立刻因为找不到 idea.md 而失败，整条流程在第二个节点
#: 就断了。Planner 不可能自己知道这个约束，所以必须显式告诉它。
#:
#: 因此这里是**单一事实来源**：编排器按它拼给 Planner 的提示
#: （见 ``engine.generate_plan``），并用 :func:`check_ordering` 事后核对。
OrderingKey = tuple[str, "str | None"]

ORDERING_CONSTRAINTS: list[tuple[OrderingKey, OrderingKey, str]] = [
    (
        ("researcher", "idea"),
        ("literature", None),
        "run_literature 第一行调 state.read_idea()，缺 idea.md 会直接抛 "
        "FileNotFoundError —— 文献检索的用途是判断某个具体想法的新颖性，"
        "所以想法必须先存在",
    ),
    (
        ("literature", None),
        ("researcher", "methods"),
        "run_methods 同样调 state.read_idea()，且方案要依据文献结果调整",
    ),
    (
        ("engineer", None),
        ("analyst", None),
        "Analyst 读取 Engineer 产出的分析结果，没有结果就没有可分析的对象",
    ),
    (
        ("reviewer", None),
        ("writer", None),
        "Writer 要按审核结论组织论文；先写后审等于让审核结论无处落地",
    ),
]


def ordering_constraints_text() -> str:
    """把顺序约束渲染成给 Planner 看的文字。

    刻意用**语义描述**而不是节点 id：Planner 自己决定节点怎么命名，
    给它 id 反而会误导它去套用我们模板里的名字。
    """
    lines = [
        "以下顺序约束来自被调用模块的输入检查，**不是建议，违反会导致运行失败**：",
        "",
    ]
    for before, after, why in ORDERING_CONSTRAINTS:
        lines.append(
            f"- 「{_describe_key(before)}」必须在「{_describe_key(after)}」之前。原因：{why}"
        )
    lines.append("")
    lines.append(
        "如果两个子任务之间存在上述关系，**不要把它们排成并行** —— "
        "后者的 depends_on 里必须包含前者的节点 id。"
    )
    return "\n".join(lines)


def _describe_key(key: OrderingKey) -> str:
    agent_id, stage = key
    if stage == "idea":
        return f"{agent_id} 的研究想法阶段"
    if stage == "methods":
        return f"{agent_id} 的方案设计阶段"
    return agent_id


def check_ordering(plan: TaskPlan) -> list[str]:
    """检查计划是否满足 :data:`ORDERING_CONSTRAINTS`。

    返回**违规描述**列表（空列表 = 全部满足）。

    ## 为什么是"返回违规"而不是"自动修好"

    自动改依赖会把"Planner 排错了"这件事掩盖掉，而那是评测要观测的信号之一。
    这里只做**检测与如实报告**：编排器把违规写进事件流，
    让"计划质量"成为可见的、可统计的量，而不是被悄悄修正掉的噪声。

    ## 判定方式

    对约束 ``(A, B)``：取计划里所有匹配 A 的节点与所有匹配 B 的节点。
    若两者都存在，则**每个** B 节点都必须能沿依赖**传递到达**某个 A 节点
    （传递可达，不是直接相邻 —— 中间插节点是合法的）。
    只要有一个 B 节点不可达，就算违规。
    """
    violations: list[str] = []
    for before, after, _why in ORDERING_CONSTRAINTS:
        a_nodes = _match(plan, before)
        b_nodes = _match(plan, after)
        if not a_nodes or not b_nodes:
            # 缺一侧就不构成约束（例如用户只跑了文献检索）
            continue
        for b in b_nodes:
            if not any(_reaches(plan, b.id, a.id) for a in a_nodes):
                violations.append(
                    f"「{_describe_key(after)}」节点 {b.id!r} 无法沿依赖到达"
                    f"「{_describe_key(before)}」节点"
                    f"（{'/'.join(a.id for a in a_nodes)}）—— 二者被排成了并行"
                )
    return violations


def _match(plan: TaskPlan, key: OrderingKey) -> list[PlanNode]:
    agent_id, stage = key
    out = []
    for n in plan.nodes:
        if n.kind != "agent" or n.agent_id != agent_id:
            continue
        if stage is not None and n.payload.get("stage") != stage:
            continue
        out.append(n)
    return out


def _reaches(plan: TaskPlan, start: str, target: str) -> bool:
    """``start`` 能否沿 depends_on 传递到达 ``target``。"""
    seen: set[str] = set()
    stack = [start]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        node = plan.node(cur)
        if node is None:
            continue
        for dep in node.depends_on:
            if dep == target:
                return True
            stack.append(dep)
    return False


def enforce_ordering(plan: TaskPlan) -> list[str]:
    """给计划补上缺失的阶段顺序依赖，返回**实际做过的修改**描述。

    ## 为什么必须真的补，而不是只报告

    第一版只做检测、把违规写进事件流。结果真实运行失败了：

    ```
    planner 生成了 literature 与 idea 并列为根节点的计划
    → 两者被并行调度
    → literature 立刻抛 FileNotFoundError（idea.md 还不存在）
    → 节点失败 → 依赖被阻断 → 整个运行 failed
    ```

    "如实记录"保证了**诚实**，但没有保证**可运行**。一个正确性约束
    在被违反时的默认行为应当是"让它变正确并留痕"，而不是"记一笔然后照旧失败"。
    用户点"开始研究"的合理预期是拿到结果，不是拿到一份关于 Planner 排错顺序的报告。

    ## 为什么不干脆让 Planner 更听话

    已经做了（约束文本已注入 prompt），而且**确实有效**——约束注入后
    另一次运行产出了完全正确的顺序。但 LLM 不保证每次都听话，
    所以不能把系统正确性押在"提示词写得好"上。这是纵深防御：
    提示词降低发生率，本函数保证即使发生也不致命。

    ## 补的是"传递可达"，不是"直接相邻"

    若 B 到 A 的路径上已有中间节点（A → X → B），则无需再补边。
    只有完全不可达时才加直接依赖，改动尽可能小。

    ## 留痕

    返回的描述会被编排器写进事件流与错误记录，
    所以"计划被改过"这件事**是可见的**，不会被当成 Planner 的原始产出。
    `RunLimits.repair_ordering` 可以关掉自动修复（评测原始计划质量时用）。
    """
    changes: list[str] = []
    for before, after, _why in ORDERING_CONSTRAINTS:
        a_nodes = _match(plan, before)
        b_nodes = _match(plan, after)
        if not a_nodes or not b_nodes:
            continue
        for b in b_nodes:
            # 已经可达就什么都不做
            if any(_reaches(plan, b.id, a.id) for a in a_nodes):
                continue
            # 选一个 A 节点作为前置。若 B 本身就在 A 的集合里就跳过
            # （同一 Agent 的两个阶段节点不可能互相依赖）。
            target = next((a for a in a_nodes if a.id != b.id), None)
            if target is None:
                continue
            b.depends_on.append(target.id)
            changes.append(
                f"为 {b.id!r}（{_describe_key(after)}）补上对 {target.id!r}"
                f"（{_describe_key(before)}）的依赖"
            )
    return changes


def default_research_workflow() -> TaskPlan:
    """默认的七 Agent 研究工作流。

    结构（箭头表示依赖）：

    ```
    plan
      ├─→ check_data                                     (condition: has_data)
      └─→ researcher ─→ literature ─→ methods
                                        ├─→ needs_code ─→ engineer ─→ analyst ─┐
                                        └──────────────────────────────────────┴─→ reviewer ─→ writer
    ```

    ## 为什么 literature 排在 researcher 之后

    这不是排版偏好，是被上游模块的输入守卫逼出来的**唯一可行顺序**：

    * `denario/modules/literature.py::run_literature` 第一行就调
      ``state.read_idea()``，idea.md 不存在时直接 ``FileNotFoundError``。
    * `denario/modules/methods.py::run_methods` 同样要求 idea.md 已存在。

    文献模块的用途是拿检索结果对照某个**具体想法**判断新颖性，
    所以想法必须先存在。这与论文 III B（构思）→ III C（文献）→ III D（方案）
    的顺序一致。

    早期版本把"提出想法"和"设计方法"合并在一个 researcher 节点里，
    于是 literature 只能排在整个节点之前或之后；排在之前时实跑必然失败，
    事件流里会看到 ``FileNotFoundError: 找不到 input_files/idea.md``。
    现在把 idea 与 methods 拆成两个节点，中间正好留出 literature 的位置 ——
    代价是同一个 Agent 出现两次，换来的是流程真正能跑通。
    """
    nodes = [
        PlanNode(
            id="plan",
            kind="agent",
            agent_id="planner",
            title="任务规划",
            description="解析研究需求，拆解为带依赖关系的任务计划",
            steps=["识别研究类型与所需阶段", "列出子任务与依赖", "指定负责 Agent"],
        ),
        PlanNode(
            id="check_data",
            kind="condition",
            condition="has_data",
            title="数据可用性检查",
            # 描述如实写：这个节点**当前不控制任何下游**（见模块开头"关于 check_data"）。
            # 它把判断结果记进运行记录（ctx.artifacts["__condition__check_data"]）供查看，
            # 但不触发跳过。原先这里写的是"判断用户是否提供了可分析的数据"，
            # 读起来像一道已生效的守卫，实际不是 —— 那是 D39。
            description=(
                "记录用户是否提供了可分析的数据（可观测；当前不用于跳过任何节点，"
                "代码执行与否由 needs_code 控制）"
            ),
            depends_on=["plan"],
        ),
        PlanNode(
            id="researcher",
            kind="agent",
            agent_id="researcher",
            title="研究想法与假设",
            description="提出可证伪的研究假设与批判意见（Researcher 的 idea 阶段）",
            depends_on=["plan"],
            # payload 是传给 handler 的节点级载荷。
            # 同一个 Agent 在流程里承担两个阶段，靠 stage 区分。
            payload={"stage": "idea"},
            steps=["提出研究想法", "自我批判与反驳", "收敛为可证伪的假设"],
        ),
        PlanNode(
            id="literature",
            kind="agent",
            agent_id="literature",
            title="文献检索与证据整理",
            description="检索真实文献，判断想法新颖性，提取可借鉴的方法，核对引用",
            # 必须在 researcher 之后：run_literature 需要 idea.md 已存在
            depends_on=["researcher"],
            steps=["按主题构造检索式", "筛选相关文献", "判断新颖性", "提取方法", "核对引用编号"],
        ),
        PlanNode(
            id="methods",
            kind="agent",
            agent_id="researcher",
            title="实验方案与方法设计",
            description="依据文献调整方案，选择方法、定义变量与评价指标（Researcher 的 methods 阶段）",
            depends_on=["literature"],
            payload={"stage": "methods"},
            steps=["依据文献调整方案", "选择方法并写出前提假设", "定义变量与指标"],
        ),
        PlanNode(
            id="needs_code",
            kind="condition",
            condition="needs_code",
            title="代码执行许可检查",
            description="判断本次运行是否允许自动执行代码",
            depends_on=["methods"],
        ),
        PlanNode(
            id="engineer",
            kind="agent",
            agent_id="engineer",
            title="分析代码生成与执行",
            description="生成 Python 分析代码，执行并回收产物",
            depends_on=["needs_code"],
            steps=["生成分析脚本", "静态安全检查", "执行", "回收图表"],
        ),
        PlanNode(
            id="analyst",
            kind="agent",
            agent_id="analyst",
            title="数据分析与结果解释",
            description="数据质量检查、统计核对、结果解释",
            depends_on=["engineer"],
            steps=["检查数据质量", "核对统计量", "区分事实与解释"],
        ),
        PlanNode(
            id="reviewer",
            kind="agent",
            agent_id="reviewer",
            title="质量审核",
            description="确定性检查 + 模型审核，给出 pass/revise/fail 结论",
            # 依赖 analyst 与 methods：即使数据阶段被跳过，
            # 也要能审核"方案本身是否自洽"
            depends_on=["analyst", "methods"],
            steps=["确定性检查", "模型审核", "给出结论与问题清单"],
        ),
        PlanNode(
            id="writer",
            kind="agent",
            agent_id="writer",
            title="论文撰写",
            description="按地下水领域期刊模板撰写论文并编译",
            depends_on=["reviewer"],
            steps=["生成 LaTeX 稿", "处理引用", "编译 PDF"],
        ),
    ]

    feedback = [
        FeedbackRule(
            from_node="reviewer",
            to_node="analyst",
            max_iterations=2,
            on_verdicts=["revise", "fail"],
        ),
    ]

    return TaskPlan(
        nodes=nodes,
        feedback=feedback,
        source="template",
        rationale=(
            "默认七 Agent 研究工作流：规划 → 想法 → 文献 → 方案 → 代码 → 分析 → 审核 → 撰写。"
            "含两个条件节点，使缺数据或未授权执行时能跳过对应阶段而不是产出空结果。"
            "Researcher 出现两次（idea 与 methods 阶段），因为文献模块要求 idea.md 先存在。"
        ),
    )


def single_agent_baseline_workflow() -> TaskPlan:
    """Single-Agent 对照组的计划：**同一个 Agent 执行全部阶段**。

    ## 这个定义在 V2.0 被修正过（真实缺陷）

    任务书第 11 节对 A 组的定义是：

    > 由**单一 Agent** 控制完整研究任务，允许循环调用工具，
    > 但**不能**由多个专业 Agent 顺序执行来冒充单 Agent。

    而 V2.0 之前的实现是：

    ```python
    linear = [("plan","planner",...), ("researcher","researcher",...),
              ("literature","literature",...), ("methods","researcher",...),
              ("engineer","engineer",...), ("analyst","analyst",...),
              ("reviewer","reviewer",...), ("writer","writer",...)]
    ```

    也就是说，**七个专业 Agent 首尾相连**。这正是任务书明文禁止的
    "用多个专业 Agent 顺序执行冒充单 Agent"。后果不是术语不准确，
    而是对照实验的**自变量被换掉了**：A 组与 B 组的差别从
    "单 Agent vs 多 Agent"变成了"线性 vs 有分叉"，
    而这恰好是 B 组与 C 组要测的东西。三组对照因此失去意义。

    ## 现在的定义

    全部阶段由**一个** Agent（``planner``）承担。选它是因为它是七个
    Agent 里唯一**自带工具调用循环**的（``planner.py`` 的多轮 tool-calling
    实现），符合"允许循环调用工具"这条要求。计划表现为一条线性链：

    ```
    sa_scope → sa_analyse → sa_self_review → sa_report
    ```

    四个节点对应"理解任务 / 分析并调用工具 / 自我审查 / 撰写结果"，
    **agent_id 全部是 planner**。所以：

    * 单一 Agent 控制完整任务 ✅
    * 允许循环调用工具 ✅（同一个 planner handler，内部多轮）
    * 不由多个专业 Agent 顺序执行冒充 ✅

    ## 为什么节点数变成 4 而 B/C 组是 8/10，以及为什么这不影响公平

    节点数是**自变量的结果**，不是需要对齐的条件。A 组只有一个执行者，
    把它拆成 8 个节点只是给同一个 Agent 加标签，反而会让它看起来像流水线。
    对齐的是更根本的东西：任务输入、可用工具、基础模型、资源预算、评价口径
    —— 这些在 :class:`researchflow.evaluation.runner.EvaluationConfig`
    里三组共用同一份配置。

    **无法完全对齐的条件必须显式记录**（任务书第 11 节要求）：
    A 组的"工具调用轮次"没有与 B/C 组节点数一一对应的关系，
    只能按 token 预算约束。这一条写在评测报告的"不可对齐条件"一节里。

    ## 它与 ``static_multi_agent_workflow`` 的关系

    两者**不再同构**（修正前 ``web/runs.py`` 把这两个名字映射到同一份模板，
    界面因此把两组说成同一件事）。现在：

    ======================  =============================================
    组                       执行者
    ======================  =============================================
    ``single_agent``        1 个 Agent（planner）
    ``static_multi_agent``  7 个专业 Agent 的固定 DAG
    ``dynamic_multi_agent`` 7 个专业 Agent + 条件路由 + 有界返工
    ======================  =============================================
    """
    #: 单 Agent 的四个阶段。``stage`` 只用于**描述**与阶段投影，
    #: 不做任何路由 —— 路由会引入条件，而 A 组的定义里不应该有条件。
    stages = [
        ("sa_scope", "理解研究任务", "读需求与数据概况，明确要回答什么、能用哪些数据"),
        ("sa_analyse", "分析并调用工具", "调用可用工具做计算与绘图，记录每次调用的结果"),
        ("sa_self_review", "自我审查", "检查自己的结论有没有据、计算有没有错，必要时回到上一步重做"),
        ("sa_report", "撰写结果报告", "把结论、证据与不确定性整理成报告"),
    ]
    nodes: list[PlanNode] = []
    prev = ""
    for node_id, title, purpose in stages:
        nodes.append(
            PlanNode(
                id=node_id,
                kind="agent",
                # **全部是 planner**：这就是"单一 Agent"的落地方式。
                agent_id="planner",
                title=title,
                description=f"{purpose}（单智能体基线：由同一个 Agent 完成全部阶段）",
                depends_on=[prev] if prev else [],
                payload={"single_agent": True, "stage": node_id},
                steps=[purpose],
            )
        )
        prev = node_id

    return TaskPlan(
        nodes=nodes,
        # 关键区别：**没有反馈规则**。返工回环是多智能体编排的能力之一，
        # 基线不应拥有它 —— 它只有 Agent 自己的工具循环。
        feedback=[],
        source="template",
        rationale=(
            "Single-Agent 基线：由一个 Agent（planner，自带工具调用循环）"
            "完成理解任务、分析、自我审查与报告四个阶段。"
            "没有任何条件路由、没有多 Agent 分工、没有编排层返工。"
        ),
    )


__all__ = ["default_research_workflow", "single_agent_baseline_workflow"]

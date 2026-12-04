"""七个 Agent 共用的执行基底。

## 为什么需要这个文件

七个 Agent 的 handler 形状是一样的：

```
计时 → 组输入（基础需求 + 本 Agent 的角色指令）→ 委派给 denario 模块
     → 收集产物 → 组装 AgentOutput → 记录耗时
```

差别只在委派目标与产物提取。把这个形状抽出来，七个 Agent 的实现就能各自
保持在几十行，而且"哪些 Agent 真的执行了代码""哪些 Agent 用了哪个模型角色"
这类横切问题只有一处需要保证正确。

## 角色指令怎么做到"真实生效"

这是本层最容易被做成假的一个点。任务书第二节明确禁止
"仅进行 UI 包装或角色名称修改"，要求"前端展示与后端真实执行逻辑一致"。

`denario` 各模块的提示词来自 ``state.read_input_description()``
（`denario/core/state.py:288`），它读的是 ``input_files/data_description.md``，
缺失时回退到项目根的 ``input.md``。也就是说：**模块真正看到的任务描述是一个
文件的内容**。

所以本层把每个 Agent 的角色指令**写进那个文件**（见 :func:`compose_agent_input`），
模块就真的会看到它。这样：

* 前端显示的 ``system_prompt`` **就是**实跑时注入的文本，不是装饰
* 想让 Planner 更保守、让 Engineer 更注重可复现，改的是真正生效的位置
* 没有任何"看起来配了其实没用"的字段

代价是它**会累积**（每个 Agent 跑完都往输入里加一段）。这是刻意的取舍，
理由见 :func:`compose_agent_input` 的说明。
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from researchflow.core.protocol import AgentSpec, ModelConfig
from researchflow.core.types import AgentInput, AgentOutput

#: 本层注入的角色指令在输入文件里的标记。
#:
#: 用成对的 HTML 注释而不是自定义分隔符，这样它：
#: * 在 Markdown 里不可见（不会污染人读的输入描述）
#: * 可被正则精确匹配，重复注入时可替换而不是堆叠
ROLE_BEGIN = "<!-- RESEARCHFLOW:AGENT-DIRECTIVES:BEGIN -->"
ROLE_END = "<!-- RESEARCHFLOW:AGENT-DIRECTIVES:END -->"

_ROLE_BLOCK = re.compile(
    re.escape(ROLE_BEGIN) + r".*?" + re.escape(ROLE_END),
    re.DOTALL,
)


def base_description_path(project_dir: Path) -> Path:
    """保存"不含任何角色指令"的原始任务描述。"""
    return project_dir / ".researchflow" / "base_input.md"


def module_state(runtime: Any, module: str, agent_id: str) -> Any:
    """构造某个 denario 模块的 ``ProjectState``，并校验模块名合法。

    ## 为什么必须有这个函数，而不是各处直接调 ``_make_state``

    上游的 ``Files.create`` 用 ``MODULE_OUTPUT_DIRS[module]`` 查输出目录，
    模块名写错时抛的是**光秃秃的** ``KeyError: 'idea'``。

    这个错误真实发生过：Researcher 写 ``_make_state("idea")``，
    但合法键是 ``idea_generation``；同理 ``methods_generation``、
    ``paper_writing`` 也被写成了 ``methods`` / ``paper``。
    三个 Agent 一起错，而且错误信息里没有任何"合法值是哪些"的提示 ——
    实跑时表现为整个流程第一步就挂，排查成本远超这个函数本身。

    ## 做法

    在调用点先查一次合法键集合，出错时把**合法值全列出来**。
    把入口收拢到一处，也意味着以后上游改名时只需要改这里。

    Parameters
    ----------
    module:
        必须是 ``denario.core.state.MODULE_OUTPUT_DIRS`` 里的键。
        取值：``idea_generation`` / ``literature`` / ``methods_generation``
        / ``analysis`` / ``paper_writing`` / ``referee``。
    """
    from denario.core.state import MODULE_OUTPUT_DIRS

    if module not in MODULE_OUTPUT_DIRS:
        valid = "、".join(sorted(MODULE_OUTPUT_DIRS))
        raise KeyError(
            f"{agent_id} 请求了未注册的模块名 {module!r}。"
            f"合法取值只有：{valid}。"
            f"（上游 Files.create 用 MODULE_OUTPUT_DIRS[module] 查目录，"
            f"写错时的原生报错不带合法值提示，所以在这里拦一次。）"
        )
    return runtime.denario._make_state(module)


def compose_agent_input(
    runtime: Any,
    agent_id: str,
    system_prompt: str,
    *,
    extra: str = "",
) -> Path:
    """把基础任务描述 + 本 Agent 的角色指令写进模块会读的输入文件。

    返回写好的路径。

    ## 为什么是"替换"而不是"追加"

    第一版设计是每个 Agent 往输入里追加一段自己的指令。那有一个明显问题：
    跑到第七个 Agent 时，输入里累积了六段已经失效的角色指令，而**模块会把
    它们全部当成当前任务要求**。例如 Reviewer 会看到"你是 Engineer，
    请生成代码"这种与它职责冲突的指示。

    所以改成：**每次替换**掉上一段角色指令，只保留当前 Agent 的一段。
    基础任务描述（用户的真实需求）始终不变。

    ## 为什么还会留在文件里

    因为模块真的会读它。清掉它等于让 ``system_prompt`` 变成装饰字段——
    那正是任务书禁止的做法。所以它的生命周期是"本次 Agent 执行期间有效"，
    由下一个 Agent 覆盖。
    """
    project_dir = Path(runtime.project_dir)
    base_path = base_description_path(project_dir)

    # 首次运行时把用户的原始输入固化下来。
    #
    # 注意来源顺序：先看 input.md（用户/前端生成的数据说明），
    # 再看 input_files/data_description.md（模块上一轮可能写过的）。
    if not base_path.is_file():
        for candidate in (
            project_dir / "input.md",
            project_dir / "input_files" / "data_description.md",
        ):
            if candidate.is_file():
                base_path.parent.mkdir(parents=True, exist_ok=True)
                base_path.write_text(
                    candidate.read_text(encoding="utf-8"), encoding="utf-8"
                )
                break
        else:
            base_path.parent.mkdir(parents=True, exist_ok=True)
            base_path.write_text("", encoding="utf-8")

    base_text = base_path.read_text(encoding="utf-8")
    # 基础文本里可能残留上一轮注入的角色块（例如 base 就是从
    # data_description.md 固化来的），先清干净。
    base_text = _ROLE_BLOCK.sub("", base_text).rstrip()

    block_lines = [
        ROLE_BEGIN,
        f"## 当前执行 Agent: {agent_id}",
        "",
        "本节由 ResearchFlow 编排器注入，用于指定本次执行的职责边界。",
        "它与上面的任务描述不冲突时以本节为准；冲突时以本节为准并在输出中说明。",
        "",
        system_prompt.strip(),
    ]
    if extra.strip():
        block_lines += ["", "### 本次额外要求", "", extra.strip()]
    block_lines.append(ROLE_END)

    composed = base_text + "\n\n" + "\n".join(block_lines) + "\n"

    # 写两份：模块可能读其中任一个，两份保持一致。
    for target in (
        project_dir / "input.md",
        project_dir / "input_files" / "data_description.md",
    ):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(composed, encoding="utf-8")

    return project_dir / "input.md"


def extract_section(text: str, heading: str) -> str:
    """从一段 Markdown 里抽取某个二级/三级标题下的正文。

    用途：从模块产出的 ``results.md`` 里取"统计结果"那一节交给 Analyst，
    而不是把整篇都塞过去。找不到时返回空串——调用方据此判断。
    """
    if not text:
        return ""
    pattern = re.compile(
        r"^#{2,4}\s*" + re.escape(heading) + r"\s*$(.*?)(?=^#{2,4}\s|\Z)",
        re.DOTALL | re.MULTILINE,
    )
    m = pattern.search(text)
    return m.group(1).strip() if m else ""


def read_text(path: str | Path | None, limit: int = 0) -> str:
    """安全读文本。文件不存在返回空串而不是抛异常。

    ``limit`` > 0 时截断，用于控制交给下游 Agent 的提示词体积。
    """
    if not path:
        return ""
    p = Path(path)
    if not p.is_file():
        return ""
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if limit and len(text) > limit:
        return text[:limit] + f"\n\n…（已截断，原文 {len(text)} 字符）"
    return text


def run_delegated(
    *,
    agent_id: str,
    runtime: Any,
    inp: AgentInput,
    system_prompt: str,
    delegate: Any,
    extract: Any,
    extra_input: str = "",
) -> AgentOutput:
    """所有 Agent 共用的执行形状。

    Parameters
    ----------
    delegate:
        无参可调用对象，内部去调 denario 模块。它抛的异常由这里统一兜住，
        转成 ``ok=False`` 的 ``AgentOutput``——**不吞异常**，错误文本会
        原样带出去（任务书第 9.10 节）。
    extract:
        收模块返回值，产出 ``(summary, artifacts)``。
    """
    compose_agent_input(runtime, agent_id, system_prompt, extra=extra_input)
    t0 = time.time()
    try:
        result = delegate()
    except Exception as exc:  # noqa: BLE001 - 故意兜住并如实上报
        return AgentOutput(
            ok=False,
            summary=f"{agent_id} 执行失败",
            error=_describe_exception(exc),
            usage={"seconds": round(time.time() - t0, 2), "agent_id": agent_id},
        )

    try:
        summary, artifacts = extract(result)
    except Exception as exc:  # noqa: BLE001
        return AgentOutput(
            ok=False,
            summary=f"{agent_id} 产出解析失败",
            error=_describe_exception(exc),
            usage={"seconds": round(time.time() - t0, 2), "agent_id": agent_id},
        )

    return AgentOutput(
        ok=True,
        summary=summary,
        artifacts=artifacts,
        usage={"seconds": round(time.time() - t0, 2), "agent_id": agent_id},
    )


def _describe_exception(exc: BaseException, *, max_chars: int = 4000) -> str:
    """把异常渲染成"一行摘要 + 完整调用栈"，便于事后定位。

    ## 为什么要带堆栈

    最初这里只写 ``f"{type(exc).__name__}: {exc}"``。结果实跑时报出的
    错误是光秃秃的一行 ``KeyError: 'idea'`` —— **完全没有定位信息**：
    是哪个文件的哪一行、哪个键、在什么上下文里取的，全都不知道。
    我为了拿到真实堆栈，不得不另写一个脚本绕过编排器直接调 handler。

    这个代价不该由下一个调试的人再付一次。错误信息是给未来的人看的，
    不是给"测试是否通过"看的。任务书第 9.10 节要求错误可追溯，
    而只有异常类型和消息是**不可追溯**的。

    ``max_chars`` 防的是堆栈过长把事件日志撑爆 —— 超长时保留尾部，
    因为最内层的帧（真正的出错点）在最后。
    """
    import traceback

    summary = f"{type(exc).__name__}: {exc}"
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    out = f"{summary}\n--- 调用栈 ---\n{tb}".rstrip()
    if len(out) > max_chars:
        # 保留摘要 + 堆栈尾部（出错点在最内层）
        keep = max_chars - len(summary) - 40
        out = f"{summary}\n--- 调用栈（已截断，保留尾部）---\n…{tb[-keep:]}"
    return out


def make_spec(
    *,
    agent_id: str,
    name: str,
    description: str,
    capabilities: list[str],
    system_prompt: str,
    role: str,
    input_schema: dict[str, str],
    output_schema: dict[str, str],
    handler: Any,
    allowed_tools: list[str] | None = None,
    timeout: float = 900.0,
    max_retries: int = 1,
    executes_code: bool = False,
) -> AgentSpec:
    """构造一个 ``AgentSpec``，把默认值集中在一处。

    集中构造的好处：七个 Agent 的字段完整性由一处保证，
    ``AgentSpec.validate()`` 的规则不会被某个 Agent 漏掉。
    """
    return AgentSpec(
        agent_id=agent_id,
        name=name,
        description=description,
        capabilities=capabilities,
        system_prompt=system_prompt,
        model_config=ModelConfig(role=role),
        input_schema=input_schema,
        output_schema=output_schema,
        allowed_tools=list(allowed_tools or []),
        timeout=timeout,
        max_retries=max_retries,
        execution_handler=handler,
        executes_code=executes_code,
    )


__all__ = [
    "ROLE_BEGIN",
    "ROLE_END",
    "base_description_path",
    "compose_agent_input",
    "extract_section",
    "make_spec",
    "read_text",
    "run_delegated",
]

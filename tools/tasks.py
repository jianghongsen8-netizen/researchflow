"""常用任务入口 —— 不用记一长串命令。

## 为什么要有这个

这个仓库有十来个检查脚本，散在 `tools/` 下。新接手的人不可能记住哪个该在
什么时候跑。更糟的是**容易漏跑**：只跑测试不跑接口快照，重构改了对外接口
也发现不了。

所以把"提交前应该跑什么"固化成一条命令：``python tools/tasks.py check``。
``.github/workflows/ci.yml`` 跑的是同样的这几件事，本地与 CI 不会脱节。

## 用法

    python tools/tasks.py              # 列出所有任务
    python tools/tasks.py check        # 提交前跑这个（测试+卫生+接口+前端）
    python tools/tasks.py test
    python tools/tasks.py hygiene
    python tools/tasks.py api
    python tools/tasks.py frontend
    python tools/tasks.py env          # 环境自检（不花钱）
    python tools/tasks.py mock         # 离线跑通一遍流水线（不花钱）

刻意**不依赖 make**：Windows 上默认没有 make，而这个项目主要是在 Windows 上
开发的。一个 Python 脚本在哪都能跑。
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 任务定义
# ---------------------------------------------------------------------------

#: 名字 -> (说明, 命令列表)
TASKS: dict[str, tuple[str, list[list[str]]]] = {
    "test": ("跑全部测试（不调模型、不花钱）", [
        [sys.executable, "tools/run_tests.py"],
    ]),
    # researchflow 的测试**必须单独跑**，不能指望 run_tests.py 收进去。
    #
    # 原因：run_tests.py 的收集规则是"tests/test_*.py 里名字以 test_ 开头的函数"，
    # 而 researchflow 的测试用的是 @case 装饰器（自带标题与通过/失败统计），
    # 函数名不叫 test_*。所以它们**一个都不会被 run_tests.py 跑到**。
    #
    # 这是一个真实存在的门禁盲区：`tasks.py check` 曾经显示"全部通过"，
    # 而 researchflow 的三套测试（orchestrator / evaluation / store）
    # 一次都没有执行过。把它们显式列在这里，才算真的进了门禁。
    "researchflow": ("researchflow 测试（编排器 / 评测 / 持久化 / 接口，不花钱）", [
        [sys.executable, "tests/test_researchflow_orchestrator.py"],
        [sys.executable, "tests/test_researchflow_evaluation.py"],
        [sys.executable, "tests/test_researchflow_store.py"],
        # 接口层的回归保护。用 TestClient 在进程内调路由，
        # 不起真实服务、不碰仓库里的 web_projects/，毫秒级。
        # 它守的是"参数到底有没有生效"—— 这类缺陷正常项目看不出来，
        # 所以必须有针对性用例（见该文件开头的说明）。
        [sys.executable, "tests/test_researchflow_web.py"],
    ]),
    # 评测跑一遍并重新生成报告。
    #
    # 它用的是**确定性桩 Agent**（不调模型、0.3 秒），所以适合进门禁：
    # 报告里的每个数字都必须是"当前代码跑出来的"，而不是某次手工跑完
    # 就再也不更新的快照。把它放进 `check` 之后，改了编排逻辑却忘了
    # 重新生成报告会立刻暴露 —— 报告与代码不一致是文档类产物最常见的腐坏方式。
    #
    # 用 --quiet 是因为它会在 `check` 的串行流程里跑，刷 10 行进度没意义。
    "evaluation": ("重跑评测并刷新报告（桩 Agent，不花钱）", [
        [sys.executable, "tools/run_evaluation.py", "--quiet"],
        # 评测必须可复现：桩 Agent 跑同一套任务集，数字应当一致。
        # 只变时间戳是可以接受的（报告里唯一易变的一行），
        # 数字变了才是真问题。这条也顺带守 SOURCE_DATE_EPOCH 的可复现性。
        [sys.executable, "tools/verify_eval_reproducible.py"],
    ]),
    "hygiene": ("代码卫生检查（未使用 import、未定义名字、可变默认参数…）", [
        [sys.executable, "tools/check_hygiene.py"],
    ]),
    "api": ("比对公开接口快照（确认重构没改对外接口）", [
        [sys.executable, "tools/api_snapshot.py", "check"],
    ]),
    "frontend": ("前端结构与 JS 语法检查", [
        [sys.executable, "tools/check_frontend.py"],
        [sys.executable, "tools/check_frontend_syntax.py"],
        # 语法 OK ≠ 能跑。这两个检查补上"执行"与"接线"两面：
        #   * runtime  —— 真 JS 引擎实际执行 8 个视图函数，抓 ReferenceError
        #                 与拼进 HTML 的 undefined / NaN
        #   * sections —— 导航 / 视图函数 / 渲染分支 / 后端接口 四向对齐
        # 它们都只在本机跑，不联网、不需要服务以外的依赖。
        [sys.executable, "tools/check_frontend_runtime.py"],
    ]),
    "ui": ("前端 8 个导航区四向对齐审计（需要服务在 8780 上跑）", [
        [sys.executable, "tools/audit_ui_sections.py"],
    ]),
    # 逐条核对产品化任务书的要求是否真的落地。
    #
    # 为什么要有这一条：任务书有十几条要求，散落在代码、测试、文档、
    # 前端、评测报告里。前面那些阶段检查的是"每部分自己好不好"，
    # 没有一条检查是"要求本身有没有被满足"。
    #
    # 它需要服务在 8780 上跑（要真发 HTTP 请求确认接口可用）——
    # 这一点是刻意的：源码里出现 "/resume" 这个子串**证明不了**接口能用。
    # 我第一次写这个检查时就是查子串，把路由改名成 "/resumeX" 后它依然是绿的
    # （因为 "/resumeX" 包含 "/resume"）。只有真发一次请求才算数。
    #
    # 服务没跑时它会把这些条目标成「判不了」而不是「通过」——
    # 未知与通过必须分开。
    "requirements": ("逐条核对产品化任务书的要求（需要服务在 8780 上跑）", [
        [sys.executable, "tools/verify_requirements.py"],
    ]),
    "env": ("本机环境自检（依赖/模板/LaTeX/写权限，不发推理请求）", [
        [sys.executable, "-m", "denario.cli", "env"],
    ]),
    "mock": ("用假后端离线跑通整条流水线（不花钱）", [
        # 三步：生成演示数据 -> 生成输入描述 -> 跑。
        # 命令行参数以 tools/make_mock_demo.py 结尾打印的用法为准
        # （写这个任务时我先写成了 --mock，实际没有这个开关，是 --provider mock）。
        [sys.executable, "-c", (
            "from pathlib import Path;"
            "import sys; sys.path.insert(0, 'tools');"
            "from make_mock_demo import build;"
            "print('输入描述:', build(Path('examples/smoke')))"
        )],
        [sys.executable, "-m", "denario.cli", "run",
         "--project", str(ROOT / "examples" / "smoke"),
         "--input", str(ROOT / "examples" / "smoke" / "input.md"),
         "--provider", "mock",
         "--literature-backend", "stub",
         "--no-citations"],
    ]),
    "smoke": ("最小冒烟：导入包 + 渲染一份 .tex", [
        [sys.executable, "-c", (
            "import denario, denario.modules.paper, denario.core.doctor;"
            "from denario.core.journal import Journal, get_preset, render_document;"
            "doc = render_document(get_preset(Journal.JH), 'body',"
            " title='t', abstract='a', authors='x');"
            "assert '\\\\documentclass' in doc and 'ctex' in doc;"
            "print('冒烟通过')"
        )],
    ]),
}

#: ``check`` 是"提交前跑这些"的组合，顺序刻意把快的放前面（早失败早停）
#:
#: `requirements` **故意不在这里**：它要真发 HTTP 请求才能证明接口可用，
#: 而"服务没跑"是常见的（比如刚 clone 下来）。把它放进来会让门禁
#: 依赖一个外部进程的状态，那是把"环境问题"伪装成"代码问题"。
#: 它按需单独跑：`python tools\tasks.py requirements`。
CHECK_SEQUENCE = ["hygiene", "api", "frontend", "test", "researchflow", "evaluation", "ui"]


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------


def run_task(name: str) -> bool:
    desc, commands = TASKS[name]
    print(f"\n{'=' * 72}\n  {name}: {desc}\n{'=' * 72}")
    for cmd in commands:
        # 只显示相对路径，避免一屏全是 C:\Users\...
        pretty = [c.replace(str(ROOT) + "\\", "").replace(str(ROOT) + "/", "")
                  for c in cmd]
        print(f"\n  $ {' '.join(pretty)}")
        t0 = time.time()
        proc = subprocess.run(cmd, cwd=str(ROOT))
        dt = time.time() - t0
        if proc.returncode != 0:
            print(f"\n  [失败] {name} 用了 {dt:.1f}s，退出码 {proc.returncode}")
            return False
        print(f"  [完成] 用了 {dt:.1f}s")
    return True


def cmd_check() -> int:
    print("提交前检查：" + " -> ".join(CHECK_SEQUENCE))
    print("（CI 跑的是同样这几件事，见 .github/workflows/ci.yml）")
    failed: list[str] = []
    for name in CHECK_SEQUENCE:
        if not run_task(name):
            failed.append(name)
    print(f"\n{'=' * 72}")
    if failed:
        print(f"  检查未通过: {', '.join(failed)}")
        print("  修好之后再提交。")
        return 1
    print("  全部通过，可以提交。")
    return 0


def cmd_list() -> int:
    print("可用任务：\n")
    print(f"  {'check':<12} 提交前跑这个（= {' + '.join(CHECK_SEQUENCE)}）")
    for name, (desc, _) in TASKS.items():
        print(f"  {name:<12} {desc}")
    print()
    print(f"用法: python tools/tasks.py <任务名>")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help", "list", "help"):
        return cmd_list()

    name = argv[0]
    if name == "check":
        return cmd_check()
    if name not in TASKS:
        print(f"未知任务 {name!r}\n")
        return cmd_list() or 1
    return 0 if run_task(name) else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""代码执行的安全策略与确定性检查。

## 先说清楚现状（不要含糊）

现有执行器是 `denario/modules/analysis.py` 的 ``CodeRunner.run``
（L208-217）：

```python
subprocess.run(
    [sys.executable, "-u", runner.name],
    cwd=str(folder),          # 项目根目录
    env=env,                  # 从 os.environ 复制，含全部环境变量
    capture_output=True,
    timeout=self.timeout,     # 默认 900 秒
)
```

**它提供了什么**：

* 超时（默认 900 秒，可由 ``CodeRunner(timeout=...)`` 调整）
* 输出捕获（stdout/stderr 收进 ``CodeRun``）
* 产物回收（图被收进 ``input_files/plots/``）
* 失败计数与重试（由 ``AnalysisSession`` 与 ``PlanningControl`` 承担）

**它没有提供什么**：

* **没有任何隔离**——不是容器、不是虚拟机、不是 seccomp、不是低权限用户
* **没有文件系统边界**——代码可以读写用户主目录里的任何东西
* **没有网络限制**——代码可以发起任意网络请求
* **继承了完整环境变量**——包括 ``OPENAI_API_KEY`` 之类的密钥

任务书第 5.2 节明确禁止把这种东西宣称为安全沙箱：

> 若当前仓库不具备可靠的隔离执行环境，则默认禁用不受信任代码的自动执行，
> 不能将普通 subprocess 宣称为安全沙箱。

## 所以本层怎么做

1. **默认关闭**。``ExecutionPolicy(allow_code_execution=False)`` 是默认值。
   要执行必须显式打开，且打开时界面上会显示真实约束（见 :meth:`describe`）。
2. **加一层确定性静态检查**（:func:`check_code_safety`）。它不是沙箱，
   只拦明显危险的模式。**它降低风险，不消除风险**——这一点写在返回值里。
3. **措辞统一**。所有面向用户的地方一律说"本机执行（非沙箱）"。

## 为什么静态检查清单这么短

长清单会给人虚假的安全感。真正的沙箱靠的是隔离机制，不是正则。
所以这里只拦两类**在科研数据分析里没有正当理由**的东西：

* 进程与系统操作（``os.system`` / ``subprocess`` / ``shutil.rmtree`` / ...）
* 网络访问（``requests`` / ``urllib`` / ``socket``）

科研分析代码需要的是 numpy/pandas/scipy/matplotlib 算数画图，
上面两类都不需要。**注意也会拦掉误报**，所以每个命中都给出原文片段，
让人能判断是不是误报。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

#: 危险的调用模式。（正则, 说明）
#:
#: 每条都对应"科研数据分析里没有正当理由"的东西。加新条目要谨慎——
#: 清单越长，误报越多，最后会被用户整体忽略。
DANGEROUS_PATTERNS: list[tuple[str, str]] = [
    (r"\bos\.system\s*\(", "执行 shell 命令"),
    (r"\bos\.popen\s*\(", "执行 shell 命令"),
    (r"\bos\.exec[lv]\w*\s*\(", "替换当前进程"),
    (r"\bsubprocess\b", "启动子进程"),
    (r"\bshutil\.rmtree\s*\(", "递归删除目录"),
    (r"\bpathlib\.Path\s*\([^)]*\)\.unlink\s*\(", "删除文件"),
    (r"\bopen\s*\([^)]*['\"]\s*[wa]\s*['\"]", "以写模式打开文件"),
    (r"\brequests\.", "发起网络请求"),
    (r"\burllib\.request\b", "发起网络请求"),
    (r"\bsocket\.socket\s*\(", "建立网络连接"),
    (r"\bftplib\b|\bsmtplib\b|\btelnetlib\b", "网络客户端"),
    (r"\bos\.remove\s*\(|\bos\.unlink\s*\(", "删除文件"),
    (r"\bos\.chmod\s*\(", "修改文件权限"),
    (r"\bctypes\b", "调用本地代码"),
    (r"\bwinreg\b|\bos\.environ\s*\[", "访问系统注册表或环境变量"),
    (r"\bpickle\.loads?\s*\(", "反序列化 pickle（可执行任意代码）"),
    (r"\beval\s*\(|\bexec\s*\(", "动态执行字符串代码"),
]

_COMPILED = [(re.compile(p), why) for p, why in DANGEROUS_PATTERNS]

#: 允许的导入白名单。用于给出一条**信息性**提示（不是硬拦截）。
#:
#: 不硬拦截的原因：科研代码可能需要 scipy 的某个子模块或自建工具模块，
#: 白名单过严会把正常代码也挡掉。所以这里只在出现"明显不该有"的顶层
#: 导入时提示，由 :func:`check_code_safety` 的调用方决定怎么用。
KNOWN_GOOD_IMPORTS = frozenset(
    {
        "numpy", "np", "pandas", "pd", "scipy", "matplotlib", "plt",
        "seaborn", "sns", "math", "statistics", "json", "csv", "pathlib",
        "datetime", "collections", "itertools", "functools", "re",
        "sklearn", "statsmodels", "sympy", "warnings", "os", "sys",
    }
)


@dataclass
class SafetyFinding:
    """一条静态检查发现。"""

    line: int
    pattern: str
    reason: str
    #: 命中的原文片段（截断到 120 字符），让人能判断是否误报。
    snippet: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "line": self.line,
            "pattern": self.pattern,
            "reason": self.reason,
            "snippet": self.snippet,
        }


@dataclass
class SafetyReport:
    """静态检查结果。

    ``blocked`` 为 True 表示**建议不执行**。调用方（编排器）据此把步骤
    标记为 skipped 并给出原因，而不是硬闯。
    """

    blocked: bool
    findings: list[SafetyFinding] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "blocked": self.blocked,
            "n_findings": len(self.findings),
            "findings": [f.to_dict() for f in self.findings],
            "note": self.note,
        }


#: 反复强调的一句话，出现在所有面向用户的输出里。
#:
#: **纯文本，不带任何标记语言。** 这句话会同时进入 CLI 输出、JSON 响应
#: 和网页正文；Markdown 的 ``**加粗**`` 在前两者里会原样显示成星号。
#: 需要强调的地方（例如网页）自己在渲染层加，不在这里加 ——
#: 一个字符串不该假设自己的消费方是浏览器。
NOT_A_SANDBOX_NOTE = (
    "注意：这是本机执行，不是沙箱。代码以当前用户权限运行，"
    "可访问文件系统与网络。静态检查只降低风险，不消除风险。"
)


def check_code_safety(code: str) -> SafetyReport:
    """对一段待执行代码做确定性静态检查。

    **这不是沙箱。** 它只拦明显危险的模式，绕过方式很多（字符串拼接、
    ``getattr`` 动态取属性、编码后的 payload 等）。它的价值在于：
    挡住模型无意写出的危险操作，并给用户一个介入点。

    宁可误报也不要漏报危险操作，所以命中即 ``blocked=True``，
    同时把原文片段附上供人判断。
    """
    findings: list[SafetyFinding] = []
    for lineno, line in enumerate(code.splitlines(), start=1):
        stripped = line.strip()
        # 跳过注释行——注释里出现 "subprocess" 不该被拦
        if stripped.startswith("#"):
            continue
        for regex, reason in _COMPILED:
            m = regex.search(line)
            if m:
                findings.append(
                    SafetyFinding(
                        line=lineno,
                        pattern=regex.pattern,
                        reason=reason,
                        snippet=stripped[:120],
                    )
                )

    return SafetyReport(
        blocked=bool(findings),
        findings=findings,
        note=NOT_A_SANDBOX_NOTE,
    )


def check_imports(code: str) -> list[str]:
    """列出代码里"不常见"的顶层导入名。

    只作提示，不拦截。用途是让用户在批准执行前看一眼这个模型打算 import 什么。
    """
    names: list[str] = []
    for line in code.splitlines():
        s = line.strip()
        m = re.match(r"^(?:from|import)\s+([A-Za-z_][\w.]*)", s)
        if not m:
            continue
        top = m.group(1).split(".")[0]
        if top not in KNOWN_GOOD_IMPORTS and top not in names:
            names.append(top)
    return names


@dataclass
class ExecutionPolicy:
    """本层对代码执行的态度。

    **默认不含糊地关闭。** 理由见模块 docstring：现有执行器没有隔离，
    而任务书要求在这种情况下默认禁用。要跑真实分析必须显式打开，
    打开时 :meth:`describe` 会把真实约束列出来。
    """

    #: 是否允许自动执行模型生成的代码。**默认 False。**
    allow_code_execution: bool = False
    #: 单次执行超时（秒）。默认与现有 ``CodeRunner`` 一致。
    timeout: float = 900.0
    #: 连续失败多少次后终止分析会话（对应论文的 ``nfails``）。
    max_failures: int = 3
    #: 是否启用静态检查。**不建议关**——关掉就只剩超时这一个约束了。
    static_check: bool = True

    def describe(self) -> dict[str, Any]:
        """如实描述当前执行环境的约束。前端直接展示这个。"""
        return {
            "allow_code_execution": self.allow_code_execution,
            "is_sandbox": False,
            "timeout_seconds": self.timeout,
            "max_failures": self.max_failures,
            "static_check_enabled": self.static_check,
            "constraints": [
                "以当前用户权限运行，无容器/虚拟机/seccomp 隔离",
                "可读写文件系统（包括项目目录之外）",
                "可发起网络请求",
                "继承父进程环境变量",
                f"单次执行超时 {self.timeout:.0f} 秒",
            ],
            "mitigations": [
                "默认关闭自动执行，需显式开启",
                "执行前做确定性静态检查（拦截进程/网络/删除类调用）",
                "失败次数达上限即终止会话",
                "全部执行记录写入事件流，可追溯",
            ],
            "note": NOT_A_SANDBOX_NOTE,
        }


__all__ = [
    "DANGEROUS_PATTERNS",
    "ExecutionPolicy",
    "NOT_A_SANDBOX_NOTE",
    "SafetyFinding",
    "SafetyReport",
    "check_code_safety",
    "check_imports",
]

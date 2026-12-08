"""环境自检 —— ``denario doctor`` 的实现。

## 为什么需要这个

这套系统的失败模式里，有一大类是**环境问题**，而它们的表现都很差：

* 没配 API key → 跑到第一个 LLM 调用才炸，前面已经建好目录、读完数据
* 装包时漏了 prompts → ``FileNotFoundError``，而错误发生在 import 阶段
* 没有 LaTeX 引擎 → 流水线**跑满 25 分钟**、论文四版全部产出，最后才发现
  编译不出 PDF（实测就是这个代价）
* 网关地址写错 → 报的是 ``URLError``，看不出是地址问题还是网络问题

``doctor`` 把这些检查全部前移到动手之前，并且**给可执行的修复建议**，
而不是丢一句"检查失败"。

## 设计

* 每项检查独立、互不阻塞（一项失败不影响后面继续查）
* 分三个严重级别：``ok`` / ``warn``（能跑但功能会缺）/ ``fail``（跑不了）
* 退出码：0 = 没有 fail，1 = 有 fail。CI 里可以直接用
* ``--json`` 输出结构化结果，便于脚本消费
* **不联网做重活**：只探测网关的 ``/models`` 端点，不实际发推理请求
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

#: 必装依赖。缺任何一个都跑不起来。
REQUIRED_DEPS = ["openai", "numpy", "pandas", "matplotlib"]

#: 可选依赖 → (什么时候需要, 缺了会怎样)
OPTIONAL_DEPS = {
    "scipy": ("部分分析代码会用到", "模型写的代码 import scipy 时会失败"),
    "fitz": ("review 模块读取 PDF 文字（PyMuPDF）", "评审只能退回渲染页面图片，慢且可能降级"),
    "fastapi": ("Web 前端", "denario web 无法启动"),
    "uvicorn": ("Web 前端", "denario web 无法启动"),
}


@dataclass
class Check:
    name: str
    status: str                       # "ok" | "warn" | "fail"
    detail: str
    fix: str = ""                     # 可执行的修复建议

    def to_dict(self) -> dict:
        return {"name": self.name, "status": self.status,
                "detail": self.detail, "fix": self.fix}


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    def add(self, check: Check) -> None:
        self.checks.append(check)

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if c.status == "fail"]

    @property
    def warnings(self) -> list[Check]:
        return [c for c in self.checks if c.status == "warn"]

    def to_dict(self) -> dict:
        return {
            "checks": [c.to_dict() for c in self.checks],
            "n_ok": sum(1 for c in self.checks if c.status == "ok"),
            "n_warn": len(self.warnings),
            "n_fail": len(self.failures),
        }


# ---------------------------------------------------------------------------
# 各项检查
# ---------------------------------------------------------------------------


def check_python() -> Check:
    v = sys.version_info
    ok = (v.major, v.minor) >= (3, 10)
    return Check(
        "Python 版本", "ok" if ok else "fail",
        f"{v.major}.{v.minor}.{v.micro}（{'满足' if ok else '不满足'} >=3.10）",
        "" if ok else "升级到 Python 3.10 或更高（本项目用了 `X | None` 语法）",
    )


def check_dependencies() -> list[Check]:
    out: list[Check] = []

    missing = [d for d in REQUIRED_DEPS if importlib.util.find_spec(d) is None]
    out.append(Check(
        "必装依赖", "fail" if missing else "ok",
        f"缺少 {missing}" if missing else f"齐全（{', '.join(REQUIRED_DEPS)}）",
        "pip install " + " ".join(missing) if missing else "",
    ))

    miss_opt = [d for d in OPTIONAL_DEPS if importlib.util.find_spec(d) is None]
    if miss_opt:
        why = "；".join(f"{d}: {OPTIONAL_DEPS[d][1]}" for d in miss_opt)
        out.append(Check(
            "可选依赖", "warn", f"缺少 {miss_opt}", f"pip install {' '.join(miss_opt)}"
            f"　（影响：{why}）",
        ))
    else:
        out.append(Check("可选依赖", "ok", "全部可用"))
    return out


def check_prompt_templates() -> Check:
    """提示词模板必须全都能读到。

    这条单列出来是因为它有个很坑的失败模式：源码目录里跑测试永远通过，
    **装包之后**才报 FileNotFoundError（package-data 少写一条）。
    """
    try:
        from denario.resources import prompt_files as PROMPT
    except Exception as exc:  # noqa: BLE001
        return Check("提示词模板", "fail", f"加载器导入失败: {exc}",
                     "重装包，或检查 denario/resources/prompt_files.py 是否存在")

    names = PROMPT.available()
    if not names:
        return Check("提示词模板", "fail", f"{PROMPT.PROMPTS_DIR} 下没有任何模板",
                     "确认 denario/resources/prompts/*.md 随包安装"
                     "（pyproject.toml 的 package-data）")

    empty = []
    for n in names:
        try:
            if not PROMPT.text(n).strip():
                empty.append(n)
        except Exception:  # noqa: BLE001
            empty.append(n)
    if empty:
        return Check("提示词模板", "fail", f"{len(empty)} 个模板为空或读不了: {empty}",
                     "模板为空会让模型自由发挥，产出的东西看似完整但完全跑偏")
    return Check("提示词模板", "ok", f"{len(names)} 个模板全部可读且非空")


def check_latex_engine() -> Check:
    """LaTeX 引擎。

    这是最值得前移的一项检查：实测没有引擎时，流水线会**跑满 25 分钟**、
    产出四版论文，最后才发现编译不出 PDF。
    """
    try:
        from denario.modules.paper.latex import _latex_available
    except Exception as exc:  # noqa: BLE001
        return Check("LaTeX 引擎", "warn", f"无法探测: {exc}", "")

    bundled = ROOT / "tools" / "bin" / "tectonic.exe"
    engine = _latex_available()
    if engine:
        name = Path(str(engine)).name
        where = "仓库自带" if Path(str(engine)) == bundled else "系统 PATH"
        return Check("LaTeX 引擎", "ok", f"{name}（{where}）@ {engine}")

    # 走到这里说明没找到可用引擎。
    #
    # ``bundled`` 必须在上面**先赋值**：早先它只在 ``if engine:`` 分支里定义，
    # 而下面又要用它 —— 一旦真的没有引擎（这正是本分支的前提），
    # 就会抛 ``UnboundLocalError``。以前之所以没暴露，是因为
    # ``_latex_available()`` 在 POSIX 上也会把自带的 Windows ``.exe``
    # 当成可用引擎返回，于是永远走不到这里。
    if os.name != "nt" and bundled.is_file():
        # 自带的是 Windows 可执行文件：在 POSIX 上**存在 ≠ 可用**。
        # 若这里只说"没找到引擎"，会让在 Linux 上看到本仓库的人以为
        # 文件缺失而反复去装 —— 要把真实原因说出来。
        fix = (
            f"仓库自带的 {bundled.name} 是 Windows 可执行文件，在当前平台无法运行；"
            "装一个本机引擎即可（brew install tectonic / apt install texlive-xetex）"
        )
    else:
        fix = ("python tools/fetch_tectonic.py" if not bundled.is_file()
               else f"自带引擎在 {bundled} 但 _latex_available() 没找到它")
    return Check(
        "LaTeX 引擎", "warn",
        "没找到 tectonic / xelatex / pdflatex / latexmk",
        f"{fix}　（没有引擎仍能跑完全流程，但产不出 PDF，只会留下 .tex）",
    )


def check_journal_templates() -> Check:
    """期刊文档类可用性。

    ``using_official_template`` 才是"当前用的是不是出版商官方版式"。
    ``official_class`` 只是"官方应该用哪个类"，两者不同——例如 WRR 的
    official_class 是 agujournal2019，但文件缺失时会回退到 elsarticle，
    此时 using_official_template 为 False。
    """
    try:
        from denario.core.journal import DEFAULT_JOURNAL, all_journals, describe_engine
    except Exception as exc:  # noqa: BLE001
        return Check("期刊文档类", "warn", f"无法探测: {exc}", "")

    try:
        journals = all_journals()
        info = describe_engine(DEFAULT_JOURNAL)
    except Exception as exc:  # noqa: BLE001
        return Check("期刊文档类", "warn", f"探测失败: {exc}", "")

    official = [j for j in journals if j.get("using_official_template")]
    missing = sorted({f for j in journals for f in j.get("files_missing", [])})
    detail = (f"{len(journals)} 个期刊，{len(official)} 个在用官方版式；"
              f"默认 {info['journal']} 用 {info['document_class']}")
    if missing:
        detail += f"；缺 {len(missing)} 个出版商 .cls: {', '.join(missing)}"

    # 缺模板时报 warn 而不是 ok——否则会出现"[OK]"后面紧跟一条"修复建议"
    # 的自相矛盾输出（实测第一版就是这样，很误导）。
    if not missing:
        return Check("期刊文档类", "ok", detail)

    return Check(
        "期刊文档类", "warn", detail,
        "这不影响跑通，只影响版式：这些期刊会退回通用 elsarticle 排版。"
        "要出版式一致的结果，把目标期刊的 .cls 放进 denario/resources/LaTeX/ "
        "就会自动切过去（多数期刊的 .cls 是出版商私有、受许可限制，CTAN 上没有）",
    )


def check_api_key() -> Check:
    """API key 是否配好。**打印时只显示前后几位**。"""
    try:
        from denario.core.config import load_env
        load_env()
    except Exception:  # noqa: BLE001
        pass

    key = ""
    for var in ("ASD_API_KEY", "DENARIO_API_KEY", "OPENAI_API_KEY"):
        if os.environ.get(var):
            key = os.environ[var]
            break

    if not key:
        return Check(
            "API key", "fail", "环境变量里没有 ASD_API_KEY / DENARIO_API_KEY / OPENAI_API_KEY",
            "在仓库根建 .env 并写 ASD_API_KEY=sk-...　（参考 .env.example）",
        )
    masked = f"{key[:8]}…{key[-4:]}" if len(key) > 14 else "(太短，可能有误)"
    return Check("API key", "ok", f"已配置 {masked}（长度 {len(key)}）")


def check_gateway(report_key: str = "") -> Check:
    """探测网关可达性，只调 /models，不发推理请求（不花钱）。"""
    import urllib.error
    import urllib.request

    base = os.environ.get("DENARIO_BASE_URL", "").rstrip("/")
    if not base:
        return Check("网关", "warn", "未设置 DENARIO_BASE_URL",
                     "在 .env 里设置，例如 https://llmapi.paratera.com/v1")
    if not report_key:
        return Check("网关", "warn", f"{base}（没有 key，跳过连通性探测）", "")

    req = urllib.request.Request(
        base + "/models", headers={"Authorization": f"Bearer {report_key}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
        n = len(data.get("data", []))
        return Check("网关", "ok", f"{base} 可达，{n} 个模型可用")
    except urllib.error.HTTPError as exc:
        hint = {401: "key 无效或过期", 403: "key 没有权限",
                404: "base_url 路径不对（常见：少写或多写 /v1）"}.get(
                    exc.code, "检查 base_url 与 key")
        return Check("网关", "fail", f"{base} 返回 HTTP {exc.code}", hint)
    except Exception as exc:  # noqa: BLE001
        return Check("网关", "warn", f"{base} 连不上: {type(exc).__name__}: {exc}",
                     "检查网络，或确认 base_url 正确")


def check_write_access() -> Check:
    """当前目录能不能写。流水线要往项目目录里落大量产物。"""
    probe = ROOT / ".denario_doctor_probe"
    try:
        probe.mkdir(parents=True, exist_ok=True)
        (probe / "x").write_text("x", encoding="utf-8")
        (probe / "x").unlink()
        probe.rmdir()
        return Check("写权限", "ok", f"{ROOT} 可写")
    except Exception as exc:  # noqa: BLE001
        return Check("写权限", "fail", f"{ROOT} 不可写: {exc}",
                     "换个有写权限的目录，或以管理员身份运行")


def check_node_for_frontend_tools() -> Check:
    """前端语法检查工具需要 node（或 Electron 内置的 node）。"""
    if shutil.which("node"):
        return Check("node（前端工具用）", "ok", f"node @ {shutil.which('node')}")

    electron = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "DSH Desktop" / "DSH Desktop.exe"
    if electron.is_file():
        return Check("node（前端工具用）", "warn",
                     "PATH 里没有 node，但有 Electron 可借用（check_frontend_syntax.py 会自动用）",
                     "")
    return Check("node（前端工具用）", "warn", "没有 node",
                 "装 Node.js 后才能跑 tools/check_frontend_syntax.py（前端语法检查）")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def run_doctor(as_json: bool = False) -> tuple[Report, int]:
    """跑全部检查。返回 (报告, 退出码)。"""
    from denario.core.config import load_env
    try:
        load_env()
    except Exception:  # noqa: BLE001
        pass

    report = Report()
    report.add(check_python())
    for c in check_dependencies():
        report.add(c)
    report.add(check_prompt_templates())
    report.add(check_api_key())
    report.add(check_gateway(_raw_api_key()))
    report.add(check_latex_engine())
    report.add(check_journal_templates())
    report.add(check_write_access())
    report.add(check_node_for_frontend_tools())

    rc = 1 if report.failures else 0
    if not as_json:
        _print_report(report)
    return report, rc


def _raw_api_key() -> str:
    for var in ("ASD_API_KEY", "DENARIO_API_KEY", "OPENAI_API_KEY"):
        if os.environ.get(var):
            return os.environ[var]
    return ""


def _print_report(report: Report) -> None:
    icon = {"ok": "[OK]  ", "warn": "[警告]", "fail": "[失败]"}
    print("Denario 环境自检")
    print("=" * 72)
    for c in report.checks:
        print(f"  {icon[c.status]} {c.name}")
        print(f"        {c.detail}")
        if c.fix:
            print(f"        修复: {c.fix}")
    print("=" * 72)
    n_ok = sum(1 for c in report.checks if c.status == "ok")
    print(f"  {n_ok} 项通过, {len(report.warnings)} 项警告, {len(report.failures)} 项失败")
    if report.failures:
        print()
        print("  有失败项 —— 修好之后再动手，否则会在流水线跑到一半时才炸。")
    elif report.warnings:
        print()
        print("  没有阻塞项，可以跑。警告项只影响部分功能（见上面的说明）。")
    else:
        print()
        print("  一切就绪。")


__all__ = ["Check", "Report", "run_doctor"]

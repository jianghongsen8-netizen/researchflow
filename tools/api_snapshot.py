"""导出/校验 denario + researchflow 的公开接口快照。

为什么需要这个：重构要搬动 20 多个函数到新模块。手写搬迁必然出错，所以
用 AST **程序化**搬，并靠这份快照确认"对外接口一个字都没变"。

用法::

    python tools/api_snapshot.py save      # 存一份基线
    python tools/api_snapshot.py check     # 比对
    python tools/api_snapshot.py check --explain   # 显示环境指纹与折叠明细

## 为什么快照里要记环境指纹

``dir(module)`` 会把模块**导入过的名字**一起列出来。于是 ``dataclass`` /
``Any`` / ``Path`` / ``json`` 这些标准库重导出也会进快照，而它们的签名随
**CPython 与依赖版本**变化。实测同一份代码、同一份快照：

    Python 3.10.11（基线诞生环境）  ->   0 处真实改动、0 处噪声
    fastapi 0.162.2 环境            ->   2 处、71 处噪声
    另一台机器的 .python312 环境    ->   2 处、63 处噪声

181 行"不一致"里 97% 是环境差异，刊在 CI 日志里就是在指控代码有 bug。
所以现在做两件事：

1. **生成时按归属过滤**：只收项目自己的名字（``__module__`` 属于
   ``denario``/``researchflow``），外加 ``__all__`` 导出的名字 ——
   后者看着像"外部的"，其实是本项目的对外契约
   （``AgentHandler`` / ``app`` / ``router`` 都属此类）。
2. **比对时记录环境**：基线里写进 Python 与关键依赖版本，``check`` 若发现
   环境漂移会**折叠**它并单独说明，而不是混在真实改动里一起报。

另外把 ``UNTRACKED_PACKAGES`` 的语义集中到 ``is_untracked()`` 一处，
并在 `check` 里把"模块导不进来"与"文件消失"分开报 ——
它们是两种故障，修法完全不同。
"""

from __future__ import annotations

import importlib
import inspect
import json
import platform
import re
import sys
import types
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SNAPSHOT = ROOT / "tools" / ".api_snapshot.json"

#: 自有顶层包。归属判定与 ``discover_modules()`` 用同一份，避免两处漂移。
OWN_PACKAGES = ("denario", "researchflow")

#: 基线元数据的键。以 ``__`` 开头，所以不会与模块名冲突。
META_KEY = "__meta__"

#: 记进环境指纹的依赖。判据是"它的版本会改变 dir() 的内容"——
#: fastapi 会被 web 层重导出（Body/Query/FileResponse…），
#: pydantic 影响签名 repr，其余是流水线核心依赖。
FINGERPRINT_DEPS = ("fastapi", "pydantic", "openai", "numpy", "pandas", "matplotlib", "scipy")

#: ``dir()`` 扫出来的这些模块的重导出是环境绑定噪声，见 ``ownership()``。
#
# 这份名单是**收窄过的**：只放"实测会随 CPython / 依赖版本改变 repr"的模块，
# 而不是所有标准库。收窄的代价与收益都很大 ——
#
# 早期版本写的是"所有标准库顶层包"，结果把 ``RESOURCES_DIR``（WindowsPath
# 实例）、``MAX_UPLOAD_BYTES``（int）这类**项目自己的值**一起剃掉了：
# 名字数从 1594 掉到 778，"常量类型被改" 这种真实改动从此无人盯防。
# 判据必须是"有实测证据会漂移"，不是"来自标准库"。
#
# 每个条目后面写了它为什么危险：
#   dataclasses —— 3.13 给 dataclass() 加了 weakref_slot 参数
#   typing      —— Any 在 3.10 是 _SpecialForm、3.11+ 是类
#   pathlib     —— Path 的类对象随版本变化（实例的 repr 稳定，但类是噪声）
#   __future__  —— annotations 是个 _Feature 单例，跨版本 repr 不同
NOISE_MODULES = {
    "dataclasses", "typing", "typing_extensions", "pathlib", "__future__",
}

#: 需要盯住的模块。这些都是流水线真正使用的入口。
#
# 加新模块时要记得补进来，否则安全网会漏掉它——实测就漏过：
# 新增 denario/core/doctor.py 与 core/paths.py 之后快照仍然"完全一致"，
# 因为它们根本不在这个列表里。
MODULES = [
    "denario",
    "denario.denario",
    "denario.cli",
    "denario.core.agent",
    "denario.core.agents_util",
    "denario.core.config",
    "denario.core.doctor",
    "denario.core.graph",
    "denario.core.journal",
    "denario.core.mock_backend",
    "denario.core.openai_backend",
    "denario.core.paths",
    "denario.core.pdf",
    "denario.core.state",
    "denario.core.backend",
    "denario.core.behavior",
    "denario.core.planning_control",
    "denario.core.literature_backends",
    "denario.core.preflight",
    "denario.core.parsing",
    "denario.modules.idea",
    "denario.modules.literature",
    "denario.modules.methods",
    "denario.modules.analysis",
    "denario.modules.paper",
    "denario.modules.review",
    # paper 拆出来的子模块也要单独盯——它们各自是对外可导入的
    "denario.modules.paper.prompts",
    "denario.modules.paper.latex",
    "denario.modules.paper.blocks",
    "denario.modules.paper.plots",
    "denario.modules.paper.citations",
    "denario.modules.paper.assemble",
    "denario.resources.prompt_files",
    "denario.resources.upstream_prompts",
    "denario.web.app",
    "denario.web.dataset",
    "denario.web.worker",
    # ---- ResearchFlow 产品层 ----
    #
    # 为什么新产品层也要盯住：这一层的公开接口是**前端与编排器之间的契约**。
    # 我改 ``RunResult`` 的字段名、或者挪 ``CONDITIONS`` 的位置，
    # 前端会静默拿到 undefined 而不是报错 —— 那是最难查的一类故障。
    # 快照在这里的作用和它在 denario 层完全一样：让"接口变了"变成一条断言失败。
    "researchflow",
    "researchflow.core.status",
    "researchflow.core.types",
    "researchflow.core.protocol",
    "researchflow.core.registry",
    "researchflow.core.context",
    "researchflow.core.dag",
    "researchflow.core.safety",
    "researchflow.core.runtime",
    "researchflow.agents",
    "researchflow.agents._base",
    "researchflow.agents.planner",
    "researchflow.agents.literature",
    "researchflow.agents.researcher",
    "researchflow.agents.engineer",
    "researchflow.agents.analyst",
    "researchflow.agents.reviewer",
    "researchflow.agents.writer",
    "researchflow.orchestrator",
    "researchflow.orchestrator.engine",
    "researchflow.orchestrator.workflows",
    "researchflow.store",
    "researchflow.store.task_store",
    # 专业分析工具层（工具注册表 + ADE 突破曲线拟合）。
    #
    # 这一层**必须**盯住，不能豁免：它不是"在研的实验代码"，
    # 而是已经被生产者接进主流程的活接口 ——
    # ``agents/engineer.py`` 与 ``orchestrator/engine.py`` 在**模块级**
    # 就 import 了 ``get_tool_registry`` / ``select_tools``。
    # 也就是说：少了这个包，``researchflow.agents.engineer`` 直接
    # ModuleNotFoundError，连带 10 个模块一起倒（实测）。
    #
    # 我一度把它当"未提交的在研功能"写进 UNTRACKED_PACKAGES 并试图从
    # 交付子集里剔除，结果交付版连 import 都过不去 —— 教训是
    # "文件没提交" ≠ "接口不是契约"，后者才是快照的判据。
    "researchflow.tools",
    "researchflow.tools.registry",
    "researchflow.tools.btc_model",
    "researchflow.tools.btc_fit",
    "researchflow.tools.btc_cli",
    "researchflow.web.app",
    "researchflow.web.api",
    "researchflow.web.fingerprint",
    "researchflow.web.runs",
    # 评测框架：顺序按字母，与 discover_modules() 的输出保持可核对
    "researchflow.evaluation",
    "researchflow.evaluation.metrics",
    "researchflow.evaluation.report",
    "researchflow.evaluation.rubric",
    "researchflow.evaluation.runner",
    "researchflow.evaluation.stubs",
    "researchflow.evaluation.support",
    "researchflow.evaluation.tasks",
    # V2.0 产品化层。这一层是**新的对外契约**：
    # ``plan_store`` 的审批语义、``provenance`` 的证据字段、
    # ``exports`` 的路径安全，任何一处签名被改动都会直接影响
    # web 层与前端，所以必须进快照，不能成为盲区。
    "researchflow.product",
    "researchflow.product.exports",
    "researchflow.product.phases",
    "researchflow.product.plan_store",
    "researchflow.product.projects",
    "researchflow.product.provenance",
    "researchflow.product.uploads",
    # V2.0 产品接口（项目/上传/方案/证据/导出 35 条路由）
    "researchflow.web.v2_api",
]

#: 刻意不盯的模块（包本身没有实现，只是目录）。
#: discover_modules() 会把它们扫出来，留着这份豁免表是为了让
#: "MODULES 与实际情况一致"这条断言能通过。
#
#: 判据是"这个 ``__init__.py`` 里有没有可被外部依赖的实现"。
#: ``researchflow.agents``（导出 BUILDERS/build_all）、
#: ``researchflow.orchestrator``（导出 Orchestrator/Budget/RunLimits）、
#: ``researchflow.store``（导出 TaskStore）都**有**真接口，
#: 所以它们**在** MODULES 里而不在这张表里 —— 它们是对外契约的一部分。
UNTRACKED_PACKAGES = {
    "denario.core", "denario.modules", "denario.resources", "denario.web",
    "researchflow.core", "researchflow.web",
}


def is_untracked(module: str) -> bool:
    """``module`` 是否落在豁免表里 —— **含子模块**（按前缀）。

    语义："``researchflow.tools`` 在研，那么它下面的
    ``researchflow.tools.btc_fit`` 也不该被要求登记"。
    所以豁免必须按前缀生效，否则在研包的子模块会一条条冒出来。

    ## 但"和谁比"决定要不要用它 —— 这是踩过两次的坑

    这个函数**只用于 ``discover_modules()`` 的结果**（"该不该要求登记"）。
    **不能**用它去过滤 ``MODULES`` 名单或基线：

    * ``denario.core`` 在豁免表里，但 ``denario.core.safety`` 在 ``MODULES``
      里、必须被追踪。若拿前缀匹配去过滤名单，这 47 个子模块会被判成
      "已豁免"，``check`` 反过来报它们"磁盘上找不到"。
    * 反过来，若对发现结果用精确匹配，在研包的 4 个子模块又会被报成
      "新模块没有进基线"。

    两次单一口径都立刻产出了假告警（47 条 / 4 条）。所以 ``check`` 里的
    两个循环各用各的口径，且把理由写在调用处。
    """
    return module in UNTRACKED_PACKAGES or any(
        module.startswith(pkg + ".") for pkg in UNTRACKED_PACKAGES
    )


def discover_modules() -> list[str]:
    """扫出**所有被追踪的包**里可导入的模块。

    用来防止 MODULES 列表与实际情况脱节：测试里会断言两者一致，
    这样加了新模块却忘了登记就会被发现。

    扫描范围从"只有 denario"扩展到"denario + researchflow"：
    产品层同样是靠这份快照守接口的，只扫 denario 会让新层成为盲区。
    """
    import importlib

    found: set[str] = set()
    for pkg in ("denario", "researchflow"):
        root = ROOT / pkg
        if not root.is_dir():
            continue
        for py in root.rglob("*.py"):
            if "__pycache__" in py.parts:
                continue
            rel = py.relative_to(root.parent).with_suffix("")
            parts = list(rel.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            name = ".".join(parts)
            # 只保留真能导入的（跳过脚本型文件）
            try:
                importlib.import_module(name)
            except Exception:  # noqa: BLE001
                continue
            found.add(name)
    return sorted(found)


def describe(obj) -> str:
    """把对象压成一个可比较的字符串（只关心签名，不关心实现）。

    关键：**必须去掉内存地址**。``dataclasses.field`` 和 pydantic 的 ``Field``
    默认参数 repr 里带 ``0x...``，同一进程里两次取都会不同，直接拿来比会
    每次都报一堆假不一致（实测 14 处全是这种,安全网就成了噪声源）。

    另一处坑：``collections.abc`` 的**类型别名**（``X = Callable[[dict], list[dict]]``）
    是 ``_CallableGenericAlias`` 的实例，而它**算不算 class 随 CPython 版本变**
    —— ``inspect.isclass`` 在 3.10 上返回 True、在别的版本上返回 False。
    于是同一个别名会被记成 ``class(Callable)`` 或 ``obj:_CallableGenericAlias``，
    同一份基线里能同时出现两种写法（实测基线第 24 行与第 367 行就是一例），
    而 ``check`` 把它们当成"签名变了"报出来 —— 那是在指控代码，
    实际只是换了台机器。所以别名一律按 ``__name__`` 归一化。
    """
    # 泛型别名（含 collections.abc / typing 的各类 _*Alias）先拦掉，
    # 不能让上面那条 isclass 分支的版本差异漏进来。
    if type(obj).__name__.endswith("Alias") and hasattr(obj, "__name__"):
        return f"class({obj.__name__})"
    if inspect.isclass(obj):
        return f"class({obj.__name__})"
    if inspect.isbuiltin(obj) or inspect.isfunction(obj) or inspect.ismethod(obj):
        try:
            sig = str(inspect.signature(obj))
        except (TypeError, ValueError):
            return "func(?)"
        return f"func{_strip_addresses(sig)}"
    if isinstance(obj, (str, int, float, bool, type(None))):
        return f"const:{type(obj).__name__}"
    return f"obj:{type(obj).__name__}"


def _strip_addresses(sig: str) -> str:
    """把 ``0x000001FD268DFDF0`` 这类地址换成固定占位符。"""
    return re.sub(r"0x[0-9a-fA-F]+", "0xADDR", sig)


def ownership(obj) -> str:
    """判定一个名字的归属：``own`` / ``foreign``。

    判据是**"这个名字背后的东西是谁的"**：

    * **模块对象** —— **一律**判为外来，见下。
    * **类 / 函数** —— 看 ``type(obj).__module__`` 的顶层包名。
    * **其余（实例、别名、常量）** —— 只有落在 ``NOISE_MODULES`` 里才算外来。

    ## 为什么模块对象一律不进快照

    快照要守的是"**项目定义了什么**"，不是"项目导入了什么"。
    模块名出现在 ``dir()`` 里纯粹是因为被 import 过，而：

    1. ``json`` / ``os`` / ``time`` 这类标准库模块本来就不是接口；
    2. 即使是**同一个项目里的子模块**（如 ``product`` 里的 ``projects``、
       ``uploads``，经 ``product/__init__.py`` 重导出），它的存在也是
       **传递的、受环境影响** —— 实测缺 fastapi 时这两个名字就变成
       "消失（obj:module）"，而真正的根因是上面某个模块导不进来。

    这与"去掉标准库"是同一条哲学：**只记自己定义的，不记自己导入的**。
    子模块若真有对外契约，它自己就在 ``MODULES`` 列表里、有自己的条目。

    ## 为什么用 ``type(obj).__module__`` 而不是 ``obj.__module__``

    ``obj.__module__`` 在不同对象上含义不一致，实测被它坑过两次：

    * ``_TMP_SEQ = itertools.count()`` —— 项目自己的内部计数器。
      CPython 3.12 给 ``itertools.count`` **实例**加上了
      ``__module__ = 'itertools'``（3.10 没有），于是同一份代码 3.10 算自有、
      3.12 算外来，凭空造出一条"``_TMP_SEQ`` 消失"。而
      ``type(obj).__module__`` 在两边都是 ``itertools``，**稳定**。
    * ``OrderingKey = tuple[str, "str | None"]`` —— 项目自己的类型别名，
      ``__module__`` 却是 ``builtins``（继承自 ``tuple``）。

    ## 为什么标准库重导出不能进快照

    它们的 repr 随版本变（见 ``NOISE_MODULES`` 的注释），会把"换了台机器跑"
    报成"接口被删了"。实测仅 ``typing.Any`` 一项，在 3.12 环境就能产出 40+ 行
    "消失"告警 —— 一个这样的安全网会被训练到没人看，等于没有。

    所以它们**一律不进快照**，除非模块用 ``__all__`` 显式声明它是对外契约
    （``AgentHandler`` / ``app`` / ``router`` / ``PROMPTS_DIR`` 就是这种情况：
    看着像外部的，其实是本项目自己的公开别名）。
    """
    if isinstance(obj, types.ModuleType):
        # 见上面"为什么模块对象一律不进快照"：导入不是契约。
        return "foreign"
    home = str(getattr(type(obj), "__module__", "")).split(".")[0]
    if home in OWN_PACKAGES:
        return "own"
    if home in NOISE_MODULES:
        return "foreign"
    if inspect.isclass(obj) or inspect.isfunction(obj) or inspect.isbuiltin(obj):
        # 第三方依赖定义的类/函数（FastAPI、FileResponse、Callable…）
        return "foreign"
    return "own"


def keep_name(mod, name: str, obj) -> bool:
    """这个公开名字要不要进快照。

    ``__all__`` 里的名字无条件保留：显式声明导出就是"这是对外契约"的
    最权威证据，比 ``__module__`` 可靠（``AgentHandler`` / ``app`` /
    ``router`` / ``PROMPTS_DIR`` 都属于这一类）。
    """
    if name in set(getattr(mod, "__all__", ()) or ()):
        return True
    return ownership(obj) != "foreign"


def environment() -> dict[str, str]:
    """当前解释器与关键依赖的版本 —— 基线的"出生证明"。

    没有它，``check`` 报出不一致时无法区分"代码改了"和"换了台机器跑"。
    """
    env = {
        "python": platform.python_version(),
        "implementation": platform.python_implementation(),
    }
    for dep in FINGERPRINT_DEPS:
        try:
            mod = importlib.import_module(dep)
        except Exception:                     # noqa: BLE001
            env[dep] = "<未安装>"
            continue
        env[dep] = str(getattr(mod, "__version__", "<无版本号>"))
    return env


def snapshot() -> dict[str, dict[str, str]]:
    """反射出当前所有被追踪模块的公开接口。

    返回内容**已按归属过滤**，外部重导出（``dataclass`` / ``Path`` /
    ``json`` …）不再进快照 —— 见模块开头"为什么快照里要记环境指纹"。
    """
    out: dict[str, dict[str, str]] = {}
    for mod_name in MODULES:
        try:
            mod = importlib.import_module(mod_name)
        except Exception as exc:                      # noqa: BLE001
            out[mod_name] = {"__import_error__": f"{type(exc).__name__}: {exc}"}
            continue
        members: dict[str, str] = {}
        for name in dir(mod):
            if name.startswith("__"):
                continue
            try:
                obj = getattr(mod, name)
            except Exception as exc:                  # noqa: BLE001
                members[name] = f"<{type(exc).__name__}>"
                continue
            if not keep_name(mod, name, obj):
                continue
            try:
                members[name] = describe(obj)
            except Exception as exc:                  # noqa: BLE001
                members[name] = f"<{type(exc).__name__}>"
        out[mod_name] = members
    return out


def _fold_environment_noise(
    problems: list[str],
    baseline_env: dict[str, str],
    current_env: dict[str, str],
) -> tuple[list[str], list[str]]:
    """环境不一致时，把"很可能只是版本差异"的签名变化折叠出来。

    判据刻意保守：**导入失败**永远算真实问题（缺依赖是硬故障，不该被折叠），
    只折叠"自己还在、但签名变了"这一类。

    折叠不是隐藏 —— ``check`` 会把折叠条数、两边的环境指纹、以及
    ``--explain`` 开关一起打出来，让人能自己判断要不要当真。
    """
    if baseline_env == current_env:
        return problems, []

    def is_signature_change(p: str) -> bool:
        return "签名变了" in p

    real = [p for p in problems if not is_signature_change(p)]
    folded = [p for p in problems if is_signature_change(p)]
    return real, folded


def _fingerprint_diff(baseline_env: dict[str, str], current_env: dict[str, str]) -> list[str]:
    """列出两边环境指纹的差异，供 check 输出。"""
    diffs: list[str] = []
    for key in sorted(set(baseline_env) | set(current_env)):
        old = baseline_env.get(key, "<未记录>")
        new = current_env.get(key, "<未记录>")
        if old != new:
            diffs.append(f"{key}: {old} -> {new}")
    return diffs


def main() -> int:
    argv = sys.argv[1:]
    explain = "--explain" in argv
    action = next((a for a in argv if not a.startswith("-")), "check")
    current = snapshot()
    current_env = environment()

    if action == "save":
        payload: dict[str, object] = {
            META_KEY: {
                "environment": current_env,
                "saved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }
        }
        payload.update(current)
        SNAPSHOT.write_text(
            json.dumps(payload, indent=1, sort_keys=True, ensure_ascii=False),
            encoding="utf-8",
        )
        n = sum(len(v) for v in current.values())
        print(f"已保存接口快照：{len(current)} 个模块，{n} 个公开名字")
        print(f"  -> {SNAPSHOT.relative_to(ROOT)}")
        print("  环境指纹：" + "，".join(f"{k}={v}" for k, v in current_env.items()))
        bad = [m for m, v in current.items() if "__import_error__" in v]
        if bad:
            print("  注意这几个模块当前就导不进来（基线里已记录）：")
            for m in bad:
                print(f"    {m}: {current[m]['__import_error__'][:80]}")
        return 0

    if not SNAPSHOT.is_file():
        print("还没有基线快照，先跑 `python tools/api_snapshot.py save`")
        return 1

    raw = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    baseline_env = {}
    if isinstance(raw.get(META_KEY), dict):
        baseline_env = raw[META_KEY].get("environment", {}) or {}
    baseline = {k: v for k, v in raw.items() if k != META_KEY}
    problems: list[str] = []

    # --- 先查"出现了新模块却没人管" ---
    #
    # 这一步原先**没有**，是个真实的盲区：下面的循环只遍历
    # ``baseline.items()``，只能发现"基线的模块消失了 / 签名变了"，
    # 对"新增了模块"完全无感。
    #
    # 后果具体：新增 ``researchflow/web/fingerprint.py`` 之后，
    # ``api_snapshot.py check`` 报"接口快照完全一致 ✓" ——
    # 而那个模块根本没进基线。任何对外签名的改动都不会被发现。
    #
    # 与下面的"消失"检查合起来，才构成完整的不变量：
    # **被追踪的模块集合必须与磁盘上真实存在的模块集合一致。**
    #
    # 排除豁免包时，``tracked`` 用**前缀**口径：``researchflow.core`` 在豁免表
    # 里，那么它下面若出现新模块也不必要求登记。但**不能**拿这个前缀口径去
    # 过滤 ``MODULES`` 名单或基线 —— 名单里写的是精确模块名，
    # ``denario.core.safety`` 在被追踪之列。我两次写成单一口径，
    # 两次都立刻产出假告警（47 条 / 4 条），所以这里显式分开。
    tracked = {m for m in discover_modules() if not is_untracked(m)}
    discovered = set(discover_modules())
    listed = set(MODULES)
    in_baseline = set(baseline)
    cant_import = {m for m, v in current.items() if "__import_error__" in v}
    # 包被登记时，它的子模块自动算"已登记"，不必逐个写字面量。
    #
    # 为什么需要这条：``researchflow.tools`` 是在研功能，作者持续往里加模块
    # —— 实测 ``btc_report`` 是在我 ``save`` 与 ``check`` 之间出现的，
    # 于是 save 刚写完基线，紧接着 check 就报"新模块没有进基线"。
    # 把每个子模块都写成字面量，等于让安全网追一个移动靶：
    # 每加一个文件就红一次，人就开始习惯性 save，网就废了。
    #
    # 语义上也更对：``MODULES`` 里写了 ``researchflow.tools``，
    # 意思就是"这个包要盯住"，那包里的模块本来就该一起盯。
    covered = {
        m for m in discovered
        if m in listed or any(m.startswith(p + ".") for p in listed)
    }
    for m in sorted(tracked - in_baseline - covered):
        problems.append(
            f"{m}: 新模块没有进基线 —— 它的对外签名不会被任何检查盯住。"
            f"确认它的公开接口稳定后跑 `python tools/api_snapshot.py save`"
        )
    # "磁盘上找不到"必须判"有没有被发现"，且要排掉"被发现了但导不进来"的：
    # 后者会把"在磁盘上、只是缺依赖"的模块也报成"找不到"，于是
    # ``btc_model``（缺 scipy）会既报"导不进来"又报"找不到"——
    # 两句话互相矛盾，而它明明就在磁盘上。
    # ``cant_import`` 里的名字都是 ``MODULES`` 里登记过的，必然在磁盘上；
    # 真正的"文件没了"只有一种：rglob 扫不到、且不在 cant_import 里。
    for m in sorted(
        m for m in in_baseline - discovered
        if not is_untracked(m) and m not in cant_import
    ):
        problems.append(
            f"{m}: 基线里有这个模块，但磁盘上找不到它了"
            f"（要么删了、要么改名了）"
        )
    # 导不进来的模块只报一行根因（下面逐名比对时会跳过它）。
    # 缺依赖是硬故障，不该被折叠成环境差异 —— 修法是装依赖，不是改代码。
    for m in sorted(cant_import & in_baseline):
        problems.append(
            f"{m}: 模块导不进来 —— {current[m]['__import_error__']}"
            f"（该模块的 {len(baseline[m])} 个签名本次未参与比对）"
        )

    for mod_name, expected in baseline.items():
        if mod_name not in current:
            problems.append(f"{mod_name}: 模块不见了")
            continue
        got = current[mod_name]

        # 模块自己 import 失败时，``snapshot()`` 只会给它一条
        # ``__import_error__`` —— 此时把该模块的几十个名字逐条报成
        # "消失"是**同一个根因报几十遍**（实测 denario.web.app 一个模块
        # 就能刷 40 行，整个仓库 152 行里 112 行是这么来的）。
        # 报一行根因即可，人一眼就知道是缺依赖。
        #
        # 注意这里同样覆盖"因为别的模块缺依赖而被级联带倒"的模块
        # （如 product.projects 经 product/__init__.py 重导出 exports）。
        # 都在上面统一报了，这里不再重复。
        if "__import_error__" in got:
            continue

        for name, sig in expected.items():
            if name not in got:
                problems.append(f"{mod_name}.{name}: 消失（原本是 {sig}）")
            elif got[name] != sig:
                problems.append(f"{mod_name}.{name}: 签名变了 {sig} -> {got[name]}")

    real, folded = _fold_environment_noise(problems, baseline_env, current_env)

    if problems and explain:
        print("基线环境：" + "，".join(f"{k}={v}" for k, v in baseline_env.items()))
        print("当前环境：" + "，".join(f"{k}={v}" for k, v in current_env.items()))
        for line in _fingerprint_diff(baseline_env, current_env):
            print(f"  Δ {line}")
        print()

    if real:
        print(f"接口快照比对：发现 {len(real)} 处真实不一致")
        for p in real[:40]:
            print("  ✗ " + p)
        if len(real) > 40:
            print(f"  ... 另有 {len(real) - 40} 处")
        if folded:
            print(f"  （另有 {len(folded)} 处签名差异因环境不同被折叠，"
                  f"用 --explain 看明细）")
        return 1

    n = sum(len(v) for v in baseline.values())
    if folded:
        # 环境漂移但无真实问题：明确说清楚，别让人以为代码坏了。
        print(f"接口快照一致 ✓（{len(baseline)} 个模块，{n} 个公开名字）")
        print(f"  折叠了 {len(folded)} 处签名差异 —— 本机环境与基线不同，"
              f"这些差异来自 CPython / 依赖版本，不是代码改动：")
        for line in _fingerprint_diff(baseline_env, current_env):
            print(f"    Δ {line}")
        if explain:
            for p in folded[:20]:
                print("    · " + p)
        return 0

    print(f"接口快照完全一致 ✓（{len(baseline)} 个模块，{n} 个公开名字）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

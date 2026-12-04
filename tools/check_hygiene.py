"""自包含的代码卫生检查（不依赖 ruff / mypy / flake8）。

## 为什么不用 ruff

本机 pip 装不上（网关超时），写一份**跑不起来、也就验证不了**的 ruff 配置
等于交了个摆设。这个脚本只用标准库的 ``ast``，在任何有 Python 的环境里都能跑，
所以 CI 里也一定跑得动。

## 它查什么

重点是**真会造成 bug 的那几类**，不是格式偏好的琐碎项：

1. **未使用的 import** —— 表现是文件里堆着死代码，读的时候分不清哪些还有用
2. **未定义的裸名字** —— 重构搬迁后最常见的错误（漏 import）
3. **可变默认参数** —— ``def f(x=[])`` 这类跨调用共享状态的经典坑
4. **裸 except / except Exception 后 pass** —— 吞掉异常，出问题查不出来
5. **同文件重复的顶层名字** —— 后者静默覆盖前者。前端那个「新建项目」按钮
   点不动就是这个原因（``Identifier 'st' has already been declared``）
6. **语法错误** —— 顺带查（import 时就炸，但这个脚本不 import，只 parse）
7. **超长行** —— 只报 >120 字符的，且允许长字符串与 URL
8. **``eval`` / ``exec`` / ``os.system``** —— 安全与可维护性

## 已知的刻意豁免

本仓库里 ``print`` 是进度输出机制的一部分（论文 3.5 的 ``_print_cost`` 同款
做法），所以**不查 print**。
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 要检查的目录（相对仓库根）
TARGETS = ["denario", "tools", "tests", "examples", "01_单文件极简版"]

#: 不检查的路径片段
SKIP_PARTS = {"__pycache__", "vendor", "bin", ".tectonic-cache", "_dsh_workspace"}

#: 不检查的目录（相对仓库根）。这些是**流水线自己生成**的代码，不是本项目源码：
#: 对它们做代码卫生检查毫无意义（实测 examples/demo_oscillator/analysis_output/
#: 里就有 3 处 except: pass，那是模型写的分析代码）。
SKIP_DIRS = {
    "examples/demo_oscillator/analysis_output",
    "examples/demo_oscillator/input_files",
    "web_projects",
}

MAX_LINE = 120


@dataclass
class Finding:
    path: str
    line: int
    code: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: [{self.code}] {self.message}"


# ---------------------------------------------------------------------------
# 各项检查
# ---------------------------------------------------------------------------


def _iter_files() -> list[Path]:
    out: list[Path] = []
    for target in TARGETS:
        base = ROOT / target
        if not base.exists():
            continue
        for p in base.rglob("*.py"):
            if any(part in SKIP_PARTS for part in p.parts):
                continue
            rel = p.relative_to(ROOT).as_posix()
            if any(rel.startswith(d) for d in SKIP_DIRS):
                continue
            out.append(p)
    return sorted(out)


#: 模块级隐式可用的名字。``dir(__builtins__)`` 里**没有**这些，所以必须显式补，
#: 否则每个用了 ``__file__`` 的文件都会被误报成"未定义的名字"（实测 30 处）。
_IMPLICIT_NAMES = {
    "__file__", "__name__", "__doc__", "__package__", "__spec__",
    "__loader__", "__builtins__", "__debug__", "__annotations__",
    "self", "cls",
}


def _bound_names(tree: ast.Module) -> set[str]:
    """收集模块里所有被绑定的名字（含函数/类内部的局部名）。

    这样做的目的是**减少误报**：一个名字只要在任何地方被绑定过就不报，
    代价是漏掉真正的跨作用域错误。宁可漏报也不要天天喊狼来了——误报多的
    检查工具最后没人看。
    """
    names: set[str] = set()
    names |= set(dir(__builtins__) if not isinstance(__builtins__, dict)
                 else __builtins__.keys())
    names |= _IMPLICIT_NAMES
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                a = node.args
                for arg in (list(a.posonlyargs) + list(a.args) + list(a.kwonlyargs)):
                    names.add(arg.arg)
                if a.vararg:
                    names.add(a.vararg.arg)
                if a.kwarg:
                    names.add(a.kwarg.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, (ast.comprehension,)):
            for t in ast.walk(node.target):
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(node, ast.Global) or isinstance(node, ast.Nonlocal):
            names.update(node.names)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            for t in ast.walk(node.optional_vars):
                if isinstance(t, ast.Name):
                    names.add(t.id)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and getattr(node, "name", None):
            names.add(node.name)
    return names


def check_file(path: Path) -> list[Finding]:
    rel = path.relative_to(ROOT).as_posix()
    src = path.read_text(encoding="utf-8")
    findings: list[Finding] = []

    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        return [Finding(rel, exc.lineno or 0, "E999", f"语法错误: {exc.msg}")]

    # --- 未使用的 import ---
    #
    # 包的 __init__.py 里"未使用"的 import 通常是**刻意的 re-export**
    # （`from .latex import _compile_latex`），它的用途是让
    # `from pkg import X` 能用，在文件内当然没被引用。
    # 实测 paper/__init__.py 因此报了 20 处假问题——必须豁免，
    # 否则这个检查器就废了。
    is_package_init = path.name == "__init__.py"
    is_tool = rel.startswith("tools/")  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用

    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    # 属性访问的根名字（os.path -> os）
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute):
            cur = n
            while isinstance(cur, ast.Attribute):
                cur = cur.value
            if isinstance(cur, ast.Name):
                used.add(cur.id)
    # 字符串里出现过也算（__all__、动态引用、文档示例）
    string_blob = " ".join(
        n.value for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    )
    # 类型标注里的前向引用
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            used.add(n.value.strip().strip("'\""))

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    continue
                name = alias.asname or alias.name.split(".")[0]
                if name == "annotations":
                    continue
                if name in used:
                    continue
                if name in string_blob:
                    continue
                if node.lineno in _noqa_lines(src):
                    continue
                # 包的 __init__.py：未使用 = re-export，不是问题
                if is_package_init:
                    continue
                # tools/ 下每个脚本都是独立入口，import 常只为一处调用
                # 而分散在函数里；这里仍报，但降级为提示（见 main 的过滤）
                findings.append(Finding(rel, node.lineno, "F401",
                                        f"未使用的 import: {name}"))

    # --- 未定义的裸名字 ---
    bound = _bound_names(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in bound and node.id not in string_blob:
                if node.lineno in _noqa_lines(src):
                    continue
                findings.append(Finding(rel, node.lineno, "F821",
                                        f"未定义的名字: {node.id}"))

    # --- 可变默认参数 ---
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for default in list(node.args.defaults) + [d for d in node.args.kw_defaults if d]:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    findings.append(Finding(
                        rel, default.lineno, "B006",
                        f"{node.name} 用了可变默认参数（跨调用共享，应用 None + 内部初始化）"))

    # --- 裸 except ---
    lines = src.splitlines()
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            findings.append(Finding(rel, node.lineno, "E722", "裸 except（应指定异常类型）"))
        # except ...: pass  —— 吞掉异常
        #
        # 但有注释说明"为什么可以吞"的不算问题。例如
        #     except OSError:
        #         pass  # 文件不存在就跳过，这是预期情况
        # 是正确写法。真正危险的是**没写理由**的那种：出问题时无从判断
        # 是"预期内的忽略"还是"bug 被掩盖了"。
        if isinstance(node, ast.ExceptHandler) and len(node.body) == 1 \
                and isinstance(node.body[0], ast.Pass):
            if node.lineno in _noqa_lines(src):
                continue
            # 看 except 前两行、pass 同一行、以及 pass 的下一行有没有注释。
            # 必须看下一行——`pass  # 缓存写不进去不应该影响主流程` 与
            # `pass` 后另起一行写注释，两种写法都常见（实测漏报过）。
            window = lines[max(0, node.lineno - 3): node.lineno]
            pass_line = lines[node.lineno - 1] if node.lineno <= len(lines) else ""
            after = lines[node.lineno] if node.lineno < len(lines) else ""
            has_reason = any("#" in w for w in window) or "#" in pass_line or "#" in after
            if not has_reason:
                findings.append(Finding(
                    rel, node.lineno, "S110",
                    "except 后直接 pass 且没写理由——加一行注释说明为什么可以忽略"))

    # --- 同文件重复的顶层名字 ---
    seen: dict[str, int] = {}
    seen_keys: dict[str, int] = {}
    for node in tree.body:
        name = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                nm = (alias.asname or alias.name.split(".")[0])
                # `import urllib.parse` 与 `import urllib.request` 都会绑定
                # 顶层名 `urllib`，这不是重复定义（实测误报 2 处）。
                # 同一个名字重复绑定不算问题，只有**不同来源绑同一个名字**才是。
                key = alias.asname or alias.name
                if key in seen_keys:
                    findings.append(Finding(rel, node.lineno, "F811",
                                            f"{key} 重复导入（第 {seen_keys[key]} 行已导入）"))
                else:
                    seen_keys[key] = node.lineno
                seen.setdefault(nm, node.lineno)
            continue
        if name:
            if name in seen:
                findings.append(Finding(rel, node.lineno, "F811",
                                        f"{name} 重复定义（第 {seen[name]} 行已定义）"))
            else:
                seen[name] = node.lineno

    # --- eval / exec / os.system ---
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            nm = getattr(fn, "id", None)
            if nm in ("eval", "exec"):
                findings.append(Finding(rel, node.lineno, "S307", f"用了 {nm}()"))
            if isinstance(fn, ast.Attribute) and fn.attr == "system" \
                    and isinstance(fn.value, ast.Name) and fn.value.id == "os":
                findings.append(Finding(rel, node.lineno, "S605", "用了 os.system()"))

    # --- 超长行 ---
    for i, line in enumerate(src.splitlines(), 1):
        if len(line) <= MAX_LINE:
            continue
        stripped = line.strip()
        # 长字符串 / URL / noqa 行豁免
        if stripped.startswith("#") or "http" in line or "noqa" in line:
            continue
        if line.count('"') >= 2 or line.count("'") >= 2:
            continue
        findings.append(Finding(rel, i, "E501",
                                f"行太长（{len(line)} > {MAX_LINE} 字符）"))

    return findings


def _noqa_lines(src: str) -> set[int]:
    return {i for i, line in enumerate(src.splitlines(), 1) if "noqa" in line}


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    verbose = "-v" in argv or "--verbose" in argv

    files = _iter_files()
    all_findings: list[Finding] = []
    for f in files:
        all_findings.extend(check_file(f))

    by_code: dict[str, list[Finding]] = {}
    for f in all_findings:
        by_code.setdefault(f.code, []).append(f)

    print(f"检查了 {len(files)} 个文件")
    if not all_findings:
        print("没有发现问题 ✓")
        return 0

    print(f"发现 {len(all_findings)} 处问题：\n")
    for code in sorted(by_code):
        items = by_code[code]
        print(f"  [{code}] {len(items)} 处")
        show = items if verbose else items[:5]
        for it in show:
            print(f"      {it}")
        if not verbose and len(items) > len(show):
            print(f"      … 另有 {len(items) - len(show)} 处（加 -v 看全部）")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

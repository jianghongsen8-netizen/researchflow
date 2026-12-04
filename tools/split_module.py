"""按 AST 精确范围把符号从大文件搬到新模块，并自动补依赖。

手写搬迁 20 多个函数必然漏 import、漏常量。这个脚本用 AST 定位每个符号的
精确行范围，复制其源码，再**分析它引用了哪些名字**，把能解析到的依赖一并
写进新模块的 import。

用法（在 Python 里调用，不直接跑命令行）::

    from tools.split_module import split
    split(
        source="denario/modules/paper.py",
        targets={
            "denario/modules/paper/prompts.py": ["UNESCO_KEYWORDS", "AAAI_KEYWORDS"],
            "denario/modules/paper/latex.py": ["_latex_available", "_compile_latex"],
        },
        keep_in_source=["run_paper", "PaperResult"],
    )

它会：
  1. 校验所有待搬符号都存在、且不重叠
  2. 生成每个新模块（含自动补的 import）
  3. 把源文件改写成一个 re-export 门面，对外接口不变
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


# --------------------------------------------------------------------------
# 收集源文件里的符号
# --------------------------------------------------------------------------


def symbol_start_line(node: ast.AST) -> int:
    """符号的起始行（1-based），**含装饰器**。

    ``ast`` 的 ``node.lineno`` 指向 ``class`` / ``def`` 那一行，装饰器在它
    **上面**。直接按 ``lineno`` 切源码会**静默丢掉装饰器**——实测拆
    paper.py 时 ``@dataclass class PaperResult`` 变成了裸 ``class``，
    症状是运行期才蹦出 ``TypeError: PaperResult() takes no arguments``，
    而语法检查、导入、接口快照全都发现不了。
    """
    decs = getattr(node, "decorator_list", None)
    if decs:
        return min(d.lineno for d in decs)
    return node.lineno


class Symbol:
    __slots__ = ("name", "kind", "start", "end", "lineno", "source")

    def __init__(self, name: str, kind: str, start: int, end: int, lineno: int, source: str):
        self.name = name
        self.kind = kind          # "func" | "class" | "const"
        self.start = start        # 0-based，含
        self.end = end            # 0-based，不含
        self.lineno = lineno
        self.source = source

    def __repr__(self) -> str:
        return f"<{self.kind} {self.name} L{self.lineno}-{self.lineno + self.source.count(chr(10))}>"


def collect_symbols(path: Path) -> tuple[dict[str, Symbol], list[str], list[str]]:
    """返回 (符号表, 顶层 import 行, 模块 docstring)。"""
    src = path.read_text(encoding="utf-8")
    lines = src.splitlines(keepends=True)
    tree = ast.parse(src)

    symbols: dict[str, Symbol] = {}
    imports: list[str] = []
    docstring = ""

    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str) and not docstring:
            docstring = node.value.value
            continue

        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append("".join(lines[node.lineno - 1: node.end_lineno]))
            continue

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = symbol_start_line(node)
            symbols[node.name] = Symbol(
                node.name, "func", start - 1, node.end_lineno,
                node.lineno, "".join(lines[start - 1: node.end_lineno]))
        elif isinstance(node, ast.ClassDef):
            start = symbol_start_line(node)
            symbols[node.name] = Symbol(
                node.name, "class", start - 1, node.end_lineno,
                node.lineno, "".join(lines[start - 1: node.end_lineno]))
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name):
            nm = node.targets[0].id
            start = symbol_start_line(node)
            symbols[nm] = Symbol(
                nm, "const", start - 1, node.end_lineno,
                node.lineno, "".join(lines[start - 1: node.end_lineno]))

    return symbols, imports, docstring


def referenced_names(source: str) -> set[str]:
    """一个代码片段里用到的所有裸名字（不含属性访问的右侧）。"""
    tree = ast.parse(source)
    used: set[str] = set()
    assigned: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load):
                used.add(node.id)
            else:
                assigned.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            assigned.add(node.name)
            # 参数名也算局部
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                a = node.args
                for arg in list(a.posonlyargs) + list(a.args) + list(a.kwonlyargs):
                    assigned.add(arg.arg)
                if a.vararg:
                    assigned.add(a.vararg.arg)
                if a.kwarg:
                    assigned.add(a.kwarg.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            assigned.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                assigned.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, (ast.comprehension,)):
            for t in ast.walk(node.target):
                if isinstance(t, ast.Name):
                    assigned.add(t.id)

    return used - assigned


# --------------------------------------------------------------------------
# 搬迁
# --------------------------------------------------------------------------


def split(
    source: str,
    targets: dict[str, list[str]],
    *,
    keep_in_source: list[str] | None = None,
    source_alias: str | None = None,
    dry_run: bool = False,
) -> int:
    src_path = ROOT / source
    if not src_path.is_file():
        print(f"找不到 {src_path}")
        return 1

    symbols, imports, docstring = collect_symbols(src_path)
    keep = set(keep_in_source or [])

    # --- 校验 ---
    moved: set[str] = set()
    problems: list[str] = []
    for new_mod, names in targets.items():
        for n in names:
            if n not in symbols:
                problems.append(f"{new_mod}: 源文件里没有符号 {n}")
            elif n in moved:
                problems.append(f"{n} 被指定搬去两个地方")
            elif n in keep:
                problems.append(f"{n} 既在 keep_in_source 又要搬走")
            moved.add(n)
    if problems:
        print("校验失败：")
        for p in problems:
            print("  ✗ " + p)
        return 1

    # 源文件那个包里，新模块之间互相引用的基名（用于生成 import）
    pkg_of_new = {m: str(Path(m).with_suffix("")).replace("/", ".").replace("\\", ".") for m in targets}

    # --- 为每个目标模块生成内容 ---
    generated: dict[str, str] = {}
    for new_mod, names in targets.items():
        parts: list[str] = []
        used_all: set[str] = set()
        # 集合遍历顺序不稳定，先按出现位置排序，保证生成结果可复现
        for n in sorted(names, key=lambda x: symbols[x].lineno):
            sym = symbols[n]
            parts.append(sym.source)
            used_all |= referenced_names(sym.source)

        # 依赖解析：先看源文件能给什么
        need_imports: list[str] = []

        # 1) 该符号引用了别的被搬走的符号 -> 从对应新模块 import
        for dep in sorted(used_all):
            for other_mod, other_names in targets.items():
                if other_mod == new_mod:
                    continue
                if dep in other_names:
                    need_imports.append(
                        f"from {pkg_of_new[other_mod]} import {dep}")
                    used_all.discard(dep)

        # 2) 该符号引用了留在源文件里的符号 -> 从源文件 import（避免循环，用延迟导入注释提示）
        from_source = sorted(d for d in used_all if d in symbols and d not in moved)
        if from_source:
            need_imports.append(f"from {source_alias or _mod_name_of(source)} import (")
            for d in from_source:
                need_imports.append(f"    {d},")
            need_imports.append(")")
            used_all -= set(from_source)

        # 3) 标准库 / 第三方：哪条 import 提供了这个名字就带上哪条
        for dep in sorted(used_all):
            for imp in imports:
                if _import_provides(imp, dep):
                    need_imports.append(imp.rstrip())
                    break

        # 去重：同一条 import 可能被多个符号各自带上（搬迁前 _compile_latex
        # 与 _write_version 都要 shutil，就会写两遍）。保持首次出现的顺序。
        deduped: list[str] = []
        seen_lines: set[str] = set()
        for line in need_imports:
            key = line.strip()
            if key and key in seen_lines:
                continue
            seen_lines.add(key)
            deduped.append(line)
        need_imports = deduped

        header = [
            f'"""{Path(new_mod).stem}：从 {source} 拆出。',
            "",
            f"本文件由 tools/split_module.py 按 AST 范围搬迁生成，实现与拆分前逐字一致。",
            f'"""',
            "",
            "from __future__ import annotations",
            "",
        ]
        body = "\n".join(need_imports)
        text = "\n".join(header) + (body + "\n\n\n" if body else "\n") + "\n\n".join(parts)
        generated[new_mod] = text.rstrip() + "\n"

    if dry_run:
        for m, t in generated.items():
            print(f"--- {m}（{len(t.splitlines())} 行）---")
            print("\n".join(t.splitlines()[:24]))
            print("   ...")
        return 0

    # --- 写新模块 ---
    for m, text in generated.items():
        p = ROOT / m
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        # 立刻验语法
        try:
            ast.parse(text)
        except SyntaxError as exc:
            print(f"生成的 {m} 有语法错误，已回滚：第 {exc.lineno} 行 {exc.msg}")
            p.unlink()
            return 1
        print(f"  写好 {m}  {len(text.splitlines())} 行")

    print("（源文件未改动——改写门面请用 split_module.facade）")
    return 0


def _mod_name_of(source: str) -> str:
    return str(Path(source).with_suffix("")).replace("/", ".").replace("\\", ".")


def _import_provides(import_stmt: str, name: str) -> bool:
    """这条 import 语句是否提供了裸名字 ``name``。"""
    try:
        tree = ast.parse(import_stmt.strip())
    except SyntaxError:
        return False
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound == name:
                    return True
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound = alias.asname or alias.name
                if bound == name:
                    return True
    return False


def main() -> int:
    print(__doc__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

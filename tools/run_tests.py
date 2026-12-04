"""极简测试运行器（无需 pytest）。

本机没有 pytest，且安装依赖不可靠，因此这里实现一个足够用的测试运行器:

* 自动发现 ``tests/test_*.py`` 中的 ``test_*`` 函数
* 支持本仓库用到的两个夹具: ``tmp_path`` 与 ``project``（后者依赖 ``tmp_path``）
* 支持 ``pytest.raises(...)`` 上下文管理器（测试里会用到）
* 统计通过/失败并返回退出码

用法::

    python tools/run_tests.py            # 跑全部
    python tools/run_tests.py parsing    # 只跑名字含 parsing 的
"""

from __future__ import annotations

import contextlib
import importlib.util
import inspect
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))


# --------------------------------------------------------------------------
# pytest 兼容层
# --------------------------------------------------------------------------
class _RaisesContext:
    def __init__(self, expected: type[BaseException]) -> None:
        self.expected = expected
        self.value: BaseException | None = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            raise AssertionError(f"DID NOT RAISE {self.expected.__name__}")
        if not issubclass(exc_type, self.expected):
            return False
        self.value = exc
        return True


class _PytestStub:
    """提供一个最小的 ``pytest`` 模块替身。"""

    @staticmethod
    def raises(expected: type[BaseException]) -> _RaisesContext:
        return _RaisesContext(expected)

    @staticmethod
    def fixture(*args, **kwargs):
        def decorator(func):
            func.__is_fixture__ = True
            return func

        if args and callable(args[0]):
            return decorator(args[0])
        return decorator

    @staticmethod
    def skip(reason: str = ""):
        raise _Skipped(reason)


class _Skipped(Exception):
    pass


def _install_pytest_stub() -> None:
    try:
        import pytest  # noqa: F401

        return
    except ImportError:
        # 没有真 pytest 就用内置的桩（见本文件上方），这是刻意的降级
        pass
    import types

    module = types.ModuleType("pytest")
    module.raises = _PytestStub.raises
    module.fixture = _PytestStub.fixture
    module.skip = _PytestStub.skip
    module.mark = types.SimpleNamespace(parametrize=lambda *a, **k: (lambda f: f))
    sys.modules["pytest"] = module


_install_pytest_stub()
import pytest  # noqa: E402  (现在是替身)


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------
FIXTURES = {
    "tmp_path": lambda: Path(tempfile.mkdtemp(prefix="denario_test_")),
}


def _resolve_fixture(name: str, module=None):
    """解析夹具: 先看测试模块里定义的夹具函数，再用内置夹具。"""
    if name in FIXTURES:
        return FIXTURES[name]()

    obj = getattr(module, name, None) if module is not None else None
    if obj is not None and callable(obj) and getattr(obj, "__is_fixture__", False):
        sub = list(inspect.signature(obj).parameters)
        return obj(**{param: _resolve_fixture(param, module) for param in sub})

    raise LookupError(f"未知夹具: {name}")


# --------------------------------------------------------------------------
# 发现与执行
# --------------------------------------------------------------------------
def _load_module(path: Path):
    key = f"_denario_test_{path.stem}"
    if key in sys.modules:
        return sys.modules[key]
    spec = importlib.util.spec_from_file_location(key, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _recorded_results(module) -> list[tuple[str, bool, str]]:
    """取出模块在 import 期间登记的 ``RESULTS`` / ``_results`` 记录。

    ## 为什么必须用"import 时的副产物"，而不是让运行器重跑函数

    本仓库有两个并存的测试写法：

    * 新写法：``def test_xxx()`` —— 运行器直接扫函数名，按需调用。
    * 旧写法：``@case("中文标题")`` 装饰 ``def t_xxx()``。这个装饰器
      **在 import 时就把函数跑掉了**，把结论 append 进模块级 ``RESULTS``，
      由模块自己的 ``main()`` 打印。

    第二种写法在 ``python tools/run_tests.py`` 下**一条都不会执行** ——
    运行器只找 ``test_*``，而模块的 ``if __name__ == "__main__"`` 在被
    import 时不会触发。而 import 时那些函数其实**已经被跑过一遍**了，
    只是没人读 ``RESULTS``。

    真实后果（V2.0 审计实测）：``test_researchflow_evaluation.py`` 的
    84 条、``test_researchflow_orchestrator.py`` 的 35 条、
    ``test_researchflow_store.py`` 的 19 条**从未被自动化跑过**，
    其中 14 条其实是失败的，包含"桩任务声明不可完成却报 completed"
    这类任务书明令禁止的缺陷。此前汇报的「81 passed / 0 failed」是假的。

    所以这里读 import 的副产物即可，**不重跑**：重跑会让同一条用例在
    一次运行里执行两遍（有的用例会起后台线程、写临时目录），
    也会把模块自己的打印重复一遍。
    """
    out: list[tuple[str, bool, str]] = []
    for attr in ("RESULTS", "_results"):
        seq = getattr(module, attr, None)
        if not isinstance(seq, list):
            continue
        for rec in seq:
            if isinstance(rec, tuple) and len(rec) >= 2 and isinstance(rec[1], bool):
                out.append(
                    (str(rec[0]), bool(rec[1]), str(rec[2]) if len(rec) > 2 else "")
                )
    return out


def collect(pattern: str | None = None) -> list[tuple[Path, str, object]]:
    """发现全部测试。

    两类都要收：

    1. ``test_*`` 函数（新写法），以及模块 ``CASES`` 里登记的函数
       （``test_researchflow_web.py`` 那种把 ``fn`` 本体存下来的）——
       按**函数对象 id** 去重，否则同时满足两者的用例会跑两遍；
    2. 模块放进 ``RESULTS`` 的既有结论（旧写法，见
       :func:`_recorded_results`）—— 函数体在 import 时已经跑过，
       这里只把结论并进总数，避免"静默不跑"。
    """
    tests: list[tuple[Path, str, object]] = []
    for path in sorted((ROOT / "tests").glob("test_*.py")):
        module = _load_module(path)
        seen_ids: set[int] = set()

        for name, obj in vars(module).items():
            if name.startswith("test_") and callable(obj):
                if pattern and pattern not in name:
                    continue
                tests.append((path, name, obj))
                seen_ids.add(id(obj))

        cases = getattr(module, "CASES", None)
        if isinstance(cases, list):
            for entry in cases:
                fn = entry[2] if len(entry) >= 3 else None
                label = entry[1] if len(entry) >= 2 else ""
                if not callable(fn) or id(fn) in seen_ids:
                    continue
                name = getattr(fn, "__name__", "") or str(label)
                if pattern and pattern not in name and pattern not in str(label):
                    continue
                tests.append((path, f"{name}  [{label}]", fn))
                seen_ids.add(id(fn))

        for title, ok, detail in _recorded_results(module):
            if pattern and pattern not in title:
                continue
            tests.append((path, f"[case] {title}", _RecordedCase(ok, detail)))

    return tests


class _RecordedCase:
    """把一个**已经在 import 期跑过**的用例结果包装成可调用项。

    为什么不让运行器重跑一遍：模块靠 ``if __name__ == "__main__"`` 调用
    ``main()``，而 import 时那个分支不执行，所以 ``RESULTS`` 里的记录
    恰恰就是"这个模块自己的 main() 会得到的结论"。重跑需要运行器知道
    每个模块 main() 的形状，那是重复实现。

    **代价**：这一项的失败信息只能是模块记录下的文本，没有独立堆栈。
    这是可接受的 —— 有记录总好过 84 条用例完全不跑。
    """

    def __init__(self, ok: bool, detail: str) -> None:
        self._ok = ok
        self._detail = detail

    # 运行器用 inspect.signature 取参数，所以必须是"看起来无参的函数"
    def __call__(self) -> str:
        if not self._ok:
            raise AssertionError(self._detail)
        return self._detail

    __signature__ = None  # type: ignore[assignment]  # 让 inspect 认为无参


def run(pattern: str | None = None, verbose: bool = True) -> int:
    tests = collect(pattern)
    if not tests:
        print("没有发现测试")
        return 1

    passed, failed, skipped = 0, 0, 0
    failures: list[tuple[str, str]] = []

    print(f"发现 {len(tests)} 个测试\n" + "=" * 72)
    for path, name, func in tests:
        params = list(inspect.signature(func).parameters)
        label = f"{path.name}::{name}"
        try:
            module = _load_module(path)
            kwargs = {param: _resolve_fixture(param, module) for param in params}
            func(**kwargs)
            passed += 1
            print(f"  PASS  {label}")
        except _Skipped as exc:
            skipped += 1
            print(f"  SKIP  {label}  ({exc})")
        except Exception:
            failed += 1
            tb = traceback.format_exc()
            failures.append((label, tb))
            print(f"  FAIL  {label}")

    print("=" * 72)
    for label, tb in failures:
        print(f"\n--- {label} ---")
        print(tb)
    print("=" * 72)
    print(f"通过 {passed} | 失败 {failed} | 跳过 {skipped} | 共 {len(tests)}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(run(arg))

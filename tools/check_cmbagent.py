"""验证 cmbagent 真的可用了：上游用的三个函数在不在、签名对不对。

## 为什么只查这三个

上游 denario 只用到 cmbagent 的三个入口（grep 实测）：

    denario/denario.py:21   from cmbagent import preprocess_task
    denario/denario.py:789  cmbagent.get_keywords(input_text, n_keywords=..., kw_type=..., api_keys=...)
    denario/idea.py:61      cmbagent.planning_and_control_context_carryover(data_description, ...)
    denario/method.py:49    同上
    denario/experiment.py:82 同上

`import cmbagent` 成功不等于这三个能用——签名不匹配会在调用时才炸。所以这里用
`inspect.signature` 把参数量出来，和上游的调用方式逐参数核对。

## 为什么要查 preprocess_task 的来源

`denario/denario.py` 是 `from cmbagent import preprocess_task`（顶层），而
`cmbagent/__init__.py` 里 `preprocess_task` 是从 `.cmbagent` 转出来的。这条链
任何一环断了都会 ImportError，所以单独确认。
"""

from __future__ import annotations

import inspect

WANTED = {
    "preprocess_task": "上游 denario.py 顶层导入",
    "get_keywords": "上游 denario.py:789 与 paper_node.py:39 调用",
    "planning_and_control_context_carryover": "上游 idea.py / method.py / experiment.py 调用",
}


def main() -> int:
    print("cmbagent 可用性验证")
    print("=" * 70)

    try:
        import cmbagent
    except Exception as exc:  # noqa: BLE001
        print(f"  import cmbagent 失败：{type(exc).__name__}: {exc}")
        return 1

    print(f"  版本      : {getattr(cmbagent, '__version__', '?')}")
    print(f"  安装位置  : {cmbagent.__file__}")
    print()

    missing: list[str] = []
    for name, why in WANTED.items():
        fn = getattr(cmbagent, name, None)
        if fn is None:
            print(f"  [** ] {name}")
            print(f"        缺失！（{why}）")
            missing.append(name)
            continue
        try:
            sig = str(inspect.signature(fn))
        except (TypeError, ValueError):
            sig = "(签名不可读)"
        print(f"  [OK ] {name}")
        print(f"        签名: {name}{sig}")
        print(f"        用途: {why}")

    # 上游调用这些函数时传的关键字，逐个核对是否在签名里。
    # 这份清单是**从上游源码里逐字抄的**，不是我臆想的——第一版我凭印象写了
    # max_rounds / engine，结果报"上游会报 TypeError"，而实际上游根本没传这两个。
    # 核对工具本身出错比不核对更糟，因为它会把人引向不存在的问题。
    call_kwargs = {
        "get_keywords": ["n_keywords", "kw_type", "api_keys"],
        "planning_and_control_context_carryover": [
            # idea.py:61
            "n_plan_reviews", "max_plan_steps", "idea_maker_model", "idea_hater_model",
            "plan_instructions", "planner_model", "plan_reviewer_model",
            "work_dir", "api_keys", "default_llm_model", "default_formatter_model",
            # method.py / experiment.py 另外还传这几个
            "researcher_model", "engineer_model",
        ],
    }
    print("\n  上游传入的关键字参数核对：")
    for fname, kws in call_kwargs.items():
        fn = getattr(cmbagent, fname, None)
        if fn is None:
            continue
        try:
            params = set(inspect.signature(fn).parameters)
        except (TypeError, ValueError):
            continue
        has_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD
            for p in inspect.signature(fn).parameters.values()
        )
        for kw in kws:
            ok = kw in params or has_var_kw
            note = "" if kw in params else ("  (靠 **kwargs 接住)" if has_var_kw else "  **上游会报 TypeError**")
            print(f"    [{'OK ' if ok else '** '}] {fname}(...{kw}=...)  {note}")

    print()
    if missing:
        print(f"  缺 {len(missing)} 个函数：{missing}")
        return 1
    print("  三个入口全部就位 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

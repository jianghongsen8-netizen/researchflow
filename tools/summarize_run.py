"""汇总一次运行的关键结果数字，供文档引用（避免凭印象写）。

用法：
    python tools/summarize_run.py <run_id> [project]
"""

from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8780/api/rf"


def get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


#: 哨兵：用来区分"产物不存在"与"产物内容恰好是这段文字"
_MISSING = object()


def art(run_id: str, name: str, project: str):
    """取一个产物，返回它**真正的值**。

    ## 两层包装都要剥

    接口返回的形状是::

        {"name": "n_papers", "type": "json", "value": 43}

    第一版只剥了 ``content`` 这一层（某个版本用过），没剥 ``value``，
    于是返回的是那个包装字典。调用方拿它去 ``.get("n_checks")``
    自然全是 ``None`` —— 屏幕上打出 ``n_checks=None n_failed=None``，
    看起来像"产物是空的"，实际是**我没剥开它**。

    ## 返回 ``_MISSING`` 而不是一句错误字符串

    更早的版本 except 之后返回 ``f"<读取失败 ...>"``。那是个**字符串**，
    而调用方按"字符串就是产物内容"来格式化，于是屏幕上打出::

        n_scripts_run         str[43]  <读取失败 HTTPError: HTTP Error 404>

    看起来像"这个产物是 43 个字符的字符串"，实际是"这个产物不存在"。
    我把 D19/D21/D33/D35 记成同一类缺陷（缺失被默认值掩盖），
    结果自己在这里又犯了一次 —— **错误绝不能伪装成数据**。

    返回独立哨兵值，调用方就必须显式处理"没有"这个情况。
    """
    q = urllib.parse.urlencode({"name": name, "project": project})
    try:
        with urllib.request.urlopen(f"{BASE}/runs/{run_id}/artifact?{q}", timeout=60) as r:
            raw = r.read().decode("utf-8", "replace")
        d = json.loads(raw)
    except Exception:  # noqa: BLE001
        # 产物不存在、或读取失败 —— 都归为"没有"，不编造内容
        return _MISSING

    # 剥包装：{"name":…, "type":…, "value":…}
    if isinstance(d, dict) and "value" in d and set(d) <= {"name", "type", "value", "chars"}:
        return d["value"]
    if isinstance(d, dict) and "content" in d and len(d) <= 4:
        return d["content"]
    return d


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    run_id = sys.argv[1]
    project = sys.argv[2] if len(sys.argv) > 2 else ""
    if not project:
        for r in get("/runs").get("runs") or []:
            if r["run_id"] == run_id:
                project = r.get("project") or ""
                break

    q = "?" + urllib.parse.urlencode({"project": project})
    d = get(f"/runs/{run_id}{q}")
    res = d.get("result") or {}
    bud = d.get("budget") or {}
    plan = d.get("plan") or {}

    print("=" * 80)
    print(f"运行 {run_id}  项目 {project}")
    print("=" * 80)
    print(f"  status={d.get('status')}  plan_source={plan.get('source')}")
    print(f"  节点 {len(plan.get('nodes') or [])} 个；"
          f"完成 {res.get('n_steps_run')} / 失败 {res.get('n_steps_failed')} / "
          f"跳过 {res.get('n_steps_skipped')}")
    print(f"  轮次={res.get('rounds')}  代码执行失败={res.get('code_failures')}")
    print(f"  token={bud.get('tokens_used')}  调用={d.get('n_llm_calls')}  "
          f"耗时={bud.get('elapsed_seconds')}s")
    print(f"  成本 complete={bud.get('cost_complete')}  未计价调用={bud.get('unpriced_calls')}")

    #: 只列**这次运行真的有**的产物。
    #:
    #: 第一版这里是一张写死的清单，里面有几个键（`n_scripts_run` 等）
    #: 在旧代码跑出来的运行里根本不存在 —— 于是每次都打出"读取失败"，
    #: 读的人会以为自己看错了。**工具不该请求它知道不存在的东西。**
    #: 先用 artifacts_summary 问清楚有哪些，再按需取。
    raw = get(f"/runs/{run_id}" + "?" + urllib.parse.urlencode({"project": project}))
    have = raw.get("artifacts_summary")
    have_keys = set(have.keys()) if isinstance(have, dict) else set()

    wanted = [
        "idea", "methods", "papers", "n_papers", "decision", "report",
        "analysis_status", "n_scripts_run", "n_scripts_failed",
        "n_scripts_with_plots", "n_plots", "n_code_files", "results",
        "narrative", "grounded", "data_quality", "paper_tex", "n_versions",
        "n_compiled", "compile_ok", "pdfs", "journal", "citations",
    ]

    print("\n各节点的关键产出：")
    absent: list[str] = []
    for key in wanted:
        # 这次运行没有这个产物就直说"无此产物"，不打成一串错误
        if have_keys and key not in have_keys:
            absent.append(key)
            continue
        v = art(run_id, key, project)
        if v is _MISSING:
            absent.append(key)
        elif isinstance(v, str):
            s = v.replace("\n", " ")[:100]
            print(f"  {key:<22} str[{len(v)}]  {s}")
        elif isinstance(v, list):
            print(f"  {key:<22} list[{len(v)}]  {str(v[:3])[:90]}")
        elif isinstance(v, dict):
            print(f"  {key:<22} dict  {json.dumps(v, ensure_ascii=False)[:150]}")
        else:
            print(f"  {key:<22} {v!r}")

    if absent:
        print(f"\n  这次运行**没有**这些产物（{len(absent)} 个）：{'、'.join(absent)}")
        print("  注意：产物名是**随代码版本变**的。旧代码跑出来的运行自然没有"
              "后加进去的产物，")
        print("  这不代表缺陷 —— 但也说明**那次运行没有验证到后加的诊断逻辑**。")

    print("\n失败样本：")
    if have_keys and "code_failure_samples" not in have_keys:
        print("  （无此产物）")
    else:
        samples = art(run_id, "code_failure_samples", project)
        if samples is _MISSING:
            print("  （无此产物）")
        else:
            for s in samples or []:
                print(f"  · {str(s)[:110]}")

    print("\n确定性检查：")
    rep = art(run_id, "deterministic_report", project)
    if rep is _MISSING:
        print("  （无此产物）")
    elif isinstance(rep, dict):
        print(f"  n_checks={rep.get('n_checks')} n_failed={rep.get('n_failed')} "
              f"n_skipped={rep.get('n_skipped')}")
        for c in rep.get("checks") or []:
            mark = "OK  " if c.get("ok") else "FAIL"
            print(f"  [{mark}] {c.get('check')}: {c.get('detail')}")

    print("\n审核结论：")
    v = art(run_id, "verdict", project)
    if v is _MISSING:
        print("  （无此产物）")
    elif isinstance(v, dict):
        print(f"  verdict={v.get('verdict')!r}  问题 {len(v.get('issues') or [])} 个")
        for iss in (v.get("issues") or [])[:5]:
            if isinstance(iss, dict):
                print(f"    · [{iss.get('severity')}] {str(iss.get('description'))[:90]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

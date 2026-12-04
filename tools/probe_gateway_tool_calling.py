"""测我们的网关模型是否支持 OpenAI 的 function calling（工具调用）。

## 为什么这是关键

cmbagent 的编排**完全建立在工具调用上**。agent 之间不是靠传文本互相转交，而是靠
调用注册过的函数来推进状态：

    functions.py:609  context_variables["plans"].append(plan_suggestion)
    functions.py:616  context_variables["final_plan"] = context_variables["plans"][-1]

`record_plan` 就是这样一个工具。planner 必须真的 **call** 它，计划才会进入
`plans`。如果模型不调工具（只回一段普通文本），那：

    plans 一直是空  ->  plans[-1] 是 None  ->  save_final_plan 收到 None
    -> TypeError: "final_plan" must be a PlannerResponse, dict/list, or formatted string

这正是第一轮 planning probe 观察到的现象（plan_setter 的 content 为空字符串）。
所以必须先把"工具调用到底支不支持"这件事单独测清楚，否则后面所有 cmbagent
失败都会指向错误的方向。

## 判据

发一个带 `tools` 的请求，要求模型调用它。看响应里有没有 `tool_calls`、
以及 `finish_reason` 是不是 `tool_calls`。这是模型/端点能力问题，
和 cmbagent 无关，所以用一个裸的 OpenAI SDK 请求来测，排除中间层干扰。
"""

from __future__ import annotations

import json
import os
import sys

MODELS = [
    "DeepSeek-V4-Flash-0731",
    "AWS-GPT-5.6-Terra",
    "AWS-Claude-Sonnet-5.5",
]

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "record_plan",
            "description": (
                "Record a proposed plan. You MUST call this function to submit "
                "the plan. Do not reply with the plan as plain text."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "plan_suggestion": {
                        "type": "string",
                        "description": "The complete plan text.",
                    },
                    "number_of_steps_in_plan": {
                        "type": "integer",
                        "description": "How many steps the plan has.",
                    },
                },
                "required": ["plan_suggestion", "number_of_steps_in_plan"],
            },
        },
    }
]


def test_one(client, model: str, label: str) -> dict:
    """对单个模型发一次带工具的请求。"""
    out = {"model": model, "label": label, "ok": False, "note": ""}
    try:
        r = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": "You coordinate a research team. Use the provided "
                               "function for every plan you produce.",
                },
                {
                    "role": "user",
                    "content": "Please set a 2-step plan to compute the mean of the "
                               "numbers 1 to 10 and write the answer to answer.md.",
                },
            ],
            tools=TOOLS,
            tool_choice="auto",
            max_tokens=300,
        )
    except Exception as exc:  # noqa: BLE001
        out["note"] = f"{type(exc).__name__}: {str(exc)[:180]}"
        return out

    ch = r.choices[0]
    msg = ch.message
    calls = getattr(msg, "tool_calls", None)
    out["finish_reason"] = ch.finish_reason
    out["has_tool_calls"] = bool(calls)
    out["content"] = (msg.content or "")[:120]
    if calls:
        out["ok"] = True
        out["tool_name"] = calls[0].function.name
        try:
            args = json.loads(calls[0].function.arguments)
            out["n_steps"] = args.get("number_of_steps_in_plan")
        except Exception:  # noqa: BLE001
            out["n_steps"] = "(参数不是合法 JSON)"
    else:
        out["note"] = "没返回 tool_calls"
    return out


def main() -> int:
    base = os.environ.get("DENARIO_LLM_BASE_URL", "").strip()
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not base or not key:
        print("缺 DENARIO_LLM_BASE_URL / OPENAI_API_KEY")
        return 1

    from openai import OpenAI

    client = OpenAI(api_key=key, base_url=base)

    print("网关模型 function calling 能力测试")
    print("=" * 74)
    print(f"  端点 {base}\n")

    results = [test_one(client, m, "auto") for m in MODELS]

    print(f"  {'模型':<26} {'工具调用':<9} {'finish_reason':<16} 说明")
    print("  " + "-" * 70)
    for r in results:
        mark = "OK" if r["ok"] else "** 不支持"
        fr = r.get("finish_reason", "-")
        note = r.get("note", "")
        if r["ok"]:
            note = f"调用 {r.get('tool_name')}，步数={r.get('n_steps')}"
        print(f"  {r['label'] + ' ' + r['model']:<26} {mark:<9} {str(fr):<16} {note[:40]}")

    print("\n  详细：")
    for r in results:
        print(f"    {r['model']}")
        print(f"      has_tool_calls = {r.get('has_tool_calls')}")
        print(f"      finish_reason  = {r.get('finish_reason')}")
        if r.get("content"):
            print(f"      content 开头    = {r['content']!r}")

    n_ok = sum(1 for r in results if r["ok"])
    print()
    if n_ok == 0:
        print("  结论：**没有一个模型支持工具调用**，cmbagent 的编排无法工作。")
    elif n_ok == len(results):
        print(f"  结论：{n_ok}/{len(results)} 个模型支持工具调用。")
    else:
        ok = [r["model"] for r in results if r["ok"]]
        print(f"  结论：{n_ok}/{len(results)} 支持。可用的：{ok}")
    return 0 if n_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

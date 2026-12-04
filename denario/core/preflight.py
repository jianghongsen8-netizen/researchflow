"""LLM 网关自检 —— 在跑长流程之前先确认每个角色真的能产出正文。

为什么需要它
------------
实测中遇到一个很隐蔽的故障: 网关上的某个推理模型会**只返回推理文本、不返回
正文**，于是每个模块都"成功"但产物是空文件。这种问题不该等到跑完 30 分钟的
analysis 之后才发现，因此这里对每个角色发一个极小的探测请求，检查:

1. 模型是否可调用（连通性 / 权限）;
2. 是否真的返回了**正文**（这是上面那个故障的直接检测）;
3. 端点是否支持**图片输入**（caption 与 referee 角色需要）。

用法::

    denario doctor
    python -m denario.core.preflight
"""

from __future__ import annotations

import base64
import io
import json
import time
from dataclasses import dataclass, field

from denario.core.config import DEFAULT_MODEL_ROLES

#: 需要视觉能力的角色（论文 III F 的 caption 与 III G 的 referee）
VISION_ROLES = {"caption", "referee"}

_PROBE_PROMPT = "Reply with exactly this token and nothing else: PROBE_OK"


@dataclass
class ModelCheck:
    role: str
    model: str
    ok: bool
    content_chars: int = 0
    reasoning_chars: int = 0
    latency: float = 0.0
    error: str = ""
    note: str = ""

    def status(self) -> str:
        if not self.ok:
            return "BAD "
        if self.content_chars == 0:
            return "BAD "
        if self.note:
            return "WARN"
        return "OK  "

    def to_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class VisionCheck:
    model: str
    ok: bool
    answer: str = ""
    error: str = ""

    def to_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class PreflightReport:
    checks: list[ModelCheck] = field(default_factory=list)
    vision: list[VisionCheck] = field(default_factory=list)
    roles_without_content: list[str] = field(default_factory=list)
    roles_unreachable: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.roles_without_content and not self.roles_unreachable

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "roles_unreachable": self.roles_unreachable,
            "roles_without_content": self.roles_without_content,
            "checks": [c.to_dict() for c in self.checks],
            "vision": [v.to_dict() for v in self.vision],
        }


def _probe_image_b64() -> str:
    """生成一张带可辨认文本的小图，用于视觉探测。"""
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        fig, ax = plt.subplots(figsize=(3.2, 2.0), dpi=80)
        ax.plot([0, 1, 2, 3], [0, 1, 0, 1], marker="o")
        ax.set_title("PROBE")
        ax.set_xlabel("x")
        ax.set_ylabel("y")
        fig.tight_layout()
        buffer = io.BytesIO()
        fig.savefig(buffer, format="png")
        plt.close(fig)
        return base64.b64encode(buffer.getvalue()).decode("ascii")
    except Exception:
        # 兜底: 1x1 白色 PNG
        return (
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
            "z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )


def preflight(
    backend,
    *,
    roles: list[str] | None = None,
    check_vision: bool = True,
    verbose: bool = True,
) -> PreflightReport:
    """对每个角色做一次最小探测。"""
    report = PreflightReport()
    target_roles = roles or sorted(DEFAULT_MODEL_ROLES)

    # 同一个模型只发一次探测请求，但每个角色都要在报告里列出
    seen: dict[str, ModelCheck] = {}
    for role in target_roles:
        model = backend.model_for(role)

        if model in seen:
            check = ModelCheck(**{**seen[model].to_dict(), "role": role})
            if verbose:
                print(
                    f"  [{check.status()}] {role:14s} {model:32s} "
                    f"（与已探测角色共用同一模型）",
                    flush=True,
                )
        else:
            started = time.time()
            check = ModelCheck(role=role, model=model, ok=False)
            try:
                resp = backend.chat(
                    [{"role": "user", "content": _PROBE_PROMPT}], role=role, max_tokens=2000
                )
                check.latency = round(time.time() - started, 1)
                check.content_chars = len((resp.text or "").strip())
                check.reasoning_chars = resp.reasoning_tokens
                check.ok = True
                if check.content_chars == 0:
                    check.note = (
                        "模型可调用但没有返回正文（只返回推理文本）。"
                        "该角色会让产物变成空文件，请换模型。"
                    )
                elif "PROBE_OK" not in resp.text.upper():
                    check.note = "返回了正文，但内容与探测提示词无关（可能模型被网关替换）"
            except Exception as exc:  # noqa: BLE001
                check.latency = round(time.time() - started, 1)
                check.error = f"{type(exc).__name__}: {str(exc)[:200]}"

            seen[model] = check
            if verbose:
                detail = check.error or (
                    f"content={check.content_chars} reasoning={check.reasoning_chars} "
                    f"{check.latency}s"
                )
                print(f"  [{check.status()}] {role:14s} {model:32s} {detail}", flush=True)

        if not check.ok:
            report.roles_unreachable.append(role)
        elif check.content_chars == 0:
            report.roles_without_content.append(role)

        if verbose and check.note:
            print(f"         -> {check.note}", flush=True)

        report.checks.append(check)

    if check_vision:
        for model in sorted({backend.model_for(r) for r in VISION_ROLES}):
            try:
                resp = backend.chat(
                    [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": "What is plotted here? One short sentence."},
                                {
                                    "type": "image_url",
                                    "image_url": {"url": "data:image/png;base64," + _probe_image_b64()},
                                },
                            ],
                        }
                    ],
                    role="caption",
                    max_tokens=2000,
                )
                answer = (resp.text or "").strip()
                report.vision.append(
                    VisionCheck(model=model, ok=bool(answer), answer=answer[:160])
                )
            except Exception as exc:  # noqa: BLE001
                report.vision.append(
                    VisionCheck(model=model, ok=False, error=f"{type(exc).__name__}: {str(exc)[:160]}")
                )
            if verbose:
                item = report.vision[-1]
                status = "OK " if item.ok else "BAD"
                print(
                    f"  [{status}] vision         {model:32s} "
                    f"{item.answer if item.ok else item.error}",
                    flush=True,
                )

    return report


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="denario-doctor", description="LLM 网关自检（在跑长流程之前先确认可用性）"
    )
    parser.add_argument("--provider", default="paratera")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--no-vision", action="store_true", help="跳过图片输入探测")
    parser.add_argument("--json", action="store_true", help="只输出 JSON 结果")
    args = parser.parse_args(argv)

    from denario.core.config import LLMConfig, build_backend

    config = LLMConfig(
        provider=args.provider, base_url=args.base_url, api_key=args.api_key, model=args.model
    )
    backend = build_backend(config)
    config.resolve()

    if not args.json:
        print("Denario 网关自检")
        print(f"  provider : {config.provider}")
        print(f"  base_url : {config.base_url or '(SDK 默认)'}")
        print(f"  api_key  : {'已设置' if config.api_key else '缺失'}")
        print()
        print("按角色探测:")

    report = preflight(backend, check_vision=not args.no_vision, verbose=not args.json)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        return 0

    print()
    if report.ok:
        print("全部角色通过。")
        return 0

    if report.roles_without_content:
        print("以下角色可调用但不返回正文（会导致产物为空文件）:")
        for role in report.roles_without_content:
            print(f"  - {role}")
    if report.roles_unreachable:
        print("以下角色不可调用:")
        for role in report.roles_unreachable:
            print(f"  - {role}")
    print()
    print("修复方式: 用环境变量覆盖对应模型，例如")
    print("  set DENARIO_MODEL_WRITER=DeepSeek-V4-Flash-0731")
    print("或统一指定:")
    print("  set DENARIO_MODEL=DeepSeek-V4-Flash-0731")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

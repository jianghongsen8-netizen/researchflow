"""端到端真实 LLM 跑通脚本（复用已生成的 idea.md，节省重复开销）。

用法::

    $env:ASD_API_KEY = "sk-..."
    python tools/run_live_demo.py --project examples/demo_oscillator
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from denario import Denario, Journal  # noqa: E402
from denario.core.journal import DEFAULT_JOURNAL  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="运行真实 LLM 端到端流程")
    parser.add_argument(
        "--project", default=str(ROOT / "examples" / "demo_oscillator")
    )
    parser.add_argument("--provider", default="paratera")
    parser.add_argument("--nsteps", type=int, default=4)
    parser.add_argument("--journal", default=DEFAULT_JOURNAL.value)
    parser.add_argument("--skip-idea", action="store_true", help="复用已有的 idea.md")
    parser.add_argument(
        "--review-version", type=int, default=4, help="评审哪个论文版本"
    )
    args = parser.parse_args()

    project = Path(args.project).resolve()
    t0 = time.time()
    summary: dict = {"project": str(project), "stages": {}}
    summary_path = project / "run_summary.json"

    def save() -> None:
        summary["total_seconds"] = round(time.time() - t0, 1)
        summary_path.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    den = Denario(
        project_dir=project,
        provider=args.provider,
        verbose=True,
        nsteps=args.nsteps,
    )
    print(f"默认模型(按角色): {den.llm_config.resolve().model_for('default')}", flush=True)

    # ---- 1. idea ---------------------------------------------------------
    if args.skip_idea and (project / "input_files" / "idea.md").is_file():
        den.set_idea()
        print(f"\n########## 1/5 IDEA: 复用已有 idea.md ##########", flush=True)
        summary["stages"]["idea"] = {"reused": True}
    else:
        print(f"\n########## 1/5 IDEA (fast) ##########", flush=True)
        den.set_data_description(project / "input.md")
        idea = den.get_idea(mode="fast")
        summary["stages"]["idea"] = {
            "chars": len(idea.idea),
            "path": str(idea.path),
            "seconds": round(time.time() - t0, 1),
        }
    save()

    # ---- 2. methods ------------------------------------------------------
    print(f"\n########## 2/5 METHODS (fast) ##########", flush=True)
    t = time.time()
    try:
        methods = den.get_method(mode="fast")
        assert methods.methods.strip(), "methods 为空"
        summary["stages"]["methods"] = {
            "chars": len(methods.methods),
            "path": str(methods.path),
            "seconds": round(time.time() - t, 1),
        }
    except Exception as exc:
        summary["stages"]["methods"] = {"error": f"{type(exc).__name__}: {exc}"}
        save()
        print(f"METHODS 失败: {exc}", flush=True)
        return 1
    save()
    print(f">>> METHODS OK: {len(methods.methods)} 字符", flush=True)

    # ---- 3. analysis -----------------------------------------------------
    print(f"\n########## 3/5 ANALYSIS (Planning & Control) ##########", flush=True)
    t = time.time()
    try:
        results = den.get_results()
        summary["stages"]["analysis"] = {
            "status": results.status,
            "plots": [str(p) for p in results.plots],
            "n_plots": len(results.plots),
            "path": str(results.path),
            "seconds": round(time.time() - t, 1),
        }
    except Exception as exc:
        summary["stages"]["analysis"] = {"error": f"{type(exc).__name__}: {exc}"}
        save()
        print(f"ANALYSIS 失败: {exc}", flush=True)
        return 1
    save()
    print(
        f">>> ANALYSIS {results.status}: {len(results.plots)} 张图, "
        f"{summary['stages']['analysis']['seconds']}s",
        flush=True,
    )

    # 论文 VI A: 分析没有正常完成时，不应当继续去"写一篇论文"。
    # 这条守卫在本复现里是刻意加的: 用一份不完整/失败的分析去生成看起来完整的
    # 稿件，正是论文警告的那类"看起来成功但结论无据"的失效。
    if results.status != "completed":
        summary["aborted"] = True
        summary["abort_reason"] = results.status
        save()
        print(
            "\n分析未正常完成，按论文 VI A 的要求**停止**，不生成论文。\n"
            f"原因: {results.status}\n"
            f"（results.md 已写出，可查看 {summary['stages']['analysis']['path']}）",
            flush=True,
        )
        return 2

    # ---- 4. paper --------------------------------------------------------
    print(f"\n########## 4/5 PAPER ##########", flush=True)
    t = time.time()
    try:
        paper = den.get_paper(journal=Journal(args.journal))
        summary["stages"]["paper"] = {
            "title": paper.title,
            "n_plots": paper.n_plots,
            "latex_available": paper.latex_available,
            "versions": [
                {k: v for k, v in (version.items() if isinstance(version, dict) else {})}
                for version in paper.versions
            ],
            "tex_path": paper.tex_path,
            "pdf_path": paper.pdf_path,
            "seconds": round(time.time() - t, 1),
        }
    except Exception as exc:
        summary["stages"]["paper"] = {"error": f"{type(exc).__name__}: {exc}"}
        save()
        print(f"PAPER 失败: {exc}", flush=True)
        return 1
    save()
    print(
        f">>> PAPER OK: {len(paper.versions)} 个版本, "
        f"{paper.n_plots} 张图, LaTeX={paper.latex_available}",
        flush=True,
    )

    # ---- 5. review -------------------------------------------------------
    print(f"\n########## 5/5 REVIEW ##########", flush=True)
    t = time.time()
    try:
        review = den.referee(paper_version=args.review_version)
        summary["stages"]["review"] = {
            "path": str(review.path),
            "score": review.score,
            "seconds": round(time.time() - t, 1),
            "self_assessment": True,
        }
    except Exception as exc:
        summary["stages"]["review"] = {"error": f"{type(exc).__name__}: {exc}"}
        save()
        print(f"REVIEW 失败: {exc}", flush=True)
        return 1
    save()
    print(f">>> REVIEW OK: 评分 {review.score}/9", flush=True)

    print("\n" + "=" * 70)
    print(f"全部完成，用时 {summary['total_seconds']}s")
    print(f"摘要已写入 {summary_path}")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

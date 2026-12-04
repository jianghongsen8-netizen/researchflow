"""流水线子进程入口（由 ``denario.web.app`` 拉起）。

单独放一个模块的原因见 ``app.py`` 的说明：分析阶段会真的执行模型写出的代码，
放进子进程既能避开 GIL、也能隔离崩溃。

每完成一个阶段就**立刻**把结果写进 ``run_summary.json``，这样即使后面某一步失败，
前端仍然能看到已经拿到的产物，而不会白等一小时。

退出码约定（前端据此判断状态）::

    0  正常完成
    2  分析阶段未正常完成 —— 按论文 VI A 的要求**故意中止**，不生成论文
    3  某阶段抛异常（详情见 run_summary.json 与日志）

"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from denario import Denario, Journal
from denario.core.journal import DEFAULT_JOURNAL

#: 阶段顺序（--stages 传入的子集按这个顺序执行）
STAGE_ORDER = ["idea", "literature", "methods", "analysis", "paper", "review"]


def _banner(title: str) -> None:
    print("\n" + "=" * 70, flush=True)
    print(f"  {title}", flush=True)
    print("=" * 70, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Denario 流水线子进程")
    parser.add_argument("--project", required=True)
    parser.add_argument("--stages", default="methods,analysis,paper,review")
    parser.add_argument("--journal", default=DEFAULT_JOURNAL.value)
    parser.add_argument("--nsteps", type=int, default=6)
    parser.add_argument("--idea-mode", default="fast", choices=["fast", "pc"])
    parser.add_argument("--method-mode", default="fast", choices=["fast", "pc"])
    parser.add_argument("--review-version", type=int, default=4)
    parser.add_argument("--add-citations", action="store_true")
    parser.add_argument("--literature-backend", default="auto")
    args = parser.parse_args()

    project = Path(args.project).resolve()
    project.mkdir(parents=True, exist_ok=True)

    wanted = [s for s in STAGE_ORDER if s in {x.strip() for x in args.stages.split(",")}]
    if not wanted:
        print(f"没有有效阶段: {args.stages!r}", flush=True)
        return 3

    if not (project / "input.md").is_file():
        print(f"缺少 {project / 'input.md'}", flush=True)
        return 3

    t0 = time.time()
    summary: dict = {"project": str(project), "stages": {}, "stages_requested": wanted}
    summary_path = project / "run_summary.json"

    def save() -> None:
        summary["total_seconds"] = round(time.time() - t0, 1)
        summary_path.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    _banner("初始化")
    den = Denario(
        project_dir=project,
        provider="paratera",
        verbose=True,
        nsteps=args.nsteps,
        literature_backend=args.literature_backend,
    )
    print(f"默认模型(按角色): {den.llm_config.resolve().model_for('default')}", flush=True)
    print(f"阶段顺序: {wanted}", flush=True)
    summary["models"] = {
        r: den.llm_config.resolve().model_for(r)
        for r in ("idea_maker", "idea_hater", "planner", "engineer",
                  "researcher", "writer", "referee", "caption")
    }

    def stage_done(name: str, payload: dict, started: float) -> None:
        payload["seconds"] = round(time.time() - started, 1)
        summary["stages"][name] = payload
        save()

    # ---- 阶段依赖检查（在花任何 token 之前做完）--------------------------
    #
    # 实跑踩到的坑: 只勾了 methods 而没勾 idea 时，methods 会因为
    # ``找不到 input_files/idea.md`` 直接失败——而这完全是可以提前说清楚的。
    # 这里在启动时就检查，避免跑了半天才报一个本可以预防的错。
    def _has_idea() -> bool:
        """是否已经有 idea 内容（本阶段生成过，或历史运行留下过）。"""
        if "idea" in wanted:
            return True
        return (project / "input_files" / "idea.md").is_file()

    needs_idea = [s for s in ("methods", "analysis", "paper") if s in wanted]
    if needs_idea and not _has_idea():
        msg = (
            f"这些阶段需要先有 idea.md: {needs_idea}。"
            f"请把「想法 idea」也勾上（它会先跑 idea 模块），"
            f"或者这个项目里已经有 idea.md 时再单独跑这些阶段。"
        )
        print(f"依赖检查失败: {msg}", flush=True)
        summary["stages"]["_preflight"] = {"error": msg}
        save()
        return 2

    if (project / "input.md").is_file():
        den.set_data_description(project / "input.md")
    elif wanted:
        msg = "项目目录里没有 input.md（数据说明）。请先在页面上生成或填写数据说明。"
        print(f"依赖检查失败: {msg}", flush=True)
        summary["stages"]["_preflight"] = {"error": msg}
        save()
        return 2
        # 下面这行**不可达**：它在 return 之后，永远执行不到，
        # 且 where 的 name / payload 在本作用域根本没有定义。
        # 保留原样是因为 docs/10_Limitations.md 第 3.7 节把它作为
        # "已知限制"定向记录着（"该分支的成功日志永远不会打印"）。
        # 要清掉它，改代码的同时必须同步改那份文档，否则两边打架。
        print(f">>> {name.upper()} OK: {payload}", flush=True)  # noqa: F821

    # ---- idea ------------------------------------------------------------
    if "idea" in wanted:
        _banner("1/… IDEA")
        t = time.time()
        try:
            # 数据说明已在启动时设置好（见上面的依赖检查）
            idea = den.get_idea(mode=args.idea_mode)
            stage_done("idea", {"chars": len(idea.idea), "path": str(idea.path)}, t)
        except Exception as exc:
            summary["stages"]["idea"] = {"error": f"{type(exc).__name__}: {exc}"}
            save()
            print(f"IDEA 失败: {exc}", flush=True)
            return 3

    # ---- literature（只做新颖性核查，不进入下游）-------------------------
    if "literature" in wanted:
        _banner("… LITERATURE（新颖性核查）")
        t = time.time()
        try:
            # 论文 III C: 这一阶段的结论**不进入下游任何环节**，纯粹给人类参考。
            # 因此它在这里是可选的、失败也不阻断后续阶段。
            from denario.modules.literature import run_literature

            # 自己造一份 state（此时可能还没有任何阶段跑过，self._state 未必存在）
            st = den._state if getattr(den, "_state", None) is not None \
                else den._make_state("literature")
            res = run_literature(st, backend=args.literature_backend)
            stage_done("literature", {
                "decision": getattr(res, "decision", None),
                "papers": getattr(res, "n_papers", None) or len(getattr(res, "papers", []) or []),
                "path": str(getattr(res, "path", "")),
            }, t)
        except Exception as exc:
            summary["stages"]["literature"] = {"error": f"{type(exc).__name__}: {exc}"}
            save()
            print(f"LITERATURE 失败（不阻断后续）: {exc}", flush=True)

    # ---- methods ---------------------------------------------------------
    if "methods" in wanted:
        _banner("… METHODS")
        t = time.time()
        try:
            methods = den.get_method(mode=args.method_mode)
            if not methods.methods.strip():
                raise RuntimeError("methods 为空")
            stage_done("methods", {
                "chars": len(methods.methods), "path": str(methods.path),
            }, t)
        except Exception as exc:
            summary["stages"]["methods"] = {"error": f"{type(exc).__name__}: {exc}"}
            save()
            print(f"METHODS 失败: {exc}", flush=True)
            return 3

    # ---- analysis --------------------------------------------------------
    if "analysis" in wanted:
        _banner("… ANALYSIS (Planning & Control)")
        t = time.time()
        try:
            results = den.get_results()
        except Exception as exc:
            summary["stages"]["analysis"] = {"error": f"{type(exc).__name__}: {exc}"}
            save()
            print(f"ANALYSIS 失败: {exc}", flush=True)
            return 3
        stage_done("analysis", {
            "status": results.status,
            "n_plots": len(results.plots),
            "path": str(results.path),
        }, t)

        # 论文 VI A: 分析没正常完成时不能继续"写一篇论文"，否则就是
        # "看起来成功但结论无据"。这条守卫是刻意加的。
        if results.status != "completed":
            summary["aborted"] = True
            summary["abort_reason"] = results.status
            save()
            print(
                "\n分析未正常完成，按论文 VI A 的要求**停止**，不生成论文。\n"
                f"原因: {results.status}\n"
                f"（results.md 已写出: {results.path}）",
                flush=True,
            )
            return 2

    # ---- paper -----------------------------------------------------------
    if "paper" in wanted:
        _banner("… PAPER")
        t = time.time()
        try:
            paper = den.get_paper(
                journal=Journal(args.journal), add_citations=args.add_citations
            )
            stage_done("paper", {
                "title": paper.title,
                "n_plots": paper.n_plots,
                "latex_available": paper.latex_available,
                "pdf_path": paper.pdf_path,
                "tex_path": paper.tex_path,
            }, t)
        except Exception as exc:
            summary["stages"]["paper"] = {"error": f"{type(exc).__name__}: {exc}"}
            save()
            print(f"PAPER 失败: {exc}", flush=True)
            return 3

    # ---- review ----------------------------------------------------------
    if "review" in wanted:
        _banner("… REVIEW（评审）")
        t = time.time()
        try:
            review = den.referee(paper_version=args.review_version)
            stage_done("review", {
                "path": str(review.path), "score": review.score,
            }, t)
        except Exception as exc:
            summary["stages"]["review"] = {"error": f"{type(exc).__name__}: {exc}"}
            save()
            print(f"REVIEW 失败: {exc}", flush=True)
            return 3

    _banner("全部完成")
    summary["done"] = True
    save()
    print(f"用时 {summary['total_seconds']}s，摘要见 {summary_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

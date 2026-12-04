"""Denario 命令行接口。

用法::

    denario info
    denario idea    --project proj --input proj/input.md
    denario novel   --project proj
    denario method  --project proj
    denario results --project proj
    denario paper   --project proj --journal APS
    denario review  --project proj
    denario run     --project proj --input proj/input.md    # 端到端

离线自检（不消耗任何 API 额度）::

    denario run --project proj --input proj/input.md --provider mock
"""

from __future__ import annotations

import argparse
import json
import sys

from denario.core.config import DEFAULT_MODEL_ROLES, PROVIDER_PRESETS
from denario.core.journal import DEFAULT_JOURNAL, Journal
from denario.denario import Denario


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", "-p", required=True, help="项目目录")
    parser.add_argument("--provider", default="paratera",
                        help=f"LLM 提供者 {sorted(PROVIDER_PRESETS)}")
    parser.add_argument("--base-url", default=None, help="覆盖 base_url")
    parser.add_argument("--api-key", default=None, help="覆盖 API key")
    parser.add_argument("--model", default=None, help="默认模型名")
    parser.add_argument("--quiet", "-q", action="store_true", help="减少输出")
    parser.add_argument("--nsteps", type=int, default=6, help="计划最大步数（论文 nsteps）")
    parser.add_argument("--nfails", type=int, default=3, help="代码失败上限（论文 nfails）")
    parser.add_argument("--nreviews", type=int, default=1, help="计划评审轮数（论文 nreviews）")
    parser.add_argument("--no-guard", action="store_true",
                        help="关闭输入数据守卫（不推荐: 论文 VI A 的关键失效模式）")


def _make_denario(args) -> Denario:
    return Denario(
        project_dir=args.project,
        provider=args.provider,
        base_url=args.base_url,
        api_key=args.api_key,
        model=args.model,
        nsteps=args.nsteps,
        nfails=args.nfails,
        nreviews=args.nreviews,
        guard_input_data=not args.no_guard,
        verbose=not args.quiet,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="denario",
        description=(
            "Denario —— 面向科学发现的多智能体系统（论文 PRX Intelligence 1, 021001 的复现版）"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # info
    sub.add_parser("info", help="显示模型映射、提供者与论文对应关系")

    # doctor
    p = sub.add_parser(
        "doctor", help="网关自检: 确认每个角色都能返回正文、视觉角色支持图片"
    )
    p.add_argument("--provider", default="paratera")
    p.add_argument("--base-url", default=None)
    p.add_argument("--api-key", default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--no-vision", action="store_true", help="跳过图片输入探测")
    p.add_argument("--json", action="store_true", help="只输出 JSON 结果")

    # env —— 本地环境自检。
    #
    # 与 doctor 的区别（名字容易混，所以写清楚）：
    #   doctor  检查**网关**：模型名对不对、每个角色能否返回正文、视觉能否读图。
    #           要发真实推理请求，花钱。
    #   env     检查**本机环境**：Python 版本、依赖、提示词模板、LaTeX 引擎、
    #           写权限。只探测 /models 端点，不发推理请求，不花钱。
    #
    # 之所以单列一个命令，是因为环境问题的表现都很差：没配 key 要跑到第一个
    # LLM 调用才炸；没有 LaTeX 引擎要跑满 25 分钟才发现产不出 PDF。这些检查
    # 应该能在动手之前跑一次。
    p = sub.add_parser("env", help="本机环境自检（依赖/模板/LaTeX/写权限，不花钱）")
    p.add_argument("--json", action="store_true", help="输出 JSON（便于 CI 消费）")

    # idea
    p = sub.add_parser("idea", help="生成研究构想（论文 III B）")
    _add_common(p)
    p.add_argument("--input", "-i", required=True, help="输入描述文件（.md）或文本")
    p.add_argument("--mode", default="fast", choices=["fast", "cmbagent"])

    # novel
    p = sub.add_parser("novel", help="文献新颖性检索（论文 III C）")
    _add_common(p)
    p.add_argument("--max-iterations", type=int, default=5)
    p.add_argument("--num-papers", type=int, default=10)
    p.add_argument("--literature-backend", default="auto",
                   choices=["auto", "semantic_scholar", "crossref", "openalex", "arxiv", "stub"])

    # method
    p = sub.add_parser("method", help="生成研究方法（论文 III D）")
    _add_common(p)
    p.add_argument("--mode", default="fast", choices=["fast", "cmbagent"])

    # results
    p = sub.add_parser("results", help="执行分析、写代码、画图（论文 III E）")
    _add_common(p)

    # paper
    p = sub.add_parser("paper", help="撰写论文（论文 III F）")
    _add_common(p)
    p.add_argument("--journal", default=DEFAULT_JOURNAL.value,
                       choices=[j.value for j in Journal])
    # 默认 None 表示"沿用 RunConfig 的设置"（默认为开启，与上游一致）。
    # 用 store_true 会把 False 显式传给 get_paper，从而静默覆盖配置里的默认值。
    p.add_argument("--add-citations", dest="add_citations", action="store_true",
                   default=None, help="强制添加引用")
    p.add_argument("--no-citations", dest="add_citations", action="store_false",
                   help="不添加引用（论文指出引用未校验支持度）")
    p.add_argument("--keyword-source", default="UNESCO", choices=["UNESCO", "AAAI", "AAS"])
    p.add_argument("--n-keywords", type=int, default=8)

    # review
    p = sub.add_parser("review", help="评审论文（论文 III G）")
    _add_common(p)
    p.add_argument("--version", type=int, default=4, help="要评审的论文版本")
    p.add_argument("--pdf", default=None, help="直接指定 PDF 路径")

    # run
    p = sub.add_parser("run", help="端到端运行全部模块")
    _add_common(p)
    p.add_argument("--input", "-i", default=None, help="输入描述文件（若未用 set_data_description）")
    p.add_argument("--idea-mode", default="fast", choices=["fast", "cmbagent"])
    p.add_argument("--method-mode", default="fast", choices=["fast", "cmbagent"])
    p.add_argument("--journal", default=DEFAULT_JOURNAL.value,
                       choices=[j.value for j in Journal])
    p.add_argument("--skip-novelty", action="store_true")
    p.add_argument("--skip-review", action="store_true")
    p.add_argument("--add-citations", dest="add_citations", action="store_true",
                   default=None, help="强制添加引用")
    p.add_argument("--no-citations", dest="add_citations", action="store_false",
                   help="不添加引用")
    p.add_argument("--literature-backend", default="auto",
                   choices=["auto", "semantic_scholar", "crossref", "openalex", "arxiv", "stub"])
    return parser


def cmd_info() -> int:
    print("Denario —— 面向科学发现的多智能体系统（复现版）")
    print()
    print("复现自: Francisco Villaescusa-Navarro et al.,")
    print('        "Denario Project: Deep Knowledge AI Agents for Scientific Discovery",')
    print("        PRX Intelligence 1, 021001 (2026), DOI: 10.1103/kk55-gc95")
    print()
    print("上游代码: https://github.com/Denario-AI/Denario (GPL-3.0)")
    print("本复现复用上游的提示词与 LaTeX 模板（逐字），编排逻辑按论文重新实现，")
    print("可在 Python 3.10 下运行，并支持任意 OpenAI 兼容网关。")
    print()
    print("可用的 LLM 提供者:")
    for name, preset in PROVIDER_PRESETS.items():
        print(f"  {name:10s} base_url={preset['base_url'] or '(SDK 默认)':40s} key={preset['api_key_env']}")
    print()
    print("智能体角色 -> 默认模型（论文 II A: 按任务选模型）:")
    for role, model in sorted(DEFAULT_MODEL_ROLES.items()):
        print(f"  {role:12s} {model}")
    print()
    print("环境变量覆盖:")
    print("  DENARIO_API_KEY           统一 API key")
    print("  DENARIO_BASE_URL          统一 base_url")
    print("  DENARIO_MODEL_<ROLE>      覆盖某个角色的模型，例如 DENARIO_MODEL_ENGINEER")
    print("  DENARIO_LLM_BACKEND=mock  强制使用离线后端")
    print("  SEMANTIC_SCHOLAR_API_KEY  提升文献检索配额")
    print()
    print("模块与论文对应:")
    for name, desc in [
        ("idea", "III B  生成研究构想 (idea_maker / idea_hater)"),
        ("novel", "III C  新颖性检索（产物不进入下游，留给人类判断）"),
        ("method", "III D  生成研究方法"),
        ("results", "III E  Cmbagent Planning & Control 深度分析"),
        ("paper", "III F  撰写论文（4 个版本）"),
        ("review", "III G  多模态评审"),
    ]:
        print(f"  {name:8s} {desc}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # 先把 .env 加载进环境变量，这样 `denario doctor` 与 `denario info`
    # 也能看到用户写在 .env 里的 key/模型设置。
    # （此前只有 Denario 类会调用 load_env，于是 `denario doctor` 报告
    #   "api_key: 缺失" 却仍然去发请求并拿到 401，很误导。）
    from denario.core.config import load_env

    load_env()

    if args.command == "info":
        return cmd_info()

    if args.command == "env":
        from denario.core.doctor import run_doctor

        report, rc = run_doctor(as_json=args.json)
        if args.json:
            print(json.dumps(report.to_dict(), indent=2, ensure_ascii=False))
        return rc

    if args.command == "doctor":
        from denario.core.preflight import main as preflight_main

        argv = ["--provider", args.provider]
        if args.base_url:
            argv += ["--base-url", args.base_url]
        if args.api_key:
            argv += ["--api-key", args.api_key]
        if args.model:
            argv += ["--model", args.model]
        if args.no_vision:
            argv.append("--no-vision")
        if args.json:
            argv.append("--json")
        return preflight_main(argv)

    den = _make_denario(args)

    if args.command == "idea":
        den.set_data_description(args.input)
        result = den.get_idea(mode=args.mode)
        print(json.dumps({"idea": result.idea, "path": result.path,
                          "iterations": result.n_iterations,
                          "seconds": result.elapsed_seconds}, indent=2, ensure_ascii=False))
        return 0

    if args.command == "novel":
        den.llm_config  # noqa: B018 - 触发配置解析
        den.literature_backend = args.literature_backend
        result = den.check_idea(max_iterations=args.max_iterations,
                                num_papers=args.num_papers)
        print(json.dumps({"decision": result.decision, "papers": result.n_papers,
                          "backend": result.backend, "path": result.path,
                          "iterations": result.iterations}, indent=2, ensure_ascii=False))
        return 0

    if args.command == "method":
        result = den.get_method(mode=args.mode)
        print(json.dumps({"path": result.path, "seconds": result.elapsed_seconds},
                         indent=2, ensure_ascii=False))
        return 0

    if args.command == "results":
        result = den.get_results()
        print(json.dumps({"path": result.path, "status": result.status,
                          "plots": result.plots, "evidence": result.evidence,
                          "input_guard": result.input_guard,
                          "seconds": result.elapsed_seconds}, indent=2, ensure_ascii=False))
        return 0 if result.status == "completed" else 2

    if args.command == "paper":
        result = den.get_paper(journal=args.journal, add_citations=args.add_citations,
                               keyword_source=args.keyword_source, n_keywords=args.n_keywords)
        print(json.dumps({"title": result.title, "versions": result.versions,
                          "captions": len(result.captions), "journal": result.journal,
                          "latex_available": result.latex_available,
                          "seconds": result.elapsed_seconds}, indent=2, ensure_ascii=False))
        return 0

    if args.command == "review":
        result = den.referee(paper_version=args.version, pdf_path=args.pdf)
        print(json.dumps({"path": result.path, "score": result.score,
                          "pages": result.n_pages, "self_assessment": True,
                          "seconds": result.elapsed_seconds}, indent=2, ensure_ascii=False))
        return 0

    if args.command == "run":
        if args.input:
            den.set_data_description(args.input)
        den.literature_backend = args.literature_backend
        summary = den.run_end_to_end(
            idea_mode=args.idea_mode,
            method_mode=args.method_mode,
            journal=args.journal,
            check_novelty=not args.skip_novelty,
            review=not args.skip_review,
            add_citations=args.add_citations,
        )
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    parser.error(f"未知命令: {args.command}")
    return 1


if __name__ == "__main__":
    sys.exit(main())

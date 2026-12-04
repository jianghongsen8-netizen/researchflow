"""Denario 主入口 —— 论文第 IV A 节的 Python API。

论文给出的典型脚本::

    from denario import Denario, Journal

    den = Denario(project_dir="project_dir")

    input_text = '''
    Analyze the experimental data stored in /path/to/data.CSV using sklearn and pandas.
    This data includes time-series measurements from a particle detector.
    '''
    den.set_data_description(input_text)

    den.get_idea()        # 生成研究构想
    den.check_idea()      # 检查构想是否新颖
    den.get_method()      # 生成研究计划
    den.get_results()     # 执行计划、写代码、画图、总结结果
    den.get_paper(journal=Journal.JH)    # 撰写论文（Journal of Hydrology）
    den.referee()         # 评审论文

本类保留同一套方法名与语义，并额外支持::

    den.set_idea() / den.set_method()    # 由用户直接提供想法与方法
    den.get_idea(mode="fast" | "cmbagent")
    den.get_method(mode="fast" | "cmbagent")

用 ``mock`` 提供者可以在无网络、无密钥的条件下验证整条流水线::

    den = Denario(project_dir="proj", provider="mock")
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from denario.core.config import LLMConfig, RunConfig, build_backend, load_env
from denario.core.journal import DEFAULT_JOURNAL, Journal
from denario.core.state import Files, ProjectState, build_prompt_file_map
from denario.resources.upstream_prompts import RESOURCES_DIR


def _read_first_existing(candidates: list[Path], what: str) -> str:
    """按顺序读取第一个存在的文件；都不存在时给出清晰的错误。"""
    for path in candidates:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    tried = "\n  ".join(str(p) for p in candidates)
    raise FileNotFoundError(
        f"未提供 {what} 文本，且以下默认路径都不存在:\n  {tried}\n"
        f"请传入文本，或用 `denario {'set_idea' if what == 'idea' else 'method'}` "
        f"先把文件放到 <project>/input_files/{what}.md"
    )


class Denario:
    """Denario 多智能体系统的会话入口。"""

    def __init__(
        self,
        project_dir: str | Path,
        *,
        # --- LLM 配置 ---
        provider: str = "paratera",
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        model_roles: dict[str, str] | None = None,
        temperature: float = 0.7,
        max_tokens: int = 4096,
        # --- 运行超参数（论文 II B / III）---
        nsteps: int = 6,
        nreviews: int = 1,
        nrounds: int = 500,
        nfails: int = 3,
        n_idea_iterations: int = 3,
        n_literature_iterations: int = 5,
        literature_papers_per_query: int = 10,
        figure_batch_size: int = 7,
        code_timeout: float = 900.0,
        guard_input_data: bool = True,
        forbid_dummy_data: bool = True,
        keyword_source: str = "UNESCO",
        n_keywords: int = 8,
        writer: str = "scientist",
        verbose: bool = True,
        literature_backend: str = "auto",
    ) -> None:
        load_env(Path(project_dir) if Path(project_dir).is_dir() else Path.cwd())

        self.project_dir = Path(project_dir).resolve()
        self.project_dir.mkdir(parents=True, exist_ok=True)

        self.llm_config = LLMConfig(
            provider=provider,
            base_url=base_url,
            api_key=api_key,
            model=model,
            model_roles=model_roles or {},
            temperature=temperature,
            max_tokens=max_tokens,
        )
        self.run_config = RunConfig(
            nsteps=nsteps,
            nreviews=nreviews,
            nrounds=nrounds,
            nfails=nfails,
            n_idea_iterations=n_idea_iterations,
            n_literature_iterations=n_literature_iterations,
            literature_papers_per_query=literature_papers_per_query,
            figure_batch_size=figure_batch_size,
            code_timeout=code_timeout,
            guard_input_data=guard_input_data,
            forbid_dummy_data=forbid_dummy_data,
            keyword_source=keyword_source,
            n_keywords=n_keywords,
        )
        self.verbose = verbose
        self.literature_backend = literature_backend
        self.writer = writer
        self._backend = None
        self._state: ProjectState | None = None

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    @property
    def backend(self):
        if self._backend is None:
            self._backend = build_backend(self.llm_config)
        return self._backend

    def _make_state(self, module: str) -> ProjectState:
        files = Files.create(self.project_dir, module)
        return ProjectState(
            project_dir=self.project_dir,
            module=module,
            files=files,
            backend=self.backend,
            run_config=self.run_config,
            prompt_files=build_prompt_file_map(files, RESOURCES_DIR),
            writer=self.writer,
        )

    def _run(self, module: str, func, *args, **kwargs):
        """统一的模块执行包装: 构造状态、跑模块、打印用量。"""
        state = self._make_state(module)
        if self.verbose:
            print("=" * 72)
            print(f"Denario :: {module}")
            print(f"  项目目录 : {self.project_dir}")
            print(f"  提供者   : {self.llm_config.provider}")
            print(f"  模型     : {self.llm_config.model or '(default)'}")
            print("=" * 72)
        result = func(state, *args, **kwargs)
        if self.verbose:
            print()
            print(state.usage.summary())
            print("=" * 72)
        self._state = state
        return result

    # ------------------------------------------------------------------
    # 输入
    # ------------------------------------------------------------------
    def set_data_description(self, input_text: str | Path) -> Path:
        """设置输入描述。

        传入字符串时视为**输入描述正文**；传入已存在的文件路径时复制该文件
        （与上游一致: ``set_data_description(f"{project_dir}/input.md")``）。
        """
        files = Files.create(self.project_dir, "idea_generation")
        if isinstance(input_text, Path) or (
            isinstance(input_text, str) and len(input_text) < 4096 and Path(input_text).is_file()
        ):
            source = Path(input_text)
            content = source.read_text(encoding="utf-8")
            # 顺手把数据文件相对路径的基准目录记录成项目目录
        else:
            content = str(input_text)

        files.data_description.write_text(content, encoding="utf-8")
        # 同时写一份 input.md，便于人工查看
        (self.project_dir / "input.md").write_text(content, encoding="utf-8")
        if self.verbose:
            print(f"[Denario] 已设置输入描述 ({len(content)} 字符) -> {files.data_description}")
        return files.data_description

    def set_idea(self, idea: str | None = None) -> Path:
        """由用户直接提供研究构想（论文表 I: idea.md 可由用户提供）。

        查找顺序与论文表 I 的产物布局一致:
        ``<project>/input_files/idea.md``，其次 ``<project>/idea.md``。
        """
        files = Files.create(self.project_dir, "idea_generation")
        if idea is None:
            content = _read_first_existing(
                [files.idea, self.project_dir / "idea.md"],
                "idea",
            )
        else:
            content = idea
        files.idea.write_text(content, encoding="utf-8")
        if self.verbose:
            print(f"[Denario] 已设置 idea ({len(content)} 字符) -> {files.idea}")
        return files.idea

    def set_method(self, method: str | None = None) -> Path:
        """由用户直接提供研究方法（methods.md）。

        查找顺序: ``<project>/input_files/methods.md``，其次
        ``<project>/methods.md``。
        """
        files = Files.create(self.project_dir, "methods_generation")
        if method is None:
            content = _read_first_existing(
                [files.methods, self.project_dir / "methods.md"],
                "methods",
            )
        else:
            content = method
        files.methods.write_text(content, encoding="utf-8")
        if self.verbose:
            print(f"[Denario] 已设置 methods ({len(content)} 字符) -> {files.methods}")
        return files.methods

    def set_results(self, results: str | None = None) -> Path:
        """由用户直接提供结果（results.md）。"""
        files = Files.create(self.project_dir, "analysis")
        if results is None:
            source = self.project_dir / "results.md"
            if not source.is_file():
                raise FileNotFoundError(f"未提供 results 文本，且默认路径 {source} 不存在")
            content = source.read_text(encoding="utf-8")
        else:
            content = results
        files.results.write_text(content, encoding="utf-8")
        if self.verbose:
            print(f"[Denario] 已设置 results ({len(content)} 字符) -> {files.results}")
        return files.results

    # ------------------------------------------------------------------
    # 六个模块
    # ------------------------------------------------------------------
    def get_idea(self, mode: str = "fast", **kwargs):
        """运行 idea 模块。``mode``: ``"fast"``（LangGraph）或 ``"cmbagent"``。"""
        from denario.modules.idea import run_idea

        return self._run("idea_generation", run_idea, mode=mode, **kwargs)

    def check_idea(self, **kwargs):
        """运行 literature 模块，检查构想是否新颖。

        注意（论文 III C）: 产物 ``literature.md`` **不会**被下游模块读取，
        新颖性的最终判断留给人类。
        """
        from denario.modules.literature import run_literature

        kwargs.setdefault("backend", self.literature_backend)
        return self._run("literature", run_literature, **kwargs)

    def get_method(self, mode: str = "fast", **kwargs):
        """运行 methods 模块。``mode``: ``"fast"`` 或 ``"cmbagent"``。"""
        from denario.modules.methods import run_methods

        return self._run("methods_generation", run_methods, mode=mode, **kwargs)

    def get_results(self, **kwargs):
        """运行 analysis 模块: 写代码、执行、画图、总结结果。"""
        from denario.modules.analysis import run_analysis

        return self._run("analysis", run_analysis, **kwargs)

    def get_paper(self, journal: str | Journal = DEFAULT_JOURNAL, **kwargs):
        """运行 paper 模块，产出 4 个版本的 .tex/.pdf。"""
        from denario.modules.paper import run_paper

        return self._run("paper_writing", run_paper, journal=journal, **kwargs)

    def referee(self, **kwargs):
        """运行 review 模块，产出 ``referee.md``。"""
        from denario.modules.review import run_review

        return self._run("referee", run_review, **kwargs)

    # ------------------------------------------------------------------
    # 端到端便捷方法
    # ------------------------------------------------------------------
    def run_end_to_end(
        self,
        *,
        idea_mode: str = "fast",
        method_mode: str = "fast",
        journal: str | Journal = DEFAULT_JOURNAL,
        check_novelty: bool = True,
        review: bool = True,
        add_citations: bool = False,
    ) -> dict[str, Any]:
        """顺序执行全部模块（论文: "by calling sequentially all the above modules,
        Denario will perform near end-to-end scientific research from an input text"）。

        唯一的例外是新颖性评估: 其报告只呈现给用户检查，不自动喂给后续模块。
        """
        started = time.time()
        out: dict[str, Any] = {"steps": {}}

        idea = self.get_idea(mode=idea_mode)
        out["steps"]["idea"] = {"path": idea.path, "seconds": idea.elapsed_seconds}

        if check_novelty:
            lit = self.check_idea()
            out["steps"]["literature"] = {
                "path": lit.path,
                "decision": lit.decision,
                "papers": lit.n_papers,
                "seconds": lit.elapsed_seconds,
                # 论文: 该产物刻意不进入下游
                "consumed_by_downstream": False,
            }

        methods = self.get_method(mode=method_mode)
        out["steps"]["methods"] = {"path": methods.path, "seconds": methods.elapsed_seconds}

        results = self.get_results()
        out["steps"]["analysis"] = {
            "path": results.path,
            "status": results.status,
            "plots": len(results.plots),
            "seconds": results.elapsed_seconds,
        }

        paper = self.get_paper(journal=journal, add_citations=add_citations)
        out["steps"]["paper"] = {
            "versions": [v["tex"] for v in paper.versions],
            "pdf": paper.pdf_path,
            "title": paper.title,
            "seconds": paper.elapsed_seconds,
        }

        if review:
            referee = self.referee(paper_version=4)
            out["steps"]["review"] = {
                "path": referee.path,
                "score": referee.score,
                "seconds": referee.elapsed_seconds,
                "self_assessment": True,
            }

        out["total_seconds"] = round(time.time() - started, 1)
        out["token_usage"] = {
            "calls": self.backend.usage.calls,
            "input": self.backend.usage.ti,
            "output": self.backend.usage.to,
        }
        (self.project_dir / "run_summary.json").write_text(
            json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return out

    # ------------------------------------------------------------------
    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"Denario(project_dir={str(self.project_dir)!r}, "
            f"provider={self.llm_config.provider!r}, "
            f"model={self.llm_config.model!r})"
        )


__all__ = ["Denario", "Journal"]

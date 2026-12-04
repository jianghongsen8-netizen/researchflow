"""Denario 项目状态与产物路径。

产物布局复刻官方实现（``denario/config.py``）与论文表 I：

    <project_dir>/
      input.md                     输入描述（用户提供，也可用 data_description.md）
      input_files/
        data_description.md        输入描述的副本
        idea.md                    idea 模块产物
        literature.md              literature 模块产物
        methods.md                 methods 模块产物
        results.md                 analysis 模块产物
        referee.md                 review 模块产物
        plots/*.png                analysis 模块产出的图
      paper/
        paper_v1.tex ... v4.tex    论文模块的四个版本（论文 III F: 四个检查点）
        paper_v1.pdf ...
        refs.bib
      *_output/                    各模块的日志与中间产物
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from denario.core.backend import LLMBackend, Usage
from denario.core.journal import DEFAULT_JOURNAL

# 文件名常量（与上游 denario/config.py 一致）
INPUT_FILES = "input_files"
PLOTS_FOLDER = "plots"
PAPER_FOLDER = "paper"
DESCRIPTION_FILE = "data_description.md"
IDEA_FILE = "idea.md"
METHOD_FILE = "methods.md"
RESULTS_FILE = "results.md"
LITERATURE_FILE = "literature.md"
REFEREE_FILE = "referee.md"

MODULE_OUTPUT_DIRS = {
    "idea_generation": "idea_generation_output",
    "literature": "literature_output",
    "methods_generation": "methods_generation_output",
    "analysis": "analysis_output",
    "paper_writing": "paper_writing_output",
    "referee": "referee_output",
}


@dataclass
class Files:
    """一次会话涉及的全部路径。"""

    folder: Path
    input_files: Path
    module_output: Path
    plots: Path
    paper_folder: Path

    data_description: Path
    idea: Path
    literature: Path
    methods: Path
    results: Path
    referee: Path
    paper_versions: list[Path]

    llm_calls: Path
    stream_log: Path
    error: Path

    @classmethod
    def create(cls, project_dir: str | Path, module: str) -> "Files":
        folder = Path(project_dir).resolve()
        input_files = folder / INPUT_FILES
        module_output = folder / MODULE_OUTPUT_DIRS[module]
        plots = input_files / PLOTS_FOLDER
        paper_folder = folder / PAPER_FOLDER
        for path in (folder, input_files, module_output, plots, paper_folder):
            path.mkdir(parents=True, exist_ok=True)

        # 每次调用某模块都开启一个新的会话日志。
        # （否则同一模块跑第二次时，events.jsonl 会与上一次的记录混在一起，
        #   时间戳从 0 重新开始，排查问题时极易误判——这是实跑中踩过的坑。）
        for name in ("events.jsonl", "LLM_calls.txt", "Error.txt"):
            stale = module_output / name
            if stale.exists():
                try:
                    stale.unlink()
                except OSError:
                    # 旧日志文件被别的进程占着就跳过，不阻塞本次运行
                    pass

        stem = module.split("_")[0]
        return cls(
            folder=folder,
            input_files=input_files,
            module_output=module_output,
            plots=plots,
            paper_folder=paper_folder,
            data_description=input_files / DESCRIPTION_FILE,
            idea=input_files / IDEA_FILE,
            literature=input_files / LITERATURE_FILE,
            methods=input_files / METHOD_FILE,
            results=input_files / RESULTS_FILE,
            referee=input_files / REFEREE_FILE,
            paper_versions=[paper_folder / f"paper_v{i}.tex" for i in (1, 2, 3, 4)],
            llm_calls=module_output / "LLM_calls.txt",
            stream_log=module_output / f"{stem}.log",
            error=module_output / "Error.txt",
        )


@dataclass
class Idea:
    """idea 模块状态（对应上游 IDEA TypedDict）。"""

    iteration: int = 0
    total_iterations: int = 4
    previous_ideas: str = ""
    idea: str = ""
    criticism: str = ""


@dataclass
class Literature:
    """literature 模块状态（对应上游 LITERATURE TypedDict）。"""

    iteration: int = 0
    max_iterations: int = 7
    query: str = ""
    decision: str = ""
    papers: str = ""
    next_agent: str = ""
    messages: str = ""
    num_papers: int = 0


@dataclass
class Referee:
    paper_version: int = 2
    report: str = ""
    images: list[str] = field(default_factory=list)


@dataclass
class Paper:
    """paper 模块状态（对应上游 PAPER TypedDict）。"""

    Title: str = ""
    Abstract: str = ""
    Keywords: str = ""
    Introduction: str = ""
    Methods: str = ""
    Results: str = ""
    Conclusions: str = ""
    References: str = ""
    summary: str = ""
    journal: str = DEFAULT_JOURNAL.value
    add_citations: bool = False
    cmbagent_keywords: bool = False
    LaTeX_code: str = ""
    LaTeX_error: str = ""
    Keywords_list: str = ""


@dataclass
class ProjectState:
    """贯穿一次会话的共享状态。

    对应上游 ``GraphState``: 用普通对象取代 TypedDict，便于在 Python 3.10 下
    无需 LangGraph 也能在模块间传递状态。提示词函数期望
    ``state['idea']['idea']`` 这样的字典式访问，因此这里提供 ``__getitem__``。
    """

    project_dir: Path
    module: str
    files: Files
    backend: LLMBackend
    run_config: Any
    #: 提示词函数需要 ``state['files']['X']`` 这种字符串路径
    prompt_files: dict[str, str] = field(default_factory=dict)

    idea: Idea = field(default_factory=Idea)
    literature: Literature = field(default_factory=Literature)
    referee: Referee = field(default_factory=Referee)
    paper: Paper = field(default_factory=Paper)

    data_description: str = ""
    idea_text: str = ""      # idea.md 的内容（供提示词使用）
    methods_text: str = ""   # methods.md 的内容
    results_text: str = ""   # results.md 的内容
    writer: str = "scientist"
    task: str = ""
    messages: list[dict] = field(default_factory=list)
    start_time: float = field(default_factory=time.time)

    # ---- 提示词适配 ----------------------------------------------------
    @property
    def usage(self) -> Usage:
        return self.backend.usage

    def as_prompt_state(self) -> dict[str, Any]:
        """构造提示词函数所需的 Mapping。

        上游提示词访问 ``state['idea']['Idea']``、``state['data_description']``、
        ``state['files']['AAS_keywords']`` 等；这里映射到本复现的字段。
        """
        idea_mapping = {
            "iteration": self.idea.iteration,
            "total_iterations": self.idea.total_iterations,
            "previous_ideas": self.idea.previous_ideas,
            "idea": self.idea.idea,
            "criticism": self.idea.criticism,
            # paper_agents 使用大写键
            "Idea": self.idea_text or self.idea.idea,
            "Methods": self.methods_text,
            "Results": self.results_text,
        }
        literature_mapping = {
            "iteration": self.literature.iteration,
            "max_iterations": self.literature.max_iterations,
            "query": self.literature.query,
            "decision": self.literature.decision,
            "papers": self.literature.papers,
            "next_agent": self.literature.next_agent,
            "messages": self.literature.messages,
            "num_papers": self.literature.num_papers,
        }
        paper_mapping = asdict(self.paper)
        paper_mapping["Keywords_list"] = self.paper.Keywords_list
        return {
            "idea": idea_mapping,
            "literature": literature_mapping,
            "paper": paper_mapping,
            "referee": {
                "paper_version": self.referee.paper_version,
                "report": self.referee.report,
                "images": self.referee.images,
            },
            "files": dict(self.prompt_files),
            "data_description": self.data_description,
            "writer": self.writer,
            "task": self.task,
            "latex": {"section_to_fix": ""},
            "params": {"num_keywords": getattr(self.run_config, "n_keywords", 8)},
            "keys": None,
            "messages": self.messages,
        }

    # ---- 日志 ----------------------------------------------------------
    def log_llm_call(self, resp) -> None:
        self.files.llm_calls.parent.mkdir(parents=True, exist_ok=True)
        with self.files.llm_calls.open("a", encoding="utf-8") as fh:
            fh.write(
                f"{resp.input_tokens} {resp.output_tokens} "
                f"{self.usage.ti} {self.usage.to}\n"
            )

    def write_stream(self, text: str) -> None:
        self.files.stream_log.parent.mkdir(parents=True, exist_ok=True)
        with self.files.stream_log.open("a", encoding="utf-8") as fh:
            fh.write(text)

    def dump_usage(self) -> None:
        path = self.files.module_output / "token_usage.json"
        path.write_text(
            json.dumps(
                {
                    "calls": self.usage.calls,
                    "total_input_tokens": self.usage.ti,
                    "total_output_tokens": self.usage.to,
                    "per_model": self.usage.per_model,
                    "elapsed_seconds": round(time.time() - self.start_time, 1),
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    # ---- 便捷访问 ------------------------------------------------------
    def read_input_description(self) -> str:
        """读取输入描述。

        官方实现要求用户先调用 ``set_data_description``；为便于 CLI 直接运行，
        这里在缺失时回退到 ``input.md``。
        """
        for candidate in (self.files.data_description, self.files.folder / "input.md"):
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8")
                if candidate is not self.files.data_description:
                    self.files.data_description.write_text(text, encoding="utf-8")
                self.data_description = text
                return text
        raise FileNotFoundError(
            f"找不到输入描述文件（已尝试 {self.files.data_description} 与 "
            f"{self.files.folder / 'input.md'}）。请先调用 set_data_description()。"
        )

    def read_idea(self) -> str:
        if not self.files.idea.is_file():
            raise FileNotFoundError(
                f"找不到 {self.files.idea}。请先运行 idea 模块，或调用 set_idea() 提供。"
            )
        self.idea_text = self.files.idea.read_text(encoding="utf-8")
        return self.idea_text

    def read_methods(self) -> str:
        if not self.files.methods.is_file():
            raise FileNotFoundError(
                f"找不到 {self.files.methods}。请先运行 methods 模块，或调用 set_method() 提供。"
            )
        self.methods_text = self.files.methods.read_text(encoding="utf-8")
        return self.methods_text

    def read_results(self) -> str:
        if not self.files.results.is_file():
            raise FileNotFoundError(
                f"找不到 {self.files.results}。请先运行 analysis 模块，或调用 set_results() 提供。"
            )
        self.results_text = self.files.results.read_text(encoding="utf-8")
        return self.results_text

    def list_plots(self) -> list[Path]:
        if not self.files.plots.is_dir():
            return []
        exts = {".png", ".jpg", ".jpeg", ".pdf"}
        return sorted(
            p for p in self.files.plots.iterdir() if p.is_file() and p.suffix.lower() in exts
        )

    def resolve_data_paths(self) -> list[Path]:
        """从输入描述中解析出被引用的本地数据文件路径。

        用于论文 VI A 所述的守卫：在编写分析代码前确认输入数据确实可读。
        """
        import re

        text = self.data_description or ""
        candidates: list[str] = []
        # 绝对 Windows / POSIX 路径，以及带扩展名的相对路径
        patterns = [
            r"[A-Za-z]:\\[^\s\"'`*<>|]+",
            r"/(?:[\w.\-]+/)+[\w.\-]+",
            r"[\w.\-/\\]+\.(?:csv|tsv|txt|json|npy|npz|h5|hdf5|fits|parquet|xlsx|dat)",
        ]
        for pattern in patterns:
            candidates += re.findall(pattern, text)

        found: list[Path] = []
        seen: set[str] = set()
        for raw in candidates:
            cleaned = raw.rstrip(".,;:)]}\"'`")
            if cleaned in seen:
                continue
            seen.add(cleaned)
            path = Path(cleaned)
            if not path.is_absolute():
                path = self.files.folder / path
            if path.exists() and path.is_file():
                found.append(path)
        return found

    def log_event(self, event: str, **payload) -> None:
        """把编排事件写入 analysis/idea 等模块的日志，便于事后审查。"""
        path = self.files.module_output / "events.jsonl"
        record = {"t": round(time.time() - self.start_time, 2), "event": event}
        record.update(payload)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def build_prompt_file_map(files: Files, resources_dir: Path) -> dict[str, str]:
    """构造提示词函数里 ``state['files'][...]`` 需要的字符串路径表。"""
    return {
        "Folder": str(files.folder),
        "data_description": str(files.data_description),
        "LLM_calls": str(files.llm_calls),
        "Temp": str(files.module_output),
        "idea": str(files.idea),
        "methods": str(files.methods),
        "literature": str(files.literature),
        "referee_report": str(files.referee),
        "Results": str(files.results),
        "AAS_keywords": str(resources_dir / "LaTeX" / "AAS_keywords.txt"),
        "LaTeX_err": str(files.module_output / "latex_err.txt"),
        "module_folder": files.module_output.name,
        "f_stream": str(files.stream_log),
    }


def ensure_env() -> None:
    """让生成的子进程可以 import 本包（analysis 模块执行代码时需要）。"""
    root = str(Path(__file__).resolve().parent.parent.parent)
    pythonpath = os.environ.get("PYTHONPATH", "")
    if root not in pythonpath.split(os.pathsep):
        os.environ["PYTHONPATH"] = root + (os.pathsep + pythonpath if pythonpath else "")

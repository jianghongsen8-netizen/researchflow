"""Denario 前端：把命令行流水线包成一个网页。

设计要点
--------
1. **整条流水线要跑约 1 小时**（论文自己的数字是每篇草稿约 30 分钟，共享网关更慢）。
   因此任务不能同步等待，必须后台跑 + 前端轮询进度。
2. **用子进程而不是线程**。理由有两个：``denario`` 的分析阶段会真的执行模型写出的
   代码（可能占用大量 CPU），而 Python 的 GIL 会让它和 Web 服务互相拖慢；
   另外子进程能干净地隔离崩溃——模型写出的脚本出错不该把 Web 服务一起带走。
   ``sys.executable -m denario.web.worker`` 就是那个子进程的入口。
3. **日志靠追加写文件**，前端按字节偏移增量拉取。这样刷新页面、关掉浏览器都不丢进度。
4. **产物直接读盘**。论文/报告/图都在项目目录里，不需要额外状态。

安全边界
--------
本服务只监听 ``127.0.0.1``，且**只允许操作项目根目录下的项目**——
所有涉及路径的接口都会把用户输入解析后校验是否落在根目录内（``_safe_project``），
防止 ``../`` 之类的路径穿越。任务目录名也做了白名单字符过滤。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse

ROOT = Path(__file__).resolve().parents[2]

from denario.core.config import DEFAULT_MODEL_ROLES  # noqa: E402
from denario.core.journal import DEFAULT_JOURNAL, all_journals  # noqa: E402
from denario.web import dataset  # noqa: E402

# --------------------------------------------------------------------------
# 项目与任务管理
# --------------------------------------------------------------------------

PROJECTS_DIR = ROOT / "web_projects"
STAGES = ["idea", "literature", "methods", "analysis", "paper", "review"]

_NAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff]{1,64}$")

#: 上传文件的后缀白名单。拒绝可执行文件，避免把项目目录变成投放点。
UPLOAD_SUFFIXES = {
    ".csv", ".tsv", ".txt", ".dat", ".json", ".jsonl", ".yaml", ".yml", ".md",
    ".npy", ".npz", ".h5", ".hdf5", ".fits", ".parquet", ".xlsx", ".xls",
    ".png", ".jpg", ".jpeg", ".pdf", ".zip",
}
MAX_UPLOAD_BYTES = 200 * 1024 * 1024      # 单个文件 200 MB
MAX_UPLOAD_FILES = 40


def _safe_project(name: str) -> Path:
    """把项目名解析成 PROJECTS_DIR 下的路径，并确保没有越界。"""
    if not _NAME_RE.match(name or ""):
        raise HTTPException(400, f"项目名不合法: {name!r}（只允许中英文、数字、_ 、-）")
    path = (PROJECTS_DIR / name).resolve()
    if not str(path).startswith(str(PROJECTS_DIR.resolve())):
        raise HTTPException(400, "项目路径越出根目录")
    return path


def _safe_file_in(project: Path, rel: str) -> Path:
    """把相对路径解析到 ``project`` 内，越界就抛 400。

    ## 为什么抽成函数

    原先这段校验**内联在** ``get_file`` 里，而 ``tests/test_web_frontend.py``
    为了测它，把逻辑**照抄了一遍**：

        target = (proj / rel).resolve()
        inside = str(target).startswith(str(proj.resolve()))

    抄件与正本各走各的，于是抄件里那句断言在 Linux 上必然失败 ——
    因为 ``"..\\..\\windows\\win.ini"`` 里的**反斜杠在 Linux 上不是路径分隔符**，
    ``resolve()`` 把它当普通文件名字符，路径根本没越界，断言却要求它越界。
    测试于是报出"越界路径未被拦截"，而产品在 Linux 上其实没有这个漏洞。

    抽成函数之后，测试可以直接调**正本**，不必再维护一份抄件：
    抄件一旦与正本不同步，测试给的就是假结论。
    """
    target = (project / rel).resolve()
    if not str(target).startswith(str(project.resolve())):
        raise HTTPException(400, "路径越出项目目录")
    return target


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


@dataclass
class Job:
    """一个后台流水线任务。"""

    project: str
    pid: int | None = None
    stage: str = "idea"
    status: str = "running"          # running / done / failed / aborted / stopped
    message: str = ""
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    log_path: str = ""
    options: dict = field(default_factory=dict)

    @property
    def elapsed(self) -> float:
        return (self.finished_at or time.time()) - self.started_at

    def to_dict(self) -> dict:
        d = asdict(self)
        d["elapsed"] = round(self.elapsed, 1)
        # 进程是否还活着（防止 UI 一直显示 running）
        alive = False
        if self.pid:
            try:
                os.kill(self.pid, 0)
                alive = True
            except (OSError, ProcessLookupError):
                alive = False
        d["alive"] = alive
        return d


#: 内存中的任务表（单机单用户，够用；持久状态在磁盘上）
_jobs: dict[str, Job] = {}
_jobs_lock = threading.Lock()


def _job_file(project: Path) -> Path:
    return project / "web_job.json"


def _load_job(project_name: str) -> Job | None:
    """先看内存，再回落到磁盘（这样重启 Web 服务也不丢任务状态）。"""
    with _jobs_lock:
        if project_name in _jobs:
            return _jobs[project_name]
    project = _safe_project(project_name)
    data = _read_json(_job_file(project), None)
    if not data:
        return None
    # 只取 dataclass 的字段。``elapsed`` 是派生属性（由 started_at/finished_at 算出），
    # 落盘时写进去只是为了方便人看，读回来时**必须丢掉**——它是 property，
    # 赋值会抛 AttributeError。
    job = Job(**{k: v for k, v in data.items() if k in Job.__dataclass_fields__})
    return job


def _save_job(job: Job) -> None:
    project = _safe_project(job.project)
    payload = asdict(job)
    payload["elapsed"] = round(job.elapsed, 1)
    _write_json(_job_file(project), payload)


# --------------------------------------------------------------------------
# 产物扫描
# --------------------------------------------------------------------------


def _artifact_list(project: Path) -> dict:
    """把项目目录里的产物整理成前端能直接渲染的结构。"""
    def size(p: Path) -> int:
        try:
            return p.stat().st_size
        except OSError:
            return 0

    files: dict[str, dict] = {}
    mapping = {
        "idea": project / "input_files" / "idea.md",
        "literature": project / "input_files" / "literature.md",
        "methods": project / "input_files" / "methods.md",
        "results": project / "input_files" / "results.md",
        "referee": project / "input_files" / "referee.md",
        "data_description": project / "input_files" / "data_description.md",
    }
    for key, path in mapping.items():
        if path.is_file():
            files[key] = {
                "path": str(path.relative_to(project)).replace("\\", "/"),
                "bytes": size(path),
                "mtime": path.stat().st_mtime,
            }

    plots_dir = project / "input_files" / "plots"
    plots = []
    if plots_dir.is_dir():
        for p in sorted(plots_dir.glob("*.png")):
            plots.append({
                "name": p.name,
                "path": str(p.relative_to(project)).replace("\\", "/"),
                "bytes": size(p),
            })

    paper_dir = project / "paper"
    papers = []
    if paper_dir.is_dir():
        for tex in sorted(paper_dir.glob("paper_v*.tex")):
            version = tex.stem.replace("paper_v", "")
            pdf = tex.with_suffix(".pdf")
            papers.append({
                "version": version,
                "tex": str(tex.relative_to(project)).replace("\\", "/"),
                "pdf": str(pdf.relative_to(project)).replace("\\", "/") if pdf.is_file() else None,
                "pdf_bytes": size(pdf) if pdf.is_file() else 0,
                "mtime": tex.stat().st_mtime,
            })
        refs = paper_dir / "refs.bib"
        if refs.is_file():
            files["refs_bib"] = {
                "path": str(refs.relative_to(project)).replace("\\", "/"),
                "bytes": size(refs),
                "mtime": refs.stat().st_mtime,
            }

    summary = _read_json(project / "run_summary.json", None)
    return {"files": files, "plots": plots, "papers": papers, "summary": summary}


def _iter_stage_events(project: Path) -> list[dict]:
    """汇总各阶段 events.jsonl 里的关键事件，给前端做时间线。"""
    events: list[dict] = []
    for name in ("idea_generation_output", "literature_output",
                 "methods_generation_output", "analysis_output",
                 "paper_writing_output", "review_output"):
        f = project / name / "events.jsonl"
        if not f.is_file():
            continue
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            obj.setdefault("stage", name.replace("_output", ""))
            events.append(obj)
    events.sort(key=lambda e: e.get("t") or 0)
    return events[-400:]


# --------------------------------------------------------------------------
# FastAPI
# --------------------------------------------------------------------------


class UTF8JSONResponse(JSONResponse):
    """JSON 响应显式带上 ``charset=utf-8``。

    ## 为什么需要自己写一个

    Starlette 的 ``JSONResponse`` 默认 ``media_type = "application/json"``，
    **不带 charset**。而 JSON 里我们的字段大量是中文（期刊标签、项目名、
    研究需求、事件说明）。

    浏览器和 Python 的 json 模块会正确按 UTF-8 解码，所以**功能一直是对的** ——
    但很多非浏览器客户端在 Content-Type 没有 charset 时按 Latin-1 解，
    于是"潮汐效应"显示成"æ½®æ±æåº"。

    这个现象真发生过，而且**极难定性**：看起来像"服务端编码坏了"，
    实际是客户端按错了编码。当时是靠 ``tools/check_frontend_encoding.py``
    比对原始字节才排除掉服务端的嫌疑的 —— 那次判断结论是"服务端没问题"，
    但**没有顺手把 charset 补上**，于是同样的乱码还会再让人查一遍。

    按 RFC 8259，JSON 的默认编码就是 UTF-8，所以显式声明不会与任何
    合规客户端冲突，只是把"本来该默认成立的事"写明白。
    """

    media_type = "application/json; charset=utf-8"


app = FastAPI(
    title="Denario 前端",
    docs_url="/api/docs",
    redoc_url=None,
    default_response_class=UTF8JSONResponse,
)


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    page = Path(__file__).parent / "static" / "index.html"
    if not page.is_file():
        return HTMLResponse("<h1>缺少 static/index.html</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"))


@app.get("/api/health")
def health() -> dict:
    return {
        "ok": True,
        "root": str(ROOT),
        "projects_dir": str(PROJECTS_DIR),
        "python": sys.executable,
        "models": DEFAULT_MODEL_ROLES,
        "tectonic": (ROOT / "tools" / "bin" / "tectonic.exe").is_file(),
        # 期刊清单连同"是否用上出版社官方模板"一起给前端。
        # 前端据此如实提示"这是通用排版"而不是假装是最终版式。
        "journals": all_journals(),
    }


@app.get("/api/projects")
def list_projects() -> dict:
    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(PROJECTS_DIR.iterdir()):
        if not p.is_dir():
            continue
        job = _load_job(p.name)
        arts = _artifact_list(p)
        out.append({
            "name": p.name,
            "mtime": p.stat().st_mtime,
            "job": job.to_dict() if job else None,
            "has_input_md": (p / "input.md").is_file(),
            "stages_done": sorted(arts["files"].keys()),
            "n_plots": len(arts["plots"]),
            "n_paper_versions": len(arts["papers"]),
        })
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return {"projects": out}


@app.post("/api/projects")
def create_project(name: str = Form(...), question: str = Form("")) -> dict:
    project = _safe_project(name)
    if project.exists():
        raise HTTPException(400, f"项目 {name!r} 已存在")
    (project / "data").mkdir(parents=True)
    (project / "input.md").write_text(
        dataset.build_input_md(question, [], project), encoding="utf-8"
    )
    return {"ok": True, "project": name, "path": str(project)}


@app.post("/api/projects/{name}/files")
async def upload_files(name: str, files: list[UploadFile] = File(...)) -> dict:
    project = _safe_project(name)
    if not project.is_dir():
        raise HTTPException(404, f"项目 {name!r} 不存在，请先创建")
    if len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(400, f"一次最多上传 {MAX_UPLOAD_FILES} 个文件")

    saved, rejected = [], []
    data_dir = project / "data"
    data_dir.mkdir(exist_ok=True)
    for uf in files:
        # 只取文件名，丢掉客户端可能带来的任何目录成分
        raw = Path(uf.filename or "").name
        if not raw:
            continue
        suffix = Path(raw).suffix.lower()
        if suffix not in UPLOAD_SUFFIXES:
            rejected.append({"name": raw, "reason": f"不支持的后缀 {suffix}"})
            continue
        dest = data_dir / raw
        size = 0
        try:
            with dest.open("wb") as fh:
                while True:
                    chunk = await uf.read(1 << 20)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise ValueError(f"超过 {MAX_UPLOAD_BYTES // 1024 // 1024} MB")
                    fh.write(chunk)
        except Exception as exc:
            dest.unlink(missing_ok=True)
            rejected.append({"name": raw, "reason": str(exc)})
            continue
        finally:
            await uf.close()
        saved.append({"name": raw, "bytes": size})
    return {"ok": True, "saved": saved, "rejected": rejected}


@app.get("/api/projects/{name}/inspect")
def inspect_project(name: str) -> dict:
    """探测数据文件，返回结构 + 生成好的 input.md 草稿。"""
    project = _safe_project(name)
    if not project.is_dir():
        raise HTTPException(404, "项目不存在")
    infos = dataset.scan_files(project)
    return {
        "files": [
            {
                "relpath": f.relpath,
                "kind": f.kind,
                "bytes": f.size_bytes,
                "n_rows": f.n_rows,
                "n_cols": f.n_cols,
                "notes": f.notes,
                "error": f.error,
                "columns": [
                    {
                        "name": c.name, "dtype": c.dtype,
                        "n_missing": c.n_missing,
                        "minimum": c.minimum, "maximum": c.maximum,
                        "mean": c.mean, "std": c.std,
                        "samples": c.samples,
                        "describe": c.describe(),
                        "guess": dataset.guess_quantity_unit(c.name),
                    }
                    for c in f.columns
                ],
            }
            for f in infos
        ]
    }


@app.post("/api/projects/{name}/input")
def write_input(
    name: str,
    question: str = Form(""),
    extra_notes: str = Form(""),
    input_md: str | None = Form(None),
) -> dict:
    """写入 input.md。传了 ``input_md`` 就用它（用户编辑过的），否则自动生成。"""
    project = _safe_project(name)
    if not project.is_dir():
        raise HTTPException(404, "项目不存在")
    if input_md is not None and input_md.strip():
        text = input_md
    else:
        infos = dataset.scan_files(project)
        text = dataset.build_input_md(question, infos, project, extra_notes=extra_notes)
    (project / "input.md").write_text(text, encoding="utf-8")
    return {"ok": True, "bytes": len(text.encode("utf-8")), "input_md": text}


@app.get("/api/projects/{name}/input", response_class=PlainTextResponse)
def read_input(name: str) -> str:
    project = _safe_project(name)
    f = project / "input.md"
    if not f.is_file():
        raise HTTPException(404, "还没有 input.md")
    return f.read_text(encoding="utf-8")


@app.post("/api/projects/{name}/run")
def start_run(
    name: str,
    stages: str = Form("methods,analysis,paper,review"),
    journal: str = Form(DEFAULT_JOURNAL.value),
    nsteps: int = Form(6),
    idea_mode: str = Form("fast"),
    method_mode: str = Form("fast"),
    review_version: int = Form(4),
    add_citations: bool = Form(True),
) -> dict:
    """启动后台流水线子进程。立即返回，前端靠 /status 轮询。"""
    project = _safe_project(name)
    if not project.is_dir():
        raise HTTPException(404, "项目不存在")
    if not (project / "input.md").is_file():
        raise HTTPException(400, "还没有 input.md，请先生成并确认数据说明")

    with _jobs_lock:
        existing = _jobs.get(name)
        if existing and existing.status == "running" and existing.to_dict()["alive"]:
            raise HTTPException(409, f"项目 {name!r} 已有任务在跑")

    chosen = [s.strip() for s in stages.split(",") if s.strip() in STAGES]
    if not chosen:
        raise HTTPException(400, f"没有有效的阶段。可选: {', '.join(STAGES)}")

    job = Job(
        project=name,
        stage=chosen[0],
        status="running",
        message="启动中…",
        log_path=str(project / "web_run.log"),
        options={
            "stages": chosen, "journal": journal, "nsteps": nsteps,
            "idea_mode": idea_mode, "method_mode": method_mode,
            "review_version": review_version, "add_citations": add_citations,
        },
    )
    (project / "web_run.log").write_text("", encoding="utf-8")

    cmd = [
        sys.executable, "-m", "denario.web.worker",
        "--project", str(project),
        "--stages", ",".join(chosen),
        "--journal", journal,
        "--nsteps", str(nsteps),
        "--idea-mode", idea_mode,
        "--method-mode", method_mode,
        "--review-version", str(review_version),
    ]
    if add_citations:
        cmd.append("--add-citations")

    creationflags = 0
    if os.name == "nt":
        # 独立进程组，方便整组终止（分析阶段可能拉起子进程）
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP

    log_fh = (project / "web_run.log").open("ab")
    proc = None
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(ROOT), stdout=log_fh, stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
    except Exception as exc:
        log_fh.close()
        raise HTTPException(500, f"无法启动任务: {exc}") from exc
    # 父进程不再需要这个句柄；子进程持有自己的副本，关掉父进程的不会影响它。
    # 不关的话每次启动都泄漏一个文件描述符。
    log_fh.close()

    job.pid = proc.pid
    job.message = "运行中"
    with _jobs_lock:
        _jobs[name] = job
    _save_job(job)

    # 后台线程守候进程退出，把状态落盘
    def _wait() -> None:
        code = proc.wait()
        with _jobs_lock:
            cur = _jobs.get(name)
            if cur is not None:
                cur.finished_at = time.time()
                cur.status = "done" if code == 0 else ("aborted" if code == 2 else "failed")
                cur.message = f"退出码 {code}"
                _save_job(cur)

    threading.Thread(target=_wait, daemon=True).start()
    return {"ok": True, "pid": proc.pid, "stages": chosen}


@app.get("/api/projects/{name}/status")
def run_status(name: str, offset: int = 0) -> dict:
    """任务状态 + 增量日志。``offset`` 是前端已读到的字节数。"""
    project = _safe_project(name)
    job = _load_job(name)
    log_path = project / "web_run.log"
    chunk, new_offset = "", offset
    if log_path.is_file():
        size = log_path.stat().st_size
        if offset > size:      # 日志被重置过
            offset = 0
        with log_path.open("rb") as fh:
            fh.seek(offset)
            data = fh.read(512 * 1024)
            new_offset = offset + len(data)
            chunk = data.decode("utf-8", errors="replace")
    return {
        "job": job.to_dict() if job else None,
        "log": chunk,
        "offset": new_offset,
        "artifacts": _artifact_list(project),
        # 阶段依赖：前端据此禁用还不能跑的阶段，并说明原因。
        # 实跑踩过的坑——只勾 methods 不勾 idea，methods 会因为没有 idea.md 直接失败。
        "prereq": {
            "has_input_md": (project / "input.md").is_file(),
            "has_idea": (project / "input_files" / "idea.md").is_file(),
        },
    }


@app.post("/api/projects/{name}/stop")
def stop_run(name: str) -> dict:
    project = _safe_project(name)  # noqa: F841 - 该调用有副作用（校验/记录/预置状态），返回值刻意不用
    job = _load_job(name)
    if not job or not job.pid:
        raise HTTPException(404, "没有正在运行的任务")
    killed = False
    try:
        if os.name == "nt":
            # /T 连子进程一起杀：分析阶段可能正在跑模型写出的脚本
            subprocess.run(["taskkill", "/PID", str(job.pid), "/T", "/F"],
                           capture_output=True, timeout=30)
        else:
            os.killpg(os.getpgid(job.pid), 15)
        killed = True
    except Exception as exc:
        raise HTTPException(500, f"停止失败: {exc}") from exc
    job.status = "stopped"
    job.message = "已被用户停止"
    job.finished_at = time.time()
    with _jobs_lock:
        _jobs[name] = job
    _save_job(job)
    return {"ok": True, "killed": killed}


@app.get("/api/projects/{name}/events")
def project_events(name: str) -> dict:
    project = _safe_project(name)
    return {"events": _iter_stage_events(project)}


@app.get("/api/projects/{name}/file")
def get_file(name: str, path: str) -> FileResponse:
    """按相对路径取文件（只允许项目目录内的文件）。"""
    project = _safe_project(name)
    target = _safe_file_in(project, path)
    if not target.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(target)


@app.delete("/api/projects/{name}")
def delete_project(name: str, confirm: str = "") -> dict:
    project = _safe_project(name)
    if confirm != name:
        raise HTTPException(400, "需要 confirm=<项目名> 才能删除")
    if not project.is_dir():
        raise HTTPException(404, "项目不存在")
    with _jobs_lock:
        _jobs.pop(name, None)
    shutil.rmtree(project)
    return {"ok": True, "deleted": name}


def main() -> int:
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="启动 Denario 前端")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()

    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    print("=" * 68)
    print("  Denario 前端")
    print(f"  项目根目录 : {PROJECTS_DIR}")
    print(f"  打开地址   : http://{args.host}:{args.port}")
    print("=" * 68)
    uvicorn.run(
        "denario.web.app:app" if args.reload else app,
        host=args.host, port=args.port, reload=args.reload, log_level="info",
    )
    return 0


__all__ = ["app", "main"]


if __name__ == "__main__":
    raise SystemExit(main())

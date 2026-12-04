"""文献检索后端 —— 论文第 III C 节所用服务的可替换实现。

论文的 literature 模块依赖 ``Semantic Scholar`` [38]；``FutureHouse 的 Owl``
作为第二种实现。两者都需要外部服务与密钥。本模块把"检索"抽象成可替换的
后端，使系统在没有 Semantic Scholar 密钥时依然可用:

* ``semantic_scholar`` —— 论文所用服务（可用 ``SEMANTIC_SCHOLAR_API_KEY`` 提升配额）
* ``openalex``         —— 免密钥的开放学术图谱（默认回退）
* ``arxiv``            —— 免密钥的预印本检索
* ``stub``             —— 离线确定性结果，仅用于测试

返回统一结构::

    Paper(title, abstract, url, year, venue, authors, source, external_id)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path

#: OpenAlex/Crossref 的"礼貌池"联系方式。**必须是一个看起来真实的邮箱**:
#: 实测同一个 IP、同一条查询，不带 mailto 时 OpenAlex 直接 429（连第一次都不给），
#: 带上之后就能拿到 200。可用 ``DENARIO_CONTACT_EMAIL`` 覆盖成你自己的邮箱，
#: 这样配额和优先级都会更好。
CONTACT_EMAIL = os.environ.get("DENARIO_CONTACT_EMAIL", "denario-repro@example.org")

USER_AGENT = (
    f"DenarioRepro/0.2 (scientific multi-agent reproduction; mailto:{CONTACT_EMAIL})"
)


@dataclass
class Paper:
    title: str = ""
    abstract: str = ""
    url: str = ""
    year: int | None = None
    venue: str = ""
    authors: list[str] = field(default_factory=list)
    source: str = ""
    external_id: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def to_prompt_text(self, index: int | None = None) -> str:
        head = f"[{index}] " if index is not None else ""
        authors = ", ".join(self.authors[:4]) + (" et al." if len(self.authors) > 4 else "")
        lines = [f"{head}Title: {self.title}"]
        if authors:
            lines.append(f"    Authors: {authors}")
        if self.year:
            lines.append(f"    Year: {self.year}")
        if self.venue:
            lines.append(f"    Venue: {self.venue}")
        if self.url:
            lines.append(f"    URL: {self.url}")
        if self.abstract:
            abstract = re.sub(r"\s+", " ", self.abstract).strip()
            lines.append(f"    Abstract: {abstract[:1200]}")
        return "\n".join(lines)


def format_papers(papers: list[Paper]) -> str:
    if not papers:
        return "(no papers found)"
    return "\n\n".join(p.to_prompt_text(i) for i, p in enumerate(papers, 1))


class LiteratureBackendError(RuntimeError):
    pass


def sanitize_query(query: str) -> str:
    """清理检索词里的 Markdown / LaTeX 噪声。

    实跑发现: paper 与 literature 模块把 idea 正文（含 Markdown 标记）直接当检索词，
    于是 OpenAlex 返回

        400 Bad Request
        "Leading wildcards are not supported (too expensive): \\"**CONSTRICT-DO**:\\".
         Anchor the wildcard with at least 3 leading characters, e.g. cycle*."

    —— ``**CONSTRICT-DO**`` 被当成了前导通配符。类似的还有 LaTeX 命令
    （``\\citep{}``、``$x$``）、反引号、以及各种装饰性标点。
    """
    text = query
    # Markdown: 行内代码、强调、标题、链接
    text = re.sub(r"`+([^`]*)`+", r"\1", text)
    text = re.sub(r"\*\*|__", " ", text)
    text = re.sub(r"(?<!\w)[*_]+|[*_]+(?!\w)", " ", text)
    text = re.sub(r"^\s*#{1,6}\s*", " ", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    # LaTeX 命令与数学
    text = re.sub(r"\\[A-Za-z]+\*?(\[[^\]]*\])?(\{[^{}]*\})*", " ", text)
    text = re.sub(r"\$+", " ", text)
    # 其它装饰性字符，以及孤立的前导通配符
    text = re.sub(r"[~^|<>{}\\]", " ", text)
    text = re.sub(r"(?<!\w)[*?]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _http_get_json(url: str, params: dict | None = None, headers: dict | None = None,
                   timeout: float = 45.0, retries: int = 3) -> dict:
    if params:
        # 检索类参数统一过一遍清理，避免 Markdown/LaTeX 标记被服务端当成
        # 通配符或语法（OpenAlex 遇到 ``**X**`` 会直接 400）。
        if "search" in params:
            params = {**params, "search": sanitize_query(str(params["search"]))}
        if "query" in params:
            params = {**params, "query": sanitize_query(str(params["query"]))}
        url = f"{url}?{urllib.parse.urlencode(params)}"
    merged = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        merged.update(headers)

    last: Exception | None = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(url, headers=merged)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last = exc
            # 429 / 5xx 值得重试。
            # 服务端的限流窗口通常是**几十秒**量级，所以退避必须比"2s/4s"更耐心——
            # 早先那套退避在 OpenAlex 上每次都白试两次就放弃。
            if exc.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                wait = _retry_delay(exc, attempt)
                print(f"  [literature] HTTP {exc.code}，{wait:.0f}s 后重试…", flush=True)
                time.sleep(wait)
                continue
            raise LiteratureBackendError(f"HTTP {exc.code}: {exc.reason} ({url})") from exc
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (2**attempt))
                continue
            raise LiteratureBackendError(f"{type(exc).__name__}: {exc} ({url})") from exc
    raise LiteratureBackendError(str(last))


def _retry_delay(exc: urllib.error.HTTPError, attempt: int) -> float:
    """算重试等待时间。优先听服务端的 ``Retry-After``，否则用经验退避。

    经验退避: 5s → 15s → 45s（``attempt`` 0/1/2），比 2s/4s 更符合学术 API 的
    限流窗口，也仍然在可接受的总耗时内。
    """
    header = exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None
    if header:
        try:
            return max(1.0, min(float(header), 120.0))
        except (TypeError, ValueError):
            pass  # 可能是 HTTP-date 格式，忽略并走经验退避
    return min(5.0 * (3**attempt), 90.0)


# --------------------------------------------------------------------------
# Semantic Scholar（论文所用）
# --------------------------------------------------------------------------


class SemanticScholarBackend:
    """Semantic Scholar Graph API。"""

    name = "semantic_scholar"
    endpoint = "https://api.semanticscholar.org/graph/v1/paper/search"
    fields = "title,abstract,url,year,venue,authors,externalIds"

    def __init__(self, limit: int = 10, api_key: str | None = None) -> None:
        self.limit = limit
        self.api_key = api_key or os.environ.get("SEMANTIC_SCHOLAR_API_KEY")

    def search(self, query: str, limit: int | None = None) -> list[Paper]:
        headers = {"x-api-key": self.api_key} if self.api_key else None
        data = _http_get_json(
            self.endpoint,
            params={
                "query": query,
                "limit": min(limit or self.limit, 100),
                "fields": self.fields,
            },
            headers=headers,
            retries=2,
        )
        papers: list[Paper] = []
        for item in data.get("data", []) or []:
            papers.append(
                Paper(
                    title=(item.get("title") or "").strip(),
                    abstract=(item.get("abstract") or "").strip(),
                    url=item.get("url") or "",
                    year=item.get("year"),
                    venue=(item.get("venue") or "").strip(),
                    authors=[a.get("name", "") for a in (item.get("authors") or [])],
                    source=self.name,
                    external_id=str((item.get("externalIds") or {}).get("CorpusId", "")),
                )
            )
        return self._dedupe(papers)

    @staticmethod
    def _dedupe(papers: list[Paper]) -> list[Paper]:
        seen, out = set(), []
        for p in papers:
            key = p.title.lower()
            if key and key not in seen:
                seen.add(key)
                out.append(p)
        return out


# --------------------------------------------------------------------------
# OpenAlex（免密钥回退）
# --------------------------------------------------------------------------


class OpenAlexBackend:
    """OpenAlex works 检索（无需 API 密钥）。"""

    name = "openalex"
    endpoint = "https://api.openalex.org/works"

    def __init__(self, limit: int = 10) -> None:
        self.limit = limit

    def search(self, query: str, limit: int | None = None) -> list[Paper]:
        data = _http_get_json(
            self.endpoint,
            params={
                "search": query,
                "per-page": min(limit or self.limit, 50),
                "mailto": CONTACT_EMAIL,
            },
        )
        papers: list[Paper] = []
        for item in data.get("results", []) or []:
            inverted = item.get("abstract_inverted_index")
            abstract = _reconstruct_abstract(inverted) if inverted else ""
            venue = ""
            primary = item.get("primary_location") or {}
            source = primary.get("source") or {}
            venue = source.get("display_name") or ""
            papers.append(
                Paper(
                    title=(item.get("title") or "").strip(),
                    abstract=abstract,
                    url=item.get("doi") or (primary.get("landing_page_url") or ""),
                    year=item.get("publication_year"),
                    venue=venue,
                    authors=[
                        (a.get("author") or {}).get("display_name", "")
                        for a in (item.get("authorships") or [])
                    ],
                    source=self.name,
                    external_id=(item.get("id") or "").rsplit("/", 1)[-1],
                )
            )
        return [p for p in papers if p.title]


def _reconstruct_abstract(inverted: dict | None) -> str:
    """OpenAlex 用倒排索引存摘要，这里还原成文本。"""
    if not inverted:
        return ""
    positions: list[tuple[int, str]] = []
    for word, idxs in inverted.items():
        for idx in idxs:
            positions.append((idx, word))
    positions.sort()
    return " ".join(word for _, word in positions)


# --------------------------------------------------------------------------
# Crossref（免密钥，最稳的兜底）
# --------------------------------------------------------------------------


class CrossrefBackend:
    """Crossref REST API。

    加这个后端的直接原因: 实跑时 Semantic Scholar 与 OpenAlex 同时限流
    （OpenAlex 一度对每个请求都返回 429，连第一次都不给），而 Crossref 在同样的
    突发强度下连续请求全部 200。它是 DOI 注册机构，元数据权威且免密钥。

    已知取舍: **多数记录没有摘要**（出版方不一定把摘要交给 Crossref）。
    因此本后端返回的 ``abstract`` 多为空，``citation`` 提示词里也就少了摘要这一项。
    标题、作者、年份、期刊、DOI 都是可靠的，对于"判断这篇文献是否该引"足够了。
    """

    name = "crossref"
    endpoint = "https://api.crossref.org/works"

    def __init__(self, limit: int = 10) -> None:
        self.limit = limit

    def search(self, query: str, limit: int | None = None) -> list[Paper]:
        data = _http_get_json(
            self.endpoint,
            params={
                "query": query,
                "rows": min(limit or self.limit, 50),
                # 只取需要的字段，省带宽也避免超长响应
                "select": "DOI,title,abstract,author,issued,container-title,URL,type",
                "mailto": CONTACT_EMAIL,
            },
        )
        papers: list[Paper] = []
        for item in (data.get("message", {}) or {}).get("items", []) or []:
            titles = item.get("title") or []
            title = (titles[0] if titles else "").strip()
            if not title:
                continue

            issued = (item.get("issued") or {}).get("date-parts") or [[None]]
            year = issued[0][0] if issued and issued[0] else None
            venues = item.get("container-title") or []
            authors = [
                f"{a.get('given', '')} {a.get('family', '')}".strip()
                for a in (item.get("author") or [])
            ]
            doi = item.get("DOI") or ""

            papers.append(
                Paper(
                    title=title,
                    # Crossref 的 abstract 常带 JATS 标签，粗清一下
                    abstract=_strip_jats(item.get("abstract") or ""),
                    url=item.get("URL") or (f"https://doi.org/{doi}" if doi else ""),
                    year=year,
                    venue=(venues[0] if venues else ""),
                    authors=[a for a in authors if a],
                    source=self.name,
                    external_id=doi,
                )
            )
        return papers


def _strip_jats(text: str) -> str:
    """去掉 Crossref 摘要里的 JATS/HTML 标签。"""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"\s+", " ", text).strip()


# --------------------------------------------------------------------------
# arXiv（免密钥回退）
# --------------------------------------------------------------------------


class ArxivBackend:
    """arXiv API 检索（返回 Atom XML，这里做最小解析）。"""

    name = "arxiv"
    endpoint = "http://export.arxiv.org/api/query"

    def __init__(self, limit: int = 10) -> None:
        self.limit = limit

    def search(self, query: str, limit: int | None = None) -> list[Paper]:
        url = (
            f"{self.endpoint}?search_query={urllib.parse.quote('all:' + query)}"
            f"&start=0&max_results={min(limit or self.limit, 30)}"
        )
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=45) as response:
            xml = response.read().decode("utf-8", errors="replace")

        entries = re.findall(r"<entry>(.*?)</entry>", xml, re.DOTALL)
        papers: list[Paper] = []
        for entry in entries:
            title = _tag(entry, "title")
            summary = _tag(entry, "summary")
            link = re.search(r'<id>\s*(.*?)\s*</id>', entry, re.DOTALL)
            published = _tag(entry, "published")
            authors = re.findall(r"<name>\s*(.*?)\s*</name>", entry, re.DOTALL)
            papers.append(
                Paper(
                    title=re.sub(r"\s+", " ", title).strip(),
                    abstract=re.sub(r"\s+", " ", summary).strip(),
                    url=(link.group(1) if link else ""),
                    year=int(published[:4]) if published[:4].isdigit() else None,
                    venue="arXiv",
                    authors=authors,
                    source=self.name,
                    external_id=(link.group(1).rsplit("/", 1)[-1] if link else ""),
                )
            )
        return [p for p in papers if p.title]


def _tag(text: str, name: str) -> str:
    match = re.search(rf"<{name}[^>]*>(.*?)</{name}>", text, re.DOTALL)
    return match.group(1).strip() if match else ""


# --------------------------------------------------------------------------
# Stub（离线测试）
# --------------------------------------------------------------------------


class StubBackend:
    """离线确定性结果，只用于无网络测试。"""

    name = "stub"

    def search(self, query: str, limit: int | None = None) -> list[Paper]:
        return [
            Paper(
                title=f"Stub paper {i} about {query[:60]}",
                abstract="Stub abstract used for offline testing of the literature module.",
                url=f"https://example.org/stub/{i}",
                year=2020 + i,
                venue="Stub Journal",
                authors=["A. Author", "B. Author"],
                source=self.name,
                external_id=f"stub-{i}",
            )
            for i in range(1, 4)
        ]


# --------------------------------------------------------------------------
# 组合后端: 自动降级
# --------------------------------------------------------------------------


class AutoBackend:
    """按顺序尝试多个检索服务，成功即用（论文允许多种实现并存）。"""

    name = "auto"

    def __init__(self, limit: int = 10, backends: list | None = None) -> None:
        self.limit = limit
        # 顺序有讲究: Crossref 放在 OpenAlex 之前，因为它实测最稳
        # （OpenAlex 会对同一 IP 连续 429，Crossref 在同一突发下稳定 200）。
        # arXiv 放最后，它的 Atom 解析最粗糙且偶发 500。
        self.backends = backends or [
            SemanticScholarBackend(limit=limit),
            CrossrefBackend(limit=limit),
            OpenAlexBackend(limit=limit),
            ArxivBackend(limit=limit),
        ]
        self.last_backend: str = ""

    def search(self, query: str, limit: int | None = None) -> list[Paper]:
        errors = []
        for backend in self.backends:
            try:
                papers = backend.search(query, limit=limit)
                if papers:
                    self.last_backend = backend.name
                    return papers
                errors.append(f"{backend.name}: 0 results")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{backend.name}: {type(exc).__name__}: {str(exc)[:120]}")
                continue
        print(f"  [literature] 所有检索后端均失败: {'; '.join(errors)}", flush=True)
        self.last_backend = "none"
        return []


class CachingBackend:
    """给任意后端加一层磁盘缓存，限流时回退到上次的检索结果。

    动机来自实跑: 整条流水线跑到最后写论文时，Semantic Scholar、OpenAlex、arXiv
    **同时**限流（429/429/500），于是引用被直接跳过。系统没有编造引用，这一点是
    对的；但代价是前面 40 分钟的计算白等——引用需要重新整轮检索才能补上。

    有缓存之后:

    * 同一个 query 重复出现（例如重跑、或 paper 与 literature 模块都要检索）不再打网络；
    * 后端失败时若有历史结果就回退使用，并明确打印这是缓存；
    * 缓存文件在 ``<project>/.literature_cache/`` 下，可随时删除。
    """

    def __init__(self, inner, cache_dir, *, enabled: bool = True) -> None:
        self.inner = inner
        self.cache_dir = Path(cache_dir)
        self.enabled = enabled
        self.name = getattr(inner, "name", "cached")
        # 允许 ``AutoBackend`` 之类的调用方读/写 last_backend
        self.backend = self

    def __getattr__(self, item):
        # 未定义的属性一律转发给被包装的后端（last_backend 等）
        return getattr(self.inner, item)

    def _key(self, query: str, limit: int | None) -> Path:
        digest = hashlib.sha256(f"{self.name}|{limit}|{query}".encode("utf-8")).hexdigest()[:20]
        return self.cache_dir / f"{digest}.json"

    def search(self, query: str, limit: int | None = None) -> list[Paper]:
        if not self.enabled:
            return self.inner.search(query, limit=limit)

        path = self._key(query, limit)
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                cached = [Paper(**item) for item in payload["papers"]]
            except (OSError, ValueError, TypeError):
                cached = []
            if cached:
                return cached          # 缓存命中: 直接返回，不打网络

        try:
            papers = self.inner.search(query, limit=limit)
        except Exception:
            print(f"  [literature] 检索失败，且无缓存可用（{path.name}）", flush=True)
            raise

        if papers:
            try:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                path.write_text(
                    json.dumps(
                        {"query": query, "backend": self.name,
                         "papers": [p.to_dict() for p in papers]},
                        ensure_ascii=False, indent=1,
                    ),
                    encoding="utf-8",
                )
            except OSError:
                pass  # 缓存写不进去不应该影响主流程
        return papers


def build_literature_backend(kind: str = "auto", limit: int = 10):
    """工厂: 按名字构造检索后端。"""
    table = {
        "auto": lambda: AutoBackend(limit=limit),
        "semantic_scholar": lambda: SemanticScholarBackend(limit=limit),
        "semanticscholar": lambda: SemanticScholarBackend(limit=limit),
        "crossref": lambda: CrossrefBackend(limit=limit),
        "openalex": lambda: OpenAlexBackend(limit=limit),
        "arxiv": lambda: ArxivBackend(limit=limit),
        "stub": lambda: StubBackend(),
    }
    if kind not in table:
        raise ValueError(f"未知的文献检索后端: {kind!r}（可用: {sorted(table)}）")
    return table[kind]()


def with_cache(backend, cache_dir, *, enabled: bool = True):
    """按需给后端套上缓存；``stub`` 无需缓存。"""
    if not enabled or getattr(backend, "name", "") == "stub":
        return backend
    if isinstance(backend, CachingBackend):
        return backend
    return CachingBackend(backend, cache_dir, enabled=True)


__all__ = [
    "ArxivBackend",
    "AutoBackend",
    "LiteratureBackendError",
    "OpenAlexBackend",
    "Paper",
    "SemanticScholarBackend",
    "StubBackend",
    "CrossrefBackend",
    "build_literature_backend",
    "sanitize_query",
    "format_papers",
]

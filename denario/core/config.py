"""全局配置与 LLM 后端工厂。

论文第 II A 节: "Denario allows the user to choose among many different
models"。原文列举 OpenAI (gpt-5 / gpt-4o / gpt-4.1 / o3-mini)、Google
(gemini-2.5-pro / flash) 与 Anthropic (claude-*) 模型, 并说明"Denario is
not limited to these LLMs, and new models, or models from other providers,
can easily be incorporated into the system"。

本复现通过一个统一的后端注册表实现同一件事: 任何 OpenAI 兼容的网关
(DeepSeek / Paratera / vLLM / Ollama / 官方 OpenAI) 都可以直接接入。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from denario.core.journal import DEFAULT_JOURNAL

# --------------------------------------------------------------------------
# .env 支持（不强制依赖 python-dotenv）
# --------------------------------------------------------------------------


def _load_dotenv(path: Path) -> None:
    """极简 .env 读取: 只填充尚未存在的环境变量。"""
    if not path.is_file():
        return
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        # .env 读不到不算错误：环境变量可能已经由 shell 设好了
        pass


def load_env(search_from: Path | None = None) -> None:
    """从当前目录向上查找 .env 并加载。"""
    here = (search_from or Path.cwd()).resolve()
    for candidate in [here, *here.parents]:
        _load_dotenv(candidate / ".env")
        _load_dotenv(candidate / ".env.local")


# --------------------------------------------------------------------------
# 默认模型分组（论文 II A: 编码用强模型, 批评/评审用 Claude 或推理模型）
# --------------------------------------------------------------------------

#: 智能体角色 -> 默认模型。可在 .env 或 Denario(...) 中覆盖。
#:
#: 论文 II A 给出的模型清单是：
#:   * OpenAI:   gpt-5-mini, gpt-4.1-mini, o3-mini, gpt-4.1, gpt-4o
#:   * Google:   gemini-2.5-pro, gemini-2.5-flash, gemini-2.0-flash
#:   * Anthropic: claude-3-7-sonnet, claude-4-Opus, claude-4.1-Opus, claude-4.5
#: 并写明选择依据是"**编码类任务**用 gemini-2.5-pro / gpt-4.1 / o3-mini，
#: **批评与评审类**默认选 Claude 系或 OpenAI 的推理模型"。
#:
#: 这些具体版本号在本网关上拿不到，因此按**同一依据**映射到今天可用的模型:
#:   * 编码 / 写作 / 研究  -> GPT 系（gpt-4.1 → AWS-GPT-5.6-Terra）
#:   * 批评 / 评审 / 规划  -> Claude 系（claude-4.x → Claude Sonnet/Opus 5.x）
#:   * 快速 / 结构化小任务 -> 轻量 DeepSeek（等价于论文里的 gemini-2.0-flash 定位）
#:
#: 全部模型都经过实测体检（见 README 第 7 节）: 严格 JSON 抽取、代码围栏抽取、
#: 长输出不截断、referee 角色读真实图。**注意 ``DeepSeek-V4-Flash-Vision-Exp``
#: 虽然名字里有 Vision，实测对真实图返回 0 字符**，因此不再用于 referee。
#:
#: 另一个实测结论: ``DeepSeek-V4.1-Flash`` **只返回推理文本、不返回正文**
#: （流式与非流式都一样），会让整段输出丢失。因此它不用于任何需要正文的角色。
#: 跑 ``denario doctor`` 可以自行复现这两项检查。
DEFAULT_MODEL_ROLES: dict[str, str] = {
    # ---- 生成类（论文: gpt-4o / gpt-4.1）----
    "idea_maker": "AWS-GPT-5.6-Terra",
    # ---- 批评/评审类（论文: "For critiquing and reviewing, our default choice
    #      is Claude models or reasoning models from OpenAI"）----
    "idea_hater": "AWS-Claude-Sonnet-5.5",
    "planner": "AWS-Claude-Sonnet-5.5",
    "plan_reviewer": "AWS-Claude-Sonnet-5.5",
    # ---- 快速结构化任务（论文: gemini-2.0-flash 的定位）----
    "plan_setter": "DeepSeek-V4-Flash-0731",
    "control": "DeepSeek-V4-Flash-0731",
    "terminator": "DeepSeek-V4-Flash-0731",
    # ---- 编码/分析类（论文: gemini-2.5-pro, gpt-4.1, o3-mini）----
    #      engineer 写出的脚本常超过 4000 token，且语法错误代价高，用强模型。
    "engineer": "AWS-GPT-5.6-Terra",
    "researcher": "AWS-GPT-5.6-Terra",
    "installer": "DeepSeek-V4-Flash-0731",
    # ---- 写作类（论文: gemini-2.5-pro 用于正式方法学；fast 用 flash 档）----
    "writer": "AWS-GPT-5.6-Terra",
    "methods_fast": "DeepSeek-V4-Flash-0731",
    "preprocess": "DeepSeek-V4-Flash-0731",
    "keywords": "DeepSeek-V4-Flash-0731",
    "title": "DeepSeek-V4-Flash-0731",
    "citation": "DeepSeek-V4-Flash-0731",
    # ---- 多模态（caption / referee 必须能读图）----
    "caption": "AWS-Claude-Sonnet-5.5",
    "referee": "AWS-Claude-Sonnet-5.5",
    # ---- 文献与摘要 ----
    "novelty": "AWS-GPT-5.6-Terra",
    "summary": "DeepSeek-V4-Flash-0731",
    "owl": "DeepSeek-V4-Flash-0731",
    "default": "AWS-GPT-5.6-Terra",
}

#: 支持的网关预设。base_url 为空表示走官方 SDK 默认地址。
PROVIDER_PRESETS: dict[str, dict[str, str]] = {
    "paratera": {
        "base_url": "https://llmapi.paratera.com/v1",
        "api_key_env": "ASD_API_KEY",
    },
    "openai": {"base_url": "https://api.openai.com/v1", "api_key_env": "OPENAI_API_KEY"},
    "deepseek": {"base_url": "https://api.deepseek.com/v1", "api_key_env": "DEEPSEEK_API_KEY"},
    "ollama": {"base_url": "http://localhost:11434/v1", "api_key_env": "OLLAMA_API_KEY"},
    "mock": {"base_url": "", "api_key_env": "MOCK_API_KEY"},
}


@dataclass
class LLMConfig:
    """一次会话的 LLM 配置。"""

    provider: str = "paratera"
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    model_roles: dict[str, str] = field(default_factory=dict)
    temperature: float = 0.7
    max_tokens: int = 4096

    #: 需要长输出的角色单独放宽上限。
    #:
    #: 实测发现: engineer 写出的分析脚本常常超过 4000 token（本复现的最长一次是
    #: 469 行），一旦被截断就是语法错误，并会连续触发重试直到 nfails 中止会话。
    #: 因此按角色给出更宽的预算。
    role_max_tokens: dict[str, int] = field(
        default_factory=lambda: {
            "engineer": 16384,
            "researcher": 16384,
            "writer": 16384,
            "methods_fast": 16384,
            # referee 需要在读完十几页论文图片后既"思考"又写出长篇报告。
            # 实测 8192 会让推理把预算耗尽、正文只剩 "..."，因此给足空间。
            "referee": 32768,
            "caption": 8192,
            "idea_maker": 8192,
            "idea_hater": 8192,
            "planner": 8192,
            "plan_reviewer": 8192,
        }
    )
    #: 覆盖模型的上下文窗口（用于粗略的对话历史裁剪）
    context_limit: int = 128_000
    timeout: float = 900.0

    def resolve(self) -> "LLMConfig":
        """填充 provider 预设中的 base_url / api_key。"""
        if self.provider == "mock":
            self.base_url = self.base_url or ""
            self.api_key = self.api_key or "mock"
            self.model = self.model or "mock-model"
            return self
        preset = PROVIDER_PRESETS.get(self.provider, {})
        if not self.base_url:
            self.base_url = os.environ.get("DENARIO_BASE_URL") or preset.get("base_url") or None
        if not self.api_key:
            env_name = preset.get("api_key_env", "")
            self.api_key = (
                os.environ.get("DENARIO_API_KEY")
                or (os.environ.get(env_name) if env_name else None)
                or ""
            )
        if not self.model:
            self.model = os.environ.get("DENARIO_MODEL") or DEFAULT_MODEL_ROLES["idea_maker"]
        return self

    def model_for(self, role: str) -> str:
        """按智能体角色返回模型名（论文 II A 的按任务选模型）。"""
        env_override = os.environ.get(f"DENARIO_MODEL_{role.upper()}")
        if env_override:
            return env_override
        if role in self.model_roles:
            return self.model_roles[role]
        return DEFAULT_MODEL_ROLES.get(role, self.model or "DeepSeek-V4.1-Flash")


@dataclass
class RunConfig:
    """论文中的可调超参数（第 II B、III 节）。"""

    #: 计划中允许的最大步数（论文: "at most nsteps steps", 典型 3-8 步）
    nsteps: int = 6
    #: planner / plan_reviewer 的评审轮数（论文: "generally set it to one"）
    nreviews: int = 1
    #: 智能体之间允许交换的最大消息数（论文默认 nrounds = 500）
    nrounds: int = 500
    #: 允许的代码执行失败次数上限，超过则 aborts
    nfails: int = 3
    #: idea 模块 fast 版的迭代次数（论文: 3 轮改动 + 最后 1 轮定稿）
    n_idea_iterations: int = 3
    #: literature 模块 Semantic Scholar 循环的最大轮数
    n_literature_iterations: int = 5
    #: 每次检索返回的论文数
    literature_papers_per_query: int = 10
    #: 论文插图分批插入的批大小（论文: "batches of seven figures"）
    figure_batch_size: int = 7
    #: 论文的版本数（论文: 共生成 4 个版本作为检查点）
    n_paper_versions: int = 4
    #: 是否让 paper 模块添加引用。
    #:
    #: 默认 ``True``，与上游 ``denario/denario.py`` 的 ``add_citations=True`` 一致。
    #: 注意论文 III F 明确指出这些引用**未经验证**是否真的支持所附的那句话，
    #: 并把化学草稿里 Sun et al. (arXiv:2406.01391) 的误引列为已知局限。
    #: 因此启用时必须保留这一警示（代码会写入 ``citation_caveat`` 事件）。
    add_citations: bool = True
    #: 目标期刊
    journal: str = DEFAULT_JOURNAL.value
    #: 关键词来源: UNESCO / AAAI / AAS
    keyword_source: str = "UNESCO"
    #: 关键词个数
    n_keywords: int = 8
    #: 单条代码执行超时（秒）
    code_timeout: float = 900.0
    #: 论文写作时结果段落的目标字数（论文: ~2000 words）
    results_words: int = 2000
    #: 方法文档的目标字数（论文: ~500 words）
    methods_words: int = 500
    #: 是否在分析前做"输入数据可读性"守卫（论文 VI A 建议的 guardrail）
    guard_input_data: bool = True
    #: 是否禁止合成/虚拟数据（论文输入文本惯例: "Do not create dummy data"）
    forbid_dummy_data: bool = True
    #: 保留的中间对话轮数上限（防止 API token 上限, 论文 III E 的 nested chat）
    max_recent_messages: int = 16


# --------------------------------------------------------------------------
# 后端工厂
# --------------------------------------------------------------------------


def build_backend(config: LLMConfig):
    """依据配置返回一个 LLM 后端实例。"""
    from denario.core.mock_backend import MockBackend

    config.resolve()
    if config.provider == "mock" or os.environ.get("DENARIO_LLM_BACKEND") == "mock":
        return MockBackend(config)
    from denario.core.openai_backend import OpenAIBackend

    return OpenAIBackend(config)


__all__ = [
    "DEFAULT_MODEL_ROLES",
    "PROVIDER_PRESETS",
    "LLMConfig",
    "RunConfig",
    "build_backend",
    "load_env",
]

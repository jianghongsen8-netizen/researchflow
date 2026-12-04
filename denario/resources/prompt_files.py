"""提示词模板加载器。

## 为什么把提示词从 .py 里搬出来

改之前，长提示词是模块里的三引号字符串：

```python
ANALYSIS_PLANNING_INSTRUCTIONS = \"\"\"{research_idea}
{methodology}
Given these datasets, ...（984 字符）
\"\"\"
```

这样做有几个实际代价：

1. **改提示词必须动 Python 文件。** 而调提示词是本项目里最频繁的操作，
   不该有语法风险。
2. **diff 看不清。** 改一个字，`git diff` 给出一整段被引号包住的文本，
   而且换行位置受代码缩进影响。
3. **没法单独复制去试验。** 想拿某个提示词去别处试，得先把三引号剥掉。
4. **长行。** 提示词里的段落自然很长，于是触发行长度检查，最后只能靠
   豁免规则掩盖。

搬到 ``denario/resources/prompts/*.md`` 之后，上面四条都消失。代价是多一次
文件读取——在 import 时读一次，之后就是模块级常量，没有运行期开销。

## 为什么保留 ``.format()`` 调用点

``text("analysis/planning")`` 返回的内容里仍有 ``{research_idea}`` 这样的
占位符，调用点照旧写 ``.format(research_idea=..., ...)``。这样改动最小，
而且**占位符在文件里看得见**——比藏在 f-string 里更清楚这个提示词要什么输入。

## 找不到文件时怎么办

直接抛错，不静默回退到空字符串。提示词为空会让模型自由发挥，产出的东西
看起来完整但完全跑偏——这种失败比崩溃难查得多。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

#: 提示词目录。``denario/resources/prompts/``
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


@lru_cache(maxsize=None)
def text(name: str) -> str:
    """读一个提示词模板。

    Parameters
    ----------
    name:
        相对 ``prompts/`` 的路径，省略 ``.md`` 后缀。
        例如 ``"analysis/planning"``、``"paper/keywords"``。

    Raises
    ------
    FileNotFoundError
        找不到模板。**刻意不返回空字符串**——空提示词会让模型自由发挥。
    """
    path = PROMPTS_DIR / f"{name}.md"
    if not path.is_file():
        raise FileNotFoundError(
            f"找不到提示词模板 {name!r}（期望在 {path}）。"
            f"请确认 denario/resources/prompts/ 随包一起安装"
            f"（见 pyproject.toml 的 package-data）。"
        )
    # 去掉末尾换行：原来写在 .py 里的三引号字符串末尾没有换行，
    # 保留它会让 .format() 之后多一个空行，改变发给模型的内容。
    return path.read_text(encoding="utf-8").rstrip("\n")


def available() -> list[str]:
    """列出所有可用模板（相对 prompts/ 的路径，无后缀）。"""
    if not PROMPTS_DIR.is_dir():
        return []
    return sorted(
        p.relative_to(PROMPTS_DIR).with_suffix("").as_posix()
        for p in PROMPTS_DIR.rglob("*.md")
    )


__all__ = ["PROMPTS_DIR", "available", "text"]

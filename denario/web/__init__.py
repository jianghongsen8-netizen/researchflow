"""Denario 的本地 Web 前端。

把命令行流水线包装成一个网页：上传数据、写研究问题、点一下就能跑，
并实时看进度与产物。

启动::

    python -m denario.web.app
    # 然后打开 http://127.0.0.1:8770

模块划分::

    dataset.py   读数据文件、生成符合论文 III A 要求的 input.md 草稿
    app.py       FastAPI 服务（项目、上传、任务、产物）
    worker.py    流水线子进程入口
    static/      前端页面（单文件，无构建步骤）
"""

from __future__ import annotations

__all__ = ["dataset", "app", "worker"]

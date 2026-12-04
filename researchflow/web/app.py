"""ResearchFlow 产品前端的服务端装配。

## 为什么不改 `denario/web/app.py`

任务书 D8 明确要求保留现有 14 条路由不变。所以这里**导入**既有 app，
把新路由挂上去，再把本层的静态页面挂到 ``/rf``：

```python
from denario.web.app import app as base_app
base_app.include_router(router, prefix="/api/rf")
```

好处是三层都保住了：

* 既有前端（``/``，14 条路由）完全不受影响，可以同时打开
* 新前端（``/rf``）用的是同一个进程、同一份 ``PROJECTS_DIR``
* 两个界面看到的是同一个项目目录，不会出现"两个前端看到不同项目"

## 端口

默认端口与既有前端不同（既有的是 8770），这样"改造没有破坏原功能"
可以被同时打开两个页面直接验证。用 ``--port`` 改。
"""

from __future__ import annotations

from pathlib import Path

from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from researchflow.web.api import router
from researchflow.web.v2_api import router as v2_router

STATIC_DIR = Path(__file__).resolve().parent / "static"


def build_app():
    """在既有 app 上挂载 ResearchFlow 路由与静态页。"""
    from denario.web.app import app as base_app

    # 幂等：重复调用（例如热重载）不会重复挂载路由。
    # 重复挂载会让同一个接口出现两条 route，行为上取第一条，
    # 但 /api/rf/info 这类无参接口会在 OpenAPI 里出现重复条目，
    # 让"到底用的是哪一条"变得不可确定。
    already = any(getattr(r, "path", "") == "/api/rf/info" for r in base_app.routes)
    if not already:
        base_app.include_router(router, prefix="/api/rf")

    # V2.0 产品接口（项目 / 上传 / 方案确认 / 证据 / 导出）。
    # 单独判断而不是复用上面的 ``already``：两个 router 的幂等性互相独立，
    # 用一个标志控制两件事会让"只挂上了半套接口"这种状态出现。
    already_v2 = any(
        getattr(r, "path", "") == "/api/rf/plans/meta" for r in base_app.routes
    )
    if not already_v2:
        base_app.include_router(v2_router, prefix="/api/rf")

    if STATIC_DIR.is_dir():
        # 静态资源用 mount，index.html 单独给路由（这样 /rf 不带斜杠也能访问）
        assets = STATIC_DIR / "assets"
        if assets.is_dir():
            base_app.mount("/rf/assets", StaticFiles(directory=str(assets)), name="rf-assets")

        @base_app.get("/rf", response_class=HTMLResponse, include_in_schema=False)
        def rf_index() -> HTMLResponse:
            page = STATIC_DIR / "index.html"
            if not page.is_file():
                return HTMLResponse(
                    "<h1>缺少 researchflow/web/static/index.html</h1>", status_code=500
                )
            return HTMLResponse(page.read_text(encoding="utf-8"))

    return base_app


app = build_app()


def main() -> int:
    import argparse

    import uvicorn

    from denario.web.app import PROJECTS_DIR

    parser = argparse.ArgumentParser(description="ResearchFlow 产品前端")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    args = parser.parse_args()

    PROJECTS_DIR.mkdir(parents=True, exist_ok=True)
    print("=" * 66)
    print("  ResearchFlow 多智能体科研协同平台")
    print("=" * 66)
    print(f"  产品前端   : http://{args.host}:{args.port}/rf")
    print(f"  既有前端   : http://{args.host}:{args.port}/")
    print(f"  API 文档   : http://{args.host}:{args.port}/api/docs")
    print(f"  项目根目录 : {PROJECTS_DIR}")
    print(f"  静态资源   : {STATIC_DIR}")
    print("=" * 66)

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""FastAPI 应用组装。

只有三件事：注册路由、把上游错误翻译成 502、把前端目录原样提供出去。

**mimetypes 修正**是这里唯一"看不出来但必须做"的一步：Windows 注册表里
.js 的 Content Type 有时是 text/plain，而 ES module 的 MIME 检查是严格的
——浏览器会直接拒绝加载 `<script type="module">`，页面白屏且控制台只有一句
"Failed to load module script"。显式登记一次即可，代价为零。
"""

from __future__ import annotations

import mimetypes

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from creditpanel.core.errors import UpstreamError
from creditpanel.core.paths import frontend_dir

from .api.providers import PROVIDERS

# 必须在挂载静态资源之前。
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")

FRONTEND = frontend_dir()


class NoCacheStaticFiles(StaticFiles):
    """每次都回源校验的静态资源。

    没有它，一个过期的 js 模块能活过一次更新，页面安静地跑着旧逻辑。
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


def create_app() -> FastAPI:
    app = FastAPI(title="CreditPanel 积分面板", docs_url=None, redoc_url=None)

    @app.exception_handler(UpstreamError)
    async def _upstream_error_handler(_request: Request, exc: UpstreamError):
        # 上游不可用是 502，不是 500：面板本身没坏，是它背后那个上游坏了。
        return JSONResponse(status_code=502, content={"detail": str(exc)})

    # 每个上游一个模块，按注册表逐个挂：新增一个上游只需要在
    # api/providers/ 里加一个文件并登记进 PROVIDERS。
    for provider in PROVIDERS:
        app.include_router(provider.router)

    @app.get("/")
    def index():
        # 外壳永不缓存，否则旧的 js 模块能活过一次更新。
        return FileResponse(
            FRONTEND / "index.html",
            headers={"Cache-Control": "no-store, must-revalidate"},
        )

    app.mount("/static", NoCacheStaticFiles(directory=str(FRONTEND)), name="static")
    return app


app = create_app()

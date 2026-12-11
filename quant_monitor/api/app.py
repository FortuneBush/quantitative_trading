"""FastAPI 应用：REST API + 静态前端。

默认只监听 127.0.0.1 且没有鉴权。改为局域网 / 公网访问前，必须先加认证、TLS 和
访问控制。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from quant_monitor import __version__
from quant_monitor.api.routes import forecast, news, review, stocks, system
from quant_monitor.config import Settings, load_settings
from quant_monitor.container import Container
from quant_monitor.providers import DataProvider, ProviderError

logger = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class _NoCacheStatic(StaticFiles):
    """本地工具：静态文件不走强缓存，改完前端刷新即可生效。"""

    async def get_response(self, path: str, scope: Any):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


def _error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def create_app(
    settings: Optional[Settings] = None,
    provider: Optional[DataProvider] = None,
    container: Optional[Container] = None,
) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.container = container or Container(settings, provider)
        app.state.container.start()
        try:
            yield
        finally:
            app.state.container.close()

    app = FastAPI(title=settings.app_name, version=__version__, lifespan=lifespan,
                  docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")

    @app.middleware("http")
    async def same_origin_writes(request: Request, call_next):
        # 防止其他网页借浏览器向本机服务发起写请求。
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and urlsplit(origin).netloc != request.headers.get("host"):
                return _error(403, "forbidden_origin", "不允许跨站写请求")
        return await call_next(request)

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException):
        return _error(exc.status_code, "http_{}".format(exc.status_code), str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(part) for part in first.get("loc", [])[1:])
        return _error(422, "invalid_request", "参数错误 {}: {}".format(where, first.get("msg", "")))

    @app.exception_handler(ValueError)
    async def value_error(_: Request, exc: ValueError):
        return _error(400, "bad_request", str(exc))

    @app.exception_handler(ProviderError)
    async def provider_error(_: Request, exc: ProviderError):
        return _error(502, "provider_error", str(exc))

    for module in (system, review, news, forecast, stocks):
        app.include_router(module.router, prefix="/api")

    app.mount("/static", _NoCacheStatic(directory=str(WEB_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(str(WEB_DIR / "index.html"), headers={"Cache-Control": "no-cache"})

    return app

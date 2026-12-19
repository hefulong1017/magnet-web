"""FastAPI 入口：应用工厂、生命周期、日志、鉴权与静态资源托管。"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from contextlib import asynccontextmanager, suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from .api.routes import router
from .api.security import SECURITY_HEADERS, ParseLimiter, is_request_authenticated, same_origin_ok
from .config import Settings, load_settings
from .core.engine import TorrentEngine
from .core.errors import AppError
from .core.events import EventBus
from .core.media import TranscodeService
from .core.store import TaskStore

VERSION = "1.0.0"
MB = 1024 * 1024
logger = logging.getLogger("magnet.app")


def configure_logging(settings: Settings) -> logging.Logger:
    """配置滚动日志 logs/app.log，同时输出到控制台。"""
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger("magnet")
    root.setLevel(logging.INFO)
    root.propagate = False
    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = RotatingFileHandler(
        settings.log_dir / "app.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    root.addHandler(file_handler)
    root.addHandler(console_handler)
    return root


def _error_response(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": code, "message": message}, headers=headers)


async def _periodic_cache_cleanup(transcode: TranscodeService) -> None:
    while True:
        await asyncio.sleep(600)
        try:
            await asyncio.to_thread(transcode.cleanup_cache)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("定时清理转码缓存失败：%s", exc)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    settings.validate()
    settings.ensure_dirs()
    configure_logging(settings)

    store = TaskStore(settings, logging.getLogger("magnet.store"))
    bus = EventBus()
    transcode = TranscodeService(settings, logging.getLogger("magnet.media"))
    engine = TorrentEngine(settings, store, bus, logging.getLogger("magnet.engine"))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()
        bus.set_loop(loop)
        # 会话创建与任务恢复可能涉及磁盘校验，放到线程中，避免阻塞事件循环
        await asyncio.to_thread(engine.start)
        cleaner = asyncio.create_task(_periodic_cache_cleanup(transcode), name="transcode-cache-cleanup")
        try:
            yield
        finally:
            cleaner.cancel()
            with suppress(asyncio.CancelledError):
                await cleaner
            await asyncio.to_thread(engine.stop)

    app = FastAPI(
        title="磁力链接在线解析 · 在线播放 · 下载",
        version=VERSION,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.bus = bus
    app.state.transcode = transcode
    app.state.engine = engine
    app.state.limiter = ParseLimiter()
    app.state.started_at = time.time()

    # ---------------- 安全中间件（同源校验 / Basic 口令 / 请求体上限 / 安全响应头） ----------------
    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        current: Settings = app.state.settings
        path = request.url.path

        # 1) 写请求同源校验，防 CSRF（不启用通配 CORS）
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if origin and not same_origin_ok(origin, request.headers.get("host")):
                return _error_response(403, "CROSS_ORIGIN_FORBIDDEN", "仅允许同源请求")

        # 2) 可选访问口令：设置后所有 /api（除健康检查与登录接口）都要求登录
        #    浏览器使用 /api/auth/login 写入的 HttpOnly Cookie，命令行也可用 HTTP Basic
        public_auth_paths = {"/api/health", "/api/auth/login", "/api/auth/logout", "/api/auth/status"}
        if path.startswith("/api/") and path not in public_auth_paths and current.access_password:
            if not is_request_authenticated(request, current.access_password):
                return _error_response(
                    401, "UNAUTHORIZED", "需要访问口令，请先登录",
                    headers={"WWW-Authenticate": 'Basic realm="Magnet Web", charset="UTF-8"'},
                )

        # 3) 根据 Content-Length 提前拒绝超大请求体；上传过程中还有分块硬上限
        raw_length = request.headers.get("content-length")
        if raw_length and raw_length.isdigit() and path.startswith("/api/"):
            length = int(raw_length)
            content_type = (request.headers.get("content-type") or "").lower()
            limit: int | None = None
            if path == "/api/torrents" and request.method == "POST":
                if "multipart/form-data" in content_type:
                    limit = int(current.max_upload_mb) * MB + 2 * MB
                else:
                    limit = 256 * 1024
            else:
                limit = 1024 * 1024
            if limit is not None and length > limit:
                return _error_response(413, "REQUEST_TOO_LARGE", f"请求体过大（上限 {limit // 1024}KB）")

        try:
            response = await call_next(request)
        except AppError as exc:
            response = JSONResponse(status_code=exc.status, content=exc.to_dict())
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        return response

    # ---------------- 统一异常处理 ----------------
    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError):
        return JSONResponse(status_code=exc.status, content=exc.to_dict())

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError):
        first = exc.errors()[0] if exc.errors() else {}
        loc = ".".join(str(part) for part in first.get("loc", []) if part not in {"query", "path", "body"})
        message = f"请求参数不合法：{loc or '参数'} {first.get('msg', '格式错误')}"
        return _error_response(422, "VALIDATION_ERROR", message)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException):
        mapping = {404: ("NOT_FOUND", "资源不存在"), 405: ("METHOD_NOT_ALLOWED", "请求方法不允许")}
        code, message = mapping.get(exc.status_code, ("HTTP_ERROR", str(exc.detail or "请求失败")))
        return _error_response(exc.status_code, code, message)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception):
        logger.exception("未处理异常 %s %s：%s", request.method, request.url.path, exc)
        return _error_response(500, "INTERNAL_ERROR", "服务器内部错误，请查看 logs/app.log")

    app.include_router(router)

    frontend_dir = (settings.base_dir / "frontend").resolve()
    if (frontend_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")
    else:
        @app.get("/", include_in_schema=False)
        async def frontend_missing():
            return _error_response(500, "FRONTEND_MISSING", "未找到 frontend/index.html，请检查项目文件是否完整")

    logger.info("应用已初始化 v%s，监听配置 %s:%s", VERSION, settings.host, settings.port)
    return app


# uvicorn backend.app:app 的入口；读取 .env / data/config.json / 环境变量
app = create_app()


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    active = app.state.settings
    print(f"启动磁力 Web：http://{active.host}:{active.port}")
    uvicorn.run("backend.app:app", host=active.host, port=active.port, reload=False, log_level="info")
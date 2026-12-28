"""
FastAPI 应用主文件

创建和配置 FastAPI 应用实例
"""

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from contextlib import asynccontextmanager
import asyncio
from sqlalchemy import text
import time
import os
import re
from uuid import uuid4

from src.utils.logger import get_logger
from src.api.auth import validate_auth_configuration
from src.config import settings
from src.database.database import engine, create_tables

logger = get_logger(__name__)
READINESS_TIMEOUT_SECONDS = 5.0


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    应用生命周期管理
    
    启动时执行初始化，关闭时执行清理
    """
    # 启动时执行
    logger.info("FastAPI 应用启动中...")
    # The project has existing SQLite databases created before newer models
    # were added. ``create_all`` is idempotent and only creates missing
    # tables, so a restart can repair an old database without touching user
    # data or pretending that migrations were applied.
    create_tables()
    validate_auth_configuration()
    from src.api.websocket import redis_event_listener
    # Do not start a background task before storage initialization succeeds.
    storage_path = os.getenv("STORAGE_PATH", "./storage")
    os.makedirs(storage_path, exist_ok=True)

    event_stop = asyncio.Event()
    event_listener = asyncio.create_task(redis_event_listener(event_stop))
    try:
        logger.info("FastAPI 应用启动完成")
        yield
    finally:
        logger.info("FastAPI 应用关闭中...")
        event_stop.set()
        event_listener.cancel()
        try:
            await event_listener
        except asyncio.CancelledError:
            pass
        logger.info("FastAPI 应用已关闭")


def create_app() -> FastAPI:
    """
    创建并配置 FastAPI 应用实例
    
    Returns:
        配置好的 FastAPI 应用实例
    """
    app = FastAPI(
        title="AI 短剧自动化生产平台",
        description="基于 AI 的短剧自动化生产系统 API",
        version="1.0.0",
        lifespan=lifespan
    )
    
    configure_middlewares(app)
    # CORS must wrap early 429 responses as well as normal route responses.
    configure_cors(app)
    
    # 配置静态文件服务
    configure_static_files(app)
    
    # 注册路由
    register_routes(app)
    
    # 配置异常处理
    configure_exception_handlers(app)
    
    return app


def configure_cors(app: FastAPI):
    """
    配置 CORS（跨域资源共享）
    
    允许前端应用跨域访问 API
    """
    # 从环境变量获取允许的源。通配符与凭据不能同时启用，否则浏览器会
    # 拒绝响应；需要 Cookie/凭据时必须配置明确的前端 Origin。
    raw_origins = os.getenv("CORS_ORIGINS", "*")
    allowed_origins = [origin.strip() for origin in raw_origins.split(",") if origin.strip()]
    if not allowed_origins:
        allowed_origins = ["*"]
    allow_credentials = "*" not in allowed_origins
    
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Retry-After"],
    )
    
    logger.info(
        f"CORS 配置完成: allowed_origins={allowed_origins}, "
        f"allow_credentials={allow_credentials}"
    )


def configure_middlewares(app: FastAPI):
    """
    配置中间件
    
    包括请求日志、性能监控、速率限制等
    """
    # 配置速率限制中间件
    from src.api.rate_limiter import RateLimitMiddleware, get_redis_client
    
    redis_client = get_redis_client()
    from src.api.rate_limiter import parse_rate_limit

    default_rate, default_period = parse_rate_limit(settings.API_RATE_LIMIT)
    app.add_middleware(
        RateLimitMiddleware,
        default_rate=default_rate,
        default_period=default_period,
        redis_client=redis_client
    )
    logger.info("速率限制中间件配置完成")
    
    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        """
        请求日志中间件
        
        记录每个请求的基本信息和响应时间
        """
        start_time = time.time()
        request_id = (request.headers.get("X-Request-ID") or "").strip()[:64] or uuid4().hex
        request.state.request_id = request_id

        # 记录请求信息
        logger.info(
            f"[{request_id}] 请求开始: {request.method} {request.url.path} "
            f"client={request.client.host if request.client else 'unknown'}"
        )
        
        # 处理请求
        response = await call_next(request)
        # Edits to a character, shot or on-disk asset need not touch Project.updated_at.
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and 200 <= response.status_code < 300:
            project_id = str(request.path_params.get("project_id", ""))
            if project_id.isdecimal():
                from src.services.production_readiness import clear_production_readiness_cache

                clear_production_readiness_cache(int(project_id))
        
        # 计算处理时间
        process_time = time.time() - start_time
        
        # 记录响应信息
        logger.info(
            f"[{request_id}] 请求完成: {request.method} {request.url.path} "
            f"status={response.status_code} "
            f"duration={process_time:.3f}s"
        )
        
        # 添加响应头
        response.headers["X-Process-Time"] = str(process_time)
        response.headers["X-Request-ID"] = request_id
        
        return response
    
    logger.info("中间件配置完成")



def configure_static_files(app: FastAPI):
    """
    配置静态文件服务
    
    提供生成的视频、图片等文件的访问
    """
    storage_path = os.getenv("STORAGE_PATH", "./storage")
    
    # 确保存储目录存在
    os.makedirs(storage_path, exist_ok=True)
    
    from src.api.routes.media import router as media_router
    app.include_router(media_router)
    
    logger.info(f"静态文件服务配置完成: path={storage_path}")


def register_routes(app: FastAPI):
    """
    注册 API 路由
    
    包括健康检查、项目管理、任务管理、WebSocket、认证等路由
    """
    # 导入路由
    from src.api.routes import projects_router, tasks_router, seedance_callback_router
    from src.api.routes.websocket import router as websocket_router
    from src.api.routes.auth import router as auth_router
    from src.api.routes.characters import router as characters_router
    from src.api.routes.localization import router as localization_router
    from src.api.character_reference import router as character_reference_router
    from src.api.character_auto_reference import router as character_auto_router
    
    # 注册业务路由
    app.include_router(auth_router)
    app.include_router(projects_router)
    app.include_router(tasks_router)
    app.include_router(seedance_callback_router)
    app.include_router(characters_router)
    app.include_router(localization_router)
    app.include_router(character_reference_router)
    app.include_router(character_auto_router)
    app.include_router(websocket_router)
    
    # 健康检查端点
    from src.services.local_previews import PREVIEW_SIGNATURE_VERSION

    @app.get("/health", tags=["健康检查"])
    def health_check():
        """
        健康检查端点
        
        用于监控系统是否正常运行
        
        Returns:
            健康状态信息
        """
        return {
            "status": "healthy",
            "preview_signature_version": PREVIEW_SIGNATURE_VERSION,
            "service": "AI 短剧自动化生产平台",
            "version": "1.0.0"
        }

    @app.get("/ready", tags=["健康检查"])
    async def readiness_check():
        """Report whether core dependencies can accept production work."""
        from starlette.concurrency import run_in_threadpool

        try:
            checks = await asyncio.wait_for(
                run_in_threadpool(collect_readiness_checks),
                timeout=READINESS_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning("Readiness probe timed out")
            checks = {"database": "timeout", "redis": "timeout"}
        ready = all(value in {"ok", "not_required"} for value in checks.values())
        response = {
            "status": "ready" if ready else "not_ready",
            "service": "AI 短剧自动化生产平台",
            "version": "1.0.0",
            "checks": checks,
        }
        if not ready:
            return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=response)
        return response
    
    # 根路径
    @app.get("/", tags=["根路径"])
    def root():
        """
        根路径端点
        
        返回 API 基本信息
        """
        return {
            "message": "欢迎使用 AI 短剧自动化生产平台 API",
            "version": "1.0.0",
            "docs": "/docs",
            "health": "/health"
        }
    
    logger.info("路由注册完成")


_POSIX_PATH_RE = re.compile(r"(?<![\w:/])/(?:[^\s,;:]+/)*([^\s,;:]+)")
_WINDOWS_PATH_RE = re.compile(r"(?<![\w])[A-Za-z]:\\(?:[^\\\s]+\\)*([^\\\s]+)")


def _safe_error_detail(exc: Exception) -> str:
    """Hide absolute filesystem paths in production 4xx messages."""
    detail = str(exc)
    environment = str(getattr(settings, "ENVIRONMENT", "development")).strip().lower()
    if environment not in {"production", "prod"}:
        return detail
    detail = _POSIX_PATH_RE.sub(lambda match: f"…/{match.group(1)}", detail)
    detail = _WINDOWS_PATH_RE.sub(lambda match: f"…\\{match.group(1)}", detail)
    return detail


def collect_readiness_checks() -> dict[str, str]:
    """Run blocking DB/Redis probes outside the event loop."""
    checks: dict[str, str] = {}
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:
        logger.warning("Readiness database check failed: {}", exc)
        checks["database"] = "unavailable"

    environment = str(getattr(settings, "ENVIRONMENT", "development")).strip().lower()
    require_redis = bool(
        getattr(settings, "READINESS_REQUIRE_REDIS", False)
        or environment in {"production", "prod"}
    )
    if require_redis:
        try:
            from src.api.rate_limiter import get_redis_client

            redis_client = get_redis_client()
            if redis_client is None or not redis_client.ping():
                raise RuntimeError("Redis ping failed")
            checks["redis"] = "ok"
        except Exception as exc:
            logger.warning("Readiness Redis check failed: {}", exc)
            checks["redis"] = "unavailable"
    else:
        checks["redis"] = "not_required"
    return checks

def configure_exception_handlers(app: FastAPI):
    """
    配置全局异常处理器
    
    统一处理各种异常，返回标准错误格式
    """
    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        """Wrap FastAPI validation errors while keeping the detail list shape."""
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content={
                "error": "请求参数校验失败",
                "detail": jsonable_encoder(exc.errors()),
                "path": request.url.path,
            },
        )

    @app.exception_handler(ValueError)
    async def value_error_handler(request: Request, exc: ValueError):
        """
        处理 ValueError 异常
        
        通常是输入验证失败
        """
        logger.warning(f"输入验证失败: {exc}")
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={
                "error": "输入验证失败",
                "detail": _safe_error_detail(exc),
                "path": request.url.path
            }
        )
    
    @app.exception_handler(FileNotFoundError)
    async def file_not_found_handler(request: Request, exc: FileNotFoundError):
        """
        处理 FileNotFoundError 异常
        
        通常是请求的资源不存在
        """
        logger.warning(f"资源不存在: {exc}")
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={
                "error": "资源不存在",
                "detail": _safe_error_detail(exc),
                "path": request.url.path
            }
        )
    
    @app.exception_handler(Exception)
    async def general_exception_handler(request: Request, exc: Exception):
        """
        处理所有未捕获的异常
        
        记录错误日志并返回通用错误响应
        """
        request_id = getattr(request.state, "request_id", None)
        logger.error(f"[{request_id}] 未捕获的异常: {exc}", exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "error": "服务器内部错误",
                "detail": "处理请求时发生错误，请稍后重试",
                "path": request.url.path,
                "request_id": request_id,
            },
            headers={"X-Request-ID": request_id} if request_id else None,
        )
    
    logger.info("异常处理器配置完成")


# 创建应用实例
app = create_app()

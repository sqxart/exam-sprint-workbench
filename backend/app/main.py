"""大学生期末工作台的 FastAPI 入口、离线初始化及单端口前端托管。"""

import re
import sqlite3
from contextlib import asynccontextmanager, closing

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, config
from .database import CourseArchivedError, get_connection, init_db
from .routers import backup, bili, composer, context_pack, courses, drafts, homework, inbox, inkdraft_bridge, jobs, kb_reader, mount_textbook_router, past_exams_router, quiz, radar, settings, system
from .services.backup_service import create_rolling_db_backup
from .services.job_service import job_runner
from .services.quiz_service import seed_default_quiz_cards
from .services.bili_service import seed_default_up_preferences
from .services.seed_courses import seed_real_courses


@asynccontextmanager
async def lifespan(application: FastAPI):
    """启动时先对已有库执行滚动热备，再升级数据库并启动唯一后台任务 Worker。"""
    if config.get_db_path().is_file():
        create_rolling_db_backup()
    db_path = init_db()
    with closing(get_connection(db_path)) as conn:
        if config.is_readonly_configured(config.READONLY_REPLAY_ROOT) and config.READONLY_REPLAY_ROOT.is_dir():
            seed_real_courses(conn, config.READONLY_REPLAY_ROOT, missing_only=True)
        seed_default_quiz_cards(conn)
        # 首次初始化偏好，后续启动保留用户的增删结果。
        seed_default_up_preferences(conn)
    job_runner.start(db_path)
    try:
        yield
    finally:
        job_runner.stop()


def create_app() -> FastAPI:
    """装配 REST 路由，仅在有构建产物时为浏览器页面启用 SPA 回退。"""
    frozen = config.is_frozen()
    docs_options = dict(docs_url=None, redoc_url=None, openapi_url=None) if frozen else {}
    application = FastAPI(title="大学生期末速通与深入伴学工作台", version=__version__, lifespan=lifespan, **docs_options)
    application.add_middleware(
        CORSMiddleware, allow_origins=[f"http://{host}:{port}" for host in ("127.0.0.1", "localhost")
                                      for port in (5173, *range(8765, 8775))], allow_methods=["*"], allow_headers=["*"],
    )
    for module in (settings, courses, bili, composer, context_pack, quiz, homework, backup, inbox, jobs, radar, kb_reader, system, inkdraft_bridge, drafts):
        application.include_router(module.router)
    mount_textbook_router(application)
    application.include_router(bili.global_router)
    application.include_router(past_exams_router)

    _course_write_re = re.compile(r"^/api/courses/([^/]+)/(.+)$")
    _archived_readonly_subpaths = ("kb/prompt-envelope", "exports/cheatsheet", "compose", "assignments/export-packet",
                                   "assignments/solve-sheet", "inkdraft/handoff")

    @application.middleware("http")
    async def guard_archived_course_writes(request: Request, call_next):
        """统一拦截已归档课程下的各类内容写入路由，返回 409 防误改。"""
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            match = _course_write_re.match(request.url.path)
            if match:
                slug, subpath = match.group(1), match.group(2)
                if slug not in ("seed", "import-manifest", "demo") and subpath not in _archived_readonly_subpaths:
                    with closing(get_connection()) as conn:
                        row = conn.execute("SELECT is_archived FROM courses WHERE slug=?", (slug,)).fetchone()
                        if row is not None and int(row["is_archived"] or 0) == 1:
                            return JSONResponse({"detail": "课程已归档，请先取消归档后再修改"}, status_code=409)
        return await call_next(request)

    @application.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        """保留可定位错误的字段与类型，不回显可能携带密钥的原始输入。"""
        if request.url.path == "/api/settings/byom":
            return JSONResponse({"detail": "模型设置字段或 JSON 格式无效"}, status_code=422)
        details = [{k: error[k] for k in ("loc", "msg", "type")} for error in exc.errors()]
        return JSONResponse({"detail": details}, status_code=422)

    @application.exception_handler(KeyError)
    @application.exception_handler(FileNotFoundError)
    async def missing(request: Request, exc: Exception):
        """统一报告不存在的课程、章节、分集、题目或文件。"""
        return JSONResponse({"detail": "请求的记录或文件不存在"}, status_code=404)

    @application.exception_handler(PermissionError)
    async def denied(request: Request, exc: PermissionError):
        """报告来源或导出的目录边界错误。"""
        return JSONResponse({"detail": "无权访问该路径"}, status_code=403)

    @application.exception_handler(CourseArchivedError)
    async def course_archived(request: Request, exc: CourseArchivedError):
        """已归档课程处于只读保护态，提示用户先取消归档。"""
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @application.exception_handler(sqlite3.IntegrityError)
    async def conflicting_record(request: Request, exc: sqlite3.IntegrityError):
        """将重复建档或无效外键转换为客户端可处理的冲突响应。"""
        return JSONResponse({"detail": "记录已存在或关联的记录无效"}, status_code=409)

    @application.exception_handler(ValueError)
    async def invalid_value(request: Request, exc: ValueError):
        """将服务层的业务校验失败转换为可读的请求错误。"""
        return JSONResponse({"detail": str(exc)}, status_code=422)

    dist = config.resolve_resource_path("frontend", "dist")
    if (dist / "assets").is_dir():
        application.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")
    if (dist / "index.html").is_file():
        @application.exception_handler(StarletteHTTPException)
        async def serve_frontend(request: Request, exc: StarletteHTTPException):
            """页面深链回退到入口，保留 API、静态资源及错误方法的原始状态码。"""
            prefix = request.url.path.split("/", 2)[1]
            if (exc.status_code == 404 and request.method in ("GET", "HEAD")
                    and prefix not in ("api", "assets")
                    and not (frozen and prefix in ("docs", "redoc", "openapi.json"))):
                return FileResponse(dist / "index.html", media_type="text/html", headers={"Cache-Control": "no-cache"})
            return await http_exception_handler(request, exc)

    return application


app = create_app()

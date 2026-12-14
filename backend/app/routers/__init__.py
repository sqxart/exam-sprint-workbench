"""工作台 HTTP 路由与请求内数据库连接。"""

from contextlib import closing
from sqlite3 import Connection

from ..database import get_connection
from ..models.schemas import CourseProfile
from ..services.mirror import load_course_profile


def open_db() -> closing[Connection]:
    """在同步路由的执行线程内创建并关闭本次请求专属的 SQLite 连接。"""
    return closing(get_connection())


def require_profile(conn: Connection, slug: str) -> CourseProfile:
    """读取课程完整快照，缺失时由 API 统一响应 404。"""
    profile = load_course_profile(conn, slug)
    if profile is None:
        raise KeyError("课程不存在")
    return profile


from .past_exams import router as past_exams_router


def mount_textbook_router(application) -> None:
    """独立挂载教材子系统，保留其他课程模块的注册入口。"""
    from .textbooks import router

    application.include_router(router)

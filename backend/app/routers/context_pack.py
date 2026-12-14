"""外部 AI 上下文包及离线建档提示接口。"""

from fastapi import APIRouter

from ..models.schemas import (
    ContextPackHistoryItem, ContextPackRequest, ContextPackResponse, CourseSlug, OfflineBuildPromptResponse,
)
from ..services import context_pack
from . import open_db

router = APIRouter(prefix="/api/courses/{slug}", tags=["上下文包"])


@router.post("/context-pack")
def create_pack(slug: CourseSlug, req: ContextPackRequest) -> ContextPackResponse:
    """生成包含考纲边界和本机可读路径的上下文包。"""
    with open_db() as conn:
        return context_pack.generate_context_pack(conn, slug, req)


@router.get("/context-packs")
def history(slug: CourseSlug) -> list[ContextPackHistoryItem]:
    """返回本课已导出的上下文包预览。"""
    with open_db() as conn:
        return context_pack.list_context_packs(conn, slug)


@router.get("/offline-build-prompt")
def build_prompt(slug: CourseSlug) -> OfflineBuildPromptResponse:
    """按已扫描的资料生成可离线复制的建档提示词。"""
    with open_db() as conn:
        return context_pack.generate_offline_build_prompt(conn, slug)

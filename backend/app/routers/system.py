"""系统能力体检（Capability Doctor）与全局跨课检索路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from ..services import capabilities_service
from . import open_db

router = APIRouter(prefix="/api", tags=["系统体检与全局检索"])


@router.get("/system/capabilities")
def get_system_capabilities() -> dict[str, Any]:
    """探测本机外部增强工具可用性与纯本地降级方案。"""
    return capabilities_service.inspect_capabilities()


@router.get("/search/global")
def search_global(
    q: str = Query(..., min_length=1, max_length=200),
    course_slug: str | None = None,
    kind: str | None = None,
    include_archived: bool = False,
    limit: int = Query(20, ge=1, le=100),
) -> dict[str, Any]:
    """跨全部未归档课程实时检索 global_kb_fts，支持 Ctrl+K 全局检索。"""
    with open_db() as conn:
        hits = capabilities_service.search_global_kb(
            conn,
            q,
            course_slug=course_slug,
            kind=kind,
            include_archived=include_archived,
            limit=limit,
        )
    return {"query": q, "total": len(hits), "hits": hits}

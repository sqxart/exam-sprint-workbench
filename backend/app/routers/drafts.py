"""MCP AI 待审核草稿提案的人工审阅、采纳入库与丢弃路由。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Path as ApiPath, Query
from pydantic import BaseModel, ConfigDict, Field

from ..models.schemas import CourseSlug
from ..services import draft_proposal_service
from . import open_db

router = APIRouter(prefix="/api", tags=["AI 草稿审核门禁"])
_PositiveId = Annotated[int, ApiPath(gt=0)]


class DraftReviewRequest(BaseModel):
    """采纳或丢弃草稿时的可选审核备注。"""

    model_config = ConfigDict(extra="forbid")
    review_note: str = Field(default="", max_length=500)


@router.get("/courses/{slug}/drafts")
def list_course_drafts(
    slug: CourseSlug,
    status: Literal["pending_review", "approved", "rejected", "all"] = "pending_review",
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """列出指定课程的外部 Agent 草稿提案与待审核计数。"""
    with open_db() as conn:
        return draft_proposal_service.list_draft_proposals(conn, slug, status=status, limit=limit)


@router.post("/courses/{slug}/drafts/{draft_id}/approve")
def approve_course_draft(
    slug: CourseSlug,
    draft_id: _PositiveId,
    req: DraftReviewRequest | None = None,
) -> dict[str, Any]:
    """人工确认采纳草稿，正式写入题库（quiz_questions+fsrs_states）或课程笔记。"""
    note = req.review_note if req is not None else ""
    try:
        with open_db() as conn:
            return draft_proposal_service.approve_draft_proposal(conn, slug, draft_id, review_note=note)
    except draft_proposal_service.DraftStatusConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/courses/{slug}/drafts/{draft_id}/reject")
def reject_course_draft(
    slug: CourseSlug,
    draft_id: _PositiveId,
    req: DraftReviewRequest | None = None,
) -> dict[str, Any]:
    """人工丢弃待审核草稿，严禁污染正式业务表。"""
    note = req.review_note if req is not None else ""
    try:
        with open_db() as conn:
            return draft_proposal_service.reject_draft_proposal(conn, slug, draft_id, review_note=note)
    except draft_proposal_service.DraftStatusConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

"""后台任务列表、提交、续跑、取消与 SSE 实时进度流路由。"""

from __future__ import annotations

import json
import time
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from ..services import job_service
from . import open_db

router = APIRouter(prefix="/api/jobs", tags=["后台任务队列"])


class JobCreateRequest(BaseModel):
    """创建后台异步任务的请求体。"""

    model_config = ConfigDict(extra="forbid")
    job_type: str = Field(..., min_length=1)
    course_slug: str = ""
    title: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    progress_total: int = Field(1, ge=1)


@router.get("")
def get_jobs(
    course_slug: str | None = None,
    status: str | None = None,
    limit: int = Query(20, ge=1, le=100),
):
    """列出后台任务记录（默认按创建时间倒序）。"""
    with open_db() as conn:
        return job_service.list_jobs(conn, course_slug=course_slug, status=status, limit=limit)


@router.post("", status_code=202)
def create_job(req: JobCreateRequest):
    """提交一个受支持的后台任务并立即返回 202 Accepted。"""
    with open_db() as conn, conn:
        job = job_service.enqueue_job(
            conn,
            req.job_type,
            course_slug=req.course_slug,
            title=req.title,
            payload=req.payload,
            progress_total=req.progress_total,
        )
    return JSONResponse(job, status_code=202)


@router.get("/{job_id}")
def get_job_detail(job_id: str):
    """查询单个后台任务当前状态与结果。"""
    with open_db() as conn:
        return job_service.get_job(conn, job_id)


@router.post("/{job_id}/resume")
def resume_job(job_id: str):
    """将 INTERRUPTED 或 FAILED 任务重新排入后台执行。"""
    with open_db() as conn, conn:
        return job_service.resume_job(conn, job_id)


@router.post("/{job_id}/cancel")
def cancel_job(job_id: str):
    """取消尚未完成的后台任务。"""
    with open_db() as conn, conn:
        return job_service.cancel_job(conn, job_id)


def _format_sse(event: str, payload: dict[str, Any]) -> str:
    """格式化单条 Server-Sent Events 帧。"""
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.get("/{job_id}/stream")
def stream_job_progress(job_id: str):
    """以 SSE (text/event-stream) 推送任务实时进度，到达终态后自动结束流。"""
    with open_db() as conn:
        initial = job_service.get_job(conn, job_id)

    def event_stream():
        last_signature: tuple[Any, ...] | None = None
        seq = job_service.job_runner.current_seq()
        deadline = time.monotonic() + 300.0
        snapshot = initial

        while True:
            sig = (
                snapshot["status"],
                snapshot["progress_current"],
                snapshot["progress_total"],
                snapshot["message"],
                snapshot["updated_at"],
            )
            if sig != last_signature:
                last_signature = sig
                yield _format_sse("progress", snapshot)
                if snapshot["status"] in job_service.TERMINAL_STATUSES:
                    yield _format_sse("done", snapshot)
                    return

            if time.monotonic() >= deadline:
                yield _format_sse("done", snapshot)
                return

            new_seq = job_service.job_runner.wait_for_change(seq, timeout=0.35)
            if new_seq == seq:
                continue
            seq = new_seq
            with open_db() as conn:
                snapshot = job_service.get_job(conn, job_id)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )

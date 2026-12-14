"""CourseHub ↔ InkDraft 跨端状态探测与零搬运交接路由。"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from ..models.schemas import CourseSlug
from ..services import assignment_packet_service, inkdraft_bridge_service
from . import open_db

router = APIRouter(prefix="/api", tags=["InkDraft 跨端直连桥"])


class InkDraftHandoffRequest(BaseModel):
    """发送已人工确认的 AssignmentPacket 到 InkDraft 的请求体。"""

    model_config = ConfigDict(extra="forbid")
    packet_dir: str | None = Field(default=None, max_length=1024)
    packet_id: str | None = Field(default=None, max_length=160)
    paper: Literal["none", "white-paper", "lined-paper", "grid-paper"] = "lined-paper"
    imaging: Literal["none", "clean-scan", "desk-photo"] = "clean-scan"
    strict: bool = False
    prefer_mode: Literal["auto", "http", "cli"] = "auto"


@router.get("/system/inkdraft-status")
def get_inkdraft_status() -> dict[str, Any]:
    """安全探测本机 InkDraft Studio HTTP 服务（loopback）及 CLI 可用性。"""
    return inkdraft_bridge_service.get_inkdraft_status()


@router.post("/courses/{slug}/inkdraft/handoff")
def handoff_to_inkdraft(slug: CourseSlug, req: InkDraftHandoffRequest) -> dict[str, Any]:
    """强制校验契约与人工确认门禁后，推送作业包到本机 InkDraft 或回退 CLI/离线指引。"""
    with open_db() as conn:
        if conn.execute("SELECT 1 FROM courses WHERE slug=?", (slug,)).fetchone() is None:
            raise KeyError("课程不存在")
    try:
        return inkdraft_bridge_service.handoff_assignment_packet(
            slug,
            packet_dir=req.packet_dir,
            packet_id=req.packet_id,
            paper=req.paper,
            imaging=req.imaging,
            strict=req.strict,
            prefer_mode=req.prefer_mode,
        )
    except inkdraft_bridge_service.PacketNotConfirmedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except inkdraft_bridge_service.PacketAccessDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except assignment_packet_service.PacketContractError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except inkdraft_bridge_service.InkDraftBridgeError as exc:
        detail: Any = {"message": str(exc), "remediation": exc.remediation} if exc.remediation else str(exc)
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc


@router.get("/courses/{slug}/inkdraft/renders/{filename}", response_class=FileResponse)
def download_inkdraft_render(slug: CourseSlug, filename: str) -> FileResponse:
    """下载通过本机 InkDraft CLI 回退渲染生成的当前课程 PDF 成品。"""
    try:
        target = inkdraft_bridge_service.resolve_rendered_pdf_path(slug, filename)
    except inkdraft_bridge_service.PacketAccessDeniedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return FileResponse(target, media_type="application/pdf", filename=target.name)

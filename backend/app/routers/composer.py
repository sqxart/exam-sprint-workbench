"""双轨文档汇编导出路由（支持 MD / 离线 HTML / Pandoc Docx / Typst PDF / 原件合并 PDF）。"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from doc_composer import DependencyMissingError, PresetName
from doc_composer.models import OutputFormat

from ..models.schemas import CourseSlug
from ..services import composer_service
from ..services.context_pack import resolve_export_path
from . import open_db

router = APIRouter(prefix="/api", tags=["双轨汇编导出"])


class ComposeItemSpec(BaseModel):
    """单个参与汇编导出的条目描述。"""

    model_config = ConfigDict(extra="allow")
    type: Literal["kb_doc", "chapter", "question", "note", "markdown", "text"] = "kb_doc"
    doc_id: str | None = None
    chapter_id: int | None = Field(default=None, gt=0)
    question_id: int | None = Field(default=None, gt=0)
    title: str = ""
    content_markdown: str = ""
    page_ranges: str = ""
    anchor: str = ""


class ComposeExportRequest(BaseModel):
    """双轨汇编导出请求体。"""

    model_config = ConfigDict(extra="forbid")
    items: list[ComposeItemSpec] = Field(..., min_length=1, max_length=100)
    output_format: OutputFormat = "md"
    preset: PresetName = None
    title: str = ""
    subtitle: str = ""
    strict: bool = False
    include_toc: bool = True
    include_page_numbers: bool = True
    paper: Literal["A4", "B5", "Letter"] = "A4"


@router.post("/courses/{slug}/compose")
def compose_course(slug: CourseSlug, req: ComposeExportRequest) -> dict[str, Any]:
    """按选中条目与排序执行双轨汇编导出，返回下载地址与可复现元数据。"""
    try:
        with open_db() as conn:
            return composer_service.compose_course_materials(
                conn,
                slug,
                items_spec=[item.model_dump() for item in req.items],
                output_format=None if req.preset and "output_format" not in req.model_fields_set else req.output_format,
                preset=req.preset,
                title=req.title,
                subtitle=req.subtitle,
                strict=req.strict,
                include_toc=req.include_toc,
                include_page_numbers=req.include_page_numbers,
                paper=req.paper,
            )
    except DependencyMissingError as exc:
        raise HTTPException(status_code=424, detail=str(exc)) from exc


@router.get("/courses/{slug}/compose/download/{filename}")
def download_composed_file(slug: CourseSlug, filename: str) -> FileResponse:
    """安全下载当前课程在 exports 目录生成的汇编产物。"""
    if not filename.startswith(f"compose_{slug}_"):
        raise PermissionError("导出文件不属于当前课程")
    target = resolve_export_path(filename)
    if not target.is_file():
        raise FileNotFoundError("汇编导出文件不存在")
    media_types = {
        ".md": "text/markdown; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".pdf": "application/pdf",
        ".zip": "application/zip",
        ".json": "application/json; charset=utf-8",
    }
    media_type = media_types.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(target, media_type=media_type, filename=target.name)

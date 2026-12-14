"""统一知识库阅览室（5 格式预览、安全 soffice 转码与 PromptEnvelope 导出）路由。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..models.schemas import CourseSlug
from ..services import kb_reader_service
from . import open_db

router = APIRouter(prefix="/api", tags=["统一知识库阅览室"])

TaskKind = Literal["explain", "summarize", "check_solution", "formula_normalize", "condense_overflow", "custom"]


class PromptEnvelopeRequest(BaseModel):
    """生成可供外部免费网页 AI 使用的无密钥 PromptEnvelope v1.0。"""

    model_config = ConfigDict(extra="forbid")
    task_kind: TaskKind = "explain"
    instruction_markdown: str = ""
    doc_id: str | None = None
    question_id: int | None = Field(default=None, gt=0)
    max_chars: int = Field(default=8000, ge=500, le=32000)


@router.get("/courses/{slug}/kb/documents")
def list_kb_documents(slug: CourseSlug, category: str | None = None, q: str | None = None):
    """获取左栏知识库树分类计数及过滤后的文档清单。"""
    with open_db() as conn:
        return kb_reader_service.list_kb_documents(conn, slug, category=category, q=q)


@router.get("/courses/{slug}/kb/documents/{doc_id:path}/office-preview")
def get_office_preview(slug: CourseSlug, doc_id: str, raw: bool = False):
    """安全转换 Office 为 PDF 并返回预览元信息或 PDF 原流；失败时自动降级 Markdown。"""
    with open_db() as conn:
        result = kb_reader_service.get_kb_office_preview(conn, slug, doc_id)
    if raw:
        if result["mode"] != "pdf" or not result["pdf_path"]:
            raise HTTPException(status_code=404, detail="当前文档已降级为简化文本预览，无 PDF 文件")
        return FileResponse(
            result["pdf_path"],
            media_type="application/pdf",
            headers={"Content-Disposition": "inline", "Cache-Control": "no-cache"},
        )
    return JSONResponse({k: v for k, v in result.items() if k != "pdf_path"})


def _build_safe_file_response(
    file_path: Path, media_type: str, filename: str, *, download: bool = False,
) -> FileResponse:
    """构造原件和附件共用的下载头与预览沙盒。"""
    # 清理控制字符和路径分隔符，Unicode 文件名通过 RFC 5987 编码发送。
    safe_name = "".join(char for char in filename if char.isprintable() and char not in '"/\\').strip() or "asset"
    if not media_type.isascii() or not media_type.isprintable():
        media_type = "application/octet-stream"
    base_type = media_type.split(";", 1)[0].strip().lower()
    suffixes = {file_path.suffix.lower(), Path(safe_name).suffix.lower()}
    is_svg = base_type == "image/svg+xml" or ".svg" in suffixes
    is_active_doc = base_type in {"text/html", "application/xhtml+xml", "text/xml", "application/xml"} or suffixes & {
        ".html", ".htm", ".xhtml", ".xml",
    }
    ascii_name = safe_name.encode("ascii", errors="ignore").decode("ascii").strip()
    if not ascii_name or ascii_name.startswith("."):
        ascii_name = f"asset{Path(safe_name).suffix}"
        ascii_name = ascii_name.encode("ascii", errors="ignore").decode("ascii")
    disposition = "inline"
    if is_active_doc or download:
        disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(safe_name, safe='')}"
    headers = {
        "Content-Disposition": disposition,
        "X-Content-Type-Options": "nosniff",
        "X-CourseHub-Filename": ascii_name,
        "Cache-Control": "no-cache",
    }
    if is_svg or is_active_doc:
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
    return FileResponse(file_path, media_type=media_type, headers=headers)


@router.get("/courses/{slug}/kb/documents/{doc_id:path}/file")
def get_kb_file(slug: CourseSlug, doc_id: str, download: bool = Query(default=False)):
    """预览或下载受沙盒保护的文档原件。"""
    with open_db() as conn:
        file_info = kb_reader_service.get_kb_document_file(conn, slug, doc_id)
    return _build_safe_file_response(*file_info, download=download)


@router.get("/courses/{slug}/kb/documents/{doc_id:path}/attachments/{att_index:int}")
def get_kb_attachment(slug: CourseSlug, doc_id: str, att_index: int, download: bool = Query(default=False)):
    """按原始附件下标预览或下载有效的本地文件。"""
    with open_db() as conn:
        file_info = kb_reader_service.get_kb_document_attachment_file(conn, slug, doc_id, att_index)
    return _build_safe_file_response(*file_info, download=download)


@router.get("/courses/{slug}/kb/documents/{doc_id:path}")
def get_kb_document(slug: CourseSlug, doc_id: str):
    """读取知识库文档详情与 5 类格式预览载荷。"""
    with open_db() as conn:
        return kb_reader_service.get_kb_document_detail(conn, slug, doc_id)


@router.post("/courses/{slug}/kb/prompt-envelope")
def create_kb_prompt_envelope(slug: CourseSlug, req: PromptEnvelopeRequest):
    """生成并校验 PromptEnvelope v1.0，供用户一键复制到外部免费 AI。"""
    with open_db() as conn:
        return kb_reader_service.build_prompt_envelope(
            conn,
            slug,
            task_kind=req.task_kind,
            instruction_markdown=req.instruction_markdown,
            doc_id=req.doc_id,
            question_id=req.question_id,
            max_chars=req.max_chars,
        )

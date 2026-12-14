"""教材定版、候选验真、分片建库与原页检索接口。"""

from hashlib import sha256
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.datastructures import UploadFile as FormUpload

from ..models.schemas import (
    ConverterBackendInfo, CourseSlug, IsbnImageResult, PdfVerificationReport, TextbookAcquisitionGuide,
    TextbookChapterDetail, TextbookClue, TextbookDetail, TextbookFileRequest, TextbookIngestRequest,
    TextbookIngestResult, TextbookLockRequest, TextbookSearchHit,
)
from ..services import textbook_service as service
from . import open_db
from .uploads import WorkspaceUploadRoute

MAX_SOURCE_BYTES = 200 * 1024**2
MAX_IMAGE_BYTES = 20 * 1024**2
_SOURCE_LOCKS = [Lock() for _ in range(32)]


class _TextbookUploadRoute(WorkspaceUploadRoute):
    """教材原件与封底、补页照片分别执行单文件限额。"""

    def upload_limits(self):
        """为表单边界和非文件字段另留一 MiB。"""
        image = self.path.endswith(("/parse-isbn-image", "/supplement-photo"))
        limit = MAX_IMAGE_BYTES if image else MAX_SOURCE_BYTES
        return limit, limit + 1024**2, 1


router = APIRouter(prefix="/api", tags=["指定教材"], route_class=_TextbookUploadRoute)
_COURSE = "/courses/{slug}/textbook"


@router.get("/textbook/backends")
def backends() -> list[ConverterBackendInfo]:
    """列出本机可用的转换器和适配器状态。"""
    return service.list_converter_backends()


@router.get(_COURSE)
def textbooks(slug: CourseSlug) -> list[TextbookDetail]:
    """列出本课锁定的教材、目录及转换进度。"""
    with open_db() as conn:
        return service.list_textbooks(conn, slug)


@router.get(_COURSE + "/clues")
def clues(slug: CourseSlug) -> list[TextbookClue]:
    """从本课档案和一手材料定位教材线索。"""
    with open_db() as conn:
        return service.mine_textbook_clues(conn, slug)


@router.post(_COURSE + "/lock")
def lock(slug: CourseSlug, req: TextbookLockRequest) -> TextbookDetail:
    """锁定教材版本并同步课程镜像。"""
    with open_db() as conn:
        return service.lock_textbook_edition(conn, slug, req)


def _require_course(conn, slug: str) -> None:
    """在处理上传内容之前确认课程存在。"""
    if not conn.execute("SELECT 1 FROM courses WHERE slug=?", (slug,)).fetchone():
        raise KeyError("课程不存在")


@router.post(_COURSE + "/parse-isbn-image")
def parse_isbn(slug: CourseSlug, file: Annotated[UploadFile, File()]) -> IsbnImageResult:
    """从上传的封底图片识别并校验 ISBN。"""
    with open_db() as conn:
        _require_course(conn, slug)
    return IsbnImageResult(**service.parse_isbn_from_image(file.file.read()))


@router.get(_COURSE + "/acquisition-guide")
def acquisition_guide(slug: CourseSlug, custom_dirs: Annotated[list[str] | None, Query()] = None) -> TextbookAcquisitionGuide:
    """检索本地书库并生成对应本书的合法获取入口。"""
    with open_db() as conn:
        return service.get_acquisition_guide(conn, slug, custom_dirs)


@contextmanager
def _save_source(conn, slug: str, upload: FormUpload, suffix: str):
    """复用内容相同的原件，处理失败时仅撤回本次创建且没有断点引用的文件。"""
    directory = service._artifact_path(slug, "sources")
    directory.mkdir(parents=True, exist_ok=True)
    digest = sha256()
    temporary = None
    try:
        with NamedTemporaryFile(dir=directory, delete=False) as stream:
            temporary = service._artifact_path(slug, Path(stream.name))
            while data := upload.file.read(1024 * 1024):
                digest.update(data)
                stream.write(data)
            if stream.tell() == 0:
                raise ValueError("上传文件为空")
        target = service._artifact_path(slug, directory / (digest.hexdigest() + suffix))
        # 同一份原件并发验真和导入时，失败请求不能删除另一个请求正在使用的文件。
        with _SOURCE_LOCKS[digest.digest()[0] % len(_SOURCE_LOCKS)]:
            created = not target.exists()
            if created:
                temporary.replace(target)
            try:
                yield target
            except BaseException:
                if created and not conn.execute(
                    "SELECT 1 FROM course_textbooks WHERE source_pdf_path=?", (str(target),)
                ).fetchone():
                    target.unlink(missing_ok=True)
                raise
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def _persist_upload_for_job(slug: str, upload: FormUpload, suffix: str) -> Path:
    """将异步教材拆章任务上传的文件持久化到课程 sources 目录，供后台 Worker 读取。"""
    directory = service._artifact_path(slug, "sources")
    directory.mkdir(parents=True, exist_ok=True)
    digest = sha256()
    temporary = None
    try:
        with NamedTemporaryFile(dir=directory, delete=False) as stream:
            temporary = service._artifact_path(slug, Path(stream.name))
            while data := upload.file.read(1024 * 1024):
                digest.update(data)
                stream.write(data)
            if stream.tell() == 0:
                raise ValueError("上传文件为空")
        target = service._artifact_path(slug, directory / (digest.hexdigest() + suffix))
        with _SOURCE_LOCKS[digest.digest()[0] % len(_SOURCE_LOCKS)]:
            if not target.exists():
                temporary.replace(target)
        return target
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def _process_source(slug: str, values: dict, upload: FormUpload | None, ingest: bool, *, async_mode: bool = False):
    """在同一个工作线程内保存原件、打开数据库并执行同步操作或入后台队列。"""
    model = TextbookIngestRequest if ingest else TextbookFileRequest
    try:
        req = model.model_validate(values)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc
    suffix = Path(req.file_path).suffix.lower()
    allowed = {".pdf", ".docx", ".md"} if ingest else {".pdf"}
    if suffix not in allowed:
        raise ValueError("不支持此操作的文件类型")
    with open_db() as conn:
        _require_course(conn, slug)
        if ingest and async_mode:
            from ..services import job_service
            assert isinstance(req, TextbookIngestRequest)
            job_path = str(_persist_upload_for_job(slug, upload, suffix)) if upload else req.file_path
            with conn:
                job = job_service.enqueue_job(
                    conn,
                    "textbook_ingest",
                    course_slug=slug,
                    title=f"教材拆章 {Path(req.file_path).name}",
                    payload={
                        "file_path": job_path,
                        "textbook_id": req.textbook_id,
                        "chunk_size": req.chunk_size,
                        "max_pages": req.max_pages,
                        "backend": req.backend,
                        "allow_small_chunks": True,
                    },
                )
            return JSONResponse(job, status_code=202)
        source = _save_source(conn, slug, upload, suffix) if upload else nullcontext(req.file_path)
        with source as path:
            if isinstance(req, TextbookIngestRequest):
                return service.ingest_textbook_file(conn, slug, path, textbook_id=req.textbook_id,
                                                    chunk_size=req.chunk_size, max_pages=req.max_pages, backend=req.backend)
            return service.verify_candidate_pdf(conn, slug, path, textbook_id=req.textbook_id)


async def _file_request(request: Request, slug: str, ingest: bool, *, async_mode: bool = False):
    """兼容 JSON 本地路径与带参数的 multipart 上传，并及时关闭上传流。"""
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type == "application/json":
        values = await request.json()
        return await run_in_threadpool(_process_source, slug, values, None, ingest, async_mode=async_mode)
    if media_type == "multipart/form-data":
        async with request.form() as form:
            upload = form.get("file")
            if not isinstance(upload, FormUpload) or not upload.filename:
                raise ValueError("请上传 file 文件")
            values = {k: v for k, v in form.items() if k != "file"}
            values["file_path"] = upload.filename
            return await run_in_threadpool(_process_source, slug, values, upload, ingest, async_mode=async_mode)
    raise HTTPException(415, "请使用 application/json 或 multipart/form-data")


def _request_body(model: type[TextbookFileRequest]) -> dict:
    """让交互式 API 文档同时展示本机路径和上传两种请求格式。"""
    schema = model.model_json_schema()
    fields = {name: field for name, field in schema["properties"].items() if name != "file_path"}
    fields["file"] = {"type": "string", "format": "binary"}
    return {"requestBody": {"required": True, "content": {
        "application/json": {"schema": schema},
        "multipart/form-data": {"schema": {"type": "object", "properties": fields, "required": ["file"]}},
    }}}


@router.post(_COURSE + "/verify-pdf", openapi_extra=_request_body(TextbookFileRequest))
async def verify_pdf(slug: CourseSlug, request: Request) -> PdfVerificationReport:
    """使用校内章节和课堂指纹核验候选 PDF。"""
    return await _file_request(request, slug, False)


@router.post(_COURSE + "/ingest", openapi_extra=_request_body(TextbookIngestRequest))
async def ingest_file(slug: CourseSlug, request: Request, async_mode: bool = False):
    """在指定页数预算内导入教材，复用此前已完成的分片；async_mode=true 时入后台队列返回 202。"""
    return await _file_request(request, slug, True, async_mode=async_mode)


@router.post(_COURSE + "/{textbook_id}/build-skeleton")
def skeleton(slug: CourseSlug, textbook_id: int) -> TextbookIngestResult:
    """凭课程目录与课堂证据生成可补页的知识库。"""
    with open_db() as conn:
        return service.build_skeleton_kb(conn, slug, textbook_id)


@router.post(_COURSE + "/{textbook_id}/supplement-photo")
def supplement(slug: CourseSlug, textbook_id: int, chapter_index: Annotated[int, Form(ge=1)],
               page_label: Annotated[str, Form(min_length=1)], file: Annotated[UploadFile, File()]) -> TextbookChapterDetail:
    """把例题照片及其可检索文字归入指定教材章节。"""
    with open_db() as conn:
        return service.supplement_page_photo(conn, slug, textbook_id, chapter_index, page_label,
                                              file.file.read(), file.filename or "photo.png")


@router.get(_COURSE + "/search")
def search(slug: CourseSlug, q: Annotated[str, Query(min_length=1)],
           limit: Annotated[int, Query(ge=1, le=100)] = 10) -> list[TextbookSearchHit]:
    """按中英文概念检索本课教材的页级片段。"""
    with open_db() as conn:
        _require_course(conn, slug)
        return service.search_textbook_fts(conn, slug, q, limit)


@router.get(_COURSE + "/{textbook_id}/chapters/{chapter_index}")
def chapter(slug: CourseSlug, textbook_id: int, chapter_index: int) -> TextbookChapterDetail:
    """读取带有页码来源的完整章节。"""
    with open_db() as conn:
        return service.get_textbook_chapter(conn, slug, textbook_id, chapter_index)

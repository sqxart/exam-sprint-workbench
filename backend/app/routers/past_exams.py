"""往年卷建档、页图校正、题库联动与双轨印刷接口。"""

import re
from typing import Annotated, Literal

from fastapi import APIRouter, File, Form, Path as ApiPath, UploadFile
from fastapi.responses import FileResponse, JSONResponse

from .. import config
from ..config import is_reserved_filename as isreserved
from ..models.schemas import (
    CourseSlug, PastExamDetectRequest, PastExamDetectResponse, PastExamExtractRequest,
    PastExamPageItem, PastExamPageProcessRequest, PastExamPaperDetail, PastExamPaperSummary,
    PastExamQuestionItem, PastExamQuestionUpdate, PastExamSendRequest, PastExamSendResult,
    PastExamSplitToQuizRequest, PastExamSplitToQuizResult, Track1PdfResponse, Track2PdfResponse,
)
from ..services import past_exam_service as papers
from . import open_db
from .uploads import WorkspaceUploadRoute

router = APIRouter(prefix="/api", tags=["往年真题卷"])
_COLLECTION = "/courses/{slug}/past-exams"
_PAPER = _COLLECTION + "/{paper_id}"
_PositiveId = Annotated[int, ApiPath(gt=0)]


class _PaperUploadRoute(WorkspaceUploadRoute):
    """多文件共用一次试卷上传的体积限额。"""

    def upload_limits(self):
        """将文件和普通字段计入同一个请求预算。"""
        return papers.MAX_UPLOAD_BYTES, papers.MAX_UPLOAD_BYTES, 1000


@router.get(_COLLECTION)
def list_papers(slug: CourseSlug) -> list[PastExamPaperSummary]:
    """列出本课程已经建档的试卷。"""
    with open_db() as conn:
        return papers.list_papers(conn, slug)


def upload(slug: CourseSlug, files: Annotated[list[UploadFile], File()], title: Annotated[str, Form(min_length=1)],
           exam_year: Annotated[str, Form()] = "", semester: Annotated[str, Form()] = "",
           source_label: Annotated[str, Form()] = "", auto_process: Annotated[bool, Form()] = True) -> PastExamPaperDetail:
    """按提交顺序拆页，可在上传后立即生成扫描预览。"""
    with open_db() as conn:
        uploads = ((file.filename or "", file.file.read()) for file in files)
        return papers.create_and_ingest_paper(conn, slug, uploads, title, exam_year, semester, source_label, auto_process)


router.add_api_route(_COLLECTION + "/upload", upload, methods=["POST"], status_code=201,
                     route_class_override=_PaperUploadRoute)


@router.get(_PAPER)
def detail(slug: CourseSlug, paper_id: _PositiveId) -> PastExamPaperDetail:
    """获取本卷逐页预览及已经提取的题目。"""
    with open_db() as conn:
        return papers.get_paper_detail(conn, slug, paper_id)


@router.patch(_PAPER + "/pages/{page_num}/process")
def process(slug: CourseSlug, paper_id: _PositiveId, page_num: _PositiveId,
            request: PastExamPageProcessRequest) -> PastExamPageItem:
    """由原图重新执行本页的透视校正和清洗。"""
    with open_db() as conn:
        return papers.process_page(conn, slug, paper_id, page_num, **request.model_dump(exclude_unset=True))


@router.post(_PAPER + "/build-track1")
def track1(slug: CourseSlug, paper_id: _PositiveId) -> Track1PdfResponse:
    """生成保留印刷文字与图形的 A4 扫描卷。"""
    with open_db() as conn:
        return Track1PdfResponse(**papers.build_track1_pdf(conn, slug, paper_id))


@router.post(_PAPER + "/extract-questions")
def extract(slug: CourseSlug, paper_id: _PositiveId,
            request: PastExamExtractRequest, async_mode: bool = False):
    """优先用原生文字切题，对扫描页识别文字并定位配图；async_mode=true 时返回 202。"""
    if async_mode:
        from ..services import job_service
        with open_db() as conn, conn:
            papers.require_paper(conn, slug, paper_id)
            job = job_service.enqueue_job(
                conn,
                "past_exam_extract",
                course_slug=slug,
                title=f"往年卷切题 #{paper_id}",
                payload={"paper_id": paper_id},
            )
        return JSONResponse(job, status_code=202)
    with open_db() as conn:
        return papers.extract_and_segment_questions(conn, slug, paper_id)


@router.patch(_PAPER + "/questions/{question_id}")
def edit_question(slug: CourseSlug, paper_id: _PositiveId, question_id: _PositiveId,
                  request: PastExamQuestionUpdate) -> PastExamQuestionItem:
    """校订一道题的题面、答案、解析、题型及所属考点。"""
    with open_db() as conn:
        return papers.update_question(conn, slug, paper_id, question_id, request)


@router.post(_PAPER + "/send-to-quiz")
def send_to_quiz(slug: CourseSlug, paper_id: _PositiveId, request: PastExamSendRequest) -> PastExamSendResult:
    """把所选试题连同复习状态加入题库，按需放入错题本。"""
    with open_db() as conn:
        return PastExamSendResult(**papers.send_questions_to_quiz(conn, slug, paper_id, **request.model_dump()))


@router.post(_PAPER + "/detect-questions")
def detect_questions(slug: CourseSlug, paper_id: _PositiveId,
                     request: PastExamDetectRequest | None = None) -> PastExamDetectResponse:
    """基于本地原生文本与 RapidOCR 检测往年卷逐题边界与归一化裁切框。"""
    opts = request or PastExamDetectRequest()
    with open_db() as conn:
        return papers.detect_paper_question_blocks(conn, slug, paper_id, use_cleaned=opts.use_cleaned)


@router.post(_PAPER + "/split-to-quiz")
def split_to_quiz(slug: CourseSlug, paper_id: _PositiveId,
                  request: PastExamSplitToQuizRequest | None = None) -> PastExamSplitToQuizResult:
    """按确认后的题号分块切出单题高清 PNG，并幂等写入往年卷试题、题库与 FSRS 复习队列。"""
    payload = request or PastExamSplitToQuizRequest()
    with open_db() as conn:
        return papers.split_paper_questions_to_quiz(
            conn,
            slug,
            paper_id,
            blocks=payload.blocks,
            to_wrongbook=payload.to_wrongbook,
            overwrite_crops=payload.overwrite_crops,
            use_cleaned=payload.use_cleaned,
        )


@router.post(_PAPER + "/build-track2")
def track2(slug: CourseSlug, paper_id: _PositiveId) -> Track2PdfResponse:
    """由当前校订版本排印刷题卷及考点解析卷。"""
    with open_db() as conn:
        return Track2PdfResponse(**papers.build_track2_typst_pdfs(conn, slug, paper_id))


@router.get("/past-exams/assets/{course_slug}/{paper_id}/{kind}/{filename}", response_class=FileResponse)
def asset(course_slug: CourseSlug, paper_id: _PositiveId, kind: Literal["raw", "cleaned", "figures", "splits"],
          filename: str) -> FileResponse:
    """仅提供所在试卷资产目录中的 PNG，禁止跨目录和设备路径访问。"""
    if not re.fullmatch(r"[\w-]+\.png", filename) or isreserved(filename):
        raise ValueError("试卷图片文件名无效")
    with open_db() as conn:
        papers.require_paper(conn, course_slug, paper_id)
    path = papers.safe_path(papers.paper_dir(course_slug, paper_id) / kind / filename)
    if not path.is_file():
        raise FileNotFoundError("试卷图片不存在")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-cache"})


@router.get("/past-exams/exports/{filename}", response_class=FileResponse)
def download(filename: str, inline: bool = False) -> FileResponse:
    """预览或下载当前版本的 PDF，文件名和数据库记录须同时匹配。"""
    match = re.fullmatch(r"past_exam_([a-z0-9]+(?:-[a-z0-9]+)*)_([1-9]\d*)_(track1_scan|track2_clean|track2_solution)\.pdf",
                         filename)
    if not match:
        raise ValueError("试卷导出文件名无效")
    slug, paper_id, track = match.groups()
    with open_db() as conn:
        paper = papers.require_paper(conn, slug, int(paper_id))
    column = {"track1_scan": "track1_pdf_path", "track2_clean": "track2_clean_pdf_path",
              "track2_solution": "track2_solution_pdf_path"}[track]
    path = papers.safe_path(config.get_data_dir() / "exports" / filename)
    if paper[column] != papers.relative_path(path) or not path.is_file():
        raise FileNotFoundError("试卷尚未导出")
    return FileResponse(path, filename=filename, media_type="application/pdf",
                        content_disposition_type="inline" if inline else "attachment",
                        headers={"Cache-Control": "no-cache"})

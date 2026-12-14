"""学习通导入、课程自测、错题本和速记卡下载接口。"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Path as ApiPath, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from ..models.schemas import (
    ChaoxingBankInfo, ChaoxingImportRequest, ChaoxingImportResult, CheatsheetExportRequest, CheatsheetExportResponse,
    CourseSlug, QuizDraftGradeResult, QuizMode, QuizQuestionCreateRequest, QuizQuestionItem, QuizSourceFilter,
    QuizSubmitRequest, QuizSubmitResult, QuizSummary,
)
from ..services import mock_exam_service, quiz_draft_service, quiz_service, triple_hit_service
from ..services.context_pack import resolve_export_path
from . import open_db
from .uploads import WorkspaceUploadRoute

router = APIRouter(prefix="/api", tags=["自测与导出"])


class _DraftUploadRoute(WorkspaceUploadRoute):
    """限制手写草稿拍照上传的单文件与请求总体积。"""

    def upload_limits(self) -> tuple[int, int, int]:
        """单文件上限 20 MB，包含草稿表单字段总预算 25 MB。"""
        limit = quiz_draft_service.MAX_DRAFT_UPLOAD_BYTES
        return limit, limit + 5 * 1024**2, 4


class ReverseFilterRequest(BaseModel):
    """按已学方法、剩余时间和来源选择原题。"""

    model_config = ConfigDict(extra="forbid")
    mastered_tags: list[str] = Field(..., min_length=1, max_length=50)
    remaining_minutes: int | None = Field(default=None, ge=1, le=1440)
    source_origins: list[str] = Field(default_factory=lambda: list(quiz_service.METHOD_SOURCE_BADGES))
    limit: int = Field(default=30, ge=1, le=100)


@router.get("/courses/{slug}/quiz/method-tags")
def method_tags(slug: CourseSlug):
    """列出本课可用于反向筛题的方法。"""
    with open_db() as conn:
        return quiz_service.list_method_tags(conn, slug)


@router.post("/courses/{slug}/quiz/reverse-filter")
def reverse_filter(slug: CourseSlug, req: ReverseFilterRequest):
    """按已学方法筛选原题，考前不足半小时附做题口令卡。"""
    with open_db() as conn:
        return quiz_service.reverse_filter_by_methods(conn, slug, **req.model_dump())


class QuizStarUpdate(BaseModel):
    """设置单题的目标收藏状态。"""

    starred: StrictBool


class QuizStarSync(BaseModel):
    """提交浏览器中待合并的历史题号。"""

    question_ids: list[StrictInt]


class QuizStars(BaseModel):
    """返回工作台当前的收藏题号。"""

    starred_ids: list[int]


@router.get("/quiz/stars")
def stars() -> QuizStars:
    """跨课程读取 SQLite 中的收藏状态。"""
    with open_db() as conn:
        return QuizStars(starred_ids=quiz_service.list_starred_ids(conn))


@router.post("/quiz/stars/sync")
def sync_stars(req: QuizStarSync) -> QuizStars:
    """幂等合并浏览器的历史收藏。"""
    with open_db() as conn:
        return QuizStars(starred_ids=quiz_service.sync_question_stars(conn, req.question_ids))


@router.put("/quiz/questions/{question_id}/star")
def set_star(question_id: Annotated[int, ApiPath(gt=0, lt=2**63)], req: QuizStarUpdate) -> QuizStarUpdate:
    """设置一道题的收藏状态，并返回保存结果。"""
    with open_db() as conn:
        return QuizStarUpdate(starred=quiz_service.set_question_star(conn, question_id, req.starred))


class TripleHitUnmergeRequest(BaseModel):
    """人工解除三源命中簇中的某道误合并题目。"""

    model_config = ConfigDict(extra="forbid")
    question_id: int = Field(..., gt=0)


class MockExamCreateRequest(BaseModel):
    """按真实题源创建真题定时模考会话。"""

    model_config = ConfigDict(extra="forbid")
    title: str = ""
    question_count: int = Field(default=10, ge=1, le=100)
    duration_minutes: int = Field(default=60, ge=5, le=300)
    source_kinds: list[str] = Field(default_factory=list)


class MockExamSubmitRequest(BaseModel):
    """提交模考答案与主观题自评得分。"""

    model_config = ConfigDict(extra="forbid")
    answers: dict[str, Any] = Field(default_factory=dict)
    self_scores: dict[str, int | float] = Field(default_factory=dict)
    enqueue_wrong_to_fsrs: bool = True


@router.get("/quiz/chaoxing-banks")
def banks() -> list[ChaoxingBankInfo]:
    """只读列出本机可用的学习通题库。"""
    return quiz_service.list_chaoxing_banks()


@router.post("/courses/{slug}/quiz/import-chaoxing")
def import_bank(slug: CourseSlug, req: ChaoxingImportRequest) -> ChaoxingImportResult:
    """将选定题库的有效题目幂等导入当前课程。"""
    with open_db() as conn:
        return ChaoxingImportResult(**quiz_service.import_chaoxing_bank(conn, slug, req.bank_key, req.limit))


@router.get("/courses/{slug}/quiz/questions")
def questions(slug: CourseSlug, mode: QuizMode = "all", chapter_id: Annotated[int, Query(gt=0)] | Literal[""] | None = None,
              limit: Annotated[int, Query(ge=1)] = 50,
              source_origin: QuizSourceFilter | Literal[""] | None = None) -> list[QuizQuestionItem]:
    """按章节、来源和复习范围列题，空筛选值表示不限。"""
    with open_db() as conn:
        return quiz_service.list_questions(conn, slug, mode, chapter_id or None, limit, source_origin)


@router.post("/courses/{slug}/quiz/questions", status_code=201)
def create_question(slug: CourseSlug, req: QuizQuestionCreateRequest) -> QuizQuestionItem:
    """创建一张立即进入复习队列的自定义题卡。"""
    with open_db() as conn:
        return quiz_service.create_custom_question(conn, slug, req)


@router.post("/courses/{slug}/quiz/questions/{question_id}/submit")
def submit(slug: CourseSlug, question_id: Annotated[int, ApiPath(gt=0)], req: QuizSubmitRequest) -> QuizSubmitResult:
    """提交答案或自评并返回判分、解析和复习排期。"""
    with open_db() as conn:
        return quiz_service.submit_answer(conn, slug, question_id, req)


def grade_draft(
    slug: CourseSlug,
    question_id: Annotated[int, ApiPath(gt=0)],
    file: Annotated[UploadFile | None, File()] = None,
    draft_text: Annotated[str, Form()] = "",
    existing_image_url: Annotated[str, Form()] = "",
    max_score: Annotated[float, Form()] = 10.0,
    self_score: Annotated[float | None, Form()] = None,
    self_rating: Annotated[int | None, Form()] = None,
    add_to_wrongbook: Annotated[bool, Form()] = False,
    record_attempt: Annotated[bool, Form()] = False,
    skip_llm: Annotated[bool, Form()] = False,
) -> QuizDraftGradeResult:
    """上传或粘贴手写草稿图片执行本地 OCR 估分（离线优雅降级），支持一键回流错题本。"""
    image_data = file.file.read() if file is not None else None
    with open_db() as conn:
        return quiz_draft_service.grade_handwritten_draft(
            conn,
            slug,
            question_id,
            image_data=image_data,
            draft_text=draft_text,
            existing_image_url=existing_image_url,
            max_score=max_score,
            self_score=self_score,
            self_rating=self_rating,
            add_to_wrongbook=add_to_wrongbook,
            record_attempt=record_attempt,
            skip_llm=skip_llm,
        )


router.add_api_route(
    "/courses/{slug}/quiz/questions/{question_id}/grade-draft",
    grade_draft,
    methods=["POST"],
    route_class_override=_DraftUploadRoute,
)


@router.get("/quiz/draft-assets/{course_slug}/{question_id}/{filename}", response_class=FileResponse)
def draft_asset(course_slug: CourseSlug, question_id: Annotated[int, ApiPath(gt=0)], filename: str) -> FileResponse:
    """仅提供本课本题隔离目录内的手写草稿 PNG，禁止跨目录与跨题访问。"""
    with open_db() as conn:
        path = quiz_draft_service.resolve_draft_asset_path(conn, course_slug, question_id, filename)
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-cache"})


@router.get("/courses/{slug}/quiz/summary")
def summary(slug: CourseSlug) -> QuizSummary:
    """统计当前课程的自测进度、正确率与错题数。"""
    with open_db() as conn:
        return quiz_service.get_quiz_summary(conn, slug)


@router.post("/courses/{slug}/exports/cheatsheet")
def cheatsheet(slug: CourseSlug, req: CheatsheetExportRequest, request: Request) -> CheatsheetExportResponse:
    """生成 Markdown 或可打印 A4 HTML 浓缩速记卡。"""
    with open_db() as conn:
        return quiz_service.export_cheatsheet(
            conn,
            slug,
            req.mode,
            req.format,
            req.include_wrongbook,
            base_url=str(request.base_url),
            columns=req.columns,
            include_triple_hit=req.include_triple_hit,
            include_formulas=req.include_formulas,
        )


@router.get("/courses/{slug}/triple-hit")
def get_triple_hit(slug: CourseSlug):
    """读取课程已聚类的 S 级三源命中簇与来源证据链。"""
    with open_db() as conn:
        clusters = triple_hit_service.list_triple_hit_clusters(conn, slug)
        return {"course_slug": slug, "cluster_count": len(clusters), "clusters": clusters}


@router.post("/courses/{slug}/triple-hit/rebuild")
def rebuild_triple_hit(slug: CourseSlug, threshold: Annotated[float, Query(ge=50.0, le=99.0)] = 78.0):
    """重新对课程全部真实题源执行跨源相似度去重聚合。"""
    with open_db() as conn, conn:
        return triple_hit_service.rebuild_triple_hit_clusters(conn, slug, threshold=threshold)


@router.post("/courses/{slug}/triple-hit/clusters/{cluster_id}/unmerge")
def unmerge_triple_hit(slug: CourseSlug, cluster_id: Annotated[int, ApiPath(gt=0)], req: TripleHitUnmergeRequest):
    """人工解除误合并的题目，不再计入跨源命中。"""
    with open_db() as conn, conn:
        return triple_hit_service.unmerge_cluster_member(conn, slug, cluster_id, req.question_id)


@router.get("/courses/{slug}/mock-exams")
def list_mock_exams(slug: CourseSlug):
    """列出课程历史及进行中的真题定时模考。"""
    with open_db() as conn:
        return {"course_slug": slug, "sessions": mock_exam_service.list_mock_exams(conn, slug)}


@router.post("/courses/{slug}/mock-exams", status_code=201)
def create_mock_exam(slug: CourseSlug, req: MockExamCreateRequest):
    """按真实题源权重抽卷生成一次定时模考。"""
    with open_db() as conn, conn:
        return mock_exam_service.create_mock_exam(
            conn,
            slug,
            title=req.title,
            question_count=req.question_count,
            duration_minutes=req.duration_minutes,
            source_kinds=req.source_kinds,
        )


@router.get("/courses/{slug}/mock-exams/{session_id}")
def get_mock_exam(slug: CourseSlug, session_id: Annotated[int, ApiPath(gt=0)]):
    """获取单次定时模考的题目列表与得分详情。"""
    with open_db() as conn:
        return mock_exam_service.get_mock_exam(conn, slug, session_id)


@router.post("/courses/{slug}/mock-exams/{session_id}/submit")
def submit_mock_exam(slug: CourseSlug, session_id: Annotated[int, ApiPath(gt=0)], req: MockExamSubmitRequest):
    """交卷判分并把错题一键并入 FSRS 复习池。"""
    with open_db() as conn, conn:
        return mock_exam_service.submit_mock_exam(
            conn,
            slug,
            session_id,
            answers=req.answers,
            self_scores=req.self_scores,
            enqueue_wrong_to_fsrs=req.enqueue_wrong_to_fsrs,
        )


@router.get("/exports/{filename}", response_class=FileResponse,
            responses={200: {"content": {"text/markdown": {}, "text/html": {}}}})
def download(filename: str) -> FileResponse:
    """仅提供导出目录内可公开的 Markdown 与 HTML 文件。"""
    try:
        path = resolve_export_path(filename)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="导出文件名无效") from exc
    media_type = {".md": "text/markdown", ".html": "text/html"}.get(path.suffix.lower())
    if not media_type or not path.is_file():
        raise FileNotFoundError("导出文件不存在")
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "no-cache"})

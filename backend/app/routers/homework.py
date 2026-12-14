"""本课程作业的导入、校订、练习配图和章节热度接口。"""

import re
import zipfile
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, File, Form, HTTPException, Path as ApiPath, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from doc_composer import DependencyMissingError

from .. import config
from ..models.schemas import (
    ChapterHomeworkWeight, CourseSlug, HomeworkCommitRequest, HomeworkOcrImageResponse, HomeworkPreviewResponse,
    HomeworkQuestionUpdateRequest, HomeworkQuickCaptureRequest, HomeworkSetDetail, HomeworkSetSummary,
    HomeworkTextParseRequest, QuizQuestionItem,
)
from ..services import assignment_packet_service, composer_service, homework_service as homework, quiz_service as quiz
from ..services.context_pack import resolve_export_path
from . import open_db
from .uploads import WorkspaceUploadRoute

router = APIRouter(prefix="/api", tags=["日常作业库"])
_BASE = "/courses/{slug}/homework"
_SET = _BASE + "/sets/{set_id}"
_PositiveId = Annotated[int, ApiPath(gt=0)]


class _HomeworkUploadRoute(WorkspaceUploadRoute):
    """题面和答案共用一次上传的体积限额。"""

    def upload_limits(self) -> tuple[int, int, int]:
        """同时限制单文件及包含表单字段的请求总大小。"""
        return homework.MAX_UPLOAD_BYTES, homework.MAX_UPLOAD_BYTES, 1000


def _uploaded(file: UploadFile) -> tuple[str, bytes]:
    """读取有界表单已经暂存在工作区的上传内容。"""
    return file.filename or "", file.file.read()


@router.get(_BASE + "/sets")
def sets(slug: CourseSlug) -> list[HomeworkSetSummary]:
    """列出本课的作业批次和题数。"""
    with open_db() as conn:
        return homework.list_homework_sets(conn, slug)


@router.get(_SET)
def detail(slug: CourseSlug, set_id: _PositiveId) -> HomeworkSetDetail:
    """读取本课一个作业批次的完整题卡。"""
    with open_db() as conn:
        return homework.get_homework_set_detail(conn, slug, set_id)


@router.delete(_SET)
def delete(slug: CourseSlug, set_id: _PositiveId) -> dict[str, bool]:
    """删除本课指定批次及其题卡。"""
    with open_db() as conn:
        return homework.delete_homework_set(conn, slug, set_id)


def photo(slug: CourseSlug, files: Annotated[list[UploadFile], File()],
          answer_files: Annotated[list[UploadFile] | None, File()] = None, title: Annotated[str, Form()] = "",
          remove_red: Annotated[bool, Form()] = True, remove_blue: Annotated[bool, Form()] = False,
          auto_commit: Annotated[bool, Form()] = False) -> HomeworkPreviewResponse:
    """清洗扫描件并预览切题结果，可同时提交独立答案页。"""
    with open_db() as conn:
        return homework.import_photo_homework(conn, slug, map(_uploaded, files), map(_uploaded, answer_files or ()),
                                             title, remove_red, remove_blue, auto_commit=auto_commit)


def document(slug: CourseSlug, file: Annotated[UploadFile, File()],
             answer_file: Annotated[UploadFile | None, File()] = None, title: Annotated[str, Form()] = "",
             auto_commit: Annotated[bool, Form()] = False) -> HomeworkPreviewResponse:
    """从电子文档提取题目、配图与参考答案。"""
    with open_db() as conn:
        answer = _uploaded(answer_file) if answer_file is not None else None
        return homework.import_doc_homework(conn, slug, _uploaded(file), answer, title, auto_commit)


@router.post(_BASE + "/import/text-parse")
def text_parse(slug: CourseSlug, req: HomeworkTextParseRequest) -> HomeworkPreviewResponse:
    """预览粘贴文本的切题、答案匹配和自动归章。"""
    with open_db() as conn:
        return homework.parse_text_homework(conn, slug, req)


@router.post(_BASE + "/commit", status_code=201)
def commit(slug: CourseSlug, req: HomeworkCommitRequest) -> HomeworkSetDetail:
    """将确认后的作业草稿一起加入练习与复习题库。"""
    with open_db() as conn:
        return homework.commit_homework_set(conn, slug, req)


def ocr_image(slug: CourseSlug, file: Annotated[UploadFile, File()]) -> HomeworkOcrImageResponse:
    """保存板书或 PPT 截图，并返回同课可引用的图片及识别文字。"""
    with open_db() as conn:
        quiz._require_course(conn, slug)
        return homework.ocr_clipboard_image(slug, *_uploaded(file))


router.add_api_route(_BASE + "/import/photo", photo, methods=["POST"], route_class_override=_HomeworkUploadRoute)
router.add_api_route(_BASE + "/import/doc", document, methods=["POST"], route_class_override=_HomeworkUploadRoute)
router.add_api_route(_BASE + "/ocr-image", ocr_image, methods=["POST"], route_class_override=_HomeworkUploadRoute)


@router.post(_BASE + "/quick-capture", status_code=201)
def quick_capture(slug: CourseSlug, req: HomeworkQuickCaptureRequest) -> QuizQuestionItem:
    """直接保存老师补充题或纯图题面。"""
    with open_db() as conn:
        return homework.quick_capture_homework(conn, slug, req)


@router.patch(_BASE + "/questions/{question_id}")
def update_question(slug: CourseSlug, question_id: _PositiveId,
                    req: HomeworkQuestionUpdateRequest) -> QuizQuestionItem:
    """按请求字段修订本课作业题。"""
    with open_db() as conn:
        return homework.update_homework_question(conn, slug, question_id, req)


@router.get(_BASE + "/weights")
def weights(slug: CourseSlug) -> list[ChapterHomeworkWeight]:
    """返回本课各章节的作业和真题频次及归一化热度。"""
    with open_db() as conn:
        return homework.compute_chapter_homework_weights(conn, slug)


@router.get("/homework/assets/{course_slug}/{bucket}/{filename}", response_class=FileResponse)
def asset(course_slug: CourseSlug, bucket: str, filename: str) -> FileResponse:
    """只提供课程资产目录中路径合法且存在的图片。"""
    path = homework.asset_path(course_slug, bucket, filename)
    with open_db() as conn:
        quiz._require_course(conn, course_slug)
    if not path.is_file():
        raise FileNotFoundError("作业图片不存在")
    return FileResponse(path, media_type=homework._IMAGE_TYPES[path.suffix], headers={"Cache-Control": "no-cache"})


class AssignmentPacketExportRequest(BaseModel):
    """导出 AssignmentPacket v1.0 目录包与可选 Zip 下载包的请求体。"""

    model_config = ConfigDict(extra="forbid")
    source: Literal["homework_set", "inbox_item"] = "homework_set"
    item_id: str | int
    human_confirmed: bool = False
    include_existing_answers: bool = False
    solved_markdown: str = ""
    paper: Literal["A4", "B5", "Letter"] = "A4"


@router.post("/courses/{slug}/assignments/export-packet")
def export_assignment_packet(slug: CourseSlug, req: AssignmentPacketExportRequest) -> dict[str, Any]:
    """导出严格通过 AssignmentPacket v1.0 校验的目录与下载包（供 InkDraft 手写渲染）。"""
    safe_item_id = re.sub(r"[^0-9A-Za-z._-]+", "_", str(req.item_id)).strip("_") or "item"
    safe_dir_name = f"packet_{slug}_{req.source}_{safe_item_id}"
    exports_dir = config.assert_safe_write_path(config.get_data_dir() / "exports")
    packet_dir = config.assert_safe_write_path(exports_dir / safe_dir_name)
    if packet_dir.parent != exports_dir:
        raise PermissionError("作业包目录必须位于 exports 目录内")
    try:
        with open_db() as conn:
            return assignment_packet_service.export_assignment_packet(
                conn,
                slug,
                source=req.source,
                item_id=req.item_id,
                out_dir=packet_dir,
                solved_from=req.solved_markdown or None,
                human_confirmed=req.human_confirmed,
                include_existing_answers=req.include_existing_answers,
                paper=req.paper,
                create_zip=True,
            )
    except assignment_packet_service.PacketNotReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/courses/{slug}/assignments/packets/{filename}", response_class=FileResponse)
def download_assignment_packet(slug: CourseSlug, filename: str) -> FileResponse:
    """下载本课程已导出的 AssignmentPacket .zip 打包文件。"""
    if not filename.startswith(f"packet_{slug}_") or not filename.endswith(".zip"):
        raise PermissionError("作业导出包不属于当前课程")
    target = resolve_export_path(filename)
    if not target.is_file():
        raise FileNotFoundError("作业导出包不存在")
    return FileResponse(target, media_type="application/zip", filename=target.name)


class SolveSheetRequest(BaseModel):
    """通过库内作业或本课此前生成的题包出稿，解答字符串只表示 Markdown 正文。"""

    model_config = ConfigDict(extra="forbid")
    source: Literal["homework_set", "inbox_item"] | None = None
    item_id: str | int | None = None
    packet_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    mode: Literal["extract-only", "solve-sheet"] = "solve-sheet"
    items: str | None = None
    chapter: str | None = None
    solutions_payload: dict | str | None = None
    human_confirmed: bool = False
    with_submit_pack: bool = False
    strict: bool = False
    paper: Literal["A4", "B5", "Letter"] | None = None


def _sheet_directory(slug: str, run_id: str) -> Path:
    """按课程与服务器签发的标识定位出稿目录，解析后逐级检查。"""
    if not re.fullmatch(r"[a-f0-9]{32}", run_id):
        raise ValueError("出稿标识无效")
    root = config.get_data_dir() / "exports"
    target = root / f"sheet_{slug}_{run_id}"
    if config.assert_safe_write_path(target) != target:
        raise PermissionError("出稿目录已重定向")
    return target


@router.post("/courses/{slug}/assignments/solve-sheet")
def create_solve_sheet(slug: CourseSlug, req: SolveSheetRequest) -> dict:
    """从作业或已导出的题单排印参考解答，返回同课下载链接和可复用的题包标识。"""
    source_dir = None
    if req.packet_id:
        if req.source or req.item_id is not None:
            raise ValueError("请选择一种题目来源")
        source_dir = _sheet_directory(slug, req.packet_id) / "packet"
        if source_dir.resolve() != source_dir or not source_dir.is_dir():
            raise FileNotFoundError("本课程没有此题包")
    elif req.item_id is None:
        raise ValueError("需要 item_id 或 packet_id")
    run_id = uuid4().hex
    out = _sheet_directory(slug, run_id)
    try:
        with open_db() as conn:
            result = composer_service.solve_sheet(conn=conn, slug=slug, item_id=req.item_id,
                source=req.source or "homework_set", packet_dir=source_dir, packet_out=out / "packet", out_dir=out,
                mode=req.mode, items_spec=req.items, chapter=req.chapter, solutions_payload=req.solutions_payload,
                paper=req.paper, human_confirmed=req.human_confirmed, strict=req.strict, with_submit_pack=req.with_submit_pack)
    except assignment_packet_service.PacketNotReadyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except DependencyMissingError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    bundle = out / "作业包.zip"
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(out.rglob("*")):
            if path.is_file() and path != bundle:
                archive.write(path, path.relative_to(out))
    base = f"/api/courses/{slug}/assignments/solve-sheet/{run_id}/"
    urls = {k: base + Path(p).name for k, p in result["artifacts"].items() if k != "images"}
    return {**{k: result[k] for k in ("stage", "human_confirmed", "range_filter", "question_count", "degraded", "warnings")},
            "packet_id": run_id, "download_url": base + bundle.name, "artifacts": urls}


@router.get("/courses/{slug}/assignments/solve-sheet/{run_id}/{filename}", response_class=FileResponse)
def download_solve_sheet(slug: CourseSlug, run_id: str, filename: str) -> FileResponse:
    """仅提供本次出稿的公开成品；提交页图及附图随 ZIP 下载。"""
    if filename not in {"作业包.zip", "参考解答.docx", "参考解答.pdf", "参考解答.html", "题单.md", "delivery-manifest.json",
                        "可选-粘贴用文本.txt", "提交步骤.txt"}:
        raise PermissionError("文件名不属于出稿成品")
    target = _sheet_directory(slug, run_id) / filename
    if config.assert_safe_write_path(target) != target:
        raise PermissionError("文件已重定向")
    if not target.is_file():
        raise FileNotFoundError("出稿成品不存在")
    return FileResponse(target, filename=target.name)

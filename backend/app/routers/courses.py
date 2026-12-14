"""课程档案、只读资料扫描、双模式及冲刺打卡接口。"""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Path as ApiPath, Query

from .. import config
from ..database import ensure_course_mutable
from ..models.schemas import (
    ChapterNode, ChapterUpdateRequest, CourseCreateRequest, CourseProfile, CourseSlug, CourseSummary,
    CourseType, CourseUpdateRequest, OfflineProfilePatchRequest, ScanDirectoryRequest, ScanDirectoryResult,
    SeedCoursesResult, SprintPartProgressRequest, SprintSpeedUpdateRequest, SprintTaskItem,
    SprintTaskUpdateRequest, StudyMode, StudyModeView,
)
from ..services import demo_course_service, ingestion, seed_courses, study_mode
from ..services.mirror import sync_course_mirror
from ..services.quiz_service import seed_default_quiz_cards
from . import open_db, require_profile

router = APIRouter(prefix="/api/courses", tags=["课程"])
PositiveId = Annotated[int, ApiPath(gt=0)]


@router.get("")
def list_courses(
    include_archived: bool = True,
    is_archived: bool | None = None,
    semester: str | None = None,
    course_type: CourseType | None = None,
) -> list[CourseSummary]:
    """返回各课的元数据和数量，支持按学期、课型与归档状态筛选。"""
    clauses: list[str] = []
    params: list[object] = []
    if is_archived is not None:
        clauses.append("c.is_archived = ?")
        params.append(1 if is_archived else 0)
    elif not include_archived:
        clauses.append("c.is_archived = 0")
    if semester is not None and semester.strip():
        clauses.append("c.semester = ?")
        params.append(semester.strip())
    if course_type is not None:
        clauses.append("c.course_type = ?")
        params.append(course_type)
    where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    with open_db() as conn:
        rows = conn.execute(
            f"""SELECT c.*,
            (SELECT COUNT(*) FROM chapters WHERE course_slug=c.slug) AS chapter_count,
            (SELECT COUNT(*) FROM course_sources WHERE course_slug=c.slug) AS source_count,
            (SELECT COUNT(*) FROM evidence_items WHERE course_slug=c.slug) AS evidence_count
            FROM courses c {where_sql}ORDER BY c.rowid""",
            params,
        )
        return [CourseSummary(**dict(row)) for row in rows]


@router.post("", status_code=201)
def create_course(req: CourseCreateRequest) -> CourseProfile:
    """首次建档时一并发布 JSON 与 Markdown 镜像。"""
    fields = req.model_dump()
    fields["is_archived"] = 1 if fields.get("is_archived") else 0
    with open_db() as conn, conn:
        columns = ",".join(fields)
        placeholders = ",".join("?" for _ in fields)
        conn.execute(f"INSERT INTO courses({columns}) VALUES({placeholders})", tuple(fields.values()))
        sync_course_mirror(conn, req.slug)
        return require_profile(conn, req.slug)


@router.post("/seed")
def seed() -> SeedCoursesResult:
    """补建真实课程档案及对应的精选题卡。"""
    with open_db() as conn:
        slugs = seed_courses.seed_real_courses(conn, config.READONLY_REPLAY_ROOT)
        seed_default_quiz_cards(conn)
        return SeedCoursesResult(seeded_slugs=slugs, course_count=conn.execute("SELECT COUNT(*) FROM courses").fetchone()[0])


@router.post("/demo")
def create_demo_course():
    """10 秒开箱：幂等生成纯合成开源示范课（微积分冲刺示范课）。"""
    with open_db() as conn, conn:
        return demo_course_service.seed_demo_course(conn)


@router.get("/{slug}")
def get_course(slug: CourseSlug) -> CourseProfile:
    """读取课程档案、考纲、资料、证据和已匹配的视频。"""
    with open_db() as conn:
        return require_profile(conn, slug)


@router.patch("/{slug}")
def update_course(slug: CourseSlug, req: CourseUpdateRequest) -> CourseProfile:
    """合并明确提交的课程字段并刷新镜像。"""
    with open_db() as conn:
        return ingestion.apply_offline_profile_patch(conn, slug, OfflineProfilePatchRequest(course=req))


@router.patch("/{slug}/chapters/{chapter_id}")
def update_chapter(slug: CourseSlug, chapter_id: PositiveId, req: ChapterUpdateRequest) -> ChapterNode:
    """用本课章节编号定位稳定的章节代码，复用补丁与镜像发布逻辑。"""
    with open_db() as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        ensure_course_mutable(conn, slug)
        row = conn.execute("SELECT chapter_code FROM chapters WHERE course_slug=? AND id=?", (slug, chapter_id)).fetchone()
        if row is None:
            raise KeyError("本课程中没有该章节")
        patch = OfflineProfilePatchRequest(chapters=[{"chapter_code": row[0], **req.model_dump(exclude_unset=True)}])
        ingestion._apply_patch(conn, slug, patch)
        sync_course_mirror(conn, slug)
        return next(c for c in require_profile(conn, slug).chapters if c.id == chapter_id)


@router.post("/{slug}/scan")
def scan(slug: CourseSlug, req: ScanDirectoryRequest) -> ScanDirectoryResult:
    """只读扫描用户选定的资料与清单，增量保存证据。"""
    with open_db() as conn:
        return ingestion.scan_and_ingest_course(conn, slug, [Path(s) for s in req.target_dirs],
                                                Path(req.manifest_path) if req.manifest_path else None, req.incremental)


@router.post("/{slug}/sync-replay")
def sync_replay(slug: CourseSlug) -> ScanDirectoryResult:
    """按课程全名或简称定位回放、转写和备考目录，再核对共享视频清单。"""
    root = config.READONLY_REPLAY_ROOT.resolve()
    with open_db() as conn:
        profile = require_profile(conn, slug)
        paths = []
        for name in (profile.name, profile.short_name):
            # 自建课程名是显示文本，不能作为通配符或跨目录路径参与定位。
            if name in ("", ".", "..") or any(c in name for c in '/\\:*?"<>|[]'):
                continue
            _, candidates = seed_courses._source_dirs(root, name)
            paths = [p for p in candidates if p.resolve().is_relative_to(root) and p.resolve() != root]
            if paths:
                break
        manifest = next(
            (p for p in sorted(root.glob("视频直链清单*.txt")) if p.is_file() and p.resolve().is_relative_to(root)),
            None,
        )
        result = ingestion.scan_and_ingest_course(conn, slug, paths, manifest)
        if not paths and manifest is None:
            result.errors.append("未找到本课回放目录或视频清单。")
        return result


@router.post("/{slug}/offline-patch")
def offline_patch(slug: CourseSlug, req: OfflineProfilePatchRequest) -> CourseProfile:
    """校验外部模型的建档 JSON，写入数据库与双存储镜像。"""
    with open_db() as conn:
        return ingestion.apply_offline_profile_patch(conn, slug, req)


@router.get("/{slug}/study-view")
def study_view(slug: CourseSlug, mode: StudyMode = "sprint", regenerate: bool = False,
               speed: Annotated[float | None, Query(ge=0.75, le=3.0)] = None,
               budget_minutes: Annotated[int | None, Query(ge=10, le=1440)] = None) -> StudyModeView:
    """获取冲刺或伴学路线，可临时指定冲刺倍速和急救预算。"""
    with open_db() as conn:
        return study_mode.build_study_mode_view(conn, slug, mode, regenerate_tasks=regenerate,
                                                speed=speed, budget_minutes=budget_minutes)


@router.patch("/{slug}/sprint-parts/{chapter_id}")
def update_sprint_part(slug: CourseSlug, chapter_id: PositiveId, req: SprintPartProgressRequest) -> ChapterNode:
    """通关或撤回章节，同步返回最新掌握状态。"""
    with open_db() as conn:
        return study_mode.toggle_sprint_part(conn, slug, chapter_id, req.passed)


@router.put("/{slug}/sprint-speed")
def update_sprint_speed(slug: CourseSlug, req: SprintSpeedUpdateRequest) -> dict:
    """保存当前课程速通计划的默认播放倍速。"""
    with open_db() as conn:
        return {"course_slug": slug, "speed": study_mode.set_course_sprint_speed(conn, slug, req.speed)}


@router.patch("/{slug}/sprint-tasks/{task_id}")
def update_task(slug: CourseSlug, task_id: PositiveId, req: SprintTaskUpdateRequest) -> SprintTaskItem:
    """打卡或撤回本课的一项冲刺任务。"""
    with open_db() as conn:
        return study_mode.toggle_sprint_task(conn, slug, task_id, req.completed)

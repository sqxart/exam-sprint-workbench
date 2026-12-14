"""水课考核红线、DDL 雷达、多课全局时间轴与 .ics 日历导出路由。"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Path as ApiPath, Response
from pydantic import BaseModel, ConfigDict, Field

from ..models.schemas import CourseSlug
from ..services import radar_service
from . import open_db

router = APIRouter(prefix="/api", tags=["红线雷达与全局时间轴"])
PositiveId = Annotated[int, ApiPath(gt=0)]
RedlineCategory = Literal["attendance", "format_limit", "assessment", "deadline_rule"]
DeadlineKind = Literal["exam", "assignment", "report", "notice"]
DirectiveCategory = Literal["plagiarism_rule", "two_step_submit", "exam_shift", "next_class_check"]


class DirectiveCreateRequest(BaseModel):
    """手工补录课程规程及原文定位。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    category: DirectiveCategory
    title: str = Field(min_length=1, max_length=200)
    detail: str = ""
    source_file: str = ""
    anchor: str = ""
    quote: str = ""
    is_acknowledged: bool = False


class DirectiveUpdateRequest(BaseModel):
    """局部编辑规程或更新确认状态。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    category: DirectiveCategory | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    detail: str | None = None
    source_file: str | None = None
    anchor: str | None = None
    quote: str | None = None
    is_acknowledged: bool | None = None


class RedlineCreateRequest(BaseModel):
    """手工创建一条课程考核红线。"""

    model_config = ConfigDict(extra="forbid")
    category: RedlineCategory = "assessment"
    title: str = Field(..., min_length=1, max_length=200)
    detail: str = ""


class RedlineUpdateRequest(BaseModel):
    """局部修改红线文本或标记是否已确认。"""

    model_config = ConfigDict(extra="forbid")
    category: RedlineCategory | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    detail: str | None = None
    is_resolved: bool | None = None


class DeadlineCreateRequest(BaseModel):
    """手工补录一条课程 DDL。"""

    model_config = ConfigDict(extra="forbid")
    kind: DeadlineKind = "assignment"
    title: str = Field(..., min_length=1, max_length=200)
    deadline_at: str = ""
    approx_label: str = ""
    year_inferred: bool = False
    notes: str = ""


class DeadlineUpdateRequest(BaseModel):
    """更新 DDL 时间、备注或勾选完成。"""

    model_config = ConfigDict(extra="forbid")
    kind: DeadlineKind | None = None
    title: str | None = Field(default=None, min_length=1, max_length=200)
    deadline_at: str | None = None
    approx_label: str | None = None
    year_inferred: bool | None = None
    notes: str | None = None
    is_completed: bool | None = None


@router.get("/courses/{slug}/radar")
def get_radar(slug: CourseSlug):
    """查询指定课程的考核红线清单与 DDL 雷达。"""
    with open_db() as conn:
        return radar_service.get_course_radar(conn, slug)


@router.get("/courses/{slug}/directives")
def get_directives(slug: CourseSlug):
    """查看老师口头要求和提交规程卡片。"""
    with open_db() as conn:
        return radar_service.list_course_directives(conn, slug)


@router.post("/courses/{slug}/directives/refresh")
def refresh_directives(slug: CourseSlug):
    """从本课已有的通知、转写和证据刷新规程卡片。"""
    with open_db() as conn, conn:
        return radar_service.refresh_course_directives(conn, slug)


@router.post("/courses/{slug}/directives", status_code=201)
def create_directive(slug: CourseSlug, req: DirectiveCreateRequest):
    """新增一张手工规程卡片。"""
    with open_db() as conn, conn:
        return radar_service.create_manual_directive(conn, slug, **req.model_dump())


@router.patch("/courses/{slug}/directives/{directive_id}")
def patch_directive(slug: CourseSlug, directive_id: PositiveId, req: DirectiveUpdateRequest):
    """修改或确认指定课程规程卡片。"""
    with open_db() as conn, conn:
        return radar_service.update_directive(conn, slug, directive_id, req.model_dump(exclude_unset=True))


@router.delete("/courses/{slug}/directives/{directive_id}", status_code=204)
def remove_directive(slug: CourseSlug, directive_id: PositiveId):
    """删除指定课程规程卡片。"""
    with open_db() as conn, conn:
        radar_service.delete_directive(conn, slug, directive_id)


@router.post("/courses/{slug}/radar/refresh")
def refresh_radar(slug: CourseSlug):
    """从课程信息与收件箱通知/作业重新抽取考核红线和 DDL。"""
    with open_db() as conn, conn:
        return radar_service.refresh_course_radar(conn, slug)


@router.post("/courses/{slug}/redlines", status_code=201)
def create_redline(slug: CourseSlug, req: RedlineCreateRequest):
    """手工新增课程红线。"""
    with open_db() as conn, conn:
        return radar_service.create_manual_redline(
            conn, slug, category=req.category, title=req.title, detail=req.detail,
        )


@router.patch("/courses/{slug}/redlines/{redline_id}")
def patch_redline(slug: CourseSlug, redline_id: PositiveId, req: RedlineUpdateRequest):
    """更新或确认课程红线。"""
    with open_db() as conn, conn:
        return radar_service.update_redline(conn, slug, redline_id, req.model_dump(exclude_unset=True))


@router.delete("/courses/{slug}/redlines/{redline_id}", status_code=204)
def remove_redline(slug: CourseSlug, redline_id: PositiveId):
    """删除课程红线。"""
    with open_db() as conn, conn:
        radar_service.delete_redline(conn, slug, redline_id)


@router.post("/courses/{slug}/deadlines", status_code=201)
def create_deadline(slug: CourseSlug, req: DeadlineCreateRequest):
    """手工补录一条课程 DDL。"""
    with open_db() as conn, conn:
        return radar_service.create_manual_deadline(
            conn,
            slug,
            kind=req.kind,
            title=req.title,
            deadline_at=req.deadline_at,
            approx_label=req.approx_label,
            year_inferred=req.year_inferred,
            notes=req.notes,
        )


@router.patch("/courses/{slug}/deadlines/{deadline_id}")
def patch_deadline(slug: CourseSlug, deadline_id: PositiveId, req: DeadlineUpdateRequest):
    """更新 DDL 时间或勾选完成状态。"""
    with open_db() as conn, conn:
        return radar_service.update_deadline(conn, slug, deadline_id, req.model_dump(exclude_unset=True))


@router.delete("/courses/{slug}/deadlines/{deadline_id}", status_code=204)
def remove_deadline(slug: CourseSlug, deadline_id: PositiveId):
    """删除一条 DDL。"""
    with open_db() as conn, conn:
        radar_service.delete_deadline(conn, slug, deadline_id)


@router.get("/timeline")
def get_timeline(include_completed: bool = False, course_slug: str | None = None):
    """聚合所有未归档课程的考试、作业和报告时间轴。"""
    with open_db() as conn:
        items = radar_service.list_global_timeline(
            conn, include_completed=include_completed, course_slug=course_slug,
        )
        return {"items": items, "total": len(items)}


@router.get("/timeline/export.ics")
def export_timeline_ics(include_completed: bool = False, course_slug: str | None = None):
    """唯一全局时间轴 .ics 日历导出接口（RFC 5545 UTF-8，UID=<item_id>@coursekit）。"""
    with open_db() as conn:
        ics_body = radar_service.export_timeline_ics(
            conn, include_completed=include_completed, course_slug=course_slug,
        )
    return Response(
        content=ics_body.encode("utf-8"),
        media_type="text/calendar; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="coursehub-timeline.ics"',
            "Cache-Control": "no-cache",
        },
    )

"""课程认亲绑定、CourseInboxManifest v1.0 导入与全局知识库检索路由。"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..models.schemas import CourseSlug
from ..search import kb_index
from ..services import inbox_service, job_service, sync_bridge_service
from . import open_db

router = APIRouter(prefix="/api", tags=["课程收件箱与统一检索"])


class ManifestImportRequest(BaseModel):
    """导入本地 Manifest 目录包的请求体。"""

    model_config = ConfigDict(extra="forbid")
    bundle_dir: str = Field(..., min_length=1)
    course_slug: str | None = None
    require_7z: bool = False


class CourseBindingRequest(BaseModel):
    """创建或更新课程外部认亲绑定关系。"""

    model_config = ConfigDict(extra="forbid")
    provider: str = Field(..., min_length=1)
    external_course_id: str = Field(..., min_length=1)
    external_class_id: str = ""
    external_course_name: str = ""
    semester: str = ""
    replay_folder: str = ""


class SyncConfigUpdateRequest(BaseModel):
    """保存本地外部同步命令与执行选项。"""

    model_config = ConfigDict(extra="forbid")
    command_template: str = Field(default="", max_length=512)
    provider: str = Field(default="chaoxing", pattern=sync_bridge_service.PROVIDER_PATTERN)
    timeout_seconds: int = Field(default=180, ge=10, le=900)
    require_7z: bool = False


class CourseSyncTriggerRequest(BaseModel):
    """选择同步平台，或提交课程和班级信息建立绑定。"""

    model_config = ConfigDict(extra="forbid")
    provider: str | None = Field(default=None, pattern=sync_bridge_service.PROVIDER_PATTERN)
    external_course_id: str | None = Field(default=None, min_length=1)
    external_class_id: str | None = None
    external_course_name: str = ""
    semester: str = ""


@router.get("/inbox/sync-config")
def get_sync_config():
    """读取公开同步设置及环境变量覆盖状态。"""
    return sync_bridge_service.get_sync_config()


@router.put("/inbox/sync-config")
def put_sync_config(req: SyncConfigUpdateRequest):
    """验证并保存本地同步设置。"""
    return sync_bridge_service.update_sync_config(**req.model_dump())


@router.post("/courses/{slug}/inbox/sync")
def sync_course_inbox(slug: CourseSlug, req: CourseSyncTriggerRequest, async_mode: bool = True):
    """确认同步条件后入队，或直接运行同步与导入。"""
    try:
        with open_db() as conn:
            with conn:
                _, _, binding = sync_bridge_service.prepare_sync_params(conn, slug, **req.model_dump())
                params = {"provider": binding["provider"], "binding_id": binding["id"]}
                if async_mode:
                    job = job_service.enqueue_job(
                        conn, "external_sync_import", course_slug=slug, payload=params, progress_total=2, notify=False,
                    )
            # 绑定和任务提交后再唤醒 Worker，长时同步期间也无需占用写锁。
            if async_mode:
                job_service.job_runner.notify_change()
                return JSONResponse(job, status_code=202)
            with conn:
                return sync_bridge_service.run_external_sync_and_import(conn, slug, **params)
    except sync_bridge_service.SyncBridgeError as exc:
        status_code = {
            "NOT_CONFIGURED": 422, "NO_BINDING": 422, "AUTH_CHALLENGE": 401,
            "ANTI_SPIDER": 429, "DEPENDENCY_MISSING": 424,
        }.get(exc.error_type, 502)
        raise HTTPException(status_code=status_code, detail={
            "message": str(exc), "error_type": exc.error_type, "exit_code": exc.exit_code,
        }) from None


@router.post("/courses/import-manifest")
def import_manifest(req: ManifestImportRequest, async_mode: bool = False):
    """校验并幂等导入 CourseInboxManifest v1.0 目录包；async_mode=true 时入后台队列返回 202。"""
    if async_mode:
        with open_db() as conn, conn:
            job = job_service.enqueue_job(
                conn,
                "manifest_import",
                course_slug=req.course_slug or "",
                title="Manifest 批量导入",
                payload={"bundle_dir": req.bundle_dir, "course_slug": req.course_slug, "require_7z": req.require_7z},
            )
        return JSONResponse(job, status_code=202)
    try:
        with open_db() as conn, conn:
            return inbox_service.import_manifest_bundle(
                conn,
                Path(req.bundle_dir),
                course_slug_override=req.course_slug,
                require_7z=req.require_7z,
            )
    except inbox_service.ContractValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except inbox_service.DependencyMissingError as exc:
        raise HTTPException(status_code=424, detail=str(exc)) from exc


@router.get("/courses/{slug}/bindings")
def get_bindings(slug: str):
    """查询指定课程的外部平台与回放目录绑定清单。"""
    with open_db() as conn:
        return {"course_slug": slug, "bindings": inbox_service.list_course_bindings(conn, slug)}


@router.put("/courses/{slug}/bindings")
def put_binding(slug: str, req: CourseBindingRequest):
    """新增或更新指定课程的外部认亲绑定记录。"""
    with open_db() as conn, conn:
        binding = inbox_service.upsert_course_binding(
            conn,
            slug,
            req.provider,
            req.external_course_id,
            req.external_class_id,
            req.external_course_name,
            req.semester,
            req.replay_folder,
        )
        return binding


@router.get("/courses/{slug}/inbox")
def get_inbox(slug: str, include_tombstoned: bool = False):
    """查看课程收件箱内的增量资料与通知记录。"""
    with open_db() as conn:
        return {
            "course_slug": slug,
            "items": inbox_service.list_inbox_items(conn, slug, include_tombstoned=include_tombstoned),
        }


@router.get("/courses/{slug}/kb/search")
def search_global_kb(
    slug: str,
    q: str = Query(..., min_length=1),
    kind: str | None = None,
    limit: int = Query(10, ge=1, le=100),
):
    """在统一全局全文索引 global_kb_fts 中检索本课教材与导入资料。"""
    with open_db() as conn:
        return kb_index.search(conn, slug, q, kind=kind, limit=limit)

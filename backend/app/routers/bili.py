"""B 站搜索、考纲分集映射及观看记录接口。"""

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Path as ApiPath, Query
from fastapi.responses import FileResponse, JSONResponse

from .. import config
from ..models import schemas as s
from ..services.bili_verify import keyframe_path
from ..models.schemas import (
    BiliImportRequest, BiliImportResult, BiliMapRequest, BiliPartMapping, BiliPartProgressRequest,
    BiliQueriesResponse, BiliSearchRequest, BiliSearchResponse, BiliVideoMapping, CourseSlug, StudyMode,
)
from ..services import bili_service, bili_verify
from . import open_db, require_profile

router = APIRouter(prefix="/api/courses/{slug}/bili", tags=["B站"])
global_router = APIRouter(prefix="/api/bili", tags=["B站"])


@router.get("/videos")
def videos(slug: CourseSlug) -> list[BiliVideoMapping]:
    """列出本课保存的视频与逐集观看状态。"""
    with open_db() as conn:
        return require_profile(conn, slug).bili_videos


@router.post("/refresh-metadata")
def refresh_metadata(slug: CourseSlug) -> list[BiliVideoMapping]:
    """刷新本课已入库视频的口碑、偏好标记、排雷与考纲覆盖，同时保留打卡和切片。"""
    with open_db() as conn:
        return bili_service.refresh_course_bili_metadata(conn, slug)


@router.get("/queries")
def queries(slug: CourseSlug, mode: StudyMode = "sprint") -> BiliQueriesResponse:
    """依据课程简称、教材及考点生成模式专属查询词。"""
    with open_db() as conn:
        terms = bili_service.build_bili_search_queries(require_profile(conn, slug), mode)
        return BiliQueriesResponse(course_slug=slug, mode=mode, queries=terms)


@router.post("/search")
def search(slug: CourseSlug, req: BiliSearchRequest) -> BiliSearchResponse:
    """按课程偏好和内容质量检索，保留实际执行的查询词。"""
    executed = []
    with open_db() as conn:
        profile = require_profile(conn, slug)
        # 在同一个请求连接上读取本课教材与偏好。
        candidates = bili_service.search_and_rank_candidates(conn, profile, req.mode, req.query,
            req.max_results, req.include_preferred_ups, req.enrich_l1, executed_queries=executed)
    return BiliSearchResponse(course_slug=slug, mode=req.mode, queries=executed, candidates=candidates)


@router.post("/map")
def map_video(slug: CourseSlug, req: BiliMapRequest) -> BiliVideoMapping:
    """按当前模式将视频各分集映射到本校章节。"""
    with open_db() as conn:
        require_profile(conn, slug)
        return bili_service.map_and_save_video(conn, slug, req.bvid, req.mode, req.source_origin,
                                               req.recommendation_reason)


@router.patch("/videos/{bvid}/parts/{page}")
def update_progress(slug: CourseSlug, bvid: str, page: Annotated[int, ApiPath(gt=0)],
                    req: BiliPartProgressRequest) -> BiliPartMapping:
    """仅修改指定课程、视频和分集的打卡或时间戳笔记。"""
    with open_db() as conn:
        return bili_service.update_part_progress(conn, slug, bvid, page, req)


@router.post("/import-recommended")
def import_recommended(slug: CourseSlug, req: BiliImportRequest) -> BiliImportResult:
    """只读解析 Markdown 推荐清单，保存属于当前课程的条目。"""
    path = Path(req.md_path) if req.md_path else config.READONLY_REPLAY_ROOT / "B站网课推荐.md"
    with open_db() as conn:
        require_profile(conn, slug)
        if not path.is_file():
            raise FileNotFoundError("推荐清单不存在")
        mapped = bili_service.import_recommended_md(conn, path, slug_filter=slug)
        return BiliImportResult(imported_count=len(mapped), videos=mapped)


@global_router.get("/up-preferences")
def preferences(course_slug: CourseSlug | None = None) -> list[s.BiliUpPreferenceItem]:
    """读取全局与指定课程的作者偏好。"""
    with open_db() as conn:
        return bili_service.list_up_preferences(conn, course_slug)


@global_router.post("/up-preferences", status_code=201)
def add_preference(req: s.BiliUpPreferenceCreateRequest) -> s.BiliUpPreferenceItem:
    """保存作者的优先或屏蔽规则。"""
    with open_db() as conn:
        return bili_service.upsert_up_preference(conn, req)


@global_router.delete("/up-preferences/{pref_id}")
def remove_preference(pref_id: int):
    """删除指定作者规则。"""
    with open_db() as conn:
        bili_service.delete_up_preference(conn, pref_id)
        return {"deleted": True}


@global_router.get("/keyframes/{course_slug}/{bvid}/{filename:path}")
def keyframe(course_slug: CourseSlug, bvid: str, filename: str):
    """返回已抽取的单帧图片，限制路径至课程关键帧目录。"""
    path = keyframe_path(course_slug, bvid, filename)
    if not path.is_file():
        raise FileNotFoundError
    return FileResponse(path, media_type="image/jpeg")


@router.patch("/videos/{bvid}")
def video_meta(slug: CourseSlug, bvid: str, req: s.BiliVideoUpdateRequest) -> BiliVideoMapping:
    """调整当前课程的视频角色、理由或学习模式。"""
    with open_db() as conn:
        return bili_service.update_video_meta(conn, slug, bvid, req)


@router.post("/videos/{bvid}/deep-verify")
def verify(slug: CourseSlug, bvid: str, req: s.BiliDeepVerifyRequest, async_mode: bool = False):
    """从分集的字幕与画面中核验实际覆盖考点；async_mode=true 时入后台队列返回 202。"""
    if async_mode:
        from ..services import job_service
        with open_db() as conn, conn:
            job = job_service.enqueue_job(
                conn,
                "bili_deep_verify",
                course_slug=slug,
                title=f"B 站深验 {bvid}",
                payload={"bvid": bvid, "request": req.model_dump()},
            )
        return JSONResponse(job, status_code=202)
    with open_db() as conn:
        return bili_verify.deep_verify_video(conn, slug, bvid, req)


@router.get("/videos/{bvid}/segments")
def segments(slug: CourseSlug, bvid: str) -> list[s.BiliSegmentItem]:
    """按分集与起始秒列出切片。"""
    with open_db() as conn:
        return bili_service.list_segments(conn, slug, bvid)


@router.post("/videos/{bvid}/segments", status_code=201)
def add_segment(slug: CourseSlug, bvid: str, req: s.BiliSegmentCreateRequest) -> s.BiliSegmentItem:
    """为指定课程视频建立手工切片。"""
    with open_db() as conn:
        return bili_service.create_segment(conn, slug, bvid, req)


@router.patch("/segments/{segment_id}")
def edit_segment(slug: CourseSlug, segment_id: int, req: s.BiliSegmentUpdateRequest) -> s.BiliSegmentItem:
    """调整切片边界、考点、判定或观看状态。"""
    with open_db() as conn:
        return bili_service.update_segment(conn, slug, segment_id, req)


@router.delete("/segments/{segment_id}")
def remove_segment(slug: CourseSlug, segment_id: int):
    """删除本课程内的指定切片。"""
    with open_db() as conn:
        bili_service.delete_segment(conn, slug, segment_id)
        return {"deleted": True}


@router.post("/auto-compose")
def compose(slug: CourseSlug, req: s.BiliAutoComposeRequest) -> s.BiliAutoComposePlan:
    """选择主课并按考纲缺口拼接其他视频。"""
    with open_db() as conn:
        return bili_service.auto_compose_course_videos(conn, slug, req)


@router.post("/ai-refine-prompt")
def refine_prompt(slug: CourseSlug, req: s.BiliAiRefinePromptRequest) -> s.BiliAiRefinePromptResponse:
    """生成精筛提示词，并按请求选择在线精筛。"""
    with open_db() as conn:
        return bili_service.build_or_run_ai_refine(conn, slug, req)


@router.post("/ai-refine-apply")
def refine_apply(slug: CourseSlug, req: s.BiliAiRefineApplyRequest) -> s.BiliAiRefinePromptResponse:
    """校验并应用外部模型给出的课程调整。"""
    with open_db() as conn:
        return bili_service.apply_ai_refine_result(conn, slug, req)


@router.get("/match-rules")
def get_match_rules(slug: CourseSlug) -> s.BiliMatchRules:
    """读取课程级 B 站分 P 匹配词典、跨章加权与超纲排雷规则。"""
    with open_db() as conn:
        profile = require_profile(conn, slug)
        return profile.bili_match_rules


@router.put("/match-rules")
def put_match_rules(slug: CourseSlug, req: s.BiliMatchRulesUpdateRequest) -> s.BiliMatchRulesSaveResponse:
    """保存课程级匹配规则至 SQLite 与 profile.json，并按需刷新已入库视频分 P 评分。"""
    with open_db() as conn:
        return bili_service.save_course_match_rules(conn, slug, req)


@router.post("/match-rules/suggest")
def suggest_match_rules(
    slug: CourseSlug,
    req: s.BiliMatchRulesSuggestRequest | None = None,
) -> s.BiliMatchRulesSuggestResponse:
    """离线从课程考纲章节、教材目录与知识库提取推荐主题词与超纲边界词。"""
    with open_db() as conn:
        require_profile(conn, slug)
        return bili_service.suggest_course_match_rules(conn, slug, req)


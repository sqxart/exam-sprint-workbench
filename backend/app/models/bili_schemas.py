"""B 站检索、分集映射、切片和精筛的数据模型。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from .quiz_homework_schemas import CourseSlug, NonemptyText, StudyMode


BiliVideoRole = Literal["primary", "gap_filler", "drill_backup"]
BiliSegmentSource = Literal["subtitle", "videoshot_ocr", "desc_comment", "manual", "ai"]
BiliUpPreferenceKind = Literal["preferred", "blocked"]
BiliPartVerdict = Literal["must_watch", "optional", "skip"]


class TimestampNote(BaseModel):
    """某一分集内可回看的时间戳与笔记。"""

    time_sec: int = Field(ge=0)
    time_label: str
    text: str


class BiliUpPreferenceCreateRequest(BaseModel):
    """全局或单门课程的 UP 主偏好。"""

    scope: NonemptyText = "global"
    up_name: NonemptyText
    uid: str = ""
    kind: BiliUpPreferenceKind = "preferred"
    priority: int = 10
    note: str = ""


class BiliUpPreferenceItem(BiliUpPreferenceCreateRequest):
    """已保存的 UP 主记录。"""

    id: int
    scope: str
    kind: BiliUpPreferenceKind
    created_at: str = ""


class BiliWarningItem(BaseModel):
    """课程视频中需留意的内容及证据。"""

    tag: str
    severity: Literal["high", "medium", "low"] = "medium"
    snippet: str = ""
    source: str = ""


class BiliCoverageReport(BaseModel):
    """考纲核心章的覆盖数与待补章节。"""

    covered_core: int = 0
    total_core: int = 0
    covered_chapter_ids: list[int] = Field(default_factory=list)
    missing_chapters: list[dict] = Field(default_factory=list)


class BiliKeyframePreview(BaseModel):
    """分集关键帧的位置、预览及本地识别文字。"""

    page: int = 1
    time_sec: int = 0
    time_label: str = "0:00"
    image_url: str = ""
    ocr_text: str = ""


class BiliSubtopicGap(BaseModel):
    """分集内已经检出的考点与缺口对应的补课资源。"""

    chapter_id: int | None = None
    chapter_title: str = ""
    page: int = 1
    missing_points: list[str] = Field(default_factory=list)
    hit_points: list[str] = Field(default_factory=list)
    suggested_fillers: list[dict] = Field(default_factory=list)


class BiliSegmentCreateRequest(BaseModel):
    """手工创建一个定位到秒的分集切片。"""

    page: int = Field(default=1, gt=0)
    start_sec: int = Field(default=0, ge=0)
    end_sec: int = Field(default=0, ge=0)
    chapter_id: int | None = None
    topic_label: str = ""
    priority_score: float = Field(default=0.0, allow_inf_nan=False)
    part_verdict: BiliPartVerdict = "must_watch"
    watched: bool = False


class BiliSegmentUpdateRequest(BaseModel):
    """局部修改切片，显式传入空章节可解除关联。"""

    start_sec: int | None = Field(default=None, ge=0)
    end_sec: int | None = Field(default=None, ge=0)
    chapter_id: int | None = None
    topic_label: str | None = None
    priority_score: float | None = Field(default=None, allow_inf_nan=False)
    part_verdict: BiliPartVerdict | None = None
    watched: bool | None = None


class BiliSegmentItem(BiliSegmentCreateRequest):
    """可播放的切片、内容证据和打卡状态。"""

    id: int
    video_id: int = 0
    course_slug: str = ""
    bvid: str = ""
    matched_chapter_title: str = ""
    source: BiliSegmentSource = "manual"
    jump_url: str = ""
    watched_at: str = ""
    evidence_text: str = ""
    keyframe_url: str = ""


class BiliPartMapping(BaseModel):
    """分集对应的校内章节、剪枝判断及观看进度。"""

    page: int
    title: str
    duration: int = 0
    chapter_id: int | None = None
    part_verdict: Literal["must_watch", "optional", "skip"] = "optional"
    reason: str = ""
    bvid: str = ""
    matched_chapter_title: str = ""
    match_score: float = 0.0
    watched: bool = False
    watched_at: str = ""
    timestamp_notes: list[TimestampNote] = Field(default_factory=list)
    jump_url: str = ""
    cid: int = 0
    manual_override: bool = False
    subtopic_hits: list[str] = Field(default_factory=list)
    subtopic_missing: list[str] = Field(default_factory=list)


class BiliVideoMapping(BaseModel):
    """课程视频的来源、剪枝时长与逐集统计。"""

    bvid: str
    title: str
    duration: int = 0
    parts: list[BiliPartMapping] = Field(default_factory=list)
    author: str = ""
    play_count: int = 0
    mode_tag: StudyMode = "sprint"
    source_origin: str = "bili_cli"
    recommendation_reason: str = ""
    effective_duration: int = 0
    optional_duration: int = 0
    saved_duration: int = 0
    must_watch_count: int = 0
    optional_count: int = 0
    skip_count: int = 0
    watched_count: int = 0
    url: str = ""
    fetched_at: str = ""
    like_count: int = 0
    coin_count: int = 0
    favorite_count: int = 0
    quality_score: float = 0.0
    style_tags: list[str] = Field(default_factory=list)
    textbook_match_note: str = ""
    warnings: list[BiliWarningItem] = Field(default_factory=list)
    role: BiliVideoRole = "primary"
    is_preferred_up: bool = False
    coverage: BiliCoverageReport = Field(default_factory=BiliCoverageReport)
    description: str = ""
    ai_summary: str = ""
    deep_verified: bool = False
    deep_verified_at: str = ""
    subtopic_gaps: list[BiliSubtopicGap] = Field(default_factory=list)
    keyframes: list[BiliKeyframePreview] = Field(default_factory=list)
    segments: list[BiliSegmentItem] = Field(default_factory=list)


class BiliSearchCandidate(BaseModel):
    """从搜索结果中提取的公开视频信息。"""

    bvid: str
    title: str
    author: str = ""
    play_count: int = 0
    duration_seconds: int = 0
    url: str = ""
    like_count: int = 0
    coin_count: int = 0
    favorite_count: int = 0
    favorite_rate: float = 0.0
    coin_rate: float = 0.0
    like_rate: float = 0.0
    quality_score: float = 0.0
    style_tags: list[str] = Field(default_factory=list)
    textbook_match_note: str = ""
    warnings: list[BiliWarningItem] = Field(default_factory=list)
    role_hint: BiliVideoRole = "primary"
    is_preferred_up: bool = False
    has_timestamp_toc: bool = False
    toc_count: int = 0
    source_channel: str = "search"


class BiliSearchResponse(BaseModel):
    """按课程模式检索后的查询词与候选视频。"""

    course_slug: CourseSlug
    mode: StudyMode
    queries: list[str]
    candidates: list[BiliSearchCandidate]


class BiliPartProgressRequest(BaseModel):
    """分别更新打卡与笔记，省略字段保留已有值。"""

    watched: bool | None = None
    timestamp_notes: list[TimestampNote] | None = None
    part_verdict: BiliPartVerdict | None = None
    chapter_id: int | None = None


class BiliVideoUpdateRequest(BaseModel):
    """微调已映射视频的角色与推荐说明。"""

    role: BiliVideoRole | None = None
    mode_tag: StudyMode | None = None
    recommendation_reason: str | None = None


class BiliDeepVerifyRequest(BaseModel):
    """选择验真分集、证据通道与每集关键帧预算。"""

    pages: list[Annotated[int, Field(gt=0)]] | None = None
    use_subtitle: bool = True
    use_videoshot: bool = True
    use_byom_vlm: bool = False
    max_frames_per_page: int = Field(default=12, ge=1, le=30)


class BiliDeepVerifyResult(BaseModel):
    """本次验真采集到的切片、缺口和降级提示。"""

    bvid: str
    video: BiliVideoMapping
    subtitle_segments: int = 0
    ocr_segments: int = 0
    desc_segments: int = 0
    keyframes_saved: int = 0
    subtopic_gaps: list[BiliSubtopicGap] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class BiliAutoComposeRequest(BaseModel):
    """设置拼课的学习模式与 UP 主偏好。"""

    mode: StudyMode = "sprint"
    prefer_up: bool = True


class BiliAutoComposePlan(BaseModel):
    """根据核心章缺口拼接的主课、补充课及有效耗时。"""

    course_slug: CourseSlug
    mode: StudyMode
    primary_video: BiliVideoMapping | None = None
    gap_fillers: list[BiliVideoMapping] = Field(default_factory=list)
    drill_backups: list[BiliVideoMapping] = Field(default_factory=list)
    selected_items: list[dict] = Field(default_factory=list)
    covered_core: int = 0
    total_core: int = 0
    coverage_rate: float = 0.0
    total_effective_seconds: int = 0
    missing_chapters: list[dict] = Field(default_factory=list)


class BiliAiRefinePromptRequest(BaseModel):
    """选择精筛模式及是否使用已配置的模型。"""

    mode: StudyMode = "sprint"
    run_online: bool = False


class BiliAiRefinePromptResponse(BaseModel):
    """供复制的提示词及本轮应用结果。"""

    course_slug: CourseSlug
    mode: StudyMode
    prompt: str
    used_llm: bool = False
    applied: bool = False
    message: str = ""
    updated_videos: int = 0
    updated_segments: int = 0


class BiliAiRefineApplyRequest(BaseModel):
    """按视频、分集和切片分别提交精筛结果。"""

    model_config = ConfigDict(extra="forbid")
    videos: list[dict] = Field(default_factory=list)
    parts: list[dict] = Field(default_factory=list)
    segments: list[dict] = Field(default_factory=list)


class BiliQueriesResponse(BaseModel):
    """当前课程与模式下可直接检索的关键词。"""

    course_slug: CourseSlug
    mode: StudyMode
    queries: list[str]


class BiliSearchRequest(BaseModel):
    """按给定查询或课程推荐词检索指定数量的视频。"""

    mode: StudyMode = "sprint"
    query: str | None = None
    max_results: int = Field(default=8, ge=1)
    include_preferred_ups: bool = True
    enrich_l1: bool = True


class BiliMapRequest(BaseModel):
    """将一个视频的分集合并到本课映射中。"""

    bvid: str = Field(pattern=r"^BV[0-9A-Za-z]{10}$")
    mode: StudyMode = "sprint"
    source_origin: str = "bili_cli"
    recommendation_reason: str = ""


class BiliImportRequest(BaseModel):
    """推荐清单的可选本地位置，缺省使用回放根目录。"""

    md_path: str | None = None


class BiliImportResult(BaseModel):
    """从推荐清单中成功映射到本课的视频。"""

    imported_count: int
    videos: list[BiliVideoMapping]


class BiliTopicGroupRule(BaseModel):
    """同一考点的课程主题词与常见讲课同义词。"""

    topic: NonemptyText = Field(max_length=60)
    synonyms: list[str] = Field(default_factory=list)
    chapter_hint: str = ""


class BiliExclusionBoundaryRule(BaseModel):
    """超纲排雷边界：可锚定到排除章节，或留空锚点作全课通用超纲排除词。"""

    anchors: list[str] = Field(default_factory=list)
    variants: list[str] = Field(default_factory=list)
    reason: str = ""


class BiliChapterBoostRule(BaseModel):
    """跨章消歧与加权规则：满足章节与标题条件时调整匹配分。"""

    chapter_include: list[str] = Field(default_factory=list)
    chapter_exclude: list[str] = Field(default_factory=list)
    title_any: list[str] = Field(default_factory=list)
    title_exclude: list[str] = Field(default_factory=list)
    bonus: float = Field(default=3.0, ge=-20.0, le=30.0, allow_inf_nan=False)


class BiliMatchRules(BaseModel):
    """课程级 B 站分 P 匹配词典、跨章加权与超纲排雷规则。"""

    topic_groups: list[BiliTopicGroupRule] = Field(default_factory=list)
    exclusion_boundaries: list[BiliExclusionBoundaryRule] = Field(default_factory=list)
    chapter_boosts: list[BiliChapterBoostRule] = Field(default_factory=list)
    noise_terms: list[str] = Field(default_factory=list)
    use_builtin_defaults: bool = True
    is_customized: bool = False
    preset_id: str = ""
    updated_at: str = ""


class BiliMatchRulesUpdateRequest(BaseModel):
    """保存课程级 B 站匹配规则，并可触发已入库分 P 重新评分。"""

    topic_groups: list[BiliTopicGroupRule] = Field(default_factory=list)
    exclusion_boundaries: list[BiliExclusionBoundaryRule] = Field(default_factory=list)
    chapter_boosts: list[BiliChapterBoostRule] = Field(default_factory=list)
    noise_terms: list[str] = Field(default_factory=list)
    use_builtin_defaults: bool = False
    rescore_videos: bool = True
    reset_to_default: bool = False


class BiliMatchRulesSaveResponse(BaseModel):
    """返回保存后的生效规则及分 P 重算统计。"""

    course_slug: CourseSlug
    rules: BiliMatchRules
    rescored_videos: int = 0
    rescored_parts: int = 0
    preserved_manual_parts: int = 0


class BiliMatchRulesSuggestRequest(BaseModel):
    """离线提取本课推荐主题词与超纲边界词的数量上限。"""

    max_topic_groups: int = Field(default=16, ge=1, le=50)
    max_exclusion_rules: int = Field(default=12, ge=1, le=30)


class BiliMatchRulesSuggestResponse(BaseModel):
    """从本课考纲、教材目录与知识库离线提取的候选匹配词条。"""

    course_slug: CourseSlug
    topic_groups: list[BiliTopicGroupRule] = Field(default_factory=list)
    exclusion_boundaries: list[BiliExclusionBoundaryRule] = Field(default_factory=list)
    noise_terms: list[str] = Field(default_factory=list)
    sources_scanned: dict[str, int] = Field(default_factory=dict)
    summary: str = ""


"""课程档案、考纲、学习模式和上下文包的数据模型。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from .bili_schemas import BiliMatchRules, BiliPartVerdict, BiliVideoMapping, BiliVideoRole
from .quiz_homework_schemas import CourseSlug, QuizQuestionItem, StudyMode, SyllabusStatus


MasteryStatus = Literal["not_started", "in_progress", "mastered"]
CourseType = Literal["exam_sprint", "report_non_exam", "deep_study"]


class EvidenceItem(BaseModel):
    """记录支持章节范围或知识点的一条可定位证据。"""

    id: int | None = None
    chapter_id: int | None = None
    source_file: str = Field(min_length=1)
    source_type: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    quote: str = Field(min_length=1)


class CourseSourceItem(BaseModel):
    """记录课程资料的类型、位置和扫描状态。"""

    id: int
    source_file: str
    source_type: str
    size_bytes: int
    mtime_ns: int
    metadata: dict = Field(default_factory=dict)


class ChapterUpdateRequest(BaseModel):
    """只应用请求中显式提供的字段，省略项保留原值。"""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="", min_length=1)
    syllabus_status: SyllabusStatus = "core"
    importance: int = Field(default=3, ge=1, le=5)
    sort_order: int = 0
    estimated_hours: float = Field(default=0, ge=0, allow_inf_nan=False)
    mastery_status: MasteryStatus = "not_started"
    notes: str = ""
    exclusion_reason: str = ""
    key_points: list[str] = Field(default_factory=list)
    question_patterns: list[str] = Field(default_factory=list)
    deep_prerequisites: list[str] = Field(default_factory=list)
    deep_derivations: list[str] = Field(default_factory=list)
    deep_extensions: list[str] = Field(default_factory=list)


class _ChapterPatch(ChapterUpdateRequest):
    """用于离线回填的章节字段，包含章节编号。"""

    chapter_code: str = Field(min_length=1)
    evidence_items: list[EvidenceItem] = Field(default_factory=list)


class ChapterNode(_ChapterPatch):
    """保存已入库的章节及其考纲状态和证据。"""

    id: int
    title: str = Field(min_length=1)
    study_note: str = ""


class CourseUpdateRequest(BaseModel):
    """接收课程基本信息的更新字段。"""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="", min_length=1)
    short_name: str = ""
    textbook: str = ""
    teacher: str = ""
    exam_date: str = ""
    exam_format: str = ""
    calculator_policy: str = ""
    grading: str = ""
    status: str = "active"
    course_type: CourseType = "exam_sprint"
    semester: str = ""
    is_archived: bool = False


class CourseCreateRequest(CourseUpdateRequest):
    """创建由课程标识定位的学习档案。"""

    slug: CourseSlug
    name: str = Field(min_length=1)


class CourseSummary(CourseCreateRequest):
    """返回课程基础信息和列表所需的汇总数据。"""

    chapter_count: int = 0
    source_count: int = 0
    evidence_count: int = 0
    created_at: str
    updated_at: str


class ContextPackRequest(BaseModel):
    """指定模式、目标章节及当前学习困难。"""

    mode: StudyMode = "sprint"
    chapter_ids: list[int] = Field(default_factory=list)
    pain_point: str = ""


class ContextPackResponse(BaseModel):
    """可直接复制的上下文与本地导出位置。"""

    course_slug: CourseSlug
    mode: StudyMode
    content: str
    file_path: str = ""
    agent_paths: list[str] = Field(default_factory=list)
    created_at: str = ""


class OfflineBuildPromptResponse(BaseModel):
    """外部模型可以直接使用的建档提示。"""

    course_slug: CourseSlug
    prompt: str


class _ByomEndpoint(BaseModel):
    """模型服务的连接参数。"""

    provider: Literal["none", "openai_compatible", "gemini", "ollama"] = "none"
    base_url: str = ""
    model: str = ""
    timeout_seconds: int = Field(default=30, ge=1, le=600)


class ByomSettingsPublic(_ByomEndpoint):
    """供界面展示的脱敏设置。"""

    has_api_key: bool = False
    api_key_hint: str = ""
    credential_notice: str = ""


class ByomSettingsUpdateRequest(_ByomEndpoint):
    """局部更新设置，显式清除指令优先。"""

    api_key: SecretStr | None = None
    clear_api_key: bool = False


class CourseProfile(CourseSummary):
    """聚合课程章节、资料、视频和学习计划所需的资料。"""

    chapters: list[ChapterNode]
    evidence_items: list[EvidenceItem]
    course_sources: list[CourseSourceItem]
    bili_videos: list[BiliVideoMapping]
    bili_match_rules: BiliMatchRules = Field(default_factory=BiliMatchRules)


class HighFreqPattern(BaseModel):
    """按题型或考点记录高频练习和对应的证据。"""

    chapter_id: int
    chapter_title: str
    pattern: str
    mastery_status: MasteryStatus
    evidence_count: int


class ModeMetrics(BaseModel):
    """汇总当前学习模式的章节、证据和视频覆盖情况。"""

    saved_hours: float
    completion_rate: float
    visible_count: int
    pruned_count: int
    completed_tasks: int
    total_tasks: int


class SprintTaskItem(BaseModel):
    """描述速通计划中的一项任务和完成状态。"""

    id: int | None = None
    course_slug: str
    day_index: int
    target_date: str = ""
    title: str
    focus_chapters: list[str]
    action_items: list[str]
    estimated_minutes: int
    completed: bool = False
    completed_at: str = ""


class ScanDirectoryRequest(BaseModel):
    """指定本次只读资料扫描的目录。"""

    target_dirs: list[str]
    manifest_path: str | None = None
    incremental: bool = True


class ScanDirectoryResult(BaseModel):
    """返回本次扫描识别的资料和导入情况。"""

    course_slug: str
    scanned_files: int = 0
    skipped_files: int = 0
    evidence_added: int = 0
    errors: list[str] = Field(default_factory=list)


class OfflineProfilePatchRequest(BaseModel):
    """接收外部 AI 回填的课程字段、章节和来源。"""

    model_config = ConfigDict(extra="forbid")
    course: CourseUpdateRequest = Field(default_factory=CourseUpdateRequest)
    chapters: list[_ChapterPatch] = Field(default_factory=list)
    evidence_items: list[EvidenceItem] = Field(default_factory=list)


class ContextPackHistoryItem(BaseModel):
    """一份已导出上下文包的创建信息及正文预览。"""

    id: int
    course_slug: CourseSlug
    mode: StudyMode
    target: str
    file_path: str
    created_at: str
    preview: str


class ReadonlySourceInfo(BaseModel):
    """本机配置的只读来源及其当前可用性。"""

    path: str
    exists: bool


class ReadonlySources(BaseModel):
    """课堂回放与学习通题库各自的目录状态。"""

    replay_root: ReadonlySourceInfo
    quiz_root: ReadonlySourceInfo


class HealthResponse(BaseModel):
    """启动状况、课程数量及模型配置状态。"""

    status: Literal["ok"] = "ok"
    course_count: int
    readonly_sources: ReadonlySources
    byom_configured: bool


class CaptureGuideStep(BaseModel):
    """从回放清单定位本课资料的一项操作。"""

    step: int
    title: str
    command_or_hint: str
    detail: str


class CaptureGuide(BaseModel):
    """面向工作台使用者的回放资料同步说明。"""

    title: str
    readonly_replay_root: str
    steps: list[CaptureGuideStep]
    sync_tip: str


class SeedCoursesResult(BaseModel):
    """本次建档的真实课程及工作台课程总数。"""

    seeded_slugs: list[str]
    course_count: int


class SprintTaskUpdateRequest(BaseModel):
    """设置或撤回一项冲刺任务的完成状态。"""

    completed: bool


class SprintVideoItem(BaseModel):
    """章节内可跳转的学习项，所有时长均以秒计。"""

    item_type: Literal["part", "segment"]
    item_id: int
    bvid: str
    video_title: str
    author: str = ""
    role: BiliVideoRole = "primary"
    page: int = 1
    start_sec: int = 0
    end_sec: int = 0
    title: str
    part_verdict: BiliPartVerdict = "must_watch"
    source: str = "part"
    priority_score: float = 0.0
    raw_seconds: int = 0
    speed_seconds: int = 0
    jump_url: str = ""
    watched: bool = False
    keyframe_url: str = ""
    is_budget_selected: bool = True
    value_density: float = 0.0


class SprintPartCard(BaseModel):
    """一个应考章节的观看进度、动笔题目与急救选择。"""

    part_index: int
    chapter_id: int
    chapter_code: str
    title: str
    syllabus_status: SyllabusStatus
    importance: int
    mastery_status: MasteryStatus
    passed: bool = False
    key_points: list[str] = Field(default_factory=list)
    question_patterns: list[str] = Field(default_factory=list)
    homework_count: int = 0
    teacher_priority_count: int = 0
    past_exam_count: int = 0
    homework_heat: float = 0.0
    heat_label: str = ""
    priority_weight: float = 0.0
    raw_video_seconds: int = 0
    speed_video_seconds: int = 0
    remaining_video_raw_seconds: int = 0
    remaining_video_speed_seconds: int = 0
    estimated_practice_seconds: int = 0
    total_speed_seconds: int = 0
    must_watch_items: list[SprintVideoItem] = Field(default_factory=list)
    optional_items: list[SprintVideoItem] = Field(default_factory=list)
    drill_backup_items: list[SprintVideoItem] = Field(default_factory=list)
    homework_questions: list[QuizQuestionItem] = Field(default_factory=list)
    past_exam_questions: list[QuizQuestionItem] = Field(default_factory=list)
    has_video_coverage: bool = False
    budget_included: bool = True
    budget_question_ids: list[int] = Field(default_factory=list)


class SprintSummary(BaseModel):
    """汇总必看项、未通关负荷与本轮急救配额。"""

    completed_parts: int = 0
    total_parts: int = 0
    watched_video_items: int = 0
    total_video_items: int = 0
    total_raw_seconds: int = 0
    total_speed_seconds: int = 0
    remaining_raw_seconds: int = 0
    remaining_speed_seconds: int = 0
    remaining_video_speed_seconds: int = 0
    remaining_practice_seconds: int = 0
    playback_speed: float = 1.0
    budget_minutes: int | None = None
    budget_active: bool = False
    budget_video_seconds: int = 0
    budget_practice_seconds: int = 0
    budget_practice_ratio: float = 0.0
    budget_selected_video_count: int = 0
    budget_selected_question_count: int = 0
    budget_note: str = ""


class SprintPartProgressRequest(BaseModel):
    """设置或撤销当前章节的通关状态。"""

    passed: bool


class SprintSpeedUpdateRequest(BaseModel):
    """本课程后续速通计划使用的播放倍速。"""

    speed: float = Field(ge=0.75, le=3.0, allow_inf_nan=False)


class StudyModeView(BaseModel):
    """返回指定学习模式下的考纲、计划和速通分集。"""

    course_slug: str
    mode: StudyMode
    days_remaining: int | None
    is_past_exam: bool
    visible_chapters: list[ChapterNode]
    pruned_chapters: list[ChapterNode]
    high_freq_patterns: list[HighFreqPattern]
    daily_plan: list[SprintTaskItem]
    metrics: ModeMetrics
    playback_speed: float = 1.0
    sprint_summary: SprintSummary = Field(default_factory=SprintSummary)
    sprint_parts: list[SprintPartCard] = Field(default_factory=list)

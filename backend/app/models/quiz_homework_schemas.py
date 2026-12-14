"""题库、作业、复习调度及速记卡的数据模型。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


SyllabusStatus = Literal["core", "low_freq", "excluded"]
StudyMode = Literal["sprint", "deep"]
NonemptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
CourseSlug = Annotated[str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]
QuizMode = Literal["all", "due", "wrongbook"]
QuestionType = Literal["single", "multi", "judge", "blank", "short", "calculation", "calc"]
QuizAnswer = NonemptyText | list[NonemptyText] | bool
ReviewRating = Annotated[int, Field(strict=True, ge=1, le=4)]
CheatsheetFormat = Literal["markdown", "html"]


class ChaoxingBankInfo(BaseModel):
    """外部题库的目录键、原始课程标识、标题及规模。"""

    bank_key: str
    course: str
    course_title: str
    question_count: int = Field(ge=0)
    section_count: int = Field(ge=0)


class ChaoxingImportRequest(BaseModel):
    """选择学习通题库，并可限制本次考虑的有效题数。"""

    bank_key: str = Field(pattern=r"^[a-z0-9_-]+$")
    limit: int | None = Field(default=None, ge=1)


class ChaoxingImportResult(BaseModel):
    """本次实际新增题数及已检查但跳过的题数。"""

    course_slug: CourseSlug
    bank_key: str
    imported: int
    skipped: int


class QuizOption(BaseModel):
    """保留原题的选项编号与文字。"""

    key: NonemptyText
    text: NonemptyText


class QuizQuestionCreateRequest(BaseModel):
    """自建题的题干、答案和解析，简写选项按顺序分配字母编号。"""

    question_type: QuestionType
    stem: NonemptyText
    options: list[QuizOption | NonemptyText] = Field(default_factory=list)
    answer: QuizAnswer
    explanation: str = ""
    chapter_id: int | None = Field(default=None, gt=0)
    section_label: str = ""
    is_teacher_priority: bool = False
    source_origin: Literal["custom", "ppt_example"] = "custom"


class FsrsState(BaseModel):
    """题卡当前复习阶段、间隔参数和错题本归属，时间均以 UTC 记录。"""

    stability: float
    difficulty: float
    reps: int
    lapses: int
    state: Literal["new", "review", "relearning"]
    due_at: str
    last_reviewed_at: str
    in_wrongbook: bool


class QuizQuestionItem(BaseModel):
    """带有章节、来源和复习状态的完整题卡。"""

    id: int
    course_slug: CourseSlug
    chapter_id: int | None
    question_type: QuestionType
    stem: str
    options: list[QuizOption]
    answer: QuizAnswer
    explanation: str
    source_origin: str
    source_file: str
    external_qid: str
    section_label: str
    fsrs: FsrsState
    homework_set_id: int | None = None
    homework_set_title: str = ""
    is_teacher_priority: bool = False
    is_starred: bool = False
    figure_urls: list[str] = Field(default_factory=list)


HomeworkSourceMode = Literal["photo_scan", "doc_upload", "text_paste", "quick_capture", "chaoxing"]
QuizSourceFilter = Literal["all", "homework", "past_exam", "chaoxing", "custom"]


class HomeworkDraftQuestion(BaseModel):
    """识别后可校订的题面、参考答案、章节和配图。"""

    order_index: int = 1
    question_no: str = ""
    question_type: QuestionType = "short"
    stem: NonemptyText
    options: list[QuizOption] = Field(default_factory=list)
    answer: QuizAnswer = "待补充参考答案"
    explanation: str = ""
    chapter_id: int | None = None
    chapter_label: str = ""
    is_teacher_priority: bool = False
    figure_urls: list[str] = Field(default_factory=list)
    source_page: int = 1


class HomeworkPreviewResponse(BaseModel):
    """导入草稿、页面预览及可选的自动入库批次。"""

    course_slug: CourseSlug
    source_mode: HomeworkSourceMode
    suggested_title: str
    draft_bucket: str = ""
    page_previews: list[dict] = Field(default_factory=list)
    questions: list[HomeworkDraftQuestion] = Field(default_factory=list)
    committed_set_id: int | None = None
    warnings: list[str] = Field(default_factory=list)


class HomeworkCommitRequest(BaseModel):
    """确认将一组校订后的作业题加入统一题库。"""

    title: NonemptyText
    source_mode: HomeworkSourceMode = "text_paste"
    source_label: str = ""
    assigned_date: str = ""
    notes: str = ""
    questions: list[HomeworkDraftQuestion] = Field(min_length=1)


class HomeworkTextParseRequest(BaseModel):
    """提交粘贴的题面和可选的独立答案区。"""

    title: str = ""
    raw_text: NonemptyText
    answer_text: str = ""
    default_teacher_priority: bool = False


class HomeworkQuickCaptureRequest(BaseModel):
    """将老师补充题录入已有批次或指定的速录批次。"""

    homework_set_id: int | None = Field(default=None, gt=0)
    set_title: str = ""
    question_type: QuestionType = "short"
    stem: str = ""
    options: list[QuizOption | NonemptyText] = Field(default_factory=list)
    answer: QuizAnswer = "待补充参考答案"
    explanation: str = ""
    chapter_id: int | None = Field(default=None, gt=0)
    is_teacher_priority: bool = True
    figure_urls: list[str] = Field(default_factory=list)


class HomeworkQuestionUpdateRequest(BaseModel):
    """仅修订请求中显式提供的题卡字段，章节可清空。"""

    model_config = ConfigDict(extra="forbid")
    stem: NonemptyText = ""
    answer: QuizAnswer = ""
    explanation: str = ""
    chapter_id: int | None = None
    is_teacher_priority: bool = False
    question_type: QuestionType = "short"


class HomeworkOcrImageResponse(BaseModel):
    """返回可入库的截图地址及 OCR 识别文字。"""

    image_url: str
    ocr_text: str
    bucket: str
    filename: str


class HomeworkSetSummary(BaseModel):
    """作业批次的来源、时间及当前题数。"""

    id: int
    course_slug: CourseSlug
    title: str
    source_mode: HomeworkSourceMode
    source_label: str
    assigned_date: str
    notes: str
    question_count: int = 0
    teacher_priority_count: int = 0
    created_at: str
    updated_at: str


class HomeworkSetDetail(HomeworkSetSummary):
    """包含完整题卡和复习状态的作业批次。"""

    questions: list[QuizQuestionItem] = Field(default_factory=list)


class ChapterHomeworkWeight(BaseModel):
    """章节内作业、老师重点和往年题的加权频次。"""

    chapter_id: int
    chapter_code: str
    chapter_title: str
    syllabus_status: SyllabusStatus
    homework_count: int = 0
    teacher_priority_count: int = 0
    past_exam_count: int = 0
    weighted_score: float = 0.0
    homework_heat: float = 0.0
    heat_label: str = ""
    subtopic_hits: dict[str, int] = Field(default_factory=dict)


class QuizSubmitRequest(BaseModel):
    """客观题提交作答，简答和计算题可仅提交一至四级自评。"""

    answer: QuizAnswer | None = None
    rating: ReviewRating | None = None


class QuizSubmitResult(BaseModel):
    """作答判定、参考答案、实际评级及下一次复习安排。"""

    question_id: int
    is_correct: bool
    correct_answer: QuizAnswer
    explanation: str
    rating: ReviewRating
    next_interval_days: float
    fsrs: FsrsState


class QuizSummary(BaseModel):
    """本课题量、已作答的不同题数及按全部作答计算的百分制正确率。"""

    course_slug: CourseSlug
    total_questions: int
    attempted_questions: int
    accuracy_rate: float
    wrongbook_count: int
    due_count: int


class CheatsheetExportRequest(BaseModel):
    """指定速记卡的学习模式、文件格式、栏数及附加板块。"""

    mode: StudyMode = "sprint"
    format: CheatsheetFormat = "markdown"
    include_wrongbook: bool = True
    columns: Literal[1, 2] = 1
    include_triple_hit: bool = True
    include_formulas: bool = True


class CheatsheetExportResponse(BaseModel):
    """速记卡正文及与同一份文件对应的本机路径和下载地址。"""

    course_slug: CourseSlug
    mode: StudyMode
    format: CheatsheetFormat
    file_path: str
    download_url: str
    content: str


class QuizDraftGradeResult(BaseModel):
    """手写草稿 OCR 识别、分步估分（支持 BYOM 与离线降级）及错题回流结果。"""

    question_id: int
    grading_mode: Literal["byom_llm", "offline_fallback"]
    used_llm: bool
    fallback_reason: str = ""
    draft_image_url: str = ""
    ocr_text: str = ""
    reference_answer: str = ""
    reference_points: list[str] = Field(default_factory=list)
    matched_keywords: list[str] = Field(default_factory=list)
    missing_keywords: list[str] = Field(default_factory=list)
    keyword_coverage: float = 0.0
    suggested_score: float = 0.0
    max_score: float = 10.0
    self_score: float | None = None
    recommended_rating: ReviewRating = 2
    step_feedback: list[str] = Field(default_factory=list)
    summary_comment: str = ""
    offline_grading_prompt: str = ""
    attempt_recorded: bool = False
    added_to_wrongbook: bool = False
    rating: ReviewRating | None = None
    next_interval_days: float | None = None
    fsrs: FsrsState | None = None

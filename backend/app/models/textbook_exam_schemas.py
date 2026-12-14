"""教材知识库和往年卷整编的数据模型。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from .quiz_homework_schemas import CourseSlug, NonemptyText, QuizOption


class TextbookClue(BaseModel):
    """可回到校内资料对应行或时间点的教材原话。"""

    source_file: str
    locator: str
    quote: str


class OfficialTocEntry(BaseModel):
    """官方目录中的章名、编号及从一开始计数的物理页。"""

    chapter_code: str = ""
    title: NonemptyText
    page_start: int = Field(default=1, ge=1)


class TextbookLockRequest(BaseModel):
    """锁定书目信息，携带记录编号时更新指定教材。"""

    model_config = ConfigDict(extra="forbid")
    textbook_id: int | None = Field(default=None, gt=0)
    title: NonemptyText
    authors: str = ""
    publisher: str = ""
    edition: str = ""
    isbn: str = ""
    official_toc: list[OfficialTocEntry] = Field(default_factory=list)


class MatchedTextbookChapter(BaseModel):
    """候选 PDF 标题与本校章节的对照结果。"""

    pdf_heading: str
    course_chapter: str
    status: str


class IsbnImageResult(BaseModel):
    """封底图读出的书号、校验位结果和可供人工核对的原文。"""

    isbn: str
    valid: bool
    raw_text: str


class PdfVerificationReport(BaseModel):
    """由书目信息与本校课堂指纹共同支持的版本判断。"""

    verification_status: Literal["verified", "drift_warning"]
    match_score: float = Field(ge=0, le=1)
    detected_isbn: str = ""
    detected_edition: str = ""
    matched_chapters: list[MatchedTextbookChapter] = Field(default_factory=list)
    drift_warnings: list[str] = Field(default_factory=list)


class ConverterBackendInfo(BaseModel):
    """转换后端的注册名称、本机可用性与用途。"""

    name: str
    available: bool
    description: str


class TextbookChapterSummary(BaseModel):
    """章节对应的物理页范围、考纲节点和可直读的文件路径。"""

    id: int
    textbook_id: int
    course_slug: CourseSlug
    chapter_index: int
    chapter_code: str = ""
    title: str
    page_start: int
    page_end: int
    matched_syllabus_chapter_id: int | None = None
    md_path: str
    excerpt: str


class TextbookChapterDetail(TextbookChapterSummary):
    """带逐页来源锚点的章节正文。"""

    content_md: str


class TextbookDetail(BaseModel):
    """课程中一部教材的锁定信息、验真证据与转换进度。"""

    id: int
    course_slug: CourseSlug
    title: str
    authors: str
    publisher: str
    edition: str
    isbn: str
    official_toc: list[OfficialTocEntry]
    source_pdf_path: str
    verification_status: Literal["verified", "drift_warning", "skeleton_only", "unverified"]
    match_score: float
    verification_report: dict
    index_md_path: str
    total_pages: int
    processed_pages: int
    chunk_size: int
    pipeline_backend: str
    status: str
    clues: list[TextbookClue]
    created_at: str
    updated_at: str
    chapters: list[TextbookChapterSummary]
    backends: list[ConverterBackendInfo]


class AcquisitionLink(BaseModel):
    """按当前教材书名或 ISBN 生成的检索入口。"""

    name: str
    url: str
    platform_url: str = ""
    keyword: str = ""
    hint: str = ""
    post_url: str = ""
    post_content_type: str = ""
    post_fields: dict = Field(default_factory=dict)


class TextbookAcquisitionGuide(BaseModel):
    """汇集本地文件、教参平台、收件箱、公开讲义及补页建库说明。"""

    course_slug: CourseSlug
    local_files: list[str]
    library_links: list[AcquisitionLink]
    inbox_path: str
    inbox_guide: str
    open_links: list[AcquisitionLink]
    skeleton_guide: str


class TextbookFileRequest(BaseModel):
    """从本机只读文件或分块保存的上传文件选择候选原件。"""

    model_config = ConfigDict(extra="forbid")
    file_path: NonemptyText
    textbook_id: int | None = Field(default=None, gt=0)


class TextbookIngestRequest(TextbookFileRequest):
    """指定本次分片转换的后端与页数预算。"""

    chunk_size: int = 12
    max_pages: int | None = Field(default=None, ge=1)
    backend: NonemptyText = "local_pymupdf_rapidocr"


class TextbookIngestResult(BaseModel):
    """已持久化的页数、实际使用的后端以及生成的章节目录。"""

    textbook_id: int
    total_pages: int
    processed_pages: int
    status: str
    index_md_path: str
    backend: str
    chunk_size: int = 12
    fallback_from: str | None = None
    chapters: list[TextbookChapterSummary] = Field(default_factory=list)


class TextbookSearchHit(BaseModel):
    """检索到的原页片段以及对应的本校章节。"""

    textbook_id: int
    chapter_index: int
    chapter_title: str
    page_range: str
    snippet: str
    matched_syllabus_chapter_id: int | None = None
    index_md_path: str = ""


PastExamQuestionType = Literal["single", "multi", "judge", "fill", "calc", "proof", "short_answer"]
_Coordinate = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
_Corner = tuple[_Coordinate, _Coordinate]


class PastExamPageProcessRequest(BaseModel):
    """按原图归一化坐标调整四角；省略的清洗选项沿用上次设置。"""

    model_config = ConfigDict(extra="forbid")
    corners: Annotated[list[_Corner], Field(min_length=4, max_length=4)] | None = None
    remove_red: bool = True
    remove_blue: bool = False
    bleach_strength: float = Field(default=0.85, ge=0, le=1, allow_inf_nan=False)
    auto_deskew: bool = True


class PastExamPageItem(BaseModel):
    """一页试卷的原图、清洗预览与可供切题的文本。"""

    id: int
    paper_id: int
    page_num: int
    original_image_path: str
    original_image_url: str
    cleaned_image_path: str
    cleaned_image_url: str
    width: int
    height: int
    corners: list[_Corner]
    options: dict
    native_text: str
    ocr_text: str
    ocr_blocks: list[dict]


class PastExamExtractRequest(BaseModel):
    """使用本地原生文本与 RapidOCR 提取试题。"""

    model_config = ConfigDict(extra="forbid")
    use_byom_vlm: Literal[False] = False


class PastExamQuestionUpdate(BaseModel):
    """仅应用显式提供的校订字段，空章节编号解除考点关联。"""

    model_config = ConfigDict(extra="forbid")
    stem: NonemptyText = ""
    answer_text: str = ""
    analysis_text: str = ""
    chapter_id: Annotated[int, Field(gt=0)] | None = None
    question_type: PastExamQuestionType = "calc"


class PastExamQuestionItem(BaseModel):
    """保留原卷编号、来源页、配图、考点及关联题卡的试题。"""

    id: int
    paper_id: int
    course_slug: CourseSlug
    order_index: int
    section_title: str
    question_no: str
    question_type: PastExamQuestionType
    stem: str
    options: list[QuizOption]
    answer_text: str
    analysis_text: str
    chapter_id: int | None
    chapter_label: str
    figure_paths: list[str]
    figure_urls: list[str]
    source_page: int
    sent_to_quiz_id: int | None


class PastExamPaperSummary(BaseModel):
    """课程试卷列表中展示的元数据、题型统计与已生成的印刷卷。"""

    id: int
    course_slug: CourseSlug
    title: str
    exam_year: str
    semester: str
    source_label: str
    input_format: str
    question_types: list[PastExamQuestionType]
    page_count: int
    question_count: int
    track1_pdf_path: str
    track1_pdf_url: str
    track2_clean_pdf_path: str
    track2_clean_pdf_url: str
    track2_solution_pdf_path: str
    track2_solution_pdf_url: str
    status: str
    created_at: str
    updated_at: str


class PastExamPaperDetail(PastExamPaperSummary):
    """可继续校正页面、编辑试题的完整试卷快照。"""

    pages: list[PastExamPageItem]
    questions: list[PastExamQuestionItem]


class PastExamSendRequest(BaseModel):
    """选择送入题库的题目，空值表示整卷。"""

    model_config = ConfigDict(extra="forbid")
    question_ids: list[Annotated[int, Field(gt=0)]] | None = None
    to_wrongbook: bool = False


class PastExamSendResult(BaseModel):
    """本次新增题卡数与已经关联的题卡数。"""

    added_count: int
    skipped_count: int


class Track1PdfResponse(BaseModel):
    """扫描印刷卷的存储位置、下载地址和页数。"""

    paper_id: int
    pdf_path: str
    download_url: str
    page_count: int


class Track2PdfResponse(BaseModel):
    """刷题卷、考点解析卷的下载地址与本次排印的题量。"""

    paper_id: int
    clean_pdf_path: str
    clean_pdf_url: str
    solution_pdf_path: str
    solution_pdf_url: str
    question_count: int


class PastExamDetectRequest(BaseModel):
    """按页检测往年卷题号边界与裁切框的可选参数。"""

    model_config = ConfigDict(extra="forbid")
    use_cleaned: bool = True


class PastExamDetectPageInfo(BaseModel):
    """待切图试卷单页的预览图、尺寸与裁切基准来源。"""

    page_num: int = Field(ge=1)
    image_url: str
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    source_kind: Literal["original", "cleaned"]


class PastExamDetectedBlock(BaseModel):
    """自动检测出的单道试题归一化裁切框、题面摘要与入库去重状态。"""

    block_id: str
    page_num: int = Field(ge=1)
    section_title: str = ""
    question_no: str = ""
    question_type: PastExamQuestionType = "calc"
    bbox: Annotated[list[_Coordinate], Field(min_length=4, max_length=4)]
    stem: str = ""
    options: list[QuizOption] = Field(default_factory=list)
    answer_text: str = ""
    analysis_text: str = ""
    chapter_id: int | None = None
    chapter_label: str = ""
    selected: bool = True
    already_in_quiz: bool = False
    existing_quiz_id: int | None = None


class PastExamDetectResponse(BaseModel):
    """试卷题号边界预览结果，供前端勾选与微调后批量切图入库。"""

    paper_id: int
    paper_title: str
    page_count: int
    pages: list[PastExamDetectPageInfo] = Field(default_factory=list)
    blocks: list[PastExamDetectedBlock] = Field(default_factory=list)


class PastExamSplitBlockInput(BaseModel):
    """前端确认或微调后的单个待切题裁切框与元数据。"""

    model_config = ConfigDict(extra="forbid")
    page_num: int = Field(ge=1)
    question_no: str = ""
    section_title: str = ""
    question_type: PastExamQuestionType = "calc"
    bbox: Annotated[list[_Coordinate], Field(min_length=4, max_length=4)]
    stem: str = ""
    options: list[QuizOption] = Field(default_factory=list)
    answer_text: str = ""
    analysis_text: str = ""
    chapter_id: Annotated[int, Field(gt=0)] | None = None
    selected: bool = True


class PastExamSplitToQuizRequest(BaseModel):
    """批量切图入库请求；blocks 为空时自动先按默认检测切分整卷。"""

    model_config = ConfigDict(extra="forbid")
    blocks: list[PastExamSplitBlockInput] | None = None
    to_wrongbook: bool = False
    overwrite_crops: bool = False
    use_cleaned: bool = True


class PastExamSplitQuestionResult(BaseModel):
    """单道切图入库试题的关联编号、高清切图地址与幂等状态。"""

    past_exam_question_id: int
    quiz_question_id: int
    page_num: int
    question_no: str
    crop_image_url: str
    status: Literal["added", "skipped"]


class PastExamSplitToQuizResult(BaseModel):
    """批量切图入库的汇总统计与逐题结果。"""

    paper_id: int
    added_count: int
    skipped_count: int
    total_selected: int
    items: list[PastExamSplitQuestionResult] = Field(default_factory=list)

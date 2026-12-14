/** 后端课程、考纲和学习视图的公共契约，保留数据库中的字段名与枚举。 */
export type StudyMode = 'sprint' | 'deep'
export type Theme = 'light' | 'eyecare' | 'dark'
export type ViewId =
  | 'overview'
  | 'timeline'
  | 'kb-reader'
  | 'homework'
  | 'past-exams'
  | 'textbook'
  | 'quiz'
  | 'bili'
  | 'syllabus'
  | 'context'
export type CourseType = 'exam_sprint' | 'report_non_exam' | 'deep_study'
export type SyllabusStatus = 'core' | 'low_freq' | 'excluded'
export type MasteryStatus = 'not_started' | 'in_progress' | 'mastered'

interface CourseFields {
  name: string
  short_name: string
  textbook: string
  teacher: string
  exam_date: string
  exam_format: string
  calculator_policy: string
  grading: string
  status: string
  course_type: CourseType
  semester: string
  is_archived: boolean
}
export type CourseUpdateRequest = Partial<CourseFields>
export interface CourseCreateRequest extends CourseUpdateRequest {
  slug: string
  name: string
}
export interface CourseSummary extends CourseFields {
  slug: string
  chapter_count: number
  source_count: number
  evidence_count: number
  created_at: string
  updated_at: string
}

export interface EvidenceItem {
  id: number | null
  chapter_id: number | null
  source_file: string
  source_type: string
  locator: string
  quote: string
}

export interface ChapterNode {
  id: number
  chapter_code: string
  title: string
  syllabus_status: SyllabusStatus
  importance: number
  sort_order: number
  estimated_hours: number
  mastery_status: MasteryStatus
  notes: string
  exclusion_reason: string
  key_points: string[]
  question_patterns: string[]
  deep_prerequisites: string[]
  deep_derivations: string[]
  deep_extensions: string[]
  evidence_items: EvidenceItem[]
  study_note: string
}

export type ChapterUpdateRequest = Partial<Omit<ChapterNode, 'id' | 'chapter_code' | 'evidence_items' | 'study_note'>>
type EvidenceInput = Pick<EvidenceItem, 'source_file' | 'source_type' | 'locator' | 'quote'> &
  Partial<Pick<EvidenceItem, 'id' | 'chapter_id'>>
export interface OfflineProfilePatchRequest {
  course?: CourseUpdateRequest
  chapters?: (ChapterUpdateRequest & { chapter_code: string; evidence_items?: EvidenceInput[] })[]
  evidence_items?: EvidenceInput[]
}

export interface TimestampNote { time_sec: number; time_label: string; text: string }
/** 映射视频在学习路线中的用途。 */
export type BiliVideoRole = 'primary' | 'gap_filler' | 'drill_backup'

/** 切片时间边界的证据来源。 */
export type BiliSegmentSource = 'subtitle' | 'videoshot_ocr' | 'desc_comment' | 'manual' | 'ai'

/** 优先选取或屏蔽指定的 UP 主。 */
export type BiliUpPreferenceKind = 'preferred' | 'blocked'

/** 课程考纲对分集或切片的观看判定。 */
export type BiliPartVerdict = 'must_watch' | 'optional' | 'skip'

/** 全局或单门课程的 UP 主偏好。 */
export interface BiliUpPreferenceCreateRequest {
  scope?: string
  up_name: string
  uid?: string
  kind?: BiliUpPreferenceKind
  priority?: number
  note?: string
}

/** 已保存的 UP 主记录。 */
export interface BiliUpPreferenceItem {
  scope: string
  up_name: string
  uid: string
  kind: BiliUpPreferenceKind
  priority: number
  note: string
  id: number
  created_at: string
}

/** 课程视频中需留意的内容及证据。 */
export interface BiliWarningItem {
  tag: string
  severity: 'high' | 'medium' | 'low'
  snippet: string
  source: string
}

/** 考纲核心章的覆盖数与待补章节。 */
export interface BiliCoverageReport {
  covered_core: number
  total_core: number
  covered_chapter_ids: number[]
  missing_chapters: Record<string, unknown>[]
}

/** 分集关键帧的位置、预览及本地识别文字。 */
export interface BiliKeyframePreview {
  page: number
  time_sec: number
  time_label: string
  image_url: string
  ocr_text: string
}

/** 分集内已经检出的考点与缺口对应的补课资源。 */
export interface BiliSubtopicGap {
  chapter_id: number | null
  chapter_title: string
  page: number
  missing_points: string[]
  hit_points: string[]
  suggested_fillers: Record<string, unknown>[]
}

/** 手工创建一个定位到秒的分集切片。 */
export interface BiliSegmentCreateRequest {
  page?: number
  start_sec?: number
  end_sec?: number
  chapter_id?: number | null
  topic_label?: string
  priority_score?: number
  part_verdict?: BiliPartVerdict
  watched?: boolean
}

/** 局部修改切片，显式传入空章节可解除关联。 */
export interface BiliSegmentUpdateRequest {
  start_sec?: number | null
  end_sec?: number | null
  chapter_id?: number | null
  topic_label?: string | null
  priority_score?: number | null
  part_verdict?: BiliPartVerdict | null
  watched?: boolean | null
}

/** 可播放的切片、内容证据和打卡状态。 */
export interface BiliSegmentItem {
  page: number
  start_sec: number
  end_sec: number
  chapter_id: number | null
  topic_label: string
  priority_score: number
  part_verdict: BiliPartVerdict
  watched: boolean
  id: number
  video_id: number
  course_slug: string
  bvid: string
  matched_chapter_title: string
  source: BiliSegmentSource
  jump_url: string
  watched_at: string
  evidence_text: string
  keyframe_url: string
}

/** 分集对应的校内章节、剪枝判断及观看进度。 */
export interface BiliPartMapping {
  page: number
  title: string
  duration: number
  chapter_id: number | null
  part_verdict: 'must_watch' | 'optional' | 'skip'
  reason: string
  bvid: string
  matched_chapter_title: string
  match_score: number
  watched: boolean
  watched_at: string
  timestamp_notes: TimestampNote[]
  jump_url: string
  cid: number
  manual_override: boolean
  subtopic_hits: string[]
  subtopic_missing: string[]
}

/** 课程视频的来源、剪枝时长与逐集统计。 */
export interface BiliVideoMapping {
  bvid: string
  title: string
  duration: number
  parts: BiliPartMapping[]
  author: string
  play_count: number
  mode_tag: StudyMode
  source_origin: string
  recommendation_reason: string
  effective_duration: number
  optional_duration: number
  saved_duration: number
  must_watch_count: number
  optional_count: number
  skip_count: number
  watched_count: number
  url: string
  fetched_at: string
  like_count: number
  coin_count: number
  favorite_count: number
  quality_score: number
  style_tags: string[]
  textbook_match_note: string
  warnings: BiliWarningItem[]
  role: BiliVideoRole
  is_preferred_up: boolean
  coverage: BiliCoverageReport
  description: string
  ai_summary: string
  deep_verified: boolean
  deep_verified_at: string
  subtopic_gaps: BiliSubtopicGap[]
  keyframes: BiliKeyframePreview[]
  segments: BiliSegmentItem[]
}

export interface CourseSourceItem {
  id: number
  source_file: string
  source_type: string
  size_bytes: number
  mtime_ns: number
  metadata: Record<string, unknown>
}
export interface CourseProfile extends CourseSummary {
  chapters: ChapterNode[]
  evidence_items: EvidenceItem[]
  course_sources: CourseSourceItem[]
  bili_videos: BiliVideoMapping[]
  bili_match_rules?: BiliMatchRules
}

export interface KbJumpTarget {
  courseSlug: string
  docId: string
  page?: number | null
}

export interface WorkspaceProps {
  course: CourseProfile
  mode: StudyMode
  onRefresh: () => Promise<void>
  pendingKbTarget?: KbJumpTarget | null
  onConsumeKbTarget?: () => void
}

export interface SprintTaskItem {
  id: number | null
  course_slug: string
  day_index: number
  target_date: string
  title: string
  focus_chapters: string[]
  action_items: string[]
  estimated_minutes: number
  completed: boolean
  completed_at: string
}

export interface HighFreqPattern {
  chapter_id: number
  chapter_title: string
  pattern: string
  mastery_status: MasteryStatus
  evidence_count: number
}
export interface ModeMetrics {
  saved_hours: number
  completion_rate: number
  visible_count: number
  pruned_count: number
  completed_tasks: number
  total_tasks: number
}
/** 章节内可跳转的学习项，所有时长均以秒计。 */
export interface SprintVideoItem {
  item_type: 'part' | 'segment'
  item_id: number
  bvid: string
  video_title: string
  author: string
  role: BiliVideoRole
  page: number
  start_sec: number
  end_sec: number
  title: string
  part_verdict: BiliPartVerdict
  source: string
  priority_score: number
  raw_seconds: number
  speed_seconds: number
  jump_url: string
  watched: boolean
  keyframe_url: string
  is_budget_selected: boolean
  value_density: number
}

/** 一个应考章节的观看进度、动笔题目与急救选择。 */
export interface SprintPartCard {
  part_index: number
  chapter_id: number
  chapter_code: string
  title: string
  syllabus_status: SyllabusStatus
  importance: number
  mastery_status: MasteryStatus
  passed: boolean
  key_points: string[]
  question_patterns: string[]
  homework_count: number
  teacher_priority_count: number
  past_exam_count: number
  homework_heat: number
  heat_label: string
  priority_weight: number
  raw_video_seconds: number
  speed_video_seconds: number
  remaining_video_raw_seconds: number
  remaining_video_speed_seconds: number
  estimated_practice_seconds: number
  total_speed_seconds: number
  must_watch_items: SprintVideoItem[]
  optional_items: SprintVideoItem[]
  drill_backup_items: SprintVideoItem[]
  homework_questions: QuizQuestionItem[]
  past_exam_questions: QuizQuestionItem[]
  has_video_coverage: boolean
  budget_included: boolean
  budget_question_ids: number[]
}

/** 汇总必看项、未通关负荷与本轮急救配额。 */
export interface SprintSummary {
  completed_parts: number
  total_parts: number
  watched_video_items: number
  total_video_items: number
  total_raw_seconds: number
  total_speed_seconds: number
  remaining_raw_seconds: number
  remaining_speed_seconds: number
  remaining_video_speed_seconds: number
  remaining_practice_seconds: number
  playback_speed: number
  budget_minutes: number | null
  budget_active: boolean
  budget_video_seconds: number
  budget_practice_seconds: number
  budget_practice_ratio: number
  budget_selected_video_count: number
  budget_selected_question_count: number
  budget_note: string
}

/** 设置或撤销当前章节的通关状态。 */
export interface SprintPartProgressRequest {
  passed: boolean
}

/** 本课程后续速通计划使用的播放倍速。 */
export interface SprintSpeedUpdateRequest {
  speed: number
}

/** 学习模式的课程范围、安排与速通进度。 */
export interface StudyModeView {
  course_slug: string
  mode: StudyMode
  days_remaining: number | null
  is_past_exam: boolean
  visible_chapters: ChapterNode[]
  pruned_chapters: ChapterNode[]
  high_freq_patterns: HighFreqPattern[]
  daily_plan: SprintTaskItem[]
  metrics: ModeMetrics
  playback_speed: number
  sprint_summary: SprintSummary
  sprint_parts: SprintPartCard[]
}

export interface ReadonlySourceInfo { path: string; exists: boolean }
export interface ReadonlySources { replay_root: ReadonlySourceInfo; quiz_root: ReadonlySourceInfo }
export interface HealthResponse {
  status: 'ok'
  course_count: number
  readonly_sources: ReadonlySources
  byom_configured: boolean
}
export type Health = HealthResponse

// 以下请求中带默认值的字段可省略，响应类型反映 Pydantic 实际序列化的完整对象。
export interface CaptureGuideStep { step: number; title: string; command_or_hint: string; detail: string }
export interface CaptureGuide {
  title: string
  readonly_replay_root: string
  steps: CaptureGuideStep[]
  sync_tip: string
}
export interface SeedCoursesResult { seeded_slugs: string[]; course_count: number }
export interface SprintTaskUpdateRequest { completed: boolean }
export interface ScanDirectoryRequest { target_dirs: string[]; manifest_path?: string | null; incremental?: boolean }
export interface ScanDirectoryResult {
  course_slug: string
  scanned_files: number
  skipped_files: number
  evidence_added: number
  errors: string[]
}
export interface OfflineBuildPromptResponse { course_slug: string; prompt: string }

interface ByomEndpoint {
  provider: 'none' | 'openai_compatible' | 'gemini' | 'ollama'
  base_url: string
  model: string
  timeout_seconds: number
}
export interface ByomSettingsPublic extends ByomEndpoint { has_api_key: boolean; api_key_hint: string; credential_notice: string }
export interface ByomSettingsUpdateRequest extends Partial<ByomEndpoint> {
  api_key?: string | null
  clear_api_key?: boolean
}
export interface ContextPackRequest { mode?: StudyMode; chapter_ids?: number[]; pain_point?: string }
export interface ContextPackResponse {
  course_slug: string
  mode: StudyMode
  content: string
  file_path: string
  agent_paths: string[]
  created_at: string
}
export interface ContextPackHistoryItem {
  id: number
  course_slug: string
  mode: StudyMode
  target: string
  file_path: string
  created_at: string
  preview: string
}

export interface BiliQueriesResponse { course_slug: string; mode: StudyMode; queries: string[] }
/** 按给定查询或课程推荐词检索指定数量的视频。 */
export interface BiliSearchRequest {
  mode?: StudyMode
  query?: string | null
  max_results?: number
  include_preferred_ups?: boolean
  enrich_l1?: boolean
}
/** 从搜索结果中提取的公开视频信息。 */
export interface BiliSearchCandidate {
  bvid: string
  title: string
  author: string
  play_count: number
  duration_seconds: number
  url: string
  like_count: number
  coin_count: number
  favorite_count: number
  favorite_rate: number
  coin_rate: number
  like_rate: number
  quality_score: number
  style_tags: string[]
  textbook_match_note: string
  warnings: BiliWarningItem[]
  role_hint: BiliVideoRole
  is_preferred_up: boolean
  has_timestamp_toc: boolean
  toc_count: number
  source_channel: string
}
export interface BiliSearchResponse extends BiliQueriesResponse { candidates: BiliSearchCandidate[] }
export interface BiliMapRequest {
  bvid: string
  mode?: StudyMode
  source_origin?: string
  recommendation_reason?: string
}
/** 分别更新打卡与笔记，省略字段保留已有值。 */
export interface BiliPartProgressRequest {
  watched?: boolean | null
  timestamp_notes?: TimestampNote[] | null
  part_verdict?: BiliPartVerdict | null
  chapter_id?: number | null
}
/** 微调已映射视频的角色与推荐说明。 */
export interface BiliVideoUpdateRequest {
  role?: BiliVideoRole | null
  mode_tag?: StudyMode | null
  recommendation_reason?: string | null
}

/** 选择验真分集、证据通道与每集关键帧预算。 */
export interface BiliDeepVerifyRequest {
  pages?: number[] | null
  use_subtitle?: boolean
  use_videoshot?: boolean
  use_byom_vlm?: boolean
  max_frames_per_page?: number
}

/** 本次验真采集到的切片、缺口和降级提示。 */
export interface BiliDeepVerifyResult {
  bvid: string
  video: BiliVideoMapping
  subtitle_segments: number
  ocr_segments: number
  desc_segments: number
  keyframes_saved: number
  subtopic_gaps: BiliSubtopicGap[]
  warnings: string[]
}

/** 设置拼课的学习模式与 UP 主偏好。 */
export interface BiliAutoComposeRequest {
  mode?: StudyMode
  prefer_up?: boolean
}

/** 根据核心章缺口拼接的主课、补充课及有效耗时。 */
export interface BiliAutoComposePlan {
  course_slug: string
  mode: StudyMode
  primary_video: BiliVideoMapping | null
  gap_fillers: BiliVideoMapping[]
  drill_backups: BiliVideoMapping[]
  selected_items: Record<string, unknown>[]
  covered_core: number
  total_core: number
  coverage_rate: number
  total_effective_seconds: number
  missing_chapters: Record<string, unknown>[]
}

/** 选择精筛模式及是否使用已配置的模型。 */
export interface BiliAiRefinePromptRequest {
  mode?: StudyMode
  run_online?: boolean
}

/** 供复制的提示词及本轮应用结果。 */
export interface BiliAiRefinePromptResponse {
  course_slug: string
  mode: StudyMode
  prompt: string
  used_llm: boolean
  applied: boolean
  message: string
  updated_videos: number
  updated_segments: number
}

/** 按视频、分集和切片分别提交精筛结果。 */
export interface BiliAiRefineApplyRequest {
  videos?: Record<string, unknown>[]
  parts?: Record<string, unknown>[]
  segments?: Record<string, unknown>[]
}

export interface BiliImportRequest { md_path?: string | null }
export interface BiliImportResult { imported_count: number; videos: BiliVideoMapping[] }

/** 同一考点的课程主题词与常见讲课同义词。 */
export interface BiliTopicGroupRule {
  topic: string
  synonyms: string[]
  chapter_hint?: string
}

/** 超纲排雷边界：可锚定排除章节，或留空锚点作全课通用超纲排除词。 */
export interface BiliExclusionBoundaryRule {
  anchors: string[]
  variants: string[]
  reason?: string
}

/** 跨章消歧与加权规则：满足章节与标题条件时调整匹配分。 */
export interface BiliChapterBoostRule {
  chapter_include: string[]
  chapter_exclude: string[]
  title_any: string[]
  title_exclude: string[]
  bonus: number
}

/** 课程级 B 站分 P 匹配词典、跨章加权与超纲排雷规则。 */
export interface BiliMatchRules {
  topic_groups: BiliTopicGroupRule[]
  exclusion_boundaries: BiliExclusionBoundaryRule[]
  chapter_boosts: BiliChapterBoostRule[]
  noise_terms: string[]
  use_builtin_defaults: boolean
  is_customized: boolean
  preset_id: string
  updated_at: string
}

/** 保存课程级匹配规则请求，支持保存后立即重算已有分 P。 */
export interface BiliMatchRulesUpdateRequest {
  topic_groups?: BiliTopicGroupRule[]
  exclusion_boundaries?: BiliExclusionBoundaryRule[]
  chapter_boosts?: BiliChapterBoostRule[]
  noise_terms?: string[]
  use_builtin_defaults?: boolean
  rescore_videos?: boolean
  reset_to_default?: boolean
}

/** 保存规则后的生效结果及分 P 重算统计。 */
export interface BiliMatchRulesSaveResponse {
  course_slug: string
  rules: BiliMatchRules
  rescored_videos: number
  rescored_parts: number
  preserved_manual_parts: number
}

/** 离线从本课资料提取推荐词条的请求参数。 */
export interface BiliMatchRulesSuggestRequest {
  max_topic_groups?: number
  max_exclusion_rules?: number
}

/** 离线提取的推荐主题词与超纲边界词。 */
export interface BiliMatchRulesSuggestResponse {
  course_slug: string
  topic_groups: BiliTopicGroupRule[]
  exclusion_boundaries: BiliExclusionBoundaryRule[]
  noise_terms: string[]
  sources_scanned: Record<string, number>
  summary: string
}

/** 作业题导入和速录的来源方式。 */
export type HomeworkSourceMode = 'photo_scan' | 'doc_upload' | 'text_paste' | 'quick_capture' | 'chaoxing'
/** 题库按题目来源筛选时允许的选项。 */
export type QuizSourceFilter = 'all' | 'homework' | 'past_exam' | 'chaoxing' | 'custom'
export type QuizMode = 'all' | 'due' | 'wrongbook'
export type QuestionType = 'single' | 'multi' | 'judge' | 'blank' | 'short' | 'calculation' | 'calc'
export type ReviewRating = 1 | 2 | 3 | 4
export type QuizAnswer = string | string[] | boolean
export type CheatsheetFormat = 'markdown' | 'html'
export interface ChaoxingBankInfo {
  bank_key: string
  course: string
  course_title: string
  question_count: number
  section_count: number
}
export interface ChaoxingImportRequest { bank_key: string; limit?: number | null }
export interface ChaoxingImportResult { course_slug: string; bank_key: string; imported: number; skipped: number }
export interface QuizOption { key: string; text: string }
export interface QuizQuestionCreateRequest {
  question_type: QuestionType
  stem: string
  options?: (QuizOption | string)[]
  answer: QuizAnswer
  explanation?: string
  chapter_id?: number | null
  section_label?: string
  is_teacher_priority?: boolean
  source_origin?: 'custom' | 'ppt_example'
}
export interface FsrsState {
  stability: number
  difficulty: number
  reps: number
  lapses: number
  state: 'new' | 'review' | 'relearning'
  due_at: string
  last_reviewed_at: string
  in_wrongbook: boolean
}
/** 带有章节、来源和复习状态的完整题卡。 */
export interface QuizQuestionItem {
  id: number
  course_slug: string
  chapter_id: number | null
  question_type: QuestionType
  stem: string
  options: QuizOption[]
  answer: QuizAnswer
  explanation: string
  source_origin: string
  source_file: string
  external_qid: string
  section_label: string
  fsrs: FsrsState
  homework_set_id: number | null
  homework_set_title: string
  is_teacher_priority: boolean
  is_starred: boolean
  figure_urls: string[]
}
/** 识别后可校订的题面、参考答案、章节和配图。 */
export interface HomeworkDraftQuestion {
  order_index: number
  question_no: string
  question_type: QuestionType
  stem: string
  options: QuizOption[]
  answer: QuizAnswer
  explanation: string
  chapter_id: number | null
  chapter_label: string
  is_teacher_priority: boolean
  figure_urls: string[]
  source_page: number
}

/** 导入草稿、页面预览及可选的自动入库批次。 */
export interface HomeworkPreviewResponse {
  course_slug: string
  source_mode: HomeworkSourceMode
  suggested_title: string
  draft_bucket: string
  page_previews: Record<string, unknown>[]
  questions: HomeworkDraftQuestion[]
  committed_set_id: number | null
  warnings: string[]
}

/** 确认将一组校订后的作业题加入统一题库。 */
export interface HomeworkCommitRequest {
  title: string
  source_mode?: HomeworkSourceMode
  source_label?: string
  assigned_date?: string
  notes?: string
  questions: (Pick<HomeworkDraftQuestion, 'stem'> & Partial<Omit<HomeworkDraftQuestion, 'stem'>>)[]
}

/** 提交粘贴的题面和可选的独立答案区。 */
export interface HomeworkTextParseRequest {
  title?: string
  raw_text: string
  answer_text?: string
  default_teacher_priority?: boolean
}

/** 将老师补充题录入已有批次或指定的速录批次。 */
export interface HomeworkQuickCaptureRequest {
  homework_set_id?: number | null
  set_title?: string
  question_type?: QuestionType
  stem?: string
  options?: (QuizOption | string)[]
  answer?: QuizAnswer
  explanation?: string
  chapter_id?: number | null
  is_teacher_priority?: boolean
  figure_urls?: string[]
}

/** 仅修订请求中显式提供的题卡字段，章节可清空。 */
export interface HomeworkQuestionUpdateRequest {
  stem?: string
  answer?: QuizAnswer
  explanation?: string
  chapter_id?: number | null
  is_teacher_priority?: boolean
  question_type?: QuestionType
}

/** 返回可入库的截图地址及 OCR 识别文字。 */
export interface HomeworkOcrImageResponse {
  image_url: string
  ocr_text: string
  bucket: string
  filename: string
}

/** 作业批次的来源、时间及当前题数。 */
export interface HomeworkSetSummary {
  id: number
  course_slug: string
  title: string
  source_mode: HomeworkSourceMode
  source_label: string
  assigned_date: string
  notes: string
  question_count: number
  teacher_priority_count: number
  created_at: string
  updated_at: string
}

/** 包含完整题卡和复习状态的作业批次。 */
export interface HomeworkSetDetail extends HomeworkSetSummary {
  questions: QuizQuestionItem[]
}

/** 章节内作业、老师重点和往年题的加权频次。 */
export interface ChapterHomeworkWeight {
  chapter_id: number
  chapter_code: string
  chapter_title: string
  syllabus_status: SyllabusStatus
  homework_count: number
  teacher_priority_count: number
  past_exam_count: number
  weighted_score: number
  homework_heat: number
  heat_label: string
  subtopic_hits: Record<string, number>
}

export interface QuizSubmitRequest { answer?: QuizAnswer | null; rating?: ReviewRating | null }
export interface QuizSubmitResult {
  question_id: number
  is_correct: boolean
  correct_answer: QuizAnswer
  explanation: string
  rating: ReviewRating
  next_interval_days: number
  fsrs: FsrsState
}
export interface QuizSummary {
  course_slug: string
  total_questions: number
  attempted_questions: number
  accuracy_rate: number
  wrongbook_count: number
  due_count: number
}
export interface CheatsheetExportRequest {
  mode?: StudyMode
  format?: CheatsheetFormat
  include_wrongbook?: boolean
  columns?: 1 | 2
  include_triple_hit?: boolean
  include_formulas?: boolean
}
export interface CheatsheetExportResponse {
  course_slug: string
  mode: StudyMode
  format: CheatsheetFormat
  file_path: string
  download_url: string
  content: string
}

// 教材版本、原件验真、分片入库与逐页检索。
export interface TextbookClue { source_file: string; locator: string; quote: string }
export interface OfficialTocEntry { chapter_code: string; title: string; page_start: number }
export interface TextbookLockRequest {
  textbook_id?: number | null
  title: string
  authors?: string
  publisher?: string
  edition?: string
  isbn?: string
  official_toc?: (Pick<OfficialTocEntry, 'title'> & Partial<Omit<OfficialTocEntry, 'title'>>)[]
}
export interface MatchedTextbookChapter { pdf_heading: string; course_chapter: string; status: string }
export interface IsbnImageResult { isbn: string; valid: boolean; raw_text: string }
export interface PdfVerificationReport {
  verification_status: 'verified' | 'drift_warning'
  match_score: number
  detected_isbn: string
  detected_edition: string
  matched_chapters: MatchedTextbookChapter[]
  drift_warnings: string[]
}
export interface ConverterBackendInfo { name: string; available: boolean; description: string }
export interface TextbookChapterSummary {
  id: number
  textbook_id: number
  course_slug: string
  chapter_index: number
  chapter_code: string
  title: string
  page_start: number
  page_end: number
  matched_syllabus_chapter_id: number | null
  md_path: string
  excerpt: string
}
export interface TextbookChapterDetail extends TextbookChapterSummary { content_md: string }
export interface TextbookDetail {
  id: number
  course_slug: string
  title: string
  authors: string
  publisher: string
  edition: string
  isbn: string
  official_toc: OfficialTocEntry[]
  source_pdf_path: string
  verification_status: PdfVerificationReport['verification_status'] | 'skeleton_only' | 'unverified'
  match_score: number
  verification_report: Record<string, unknown>
  index_md_path: string
  total_pages: number
  processed_pages: number
  chunk_size: number
  pipeline_backend: string
  status: string
  clues: TextbookClue[]
  created_at: string
  updated_at: string
  chapters: TextbookChapterSummary[]
  backends: ConverterBackendInfo[]
}
export interface AcquisitionLink {
  name: string
  url: string
  platform_url: string
  keyword: string
  hint: string
  post_url: string
  post_content_type: string
  post_fields: Record<string, unknown>
}
export interface TextbookAcquisitionGuide {
  course_slug: string
  local_files: string[]
  library_links: AcquisitionLink[]
  inbox_path: string
  inbox_guide: string
  open_links: AcquisitionLink[]
  skeleton_guide: string
}
export interface TextbookFileRequest { file_path: string; textbook_id?: number | null }
export interface TextbookIngestRequest extends TextbookFileRequest {
  chunk_size?: number
  max_pages?: number | null
  backend?: string
}
export interface TextbookIngestResult {
  textbook_id: number
  total_pages: number
  processed_pages: number
  status: string
  index_md_path: string
  backend: string
  chunk_size: number
  fallback_from: string | null
  chapters: TextbookChapterSummary[]
}
export interface TextbookSearchHit {
  textbook_id: number
  chapter_index: number
  chapter_title: string
  page_range: string
  snippet: string
  matched_syllabus_chapter_id: number | null
  index_md_path: string
}

// 往年卷题型保留原卷分类，送题接口负责转换为题库题型。
export type PastExamQuestionType = 'single' | 'multi' | 'judge' | 'fill' | 'calc' | 'proof' | 'short_answer'
export type ExamCorner = [number, number]
export interface PastExamPageProcessRequest {
  corners?: [ExamCorner, ExamCorner, ExamCorner, ExamCorner] | null
  remove_red?: boolean
  remove_blue?: boolean
  bleach_strength?: number
  auto_deskew?: boolean
}
export interface PastExamPageItem {
  id: number
  paper_id: number
  page_num: number
  original_image_path: string
  original_image_url: string
  cleaned_image_path: string
  cleaned_image_url: string
  width: number
  height: number
  corners: ExamCorner[]
  options: Record<string, unknown>
  native_text: string
  ocr_text: string
  ocr_blocks: Record<string, unknown>[]
}
export interface PastExamExtractRequest { use_byom_vlm?: false }
export interface PastExamQuestionUpdate {
  stem?: string
  answer_text?: string
  analysis_text?: string
  chapter_id?: number | null
  question_type?: PastExamQuestionType
}
export interface PastExamQuestionItem {
  id: number
  paper_id: number
  course_slug: string
  order_index: number
  section_title: string
  question_no: string
  question_type: PastExamQuestionType
  stem: string
  options: QuizOption[]
  answer_text: string
  analysis_text: string
  chapter_id: number | null
  chapter_label: string
  figure_paths: string[]
  figure_urls: string[]
  source_page: number
  sent_to_quiz_id: number | null
}
export interface PastExamPaperSummary {
  id: number
  course_slug: string
  title: string
  exam_year: string
  semester: string
  source_label: string
  input_format: string
  question_types: PastExamQuestionType[]
  page_count: number
  question_count: number
  track1_pdf_path: string
  track1_pdf_url: string
  track2_clean_pdf_path: string
  track2_clean_pdf_url: string
  track2_solution_pdf_path: string
  track2_solution_pdf_url: string
  status: string
  created_at: string
  updated_at: string
}
export interface PastExamPaperDetail extends PastExamPaperSummary { pages: PastExamPageItem[]; questions: PastExamQuestionItem[] }
export interface PastExamSendRequest { question_ids?: number[] | null; to_wrongbook?: boolean }
export interface PastExamSendResult { added_count: number; skipped_count: number }
export interface Track1PdfResponse { paper_id: number; pdf_path: string; download_url: string; page_count: number }
export interface Track2PdfResponse {
  paper_id: number
  clean_pdf_path: string
  clean_pdf_url: string
  solution_pdf_path: string
  solution_pdf_url: string
  question_count: number
}

export type BackgroundJobStatus = 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'INTERRUPTED' | 'CANCELLED'

/** SQLite 后台任务队列与 SSE 进度流返回的任务记录。 */
export interface BackgroundJobItem {
  id: string
  course_slug: string
  job_type: string
  title: string
  status: BackgroundJobStatus
  progress_current: number
  progress_total: number
  message: string
  error_text: string
  result?: Record<string, unknown>
  created_at: string
  updated_at: string
}

// B-2：水课红线雷达、全局时间轴、三源命中、定时模考与统一知识库阅览室。
export type RedlineCategory = 'attendance' | 'format_limit' | 'assessment' | 'deadline_rule'
export type DeadlineKind = 'exam' | 'assignment' | 'report' | 'notice'

export interface CourseRedlineItem {
  id: number
  course_slug: string
  category: RedlineCategory
  title: string
  detail: string
  source_kind: string
  source_ref: string
  is_manual: boolean
  is_resolved: boolean
  created_at: string
  updated_at: string
}

export interface CourseDeadlineItem {
  id: number
  course_slug: string
  item_id: string
  kind: DeadlineKind
  title: string
  deadline_at: string
  approx_label: string
  year_inferred: boolean
  approx: boolean
  source_kind: string
  source_ref: string
  notes: string
  is_manual: boolean
  is_completed: boolean
  completed_at: string
  created_at: string
  updated_at: string
}

export interface CourseRadarData {
  course_slug: string
  course_name: string
  course_type: CourseType
  is_archived: boolean
  redlines: CourseRedlineItem[]
  deadlines: CourseDeadlineItem[]
  pending_deadlines: number
  unresolved_redlines: number
}

export interface TimelineItem extends CourseDeadlineItem {
  course_name: string
  course_type: CourseType
  semester: string
}

export interface TripleHitMember {
  id: number
  question_id: number
  source_kind: string
  source_label: string
  similarity_score: number
  stem: string
  question_type: QuestionType
  source_origin: string
  source_file: string
  section_label: string
  is_teacher_priority: boolean
  chapter_id: number | null
  chapter_title: string
}

export interface TripleHitCluster {
  id: number
  course_slug: string
  canonical_stem: string
  source_kinds: string[]
  source_labels: string[]
  source_count: number
  tier: string
  is_dismissed: boolean
  members: TripleHitMember[]
  created_at: string
  updated_at: string
}

export interface MockExamQuestion extends QuizQuestionItem {
  source_kind: string
}

export interface MockExamQuestionResult {
  question_id: number
  is_correct: boolean
  rating: ReviewRating
  is_subjective: boolean
  user_answer: unknown
  correct_answer: QuizAnswer
  explanation: string
}

export interface MockExamSession {
  id: number
  course_slug: string
  title: string
  duration_minutes: number
  question_ids: number[]
  question_count: number
  answers: Record<string, unknown>
  self_scores: Record<string, number>
  objective_score: number
  total_score: number
  status: 'in_progress' | 'submitted'
  started_at: string
  submitted_at: string
  created_at: string
  questions: MockExamQuestion[]
  results?: MockExamQuestionResult[]
  wrong_question_ids?: number[]
  synced_to_fsrs?: boolean
}

export type KbPreviewKind = 'pdf' | 'office' | 'markdown_text' | 'image' | 'code_notebook' | 'archive'

export interface KbDocumentSummary {
  doc_id: string
  course_slug: string
  kind: string
  category: string
  category_label: string
  ref_id: string
  title: string
  rel_path: string
  sha256: string
  media_type: string
  preview_kind: KbPreviewKind
  code_language: string
  chapter_id: number | null
  trust_level: string
  anchor: string
  snippet: string
  metadata: Record<string, unknown>
  updated_at: string
  attachment_count?: number
  ready_attachment_count?: number
}

export interface KbAssignmentMeta {
  status?: string
  deadline_at?: string | null
  deadline_countdown_raw?: string | null
  score?: number | null
  timed?: boolean
  redo_remaining?: number | null
}

export interface KbDocumentAttachment {
  index: number
  original_name?: string | null
  media_type?: string
  size_bytes?: number
  status: 'ready' | 'unresolved'
  reason?: string
  preview_kind: KbPreviewKind | ''
  code_language?: string
  file_url: string
  download_url: string
}

export interface KbExtractedChild {
  doc_id: string
  title: string
  media_type: string
  anchor: string
  preview_kind: KbPreviewKind
}

export interface NotebookCell {
  cell_type: string
  source: string
  outputs: string[]
}

export interface KbDocumentDetail extends KbDocumentSummary {
  has_file: boolean
  file_url: string
  download_url: string
  published_at: string
  archive_status: string
  assignment_meta: KbAssignmentMeta | null
  attachments: KbDocumentAttachment[]
  extracted_children: KbExtractedChild[]
  office_preview_url: string
  content_text: string
  pages: { page_num: number; text: string }[]
  notebook_cells: NotebookCell[]
}

export interface ExternalSyncConfig {
  command_template: string
  provider: string
  timeout_seconds: number
  require_7z: boolean
  env_overridden: boolean
  credential_notice?: string
}

export interface CourseBindingItem {
  id: number
  course_slug: string
  provider: string
  external_course_id: string
  external_class_id: string
  external_course_name: string
  semester: string
  replay_folder: string
  updated_at?: string
}

export interface ManifestImportResult {
  course_slug: string
  manifest_id?: string
  created: number
  updated: number
  skipped: number
  tombstoned?: number
  archives_extracted?: number
  dependency_missing?: boolean
  warnings?: string[]
  errors?: Array<{ item_id?: string; reason?: string }>
  sync_exit_code?: number
  partial_from_sync?: boolean
}

export interface KbOfficePreviewMeta {
  mode: 'pdf' | 'simplified_markdown'
  is_simplified: boolean
  notice: string
  markdown: string
  pdf_url?: string
  cached: boolean
}

export interface PromptEnvelopeResponse {
  envelope: Record<string, unknown>
  formatted_prompt: string
}

export interface GlobalSearchHit extends KbDocumentSummary {
  course_name: string
  course_short_name: string
  course_type: CourseType
}

export interface GlobalSearchResponse {
  query: string
  total: number
  hits: GlobalSearchHit[]
}

export interface QuizMethodTag {
  tag: string
  chapter_id: number | null
  chapter_title: string
  question_count: number
  source_kinds: string[]
}

export interface QuizMethodTagsResponse {
  course_slug: string
  tags: QuizMethodTag[]
}

export interface QuizReverseFilterRequest {
  mastered_tags: string[]
  remaining_minutes?: number | null
  source_origins?: string[]
  limit?: number
}

export interface QuizReverseFilterResponse {
  course_slug: string
  mastered_tags: string[]
  remaining_minutes: number | null
  rush_mode: boolean
  matched_count: number
  matched_questions: Array<{
    question: QuizQuestionItem
    matched_methods: string[]
    source_badge: string
    one_liner_cue: string
  }>
  excluded_count: number
  excluded_reasons: string[]
  quick_drill_card: null | {
    skip_video_notice: string
    hide_videos: boolean
    cues: Array<{ tag: string; cue: string; question_ids: number[]; sample_stem: string }>
  }
}

export type CourseDirectiveCategory = 'plagiarism_rule' | 'two_step_submit' | 'exam_shift' | 'next_class_check'

export interface CourseDirectiveCreateRequest {
  category: CourseDirectiveCategory
  title: string
  detail: string
  source_file: string
  anchor: string
  quote: string
}

export interface CourseDirectiveItem extends CourseDirectiveCreateRequest {
  id: number
  course_slug: string
  is_manual: boolean
  is_acknowledged: boolean
}

export interface CourseDirectivesResponse {
  course_slug: string
  directives: CourseDirectiveItem[]
}

export type ComposePreset = 'concise-quiz' | 'mobile-commute' | 'chapter-split-bundle'
export type ComposeOutputFormat = 'md' | 'html' | 'docx' | 'pdf' | 'merge_pdf'

export interface ComposeExportRequest {
  items: ComposeItemInput[]
  output_format?: ComposeOutputFormat
  preset?: ComposePreset | null
  title: string
  include_toc: boolean
  include_page_numbers: boolean
  paper: 'A4'
}

export interface ComposeItemInput {
  type: 'kb_doc' | 'chapter' | 'question' | 'note'
  doc_id?: string
  chapter_id?: number
  question_id?: number
  title?: string
  content_markdown?: string
  page_ranges?: string
  anchor?: string
}

export interface ComposeExportResponse {
  course_slug: string
  output_path: string
  metadata_path: string
  filename: string
  download_url: string
  extra_artifacts: Array<{ kind: string; filename: string; path: string; download_url: string }>
  requested_format: string
  actual_format: string
  degraded: boolean
  warnings: string[]
  metadata: {
    generated_at: string
    title: string
    tools: {
      pandoc_version: string
      typst_version: string
      pymupdf_version: string
    }
    font: {
      family: string
      font_file: string
      source: string
    }
    inputs: Array<{ item_id: string; title: string; kind: string; page_ranges: string; anchor: string }>
  }
}

export interface AssignmentPacketExportResponse {
  course_slug: string
  packet_dir: string
  packet_json_path: string
  stage: 'questions_only' | 'solved'
  human_confirmed: boolean
  question_count: number
  asset_count: number
  zip_filename: string
  download_url: string
  packet: Record<string, unknown>
}

export interface CapabilityItem {
  id: 'bili' | 'seven_zip' | 'soffice' | 'pandoc' | 'typst'
  name: string
  available: boolean
  logged_in?: boolean
  status: 'green' | 'yellow' | 'red'
  version: string
  affected_features: string[]
  fallback_strategy: string
  install_guide: string
  command_hint: string
}

export interface CapabilitiesResponse {
  core_ready: boolean
  summary: {
    green: number
    yellow: number
    red: number
    total: number
  }
  items: CapabilityItem[]
}

export interface DemoCourseResponse {
  course_slug: string
  course_name: string
  kb_document_count: number
  homework_set_id: number
  exam_date: string
}

export type InkDraftBridgeMode = 'http' | 'cli' | 'none'

export interface InkDraftStatusResponse {
  available: boolean
  mode: InkDraftBridgeMode
  base_url: string
  cli_path: string
  detail: string
  version?: string
  http_available?: boolean
  cli_available?: boolean
}

export interface InkDraftHandoffRequest {
  packet_dir?: string | null
  packet_id?: string | null
  paper?: 'none' | 'white-paper' | 'lined-paper' | 'grid-paper'
  imaging?: 'none' | 'clean-scan' | 'desk-photo'
  strict?: boolean
  prefer_mode?: 'auto' | 'http' | 'cli'
}

export interface InkDraftHandoffResponse {
  ok: boolean
  mode: InkDraftBridgeMode
  status: 'handed_off' | 'rendered_via_cli' | 'offline_fallback'
  packet_id: string
  packet_dir: string
  base_url: string
  project_id: string
  project_title: string
  open_url: string
  output_pdf_path: string
  output_pdf_filename?: string
  download_url?: string
  page_count?: number | null
  detail: string
  guidance: string
}

export type DraftProposalType = 'quiz_cards' | 'study_note'
export type DraftProposalStatus = 'pending_review' | 'approved' | 'rejected'

export interface DraftProposalQuizCard {
  question_type: QuestionType
  stem: string
  options: QuizOption[]
  answer: QuizAnswer
  explanation: string
  chapter_id: number | null
  section_label: string
  is_teacher_priority: boolean
}

export interface DraftProposalPayload {
  cards?: DraftProposalQuizCard[]
  title?: string
  content_markdown?: string
  chapter_id?: number | null
  tags?: string[]
}

export interface DraftProposalItem {
  id: number
  course_slug: string
  proposal_type: DraftProposalType
  source_agent: string
  title: string
  summary: string
  payload: DraftProposalPayload
  status: DraftProposalStatus
  review_note: string
  result: Record<string, unknown>
  created_at: string
  reviewed_at: string
}

export interface DraftProposalListResponse {
  course_slug: string
  pending_count: number
  total: number
  drafts: DraftProposalItem[]
}

export interface DraftProposalReviewResponse {
  draft: DraftProposalItem
  applied?: Record<string, unknown>
}

// 往年卷按题号批量切图入库与手写草稿 OCR 估分回流。
export interface PastExamDetectRequest {
  use_cleaned?: boolean
}
export interface PastExamDetectPageInfo {
  page_num: number
  image_url: string
  width: number
  height: number
  source_kind: 'original' | 'cleaned'
}
export interface PastExamDetectedBlock {
  block_id: string
  page_num: number
  section_title: string
  question_no: string
  question_type: PastExamQuestionType
  bbox: [number, number, number, number]
  stem: string
  options: QuizOption[]
  answer_text: string
  analysis_text: string
  chapter_id: number | null
  chapter_label: string
  selected: boolean
  already_in_quiz: boolean
  existing_quiz_id: number | null
}
export interface PastExamDetectResponse {
  paper_id: number
  paper_title: string
  page_count: number
  pages: PastExamDetectPageInfo[]
  blocks: PastExamDetectedBlock[]
}
export interface PastExamSplitBlockInput {
  page_num: number
  question_no?: string
  section_title?: string
  question_type?: PastExamQuestionType
  bbox: [number, number, number, number]
  stem?: string
  options?: QuizOption[]
  answer_text?: string
  analysis_text?: string
  chapter_id?: number | null
  selected?: boolean
}
export interface PastExamSplitToQuizRequest {
  blocks?: PastExamSplitBlockInput[] | null
  to_wrongbook?: boolean
  overwrite_crops?: boolean
  use_cleaned?: boolean
}
export interface PastExamSplitQuestionResult {
  past_exam_question_id: number
  quiz_question_id: number
  page_num: number
  question_no: string
  crop_image_url: string
  status: 'added' | 'skipped'
}
export interface PastExamSplitToQuizResult {
  paper_id: number
  added_count: number
  skipped_count: number
  total_selected: number
  items: PastExamSplitQuestionResult[]
}
export interface QuizDraftGradeResult {
  question_id: number
  grading_mode: 'byom_llm' | 'offline_fallback'
  used_llm: boolean
  fallback_reason: string
  draft_image_url: string
  ocr_text: string
  reference_answer: string
  reference_points: string[]
  matched_keywords: string[]
  missing_keywords: string[]
  keyword_coverage: number
  suggested_score: number
  max_score: number
  self_score: number | null
  recommended_rating: ReviewRating
  step_feedback: string[]
  summary_comment: string
  offline_grading_prompt: string
  attempt_recorded: boolean
  added_to_wrongbook: boolean
  rating: ReviewRating | null
  next_interval_days: number | null
  fsrs: FsrsState | null
}

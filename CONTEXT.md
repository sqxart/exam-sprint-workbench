# CONTEXT.md — 核心领域术语表

为避免前后端与多 Agent 协作出现命名漂移，以下核心领域概念全仓保持唯一命名：

| 标准术语 | 代码标识 | 定义 | Avoid（禁止混用） |
|---|---|---|---|
| 课程档案 | `CourseProfile` / `course` | 单门课的结构化权威档案，含教材、考期、开闭卷约束、评分构成、章节考点矩阵与资料源，双存于 SQLite 与 `workspace_data/courses/<slug>/profile.json` | `subject`, `lesson_pack` |
| 章节考点节点 | `ChapterNode` / `chapter` | 课程考纲中的章节/专题单元，包含 `syllabus_status`（`core` 必考核心 / `low_freq` 选考低频 / `excluded` 明确不考·跳过）、考频星级、核心公式/题型与证据列表 | `topic_card`, `outline_row` |
| 溯源证据 | `EvidenceItem` / `evidence` | 挂接在章节或考试约束上的严格一手出处，含 `source_file`、`locator`（页码/时间戳/PPT 编号）、`quote`（老师原话或通知摘录）与 `source_type` | `citation_note`, `ref_blob` |
| 学习模式 | `StudyMode` (`sprint` / `deep`) | `sprint` = 考前极简 Part 闯关急救流（剪枝折叠 `excluded` 章节、全局倍速实时联动、极限急救预算压缩与就地刷题）；`deep` = 深入伴学（展开全链路前置、原理推导与拓展） | `fast_mode`, `full_mode` |
| 速通闯关块 | `SprintPartCard` / `sprint_part` | 速通模式下按「考纲核心 × 作业高频热度」排序的章节闯关卡片，聚合「学什么 / 看什么（分 P 或切片直接打勾） / 有余力再刷（日常作业与往年真题就地作答）」，通关即同步 `chapters.mastery_status='mastered'` | `day_task`, `daily_row` |
| 分P考纲映射 | `BiliPartMapping` / `part_verdict` | B 站多 P 视频逐 P 与本校考纲交叉匹配的结果：`must_watch`（必看·对应考点）、`optional`（补弱选看）、`skip`（跳过·本校不考），支持人工锁定 `manual_override` | `episode_tag`, `p_label` |
| 集内精确切片 | `BiliSegmentItem` / `bili_segments` | 通过字幕时间线、`x/player/videoshot` 雪碧图 RapidOCR、课代表时间戳目录、AI 精筛或手工切分产生的分集内精确起止秒区间，附 `?p=N&t=S` 直达空降链接与独立观看打卡 | `clip_item`, `sub_part` |
| 喜好 UP 主配置 | `BiliUpPreferenceItem` / `bili_up_preferences` | 全局（`scope='global'`）或单课专属的偏好 UP 主（`preferred`，搜课加权且优先主课）与拉黑 UP 主（`blocked`，自动过滤） | `fav_author`, `blacklist` |
| 日常作业批次 | `HomeworkSetSummary` / `homework_sets` | 独立日常作业库中的作业批次（支持拍照扫描、电子文档、文本粘贴与老师板书例题 `Ctrl+V` OCR 速录 4 种渠道），与统一题库 `quiz_questions(source_origin='homework')` 打通 | `assignment_pack`, `hw_batch` |
| 章节作业热度 | `ChapterHomeworkWeight` / `homework_heat` | 综合本章节日常作业题数、老师重点加权（2.5x）与往年真题频次归一化出的 0–100 热度值，用于反哺 B 站切片优先级排序与速通急救压缩 | `chapter_score`, `freq_rank` |
| 防跑偏上下文包 | `ContextPack` | 按「课程 + 学习模式 + 目标章节/卡点」组装的高密度 Prompt 与可读 Markdown 文件，显式锁定本校考纲边界、明确不考禁区与老师记号习惯 | `prompt_dump`, `ai_note` |
| 错题与间隔复习 | `QuizQuestion` / `FsrsState` | 来自日常作业、往年真题、只读学习通题库或自定义题卡的题目（按 `source_origin` 区分）、作答记录、错题本状态以及简易 FSRS（`stability`, `difficulty`, `due_at`, `reps`, `lapses`）复习排期 | `flashcard_log`, `error_list` |

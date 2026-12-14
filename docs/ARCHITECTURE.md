# 系统架构与终验验收报告 (ARCHITECTURE)

## 1. 分层架构总览

系统遵循「原始资料只读接入 → 权威课程档案与双存储镜像 → 多维学习变换与交付」三层本地优先架构，全部运行态数据严格隔离于仓库内 `workspace_data/`：

```mermaid
flowchart LR
    subgraph RO["外部只读资产（严禁写入）"]
        R1["<readonly_replay_root>\n(PPT / ASR / 笔记 / 复习PDF / 直链清单)"]
        R2["<readonly_quiz_root>\n(22门 bank.json)"]
    end

    subgraph BE["FastAPI 后端 (backend/app)"]
        S1["ingestion + seed_courses\n一手情报扫描与证据溯源"]
        S2["study_mode\n速通剪枝 / 深入伴学双模式"]
        S3["textbook_service\n定版 / PPT指纹验真 / 防OOM拆章 / FTS5"]
        S4["bili_service\nbili CLI + 分P考纲交叉映射"]
        S5["context_pack + byom_client\n防跑偏上下文包 + 脱敏BYOM"]
        S6["past_exam_service\nOpenCV轨1扫描净化 + RapidOCR/Typst轨2"]
        S7["quiz_service\n学习通导入 / FSRS / 错题本 / 速记卡"]
    end

    subgraph STORE["双存储隔离边界 (workspace_data/)"]
        DB[("SQLite WAL\nworkbench.db\n(19表 + FTS5)")]
        MIR["可读镜像\ncourses/<slug>/profile.json\nCOURSE_BRIEF.md\ntextbook/INDEX.md + chXX.md"]
        EXP["导出产物\nexports/*.md / *.html / *.pdf"]
    end

    subgraph FE["React + Vite + TS 学术考前指挥舱"]
        UI["7 大工作区 + 3 主题（纸墨/护眼/深夜）\n可视化拖拽四角编辑器 + 响应式移动端"]
    end

    R1 -.只读.-> S1
    R1 -.只读.-> S3
    R1 -.只读.-> S4
    R2 -.只读.-> S7
    S1 & S2 & S3 & S4 & S5 & S6 & S7 --> DB
    S1 & S3 & S4 --> MIR
    S5 & S6 & S7 --> EXP
    FE <-->|"REST /api/* (55 端点)"| BE
```

## 2. 数据隔离与安全机制

1. **只读源路径守卫 (`backend/app/config.py`)**：`assert_safe_write_path` 强制解析符号链接/目录联接后校验，任何目标路径若落入 `READONLY_ROOTS` 或越出当前 `workspace_data/`，均在落盘前抛出 `PermissionError`。
2. **multipart 仓内暂存与上限 (`backend/app/routers/uploads.py`)**：教材与往年卷上传在解析层即流式限额计数并暂存于经路径守卫校验的仓内安全目录，拒绝超限文件与非法 ZIP 成员（ZipSlip 防护），失败自动清理暂存原件。
3. **密钥零明文泄露 (`backend/app/services/byom_client.py`, `ingestion.py`, `mirror.py`)**：
   - BYOM 设置接口仅返回掩码提示 `api_key_hint`；切换模型供应商或服务主机时前后端同步解绑旧密钥并清空旧自定义 `base_url`；
   - 证据抽取与双存储镜像发布均对 `Cookie:`、`Authorization:`、`Bearer`、`X-API-Key:`、`sk-...`、`api_key=`、`access_token=` 执行正则脱敏为 `[REDACTED]`。

## 3. 核心数据表与 REST API 路由

- **SQLite 数据库（WAL 模式 + 外键约束）**：共 19 张数据表与 1 张中文 2-gram 增强的 `textbook_fts`（SQLite FTS5）全文检索虚表：
  - 课程与建档：`courses`, `chapters`, `evidence_items`, `course_sources`, `sprint_tasks`
  - B 站筛课：`bili_videos`, `bili_parts`, `bili_search_cache`
  - 上下文包与题库：`context_packs`, `quiz_questions`, `quiz_attempts`, `fsrs_states`
  - 子系统 A 教材库：`course_textbooks`, `textbook_chapters`, `textbook_pages_state`, `textbook_page_photos`, `textbook_fts`
  - 子系统 B 往年卷：`past_exam_papers`, `past_exam_pages`, `past_exam_questions`
- **REST API 路由分布（共 7 个模块）**：
  - `routers/settings.py`：健康检查、BYOM 脱敏配置、采集向导说明
  - `routers/courses.py`：课程 CRUD、5 门课幂等建档、章节更新、目录扫描、外部课堂回放目录增量同步、离线 JSON 回填、双模式视图与冲刺打卡
  - `routers/bili.py`：差异化检索词、B 站搜课、分 P 考纲映射、观看打卡与时间戳笔记、`B站网课推荐.md` 导入
  - `routers/context_pack.py`：防跑偏上下文包生成与历史、离线建档 Prompt 生成
  - `routers/quiz.py`：学习通 22 门题库只读浏览/导入、自测抽题/判分/FSRS、错题本、速记卡 Markdown/HTML 导出与安全下载
  - `routers/textbooks.py`：教材线索挖掘、定版、ISBN 封底图识别、五路获取向导、PPT 指纹验真、防 OOM 分片转换与断点续跑、骨架兜底、例题拍照补页与 FTS5 检索
  - `routers/past_exams.py`：全格式试卷上传拆页、四点透视与去红蓝笔重洗、轨 1 A4 300 DPI PDF 编译、轨 2 OCR 切题裁图与校订、一键送入题库/错题本、Typst 双卷编译与安全预览下载

## 4. 实测验收报告

### 4.1 自动化测试与构建
- **后端全量测试**：`python -X utf8 -m pytest backend/tests -v --basetemp=".pytest_cache/tmp"` — **96/96 PASSED**（覆盖只读隔离、双镜像、双模式剪枝、B 站分 P 映射、防跑偏上下文包、BYOM 脱敏、题库与 FSRS、教材验真与 FTS5、往年卷 OpenCV/RapidOCR/Typst 双轨 PDF、全量 REST API 集成及审计回归）。
- **前端类型与生产构建**：`tsc --noEmit && vite build` — **0 错误通过**（产物 `dist/index.html`、`index.js` 305.86 kB / gzip 93.96 kB、`index.css` 49.70 kB / gzip 11.02 kB）。
- **只读源目录完整性验证**：`<readonly_quiz_root>`（1,194 文件）与工作台涉及的全部课程源目录校验均为 **0 写入、0 修改、0 污染**。

### 4.2 真实课程与双轨产物实跑结果
- **5 门高校课程样例**：共落盘 44 个章节、554 条一手溯源证据、10 份双存储可读镜像（`profile.json` + `COURSE_BRIEF.md`）与 30 道精选初始自测题卡。
- **真实 `bili` CLI 分 P 考纲映射**：实跑入库 **16 个真实视频、469 个分 P**（必看 248 P / 补弱 216 P / 跳过 5 P），总观看片长从 **197 小时 54 分**剪枝至 **112 小时 35 分**，节省 **85 小时 19 分（43.1%）**。
- **子系统 A 真实 PDF 验真与拆章**：对真实 223 页《离散数学/复习.pdf》执行官方起页指纹验真，匹配度 **66.7%**（精准覆盖 Ch1–7 四大模块并诚实预警缺失 Ch14–17 图论），完成前 36 页分片断点拆章并生成 `INDEX.md` + 逐章 `chXX.md` 与 FTS5 中文全文检索；概率论同步完成无 PDF 骨架知识库建档并自动注入上下文包。
- **子系统 B 模拟歪斜红笔实拍图 + Word 混合双轨 PDF**：实测生成 2 页轨 1 A4 300 DPI 扫描净化卷（四点透视拉正、渐变阴影漂白至纯白、红笔批改清除且正态分布曲线配图 100% 锐利保留）与轨 2 Typst 0.15.1 编译的《纯净印刷刷题卷.pdf》+《考点与解析对照卷.pdf》（4 道题跨页准确切分、正态曲线配图自动裁切嵌入第 2 题、自动打标本校章节并全量送入题库）。

### 4.3 浏览器端到端与逐图目视验收
- 在本机真实 Chrome 下遍历 5 门课程、7 大模块、速通/伴学双模式与纸墨/护眼/深夜三主题，并实测 `1440×900` 桌面端与 `390×844` 移动端视口：
  - `console.error === 0`、`pageerror === 0`、无 `HTTP >= 400` 失败请求；
  - 桌面端与 `390×844` 移动端均 `scrollWidth <= innerWidth`（零水平溢出）；
  - 全部 14 张界面截图与 7 张双轨 PDF 渲染页图均已逐张目视核验，确认无重叠裁切、无低对比文字。

### 4.4 两轮止损只读体检摘要（Codex `gpt-6.2-astra --sandbox read-only`）
- **第 1 轮（双路全仓体检）**：检出 2 项后端 P0（BYOM 换主机误带旧 Key、超 1 MiB 教材上传经系统 TEMP 暂存）及前后端高体感 P1（223 页 PDF 验真低估、跨页切题第 3/4 题粘连、FSRS 极端连续 Easy 溢出、多选题与答案同步、跨切场回包竞态、刷题与笔记防重入、四角拖拽缩放跳位、小屏对比度与 `start.ps1` 超时提示）→ 双 Worktree 定点全部修复并经回归验证。
- **第 2 轮（止损终验复检）**：检出 2 项精细残留 P0（前端切换供应商保留旧自定义地址、冒号认证头及历史镜像二次脱敏）与 1 项 P1（无标准答案多选题送题回退自评）→ 已全部定点清零并补齐专项回归测试 `test_r2_audit_closure.py`；低优 P2 观察项（如整幅图框 `touch-action: none` 与跨主标签切换请求锁）记入观察清单，严格遵循 2 轮止损封板。

---

## 5. v2 体验重塑与核心引擎升级（`feat/v2-sprint-homework-bili`）

### 5.1 新增架构与数据表演进
在 v1.0（19 张表 + FTS5）基础上幂等升级至 **23 张业务表 + 1 张 FTS5 虚表**，并保持 100% 向后兼容旧库与旧 API 契约：
- **新增数据表**：
  - `bili_up_preferences`：全局/单课偏好 UP 主与黑名单配置（默认首次初始化框框老师、宋浩、蜂考、猴博士，支持增删且不回弹）。
  - `bili_segments`：集内精确切片表（存储 `bvid`, `page`, `start_sec`, `end_sec`, `chapter_id`, `topic_label`, `priority_score`, `source`, `jump_url`, `watched`, `keyframe_url`）。
  - `homework_sets`：独立日常作业库批次表（支持 `photo_scan`, `doc_upload`, `text_paste`, `quick_capture`, `chaoxing` 来源形态）。
  - `app_preferences`：工作台与单课级偏好键值表（如单课速通默认倍速与初始化标记）。
- **核心表增量列**：
  - `bili_videos` 新增互动统计（赞/币/藏）、干货口碑分 `quality_score`、讲法风格标签、教材匹配提示、简介与热评排雷警告、视频三角色（`primary`/`gap_filler`/`drill_backup`）、核心章覆盖缺口、L2 深度验真标记、子考点缺口与关键帧画廊 JSON。
  - `bili_parts` 新增 `cid`、`manual_override`（人工锁定标记）与子考点命中/缺失报告。
  - `quiz_questions` 新增 `homework_set_id`、`is_teacher_priority`（老师强调/原题高频）与 `figure_urls_json`（仓内安全静态配图列表）。

### 5.2 三大升级模块核心能力
1. **B 站五维漏斗精筛与集内切片引擎（`bili_service.py` + `bili_verify.py` + `routers/bili.py` + `BiliMapperView.tsx`）**：
   - **偏好 UP 主 + 黑名单**：自动叠加「偏好 UP 主 + 课程简称」定向检索与 `bili user-videos`（过滤跨学科串课），候选打分显著加权并在一键拼课优先主课；黑名单全局/单课拦截。
   - **L1 五维初筛**：基于 `bili video <BV> --ai -c --json` 计算收藏率/投币率/赞播比干货口碑分，自动打标讲法风格、比对教材线索、高亮简介与热评排雷标签并正则提取课代表时间戳目录；动态本课术语索引融合考纲 + 教材目录 + 老师原话 + 作业高频题干并自动剔除跨章泛用词。
   - **L2 深度内容验真**：融合 `bili video -st` / `x/player/v2` 带时间线字幕（长字幕 45 秒窗口聚类防碎片）与 `x/player/videoshot` 雪碧图抽帧 + 本机 `RapidOCR` 识别板书/PPT 关键词；关键帧 JPEG 落盘仓内经白名单接口 `/api/bili/keyframes/...` 供前端 3 秒肉眼抽查；子考点防挂羊头缺口检测自动推荐补洞切片；支持跨视频一键拼课、在线 BYOM / 0 Key 离线 AI 精筛与全量人工微调。
2. **独立日常作业库与高频权重反哺（`homework_service.py` + `routers/homework.py` + `HomeworkBankView.tsx`）**：
   - 完整落地 4 种导入渠道：① 纸质拍照/扫描 PDF（复用 OpenCV 去红蓝笔迹与切题裁图，支持附独立答案页按题号对齐）；② 电子版作业（`.pdf`/`.docx`/`.md`/`.txt` 单文件或题目+答案成对解析）；③ 群消息/平台批量文本粘贴智能切分预览；④ 老师自编题/PPT/板书 `Ctrl+V` 直接粘贴截图 → `RapidOCR` 识字或纯图题干秒级入库。
   - 与统一题库打通并支持 `source_origin`（全部/日常作业/往年真题/网课题库/自定义）筛选；章节热度按普通作业 `1.0`、老师重点 `2.5`、往年真题 `1.2` 加权归一化（0–100），实时反哺 B 站切片排序与速通急救压缩。
3. **极简速通 Part 闯关急救流（`study_mode.py` + `OverviewSprintView.tsx` + `SidebarNav.tsx`）**：
   - 侧边栏精简重组为三分组（主舞台 / 题源与资料 / 课程配置），「日常作业库」与「往年卷整编」并列；保留完整 `deep` 深入伴学路线。
   - 速通视图顶部提供闯关进度、必看视频进度、全局剩余时长与 `1.0x~2.0x` 全局倍速切换器（前端瞬时联动折算 + 后端持久化）；提供「极限急救模式（N 分钟/小时）」，按得分性价比压缩核心视频切片并硬性预留 **20%–30% 动笔刷题底线**；每个 Part 采用三段式闭环（学什么 / 看什么直接打勾 / 有余力再刷就地作答并计入 FSRS 错题本），通关状态持久化并同步双存储镜像。

### 5.3 v2 实测验收结果
- **自动化测试与构建**：后端 `python -X utf8 -m pytest backend/tests -v --basetemp=".pytest_cache/tmp"` **138/138 PASS**（原有 96 + 新增 42）；前端 `npx tsc --noEmit && npm run build` **0 错误通过**。
- **真实课程全链路实跑（概率论 & 离散数学）**：
  - 偏好 UP 主检索与 L1 评分：概率论 Top 4 命中框框老师（63.72）/猴博士/宋浩并识别「考研太深」排雷；离散数学 Top 4 命中蜂考/数学建模老哥并识别「缺章」「公式勘误」与屈婉玲第 2 版教材线索。
  - 真实 `x/player/videoshot` 雪碧图 + RapidOCR + 字幕验真：框框老师 `BV168411Z7pf` 产出 3 条高密度字幕切片 + 2 条雪碧图 OCR 切片 + 6 张关键帧；离散数学 `BV1nE421N7Fe` 产出 4 条字幕切片 + 3 条 OCR 切片（精准识别并拦截「代数系统」禁区）+ 12 张关键帧，全部切片具备 `?p=N&t=S` 直达链接。
  - 跨视频一键拼课：概率论由 31 小时伴学全集精简为框框老师主课 + 宋浩补洞（有效耗时 20,207s）；离散数学选出数学建模老哥主课 + 屈婉玲补洞（4,813s）。
  - 日常作业库实跑 3 种导入（文本粘贴、电子文档+答案成对上传、板书截图 RapidOCR 速录）均准确归章挂载至速通 Part，90 分钟@1.5x 急救计划严格预留 22.5 分钟（25%）动笔时间。
- **真机浏览器双视口 E2E（端口 `8768`）**：桌面 `1440×900` 与移动 `390×844` 全流程覆盖速通 Part、倍速联动、勾选打卡、就地刷作业题、极限急救压缩、深入伴学、三主题切换、日常作业库 4 种导入与配图加载、B 站偏好 UP/关键帧/切片/手动微调及题库来源筛选，结果 `console.error === 0`、`pageerror === 0`、`HTTP >= 400 === 0`、零横向溢出，验证完毕已停止 `8768` 进程且外部只读目录零污染。


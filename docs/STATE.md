# STATE.md — 项目微步交接状态

- **分支 / 基线**：`main`（`v3.3.0` 开源首发基线 · SQLite `v11`）
- **最新进展（`v3.3.0` 开源首发准备与三路核心能力合入）**：
  - **开源工程与版本对齐（`v3.3.0`）**：统一 `pyproject.toml`、`backend/app/__init__.py`、`backend/app/main.py`、`backend/app/mcp_server.py`、`backend/app/services/kb_reader_service.py`、`frontend/package.json`、`frontend/package-lock.json` 与 `packaging/build_windows_exe.ps1`（`SOURCE.md` 写入版本号）至 `3.3.0`；脱敏 `AGENTS.md`、`docs/ARCHITECTURE.md`、`docs/STATE.md` 与 `seed_courses.py` 文档串，取消跟踪 `workspace_data/.gitkeep`；补齐 `.github/workflows/ci.yml`、`.github/workflows/release.yml`、`CONTRIBUTING.md`、`SECURITY.md`、Issue 模板与更新后的 `README.md`。
  - **CourseHub ↔ InkDraft 零搬运直连桥与 MCP 隔离草稿回写（`inkdraft_bridge_service.py`、`inkdraft_bridge.py`、`draft_proposal_service.py`、`drafts.py`、`mcp_server.py`、`database.py`、`AssignmentPacketBox.tsx`、`DraftProposalsModal.tsx`、`TopCommandBar.tsx`）**：新增 `GET /api/system/inkdraft-status`（11 端口并发 loopback 探测 `<= 1.2s` + CLI 检测）与 `POST /api/courses/{slug}/inkdraft/handoff`（强制 `assignment-packet` 契约与 `stage=='solved' && review.human_confirmed==True` 门禁，支持 HTTP 直推 `/api/projects`、CLI 离线回退与离线指引）；数据库升级至 `v11` 新增隔离表 `agent_draft_proposals`，MCP 保持原有 6 只读工具不变并新增 `propose_quiz_cards`/`propose_study_note`/`list_draft_proposals`（64 KiB 上限、凭据脱敏、零污染正式表），配合顶栏「AI 草稿」角标弹窗人工采纳/丢弃；新增 `test_inkdraft_bridge_and_mcp_drafts.py` 6 项回归。
  - **B 站分 P 匹配词典课程化与前端编辑器（`bili/match_presets.py`、`bili/match_rules.py`、`bili/matcher.py`、`routers/bili.py`、`BiliMapperView.tsx`）**：将 5 门内置学科规则抽离为结构化预设，支持每门课在 `app_preferences` 与 `profile.json` 双向持久化主题词/同义词、超纲排雷、跨章加权与噪声词；新增 `GET/PUT /api/courses/{slug}/bili/match-rules` 与离线多源扩词 `POST .../suggest` 及分 P 重算（保留 `manual_override` 与观看打卡），并在 `BiliMapperView` 挂载可视化编辑弹窗；新增 `test_bili_match_rules.py` 6 项回归。
  - **往年卷按题号批量切图入库与手写草稿估分回流（`past_exam/split_crop.py`、`quiz_draft_service.py`、`routers/past_exams.py`、`routers/quiz.py`、`PastExamsView.tsx`、`QuizWorkbenchView.tsx`）**：新增 `POST /api/courses/{slug}/past-exams/{paper_id}/detect-questions` 与 `split-to-quiz`（支持原生 PDF 与扫描件 RapidOCR、`use_cleaned` 基准图一致、前端裁切框微调与幂等防重入库）；新增 `POST /api/courses/{slug}/quiz/questions/{question_id}/grade-draft` 与手写草稿估分弹窗（上传/拖拽/`Ctrl+V` 粘图、BYOM/离线降级分步点评与一键回流错题本 FSRS）；新增 `test_past_exam_split_and_grading.py` 6 项回归。
- **`v3.2.x` 桌面壳与补丁基线**：
  - **桌面端下载与导航协议守卫（`desktop_shell.py`）**：开启 `ALLOW_DOWNLOADS`；WebView2 `NavigationStarting`/`NewWindowRequested` 锁定本机同源并拦截 `about:`/`blob:`/`data:`/`javascript:`；冻结态禁用 `/docs`/`/redoc`/`/openapi.json`，同体支持 GUI/`cli`/`mcp`。
  - **PyInstaller `--onedir` 便携打包（`packaging/`）**：仅保留 `opencv-python-headless`，完整收集 PyMuPDF、RapidOCR、ONNX Runtime、MarkItDown、Magika 与本地 KaTeX 字体，随包附齐 `LICENSE`、`OFL.txt`、`THIRD_PARTY_NOTICES.md`、`SOURCE.md` 与 `start_coursehub.bat`。
  - **跨仓契约与安全收口**：锁定 `coursekit-contracts` `v1.0.2`（4 项运行时 Schema 锁）；`backup_service.py` 跨进程独占还原锁、`inbox_service.py` 墓碑互斥与跨学期防误并，全仓严守只读源目录与零明文密钥红线。
- **最近验证（`v3.3.0` 封版基线）**：
  - 后端全量测试（`.venv` Python 3.14.7）：**312 passed, 1 warning (0 failed)**。
  - 前端构建与离线门禁：`tsc --noEmit` 0 error，`vite build` 成功，`check:bundle` 通过（`cdn_hits: 0`，`katex_woff2_count: 19`）。
  - 生态契约对齐：`coursekit-contracts` 与 `inkdraft-studio` 零漂移校验通过，跨仓静态隐私扫描 0 violations、0 warnings。

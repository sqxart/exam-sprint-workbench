# AGENTS.md — 大学生期末速通与深入伴学工作台 (Exam Sprint Workbench)

## 1. 项目定位与技术栈

本地优先的全栈学习工作台，打通：
`一手课堂资料只读扫描与课程建档 -> 考纲深度边界锁定 -> 速通/伴学双模式引擎 -> bili CLI 分P级考纲筛课 -> AI 防跑偏上下文包导出 -> 题库自测 / 错题本 / FSRS / 速记卡导出`。

- **后端**：Python 3.11+（推荐使用仓库独立 `.venv`，当前开发基线 Python 3.14）+ FastAPI + Pydantic v2 + SQLite (WAL 模式) + 双存储可读镜像 (`workspace_data/courses/<slug>/{profile.json, COURSE_BRIEF.md}`)
- **前端**：React + Vite + TypeScript（构建产物 `frontend/dist` 由 FastAPI 单端口托管）
- **外部工具集成**：本机 `bili` CLI（`bili search --type video --json`、`bili video --json`）+ B 站公开分 P 接口 `x/player/pagelist`（带 SQLite 缓存、超时保护与优雅降级）
- **模型策略**：支持 BYOM（OpenAI 兼容 / Gemini / 本地 Ollama 可选），但**默认零 API Key / 离线可完整跑通全部 5 大核心模块**（支持本地规则解析 + 导出离线外部 AI 建档 Prompt 并回填 JSON）。

## 2. 严格数据隔离与安全红线

1. **只读源目录铁律**：对通过环境变量 `COURSEHUB_REPLAY_ROOT` / `COURSEHUB_QUIZ_ROOT`（或本地 `settings.json` 中 `readonly_replay_root` / `readonly_quiz_root`）挂载的外部课程与题库源目录 **绝对只读访问**，任何脚本、解析器、测试或导入流程严禁向只读源目录执行写入、重命名、移动、删除或创建临时文件操作。
2. **本地落盘边界**：所有 SQLite 数据库、双存储可读镜像、B 站检索缓存、笔记打卡与导出产物必须写入本仓库内 `workspace_data/`。
3. **密钥零泄漏**：严禁在日志、API 响应、错误堆栈、配置文件示例、双存储镜像或终端输出中明文打印任何 API Key / Token / Cookie。配置接口回传仅允许返回脱敏状态（如 `configured: true`, `key_hint: "sk-...xxxx"`）。

## 3. 常用命令与端口

- **默认服务端口**：`127.0.0.1:8765`（前端 Vite 开发端口：`5173`，代理 `/api` 至 `8765`）
- **一键启动（构建并运行）**：`.\start.ps1`
- **后端单测与集成测试**：`python -X utf8 -m pytest backend/tests -v`
- **前端构建**：`Set-Location frontend; npm run build`
- **首发真实课程建档**：`python -X utf8 -m backend.app.services.seed_courses`

## 4. 多 Agent 协作分工红线

- **主控 Agent**：把控领域模型、接口契约、视觉审美品控、真实数据验证、最终合并与 `git commit`；每完成一个阶段立刻更新 `docs/STATE.md`（保持 ≤ 80 行）。
- **Codex 执行 Agent**：严格在规格书白名单文件内施工、补齐简体中文函数文档注释与关键行内注释、执行规定自测命令，严禁触碰只读源目录，严禁越界修改冻结文件。
- **Shell 规范**：Windows PowerShell 5.1 环境禁用 `&&`，语句分隔使用 `;`；Python 一律显式调用 `python -X utf8`（禁止 `python3`）。

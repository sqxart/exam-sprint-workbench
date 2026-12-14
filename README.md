# CourseHub · 大学生期末速通与深入伴学工作台 (v3.3.0)

[![CI](https://github.com/sqxart/exam-sprint-workbench/actions/workflows/ci.yml/badge.svg)](https://github.com/sqxart/exam-sprint-workbench/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/sqxart/exam-sprint-workbench?display_name=tag)](https://github.com/sqxart/exam-sprint-workbench/releases)
[![License: AGPL-3.0-only](https://img.shields.io/badge/License-AGPL--3.0--only-blue.svg)](LICENSE)

面向高校真实课程资料的**本地优先**全栈学习工作台。以本校课堂回放、PPT、教材、转写稿和教师通知作为唯一考纲事实源，零 API Key 离线即可跑通全流程；同时提供桌面绿色便携包、`coursehub` CLI 与受门禁保护的本地 `stdio` MCP Server。

---

## 快速上手（Windows 绿色便携包，推荐）

无需安装 Python、Node.js 或配置任何大模型 API Key：

1. 前往 [GitHub Releases](https://github.com/sqxart/exam-sprint-workbench/releases) 下载 `CourseHub-windows-x64.zip` 与校验文件 `CourseHub-windows-x64.zip.sha256`。
2. 核对 SHA-256（可选，PowerShell）：
   ```powershell
   Get-FileHash .\CourseHub-windows-x64.zip -Algorithm SHA256
   ```
3. **完整解压**压缩包到任意本地目录（勿在压缩软件预览窗口内直接运行），双击 **`CourseHub.exe`** 或 **`start_coursehub.bat`** 启动桌面窗口。
   - 用户数据默认保存在 `%LOCALAPPDATA%\CourseHub`（可通过 `WORKBENCH_DATA_DIR` 覆盖），重装或升级覆盖程序目录不会丢失数据。
   - 同一个可执行文件亦支持命令行与 MCP 接入：`CourseHub.exe cli doctor --json`、`CourseHub.exe mcp`。
4. **10 秒体验示范课**：首次启动为空库时，点击欢迎页或侧栏 **「10 秒体验示范课」**，即刻生成纯合成的《微积分冲刺示范课（开源样例）》（含本地 KaTeX 公式、Mermaid 流程图、PDF 公式卡、三源命中样例与 DDL 雷达）。
5. **零 API Key 免费 AI 伴学**：在「统一知识库阅览室」或「AI 上下文包」中一键复制符合契约的 **`PromptEnvelope v1.0`**，粘贴进任意免费网页 AI 对话框即可获得锚定本校考纲边界的解答（自动剔除密钥与不考范围）。
6. **无外部依赖也能用**：
   - 顶栏 **「环境体检」** 面板用绿/黄/红灯标明 `bili`、`7z`、`soffice`、`pandoc`、`typst` 可用状态与对应离线降级路径。
   - 未安装或未登录 `bili` CLI 时，在「B 站筛课」页直接粘贴 B 站视频链接或 BV 号即可免登录拉取全部分 P 目录。
   - 缺少 `pandoc` / `typst` 时，「汇编导出工作台」自动降级导出标准 Markdown 或零外链可打印离线 HTML。
   - 任意页面按 **`Ctrl+K`** 即可跨未归档课程全文检索（支持中文二元分词）并直达原文件页码。

---

## v3.3.0 核心特性

- **CourseHub ↔ InkDraft 零搬运直连桥**：自动探测本机 loopback 运行中的 [InkDraft Studio](https://github.com/sqxart/inkdraft-studio) 工作台（`<= 1.2s`）并一键交接已核对作业包；严格执行 `stage="solved"` 与 `review.human_confirmed=true` 双重门禁，无运行服务时平滑回退至 CLI 或本地目录包导出。
- **MCP 隔离草稿回写通道（SQLite v11）**：保留原有 6 个 SQLite `?mode=ro` 只读工具不变，新增 `propose_quiz_cards`、`propose_study_note`、`list_draft_proposals` 三个受控提案工具（64 KiB 体积上限、自动凭据脱敏、严禁直写正式表）；所有 Agent 提案统一落入 `agent_draft_proposals` 隔离表，经顶栏 **「AI 草稿」** 弹窗人工审阅后采纳或丢弃。
- **B 站分 P 匹配词典课程化与离线自动扩词**：将学科匹配规则抽离为课程级可配置项（主题词/同义词、超纲排雷、跨章加权与噪声词），支持基于教材目录、考纲与知识库本地离线建议词条，并在前端可视化编辑、一键重算分 P 判定（保留人工锁定与观看进度）。
- **往年卷按题批量切图入库与手写草稿估分回流**：支持原生 PDF 与扫描件 RapidOCR 自动识别题号、裁切框微调与幂等送入题库；刷题页支持上传、拖拽或 `Ctrl+V` 粘贴手写草稿图，按 BYOM 或纯离线降级输出分步估分并一键回流错题本与 FSRS 排期。
- **知识库安全附件预览与外部同步桥接**：支持附件安全流、内联图片灯箱、归档包内子文件跳转，以及面向外部 `CourseInboxManifest v1.0` 目录包的界面内导入入口。

---

## 源码运行（开发者与自定义部署）

要求 Python 3.11+ 与 Node.js 20+：

- **Windows 一键启动**：双击根目录 `start.bat` 或在 PowerShell 运行 `.\start.ps1`，首次运行会自动创建 `.venv`、构建前端并在浏览器打开 `http://127.0.0.1:8765`。
- **手动开发验证**：
  ```powershell
  # 安装后端依赖（保持仅安装 opencv-python-headless）
  python -X utf8 -m venv .venv
  .\.venv\Scripts\python.exe -X utf8 -m pip install -r backend/requirements.txt
  .\.venv\Scripts\python.exe -X utf8 -m pip uninstall -y opencv-python
  .\.venv\Scripts\python.exe -X utf8 -m pip install --force-reinstall --no-deps 'opencv-python-headless>=4.9.0'

  # 后端全量测试
  .\.venv\Scripts\python.exe -X utf8 -m pytest backend/tests -v

  # 前端类型检查、生产构建与离线零 CDN 门禁
  Set-Location frontend; npm ci; npx tsc --noEmit; npm run build; npm run check:bundle
  ```
- **自行构建 Windows 绿色便携包**：参见 [packaging/README.md](packaging/README.md)。

---

## AI Agent 与命令行工具链（Skill + CLI + MCP）

仓库内置开源 Agent Skill（[skills/course-hub/SKILL.md](skills/course-hub/SKILL.md)），同时提供标准化 CLI 与本地 `stdio` MCP Server：

### 1. `coursehub` CLI（遵守 `CLIEnvelope v1.0` 与 `0~9` 退出码）

```powershell
# 环境能力体检
coursehub doctor --json

# 跨课程全文检索（unicode61 二元中文分词）
coursehub search "极限" --course demo-calculus --json

# doc_composer 双轨汇编导出（md / html / docx / pdf / merge_pdf）
coursehub compose --course demo-calculus --plan "demo-calculus:material:lecture-limits" --format html --out ./out.html --json

# 导出 AssignmentPacket v1.0 作业包（默认 questions_only；仅人工核对后可加 --human-confirmed）
coursehub export-assignment --course demo-calculus --source homework_set --id 1 --out ./pkt_dir --json

# 确定性渲染 PromptEnvelope v1.0 为 Markdown
coursehub prompt-render --envelope contracts/fixtures/valid/prompt_explain.json --out ./prompt.md --json

# 导入 CourseInboxManifest v1.0 目录包与重建全文索引
coursehub import-manifest ./bundle_dir --json
coursehub reindex --json
```

### 2. 本地 `stdio` MCP Server（`coursehub-mcp`）

`backend/app/mcp_server.py` 仅通过标准输入输出（`stdio`）运行 JSON-RPC 2.0，**绝不监听任何 TCP/HTTP 端口**：

- **6 个只读检索工具**（底层 SQLite `?mode=ro`）：`list_courses`、`search_kb`、`read_kb_document`、`get_course_radar`、`get_timeline`、`render_prompt_envelope`。
- **3 个受审草稿提案工具**（仅写隔离表 `agent_draft_proposals`，不触碰正式表）：`propose_quiz_cards`、`propose_study_note`、`list_draft_proposals`。

---

## 核心子系统与独立子包

- **双轨文档汇编（`doc_composer/`）**：独立无 UI Python 子包。轨道 1 支持 `md` / 离线自包含可打印 `html` / Pandoc `.docx` / Typst `.pdf`；轨道 2（`merge_pdf`）支持多份 PDF（含 `soffice` 跨进程锁转换的 Office 文档）按页码范围截取合并，自动写入树形书签 TOC 与统一页脚页码。
- **考前总览 / 水课红线 / 全局时间轴**：支持 `exam_sprint` / `essay_project` / `pass_fail` 三种课型、学期归档只读保护、红线与 DDL 雷达及 RFC 5545 `.ics` 日历导出。
- **三源命中 / 全键盘刷题 / 定时模考 / FSRS**：仅消费真实题源（不编造仿真模拟题），跨 ≥2 类真实来源自动聚合 S 级命中，结合 FSRS 间隔复习调度。
- **5 格式统一知识库阅览室**：覆盖 PDF / Office / Markdown（离线 KaTeX + Mermaid）/ 图片 / 代码 Notebook，前端构建门禁确保 `cdn_hits: 0`。

---

## CourseKit 开源生态

CourseHub 与以下开源项目通过标准化离线 JSON Schema 与统一 CLI 退出码解耦协作：

| 项目 | 职责 | 协议 |
| --- | --- | --- |
| [**coursekit-contracts**](https://github.com/sqxart/coursekit-contracts) | 跨项目数据契约真源（`CourseInboxManifest`、`AssignmentPacket`、`PromptEnvelope`、`CLIEnvelope`）与黄金 Fixtures | MIT |
| [**exam-sprint-workbench** (CourseHub)](https://github.com/sqxart/exam-sprint-workbench) | 本项目：本地课程知识库、考纲锁定、B 站分 P 筛课、双轨汇编、题库/FSRS 与作业包交接 | AGPL-3.0-only |
| [**inkdraft-studio** (InkDraft Studio)](https://github.com/sqxart/inkdraft-studio) | 纯 CPU 矢量手写实验报告与理工科作业渲染工作室，直接承接 CourseHub 已人工确认的 `AssignmentPacket v1.0` | AGPL-3.0-or-later |

---

## 开源许可、安全与贡献

- 本项目源码以 **[GNU AGPL-3.0-only](LICENSE)** 发布；随包 KaTeX 本地数学字体遵循 **[SIL OFL 1.1](OFL.txt)**，完整第三方依赖与许可声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 安全边界与漏洞上报渠道见 [SECURITY.md](SECURITY.md)，贡献指南见 [CONTRIBUTING.md](CONTRIBUTING.md)，项目架构与演进记录见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 与 [docs/STATE.md](docs/STATE.md)。

---
name: course-hub
description: 操作 CourseHub 本地课程知识库、双轨文档汇编、作业包交接与只读 stdio MCP 检索。当需要检索学生课程资料、组装防跑偏 PromptEnvelope、导出汇编文档、交接 AssignmentPacket 给 InkDraft，或通过 CLI/MCP 只读读取课内知识库时使用。
---

# CourseHub Agent Skill (`course-hub`)

CourseHub 是本地优先的大学生课程知识库与备考工作台。任何 Agent（通过 CLI 或只读 MCP）调用本技能时，**严禁向外部教学平台写回数据，严禁编造未给出依据的仿真模拟题**。

---

## 1. 只读 `stdio` MCP 工具白名单（`coursehub-mcp`）

`coursehub-mcp` 仅通过标准输入输出（`stdio`）运行，**不监听任何 TCP/HTTP 端口**，且底层以 SQLite `?mode=ro` 只读模式连接，绝不暴露写库/导入/删除/爬取工具：

| 工具名 | 用途 | 关键参数 |
|---|---|---|
| `list_courses` | 列出已建档课程 | `include_archived`, `semester`, `course_type` |
| `search_kb` | 跨课全文检索 `global_kb_fts`（支持二元中文分词） | `query`, `course_slug`, `kind`, `limit` |
| `read_kb_document` | 读取单篇文档正文片段与出处锚点 | `course_slug`, `doc_id`, `max_chars` |
| `get_course_radar` | 查询水课考核红线与 DDL 雷达 | `course_slug` |
| `get_timeline` | 查询全局未归档课程时间轴 | `course_slug`, `include_completed` |
| `render_prompt_envelope` | 生成通过契约校验、零 API Key 的 `PromptEnvelope v1.0` | `course_slug`, `doc_id`, `question_id`, `task_kind` |

---

## 2. `coursehub` CLI `--json` 标准调用流

所有命令统一支持 `--json`，输出遵循 `contracts/schemas/cli-envelope.schema.json`（`CLIEnvelope v1.0`，UTF-8 无 BOM）：

```bash
# 1) 本地环境体检（确认 bili / 7z / soffice / pandoc / typst 可用性及降级策略）
coursehub doctor --json

# 2) 跨课全文检索（支持两字中文词）
coursehub search "切比雪夫" --course probability-a --json

# 3) 双轨汇编导出（轨道 1: md / html / docx / pdf；轨道 2: merge_pdf）
coursehub compose --course demo-calculus --plan "doc1,doc2" --format html --out ./out.html --json
# 严格模式下缺少 pandoc/typst/soffice 返回退出码 8；非严格模式自动降级为 md/html

# 4) 导出作业包（供 InkDraft 手写渲染；默认 stage="questions_only"）
coursehub export-assignment --course demo-calculus --source homework_set --id 1 --out ./pkt_dir --json
# 仅在提供解答且人工核对确认后才可追加 --human-confirmed（否则退码 7 PACKET_NOT_READY）：
coursehub export-assignment --course demo-calculus --source homework_set --id 1 --out ./pkt_dir --solved-from ./solved.md --human-confirmed --json

# 5) 确定性渲染 PromptEnvelope v1.0（逐字节校验契约且禁止含 api_key）
coursehub prompt-render --envelope ./prompt.json --out ./prompt.md --json

# 6) 导入 CourseInboxManifest v1.0 目录包与重建全文索引
coursehub import-manifest ./bundle_dir --json
coursehub reindex --json
```

### 备考导出预设

```bash
coursehub compose --course demo-calculus --plan ./questions.json --preset concise-quiz --out workspace_data/exports/题库.docx --json
coursehub compose --course demo-calculus --plan ./notes.json --preset mobile-commute --out workspace_data/exports/通读.pdf --json
coursehub compose --course demo-calculus --plan ./chapters.json --preset chapter-split-bundle --out workspace_data/exports/分章合订本.pdf --json
```

| 预设 | 产物 | 可显式指定的 `--format` |
|---|---|---|
| `concise-quiz` | Word 与 PDF，选择题勾选正确选项，判断题在题干末尾标对错 | `docx`、`pdf` |
| `mobile-commute` | 105 × 186 mm 竖屏 PDF，突出核心口令、考点、译文及笔记 | `pdf`、`html` |
| `chapter-split-bundle` | 分章 PDF、带书签和总页码的合订本 PDF，以及包含全部 PDF 的 ZIP | `merge_pdf`、`pdf` |

题单可用 `{"items":[{"type":"question","question_id":1}]}` 引用库内题目。自由文本可使用 `type: "markdown"` 与 `content_markdown`。分章计划可通过 `chapter` 指定章名，也可使用 `ch01` 锚点或以 `第一章` 开头的标题。主产物见 `data.output_path`，其余文件见 `data.extra_artifacts`，均写到 `--out` 同目录。缺 Typst 时，题库和通读的 PDF 由离线 HTML 替代，分章文字资料用 PyMuPDF 排为 A4。需要 Typst 的严格导出缺依赖时返回退出码 `8`。

### 按范围取题、补解与出稿

1. **取题**。从 `homework_set`、`inbox_item` 或 `--packet-dir` 提取题单。`extract-only` 生成清除解答的题包和 `题单.md`。已有题包默认原地写回，保留原包请指定 `--packet-out`。

   ```bash
   coursehub solve-sheet --course demo-calculus --source homework_set --id 1 --mode extract-only --out-dir workspace_data/exports/作业一/题单 --json
   ```

2. **补解**。按题单中的 `qid` 准备 UTF-8 JSON，例如 `{"answers":{"1":{"standard_solution":"逐步推导……","detailed_explanation":"适用条件……","final_answer":"结论……"}}}`。Markdown 每题以 `## <qid>` 开头，随后分行写 `【规范作答】`、`【详解】`、`【最终答案】` 及其正文。配图用 `figures` 数组，`path` 指向包内 `assets/` 中已有图片，`placement` 取 `stem`、`solution` 或 `explanation`。

3. **出稿**。选择 `--items 1,3,5-8`、`--chapter "极限"` 或省略范围取全部题目。单个标记优先匹配精确题号，数字区间按原包序号（从 1 起）。`--solutions-from` 可省略以重排已有解答。写回时保留未选题，选中题的规范作答、详解及结论驱动 Word 和印刷 PDF。缺 Typst 时提供离线 HTML，`--strict` 则返回 8。

   ```bash
   coursehub solve-sheet --packet-dir workspace_data/exports/作业一/题单/packet --solutions-from answers.md --items 1 --out-dir workspace_data/exports/作业一/成品 --with-submit-pack --json
   ```

   每次写回默认清除人工确认。逐题核对后，用同一范围加 `--human-confirmed` 重跑，把返回的 `packet_dir` 交给 InkDraft 生成手写 PDF。`--with-submit-pack` 输出粘贴文本、提交步骤和 `delivery-manifest.json`，有印刷 PDF 时还输出逐页 PNG。为每次作业指定独立成品目录，重跑会替换同名成品。

---

## 3. CLI 退出码（0~9）与处置规则

| 退出码 | 错误类型 | 标准处置 |
|---|---|---|
| `0` | `OK` | 正常读取 `data` 字段 |
| `1` | `INTERNAL` | 内部异常，读取 `error.message` 与 `error.remediation` 排查 |
| `2` | `USAGE` | 参数/路径错误或 `argparse` 校验失败，修正命令参数后重试 |
| `3` | `AUTH_CHALLENGE` | 鉴权挑战（仅上游采集侧触发，停止自动重试并提示用户） |
| `4` | `ANTI_SPIDER` | 反爬风控（停止请求并提示用户） |
| `5` | `BUSY` | SQLite 忙锁冲突，关闭占用进程或稍后重试 |
| `6` | `CONTRACT_INVALID` | 未通过 `contracts/schemas/*.schema.json` 校验或包含敏感字段（如 `api_key`） |
| `7` | `PACKET_NOT_READY` | 未提供/核对有效解答时禁止标为 `solved` / `human_confirmed` |
| `8` | `DEPENDENCY_MISSING` | `--strict` 或 `--require-7z` 模式下缺少外部依赖；去掉 `--strict` 可触发纯本地降级 |
| `9` | `PARTIAL` | 批量导入部分条目失败，需人工检查 `data.errors` |

---

## 4. 不可违背的红线

1. **禁止写学习通 / 外部平台**：Agent 绝不得向学习通或学校教务系统执行提交作业、刷课、签到等写操作。
2. **严禁编造仿真模拟题**：所有题目、考点与上下文信封必须锚定 `kb_documents` / `quiz_questions` 真实来源，`constraints.forbid_fabricated_questions` 恒为 `true`。
3. **零密钥泄漏**：`PromptEnvelope` 与 `coursehub doctor` 输出严禁包含任何 `api_key`、Token、Cookie 或个人隐私路径。
4. **未核对不出稿**：向 `InkDraft` 交接 `AssignmentPacket` 时，未经人工明确核对解答，严禁设置 `human_confirmed: true`。

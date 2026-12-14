# 参与贡献

感谢关注并参与 CourseHub（`exam-sprint-workbench`）。本项目采用本地优先架构，面向高校真实课程资料与离线学习场景。提交改动前请先阅读以下约定。

## 本地开发环境

要求 Python 3.11+ 与 Node.js 20+（CI 使用 Python 3.12 与 Node.js 22）。

### 后端（Python + FastAPI + SQLite）

```powershell
python -X utf8 -m venv .venv
.\.venv\Scripts\python.exe -X utf8 -m pip install -r backend/requirements.txt
# RapidOCR 元数据会引入 opencv-python，须保持仅安装 headless 轮包
.\.venv\Scripts\python.exe -X utf8 -m pip uninstall -y opencv-python
.\.venv\Scripts\python.exe -X utf8 -m pip install --force-reinstall --no-deps 'opencv-python-headless>=4.9.0'
```

### 前端（React + Vite + TypeScript）

```powershell
Set-Location frontend
npm ci
npm run dev
```

前端开发服务默认监听 `127.0.0.1:5173`，并将 `/api` 代理到后端 `127.0.0.1:8765`。

## 必跑验证命令

提交 Pull Request 前请在仓库根目录确认全部检查通过：

```powershell
# 1. 后端全量测试
.\.venv\Scripts\python.exe -X utf8 -m pytest backend/tests -v

# 2. 前端类型检查、生产构建与离线零 CDN 门禁
Set-Location frontend; npx tsc --noEmit; npm run build; npm run check:bundle
```

如需构建 Windows x64 绿色便携包，先安装桌面附加依赖 `pip install '.[desktop]'` 并重新清理 `opencv-python`，随后运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File packaging/build_windows_exe.ps1 -RequireClean
```

## 工程与隐私底线

1. **外部源目录严格只读**：所有落盘操作必须经过 `backend/app/config.py` 的 `assert_safe_write_path` 边界守卫，禁止向 `COURSEHUB_REPLAY_ROOT` / `COURSEHUB_QUIZ_ROOT` 写入或创建临时文件。
2. **离线与零 CDN**：前端构建产物不得引入任何外部 CDN 脚本、样式或字体（由 `npm run check:bundle` 强拦截）。
3. **不编造真题、严守人工确认门禁**：所有题目与上下文包必须锚定真实资料源；向 InkDraft 交接 `AssignmentPacket` 时，未经人工核对严禁置 `review.human_confirmed = true`。
4. **零敏感信息入库**：测试样例、文档与截图一律使用合成数据，禁止提交真实姓名、学号、教师姓名、本机绝对路径、私有凭据或 `workspace_data/` 运行态数据库。
5. **跨仓契约同步**：`contracts/` 受 `contracts/contracts.lock.json` 逐字节 SHA-256 锁定，契约变更应先提交至 [coursekit-contracts](https://github.com/sqxart/coursekit-contracts) 再同步回本仓。

## Commit 信息与许可协议

- 推荐使用 Conventional Commits 前缀：`feat(...)`、`fix(...)`、`docs(...)`、`refactor(...)`、`test(...)`、`ci(...)`。
- 本项目以 **GNU AGPL-3.0-only** 开源发布，提交贡献即表示你同意所提交代码在相同许可条款下分发。

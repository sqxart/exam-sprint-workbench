# 安全策略

## 安全边界设计

CourseHub 以本地单机运行为默认边界，核心防线如下：

- **只读外部资料隔离**：`backend/app/config.py` 对写入路径做符号链接解析与数据根归属检查，拦截任何越界写盘或向只读课程资料源的写入行为。
- **凭据存储与脱敏**：BYOM 模型 API Key 仅保存于操作系统凭据库（`keyring`），配置接口仅返回脱敏掩码；日志、双存储镜像、`PromptEnvelope` 与 MCP 草稿提案均执行敏感凭据脱敏。
- **本地监听与协议守卫**：桌面壳仅绑定 `127.0.0.1`，冻结态关闭 `/docs`、`/redoc` 与 `/openapi.json`，WebView2 拦截 `javascript:` / `data:` / `blob:` 等非同源高危导航。
- **受控 MCP 通道**：`coursehub-mcp` 仅运行于本地 `stdio`，不监听网络端口；原有 6 个工具为 SQLite `?mode=ro` 只读查询，新增提案工具仅写入隔离待审表（64 KiB 上限、凭据脱敏），严禁直写正式课程或题库表。
- **离线零外链与压缩包防护**：前端强制 0 CDN 离线构建；7-Zip / ZIP 解压与 `.esw.zip` 备份还原内置路径穿越（ZipSlip）与并发独占锁防护。

## 支持版本

| 版本 | 安全修复支持 |
| :--- | :---: |
| `3.3.x` | 支持 |
| `< 3.3.0` | 不支持 |

## 报告安全漏洞或隐私问题

如果你发现路径穿越、凭据泄露、WebView2 导航绕过、MCP 权限越界、依赖供应链隐患或仓库内残留隐私信息，**请勿在公开 Issue 中直接披露利用细节**。

请通过私密渠道提交：

- **GitHub Security Advisories**：<https://github.com/sqxart/exam-sprint-workbench/security/advisories/new>

报告时请尽量附带：

1. 影响版本与运行形态（Windows 便携包 / 源码运行 / CLI / MCP）；
2. 涉及的模块路径、接口或触发条件；
3. 最小复现步骤（请使用脱敏或合成数据，勿附真实 API Key、Cookie 或个人文件）。

维护者将在收到报告后的 7 个工作日内确认响应，并在修复合入及发布新版本后再协调公开披露。

"""CourseHub stdio MCP Server（纯标准输入输出 JSON-RPC 2.0：只读知识检索 + 隔离待审核草稿回写）。"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from . import __version__, config
from .database import get_connection, init_db
from .services import (
    capabilities_service,
    draft_proposal_service,
    kb_reader_service,
    prompt_render_service,
    radar_service,
)

SERVER_INFO = {"name": "coursehub-mcp", "version": __version__}
SUPPORTED_PROTOCOL = "2024-11-05"

CORE_READONLY_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "list_courses",
        "description": "只读列出 CourseHub 已建档课程（支持按学期、课型或是否含归档课程过滤）。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "include_archived": {"type": "boolean", "default": False},
                "semester": {"type": "string"},
                "course_type": {"type": "string", "enum": ["exam_sprint", "essay_project", "pass_fail"]},
            },
        },
    },
    {
        "name": "search_kb",
        "description": "只读跨课程全文检索 global_kb_fts（支持二元中文分词）。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "course_slug": {"type": "string"},
                "kind": {"type": "string"},
                "include_archived": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10},
            },
        },
    },
    {
        "name": "read_kb_document",
        "description": "只读获取指定课程下单个知识库文档的正文片段、定位锚点与预览元数据。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["course_slug", "doc_id"],
            "properties": {
                "course_slug": {"type": "string", "minLength": 1},
                "doc_id": {"type": "string", "minLength": 1},
                "max_chars": {"type": "integer", "minimum": 100, "maximum": 32000, "default": 6000},
            },
        },
    },
    {
        "name": "get_course_radar",
        "description": "只读查询课程水课考核红线清单与 DDL 雷达。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["course_slug"],
            "properties": {
                "course_slug": {"type": "string", "minLength": 1},
            },
        },
    },
    {
        "name": "get_timeline",
        "description": "只读查询跨课程全局时间轴（自动过滤已归档课程）。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "course_slug": {"type": "string"},
                "include_completed": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "render_prompt_envelope",
        "description": "只读构造并通过契约校验 PromptEnvelope v1.0（永不含 API Key），输出标准 Markdown。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["course_slug"],
            "properties": {
                "course_slug": {"type": "string", "minLength": 1},
                "doc_id": {"type": "string"},
                "question_id": {"type": "integer", "minimum": 1},
                "task_kind": {
                    "type": "string",
                    "enum": ["explain", "summarize", "check_solution", "formula_normalize", "condense_overflow", "custom"],
                    "default": "explain",
                },
                "instruction_markdown": {"type": "string", "default": ""},
                "max_chars": {"type": "integer", "minimum": 500, "maximum": 32000, "default": 6000},
            },
        },
    },
]

DRAFT_PROPOSAL_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "propose_quiz_cards",
        "description": "向隔离待审核池（agent_draft_proposals）提交题卡草稿，严禁直接写入正式题库，须经用户在界面审核采纳后生效。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["course_slug", "cards"],
            "properties": {
                "course_slug": {"type": "string", "minLength": 1},
                "title": {"type": "string", "maxLength": 160},
                "summary": {"type": "string", "maxLength": 500},
                "source_agent": {"type": "string", "maxLength": 80, "default": "mcp"},
                "cards": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": draft_proposal_service.MAX_QUIZ_CARDS_PER_PROPOSAL,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["question_type", "stem", "answer"],
                        "properties": {
                            "question_type": {
                                "type": "string",
                                "enum": ["single", "multi", "judge", "blank", "short", "calculation", "calc"],
                            },
                            "stem": {"type": "string", "minLength": 1, "maxLength": 4000},
                            "options": {"type": "array", "maxItems": 12},
                            "answer": {},
                            "explanation": {"type": "string", "maxLength": 4000, "default": ""},
                            "chapter_id": {"type": "integer", "minimum": 1},
                            "section_label": {"type": "string", "maxLength": 120, "default": ""},
                            "is_teacher_priority": {"type": "boolean", "default": False},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "propose_study_note",
        "description": "向隔离待审核池（agent_draft_proposals）提交课程学习笔记草稿，严禁直接写入正式知识库或章节，须经人工审核采纳后生效。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["course_slug", "title", "content_markdown"],
            "properties": {
                "course_slug": {"type": "string", "minLength": 1},
                "title": {"type": "string", "minLength": 1, "maxLength": 160},
                "content_markdown": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": draft_proposal_service.MAX_NOTE_CONTENT_CHARS,
                },
                "chapter_id": {"type": "integer", "minimum": 1},
                "tags": {
                    "type": "array",
                    "maxItems": draft_proposal_service.MAX_TAGS_COUNT,
                    "items": {"type": "string", "maxLength": 40},
                },
                "summary": {"type": "string", "maxLength": 500},
                "source_agent": {"type": "string", "maxLength": 80, "default": "mcp"},
            },
        },
    },
    {
        "name": "list_draft_proposals",
        "description": "只读查询隔离池中的 AI 待审核/已审草稿提案列表（支持按课程和状态筛选）。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "course_slug": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["pending_review", "approved", "rejected", "all"],
                    "default": "pending_review",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50},
            },
        },
    },
]

# 保持既有符号名称向后兼容：所有暴露工具均禁止直接修改正式课程/题库/考纲表。
READONLY_TOOL_SCHEMAS: list[dict[str, Any]] = [*CORE_READONLY_TOOL_SCHEMAS, *DRAFT_PROPOSAL_TOOL_SCHEMAS]


def _open_draft_write_conn() -> sqlite3.Connection:
    """仅用于向隔离草稿表 agent_draft_proposals 写入提案的连接，严禁在未初始化目录空建库。"""
    db_path = config._data_root() / "workbench.db"
    if not db_path.is_file():
        raise FileNotFoundError("工作台数据库尚未初始化，请先启动服务或运行 coursehub 导入课程")
    init_db(db_path)
    return get_connection(db_path)


def _open_readonly_conn() -> sqlite3.Connection:
    """以 SQLite ?mode=ro 只读模式打开工作台数据库，不触发目录创建且在引擎层杜绝任何写入。"""
    db_path = config._data_root() / "workbench.db"
    if not db_path.is_file():
        raise FileNotFoundError("工作台数据库尚未初始化，请先启动服务或运行 coursehub 导入课程")
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _tool_list_courses(args: dict[str, Any]) -> dict[str, Any]:
    include_archived = bool(args.get("include_archived", False))
    semester = (args.get("semester") or "").strip()
    course_type = (args.get("course_type") or "").strip()
    clauses: list[str] = []
    params: list[Any] = []
    if not include_archived:
        clauses.append("is_archived = 0")
    if semester:
        clauses.append("semester = ?")
        params.append(semester)
    if course_type:
        clauses.append("course_type = ?")
        params.append(course_type)
    where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    with closing(_open_readonly_conn()) as conn:
        rows = conn.execute(
            f"""SELECT slug, name, short_name, course_type, semester, is_archived, exam_date, teacher
                FROM courses {where_sql}ORDER BY rowid""",
            params,
        ).fetchall()
    return {"courses": [dict(r) for r in rows]}


def _tool_search_kb(args: dict[str, Any]) -> dict[str, Any]:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ValueError("query 不能为空")
    with closing(_open_readonly_conn()) as conn:
        hits = capabilities_service.search_global_kb(
            conn,
            query,
            course_slug=args.get("course_slug"),
            kind=args.get("kind"),
            include_archived=bool(args.get("include_archived", False)),
            limit=int(args.get("limit") or 10),
        )
    return {"query": query, "total": len(hits), "hits": hits}


def _tool_read_kb_document(args: dict[str, Any]) -> dict[str, Any]:
    slug = str(args.get("course_slug") or "").strip()
    doc_id = str(args.get("doc_id") or "").strip()
    max_chars = max(100, min(32000, int(args.get("max_chars") or 6000)))
    with closing(_open_readonly_conn()) as conn:
        detail = kb_reader_service.get_kb_document_detail(conn, slug, doc_id)
    text = str(detail.get("content_text") or "")
    if len(text) > max_chars:
        detail["content_text"] = text[:max_chars] + "\n\n...（内容已按 max_chars 截断）"
        detail["truncated"] = True
    else:
        detail["truncated"] = False
    return detail


def _tool_get_course_radar(args: dict[str, Any]) -> dict[str, Any]:
    slug = str(args.get("course_slug") or "").strip()
    with closing(_open_readonly_conn()) as conn:
        return radar_service.get_course_radar(conn, slug)


def _tool_get_timeline(args: dict[str, Any]) -> dict[str, Any]:
    with closing(_open_readonly_conn()) as conn:
        items = radar_service.list_global_timeline(
            conn,
            include_completed=bool(args.get("include_completed", False)),
            course_slug=args.get("course_slug"),
        )
    return {"total": len(items), "items": items}


def _tool_render_prompt_envelope(args: dict[str, Any]) -> dict[str, Any]:
    slug = str(args.get("course_slug") or "").strip()
    max_chars = max(500, min(32000, int(args.get("max_chars") or 6000)))
    with closing(_open_readonly_conn()) as conn:
        built = kb_reader_service.build_prompt_envelope(
            conn,
            slug,
            task_kind=str(args.get("task_kind") or "explain"),
            instruction_markdown=str(args.get("instruction_markdown") or ""),
            doc_id=args.get("doc_id"),
            question_id=args.get("question_id"),
            max_chars=max_chars,
        )
    rendered_md = prompt_render_service.render_prompt_envelope_markdown(built["envelope"])
    return {
        "envelope": built["envelope"],
        "rendered_markdown": rendered_md,
    }


def _tool_propose_quiz_cards(args: dict[str, Any]) -> dict[str, Any]:
    slug = str(args.get("course_slug") or "").strip()
    cards = args.get("cards")
    if not isinstance(cards, list) or not cards:
        raise ValueError("cards 必须为非空数组")
    with closing(_open_draft_write_conn()) as conn:
        draft = draft_proposal_service.create_quiz_cards_proposal(
            conn,
            slug,
            cards,
            title=str(args.get("title") or ""),
            summary=str(args.get("summary") or ""),
            source_agent=str(args.get("source_agent") or "mcp"),
        )
    return {
        "draft_id": draft["id"],
        "course_slug": draft["course_slug"],
        "proposal_type": draft["proposal_type"],
        "status": draft["status"],
        "title": draft["title"],
        "summary": draft["summary"],
        "card_count": len(draft["payload"].get("cards") or []),
        "created_at": draft["created_at"],
        "notice": "题卡草稿已进入隔离审核池（pending_review），须在 CourseHub 界面人工采纳后才会写入正式题库。",
    }


def _tool_propose_study_note(args: dict[str, Any]) -> dict[str, Any]:
    slug = str(args.get("course_slug") or "").strip()
    raw_chapter = args.get("chapter_id")
    if raw_chapter is None:
        chapter_id = None
    elif isinstance(raw_chapter, int) and not isinstance(raw_chapter, bool) and raw_chapter > 0:
        chapter_id = raw_chapter
    else:
        raise ValueError("chapter_id 必须为正整数")
    tags = args.get("tags") if isinstance(args.get("tags"), list) else []
    with closing(_open_draft_write_conn()) as conn:
        draft = draft_proposal_service.create_study_note_proposal(
            conn,
            slug,
            title=str(args.get("title") or ""),
            content_markdown=str(args.get("content_markdown") or ""),
            chapter_id=chapter_id,
            tags=[str(t) for t in tags],
            summary=str(args.get("summary") or ""),
            source_agent=str(args.get("source_agent") or "mcp"),
        )
    return {
        "draft_id": draft["id"],
        "course_slug": draft["course_slug"],
        "proposal_type": draft["proposal_type"],
        "status": draft["status"],
        "title": draft["title"],
        "summary": draft["summary"],
        "created_at": draft["created_at"],
        "notice": "学习笔记草稿已进入隔离审核池（pending_review），须在 CourseHub 界面人工采纳后才会写入正式知识库。",
    }


def _tool_list_draft_proposals(args: dict[str, Any]) -> dict[str, Any]:
    slug = (args.get("course_slug") or "").strip() or None
    status = str(args.get("status") or "pending_review")
    if status not in ("pending_review", "approved", "rejected", "all"):
        raise ValueError("status 必须为 pending_review / approved / rejected / all")
    limit = int(args.get("limit") or 50)
    with closing(_open_readonly_conn()) as conn:
        return draft_proposal_service.list_draft_proposals(conn, slug, status=status, limit=limit)


_TOOL_DISPATCH = {
    "list_courses": _tool_list_courses,
    "search_kb": _tool_search_kb,
    "read_kb_document": _tool_read_kb_document,
    "get_course_radar": _tool_get_course_radar,
    "get_timeline": _tool_get_timeline,
    "render_prompt_envelope": _tool_render_prompt_envelope,
    "propose_quiz_cards": _tool_propose_quiz_cards,
    "propose_study_note": _tool_propose_study_note,
    "list_draft_proposals": _tool_list_draft_proposals,
}


def handle_rpc_request(request: dict[str, Any]) -> dict[str, Any] | None:
    """处理单条 MCP JSON-RPC 2.0 请求，通知消息返回 None。"""
    req_id = request.get("id")
    method = str(request.get("method") or "")
    raw_params = request.get("params")
    params = {} if raw_params is None else raw_params

    if method == "notifications/initialized":
        return None
    if req_id is None and method.startswith("notifications/"):
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if not isinstance(params, dict):
        return err(-32602, "Invalid params: expected object")

    if method == "initialize":
        client_proto = str(params.get("protocolVersion") or SUPPORTED_PROTOCOL)
        return ok(
            {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": READONLY_TOOL_SCHEMAS})
    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments")
        if tool_args is None:
            tool_args = {}
        if not isinstance(tool_args, dict):
            return err(-32602, "Invalid arguments: expected object")
        handler = _TOOL_DISPATCH.get(tool_name)
        if handler is None:
            return ok(
                {
                    "isError": True,
                    "content": [{"type": "text", "text": f"拒绝调用：只读 MCP 未暴露工具 '{tool_name}'"}],
                }
            )
        try:
            payload = handler(tool_args)
            return ok(
                {
                    "isError": False,
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "structuredContent": payload,
                }
            )
        except Exception as exc:  # noqa: BLE001
            return ok(
                {
                    "isError": True,
                    "content": [{"type": "text", "text": f"工具执行失败：{exc}"}],
                }
            )

    return err(-32601, f"Method not found: {method}")


def main() -> int:
    """通过标准输入输出运行只读 MCP Server（严禁打开任何网络端口）。"""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        if not isinstance(request, dict):
            continue
        response = handle_rpc_request(request)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

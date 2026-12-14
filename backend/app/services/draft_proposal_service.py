"""MCP 安全草稿回写隔离池与人工审核采纳服务（严禁外部 Agent 直接写正式业务表）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .. import config
from ..database import ensure_course_mutable
from ..models.schemas import QuizAnswer, QuizOption, QuizQuestionCreateRequest, QuestionType
from ..search import kb_index
from . import quiz_service
from .ingestion import redact_credentials
from .mirror import sync_course_mirror

ProposalType = Literal["quiz_cards", "study_note"]
ProposalStatus = Literal["pending_review", "approved", "rejected"]

MAX_PROPOSAL_PAYLOAD_BYTES = 64 * 1024
MAX_QUIZ_CARDS_PER_PROPOSAL = 20
MAX_NOTE_CONTENT_CHARS = 24_000
MAX_TITLE_CHARS = 160
MAX_SUMMARY_CHARS = 500
MAX_REVIEW_NOTE_CHARS = 500
MAX_SOURCE_AGENT_CHARS = 80
MAX_PENDING_PROPOSALS_PER_COURSE = 200
MAX_CARD_STEM_CHARS = 4_000
MAX_CARD_EXPLANATION_CHARS = 4_000
MAX_TAGS_COUNT = 12


class DraftStatusConflictError(ValueError):
    """草稿已被采纳或丢弃，禁止重复审核或二次入库。"""


class DraftCardInput(BaseModel):
    """外部 Agent 提交的单张待审核题卡结构。"""

    model_config = ConfigDict(extra="forbid")
    question_type: QuestionType
    stem: str = Field(min_length=1, max_length=MAX_CARD_STEM_CHARS)
    options: list[QuizOption | str] = Field(default_factory=list, max_length=12)
    answer: QuizAnswer
    explanation: str = Field(default="", max_length=MAX_CARD_EXPLANATION_CHARS)
    chapter_id: int | None = Field(default=None, gt=0)
    section_label: str = Field(default="", max_length=120)
    is_teacher_priority: bool = False


class QuizCardsDraftPayload(BaseModel):
    """题卡类草稿的严格载荷契约。"""

    model_config = ConfigDict(extra="forbid")
    cards: list[DraftCardInput] = Field(min_length=1, max_length=MAX_QUIZ_CARDS_PER_PROPOSAL)


class StudyNoteDraftPayload(BaseModel):
    """课程学习笔记类草稿的严格载荷契约。"""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    content_markdown: str = Field(min_length=1, max_length=MAX_NOTE_CONTENT_CHARS)
    chapter_id: int | None = Field(default=None, gt=0)
    tags: list[str] = Field(default_factory=list, max_length=MAX_TAGS_COUNT)


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _sanitize_source_agent(source_agent: str) -> str:
    cleaned = redact_credentials((source_agent or "mcp").strip())[:MAX_SOURCE_AGENT_CHARS]
    return cleaned or "mcp"


def _sanitize_answer(answer: QuizAnswer) -> QuizAnswer:
    if isinstance(answer, bool):
        return answer
    if isinstance(answer, list):
        cleaned = [redact_credentials(str(item).strip()) for item in answer if str(item).strip()]
        if not cleaned:
            raise ValueError("题目答案列表不能为空")
        return cleaned
    cleaned_str = redact_credentials(str(answer).strip())
    if not cleaned_str:
        raise ValueError("题目答案不能为空")
    return cleaned_str


def _sanitize_options(options: list[QuizOption | str]) -> list[dict[str, str]]:
    parsed = quiz_service._options(options)
    return [
        {
            "key": redact_credentials(opt.key.strip())[:16],
            "text": redact_credentials(opt.text.strip())[:1000],
        }
        for opt in parsed
    ]


def _serialize_and_check_payload(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    if len(raw.encode("utf-8")) > MAX_PROPOSAL_PAYLOAD_BYTES:
        raise ValueError(f"草稿载荷体积超过上限（最大 {MAX_PROPOSAL_PAYLOAD_BYTES // 1024} KiB）")
    return raw


def _check_pending_quota(conn: sqlite3.Connection, slug: str) -> None:
    count = int(
        conn.execute(
            "SELECT COUNT(*) FROM agent_draft_proposals WHERE course_slug=? AND status='pending_review'",
            (slug,),
        ).fetchone()[0]
    )
    if count >= MAX_PENDING_PROPOSALS_PER_COURSE:
        raise ValueError(f"当前课程待审核 AI 草稿已达上限（{MAX_PENDING_PROPOSALS_PER_COURSE} 条），请先在界面审核清理")


def _require_chapter_if_given(conn: sqlite3.Connection, slug: str, chapter_id: int | None) -> None:
    if chapter_id is None:
        return
    row = conn.execute(
        "SELECT 1 FROM chapters WHERE course_slug=? AND id=?",
        (slug, chapter_id),
    ).fetchone()
    if row is None:
        raise ValueError(f"课程 {slug} 中不存在章节 ID {chapter_id}")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except json.JSONDecodeError:
        payload = {}
    try:
        result = json.loads(row["result_json"] or "{}")
    except json.JSONDecodeError:
        result = {}
    return {
        "id": int(row["id"]),
        "course_slug": row["course_slug"],
        "proposal_type": row["proposal_type"],
        "source_agent": row["source_agent"],
        "title": row["title"],
        "summary": row["summary"],
        "payload": payload,
        "status": row["status"],
        "review_note": row["review_note"],
        "result": result,
        "created_at": row["created_at"],
        "reviewed_at": row["reviewed_at"],
    }


def create_quiz_cards_proposal(
    conn: sqlite3.Connection,
    slug: str,
    cards: list[dict[str, Any]],
    *,
    title: str = "",
    summary: str = "",
    source_agent: str = "mcp",
) -> dict[str, Any]:
    """校验题卡草稿并仅写入隔离表 agent_draft_proposals（status='pending_review'）。"""
    try:
        validated = QuizCardsDraftPayload.model_validate({"cards": cards})
    except ValidationError as exc:
        raise ValueError(f"题卡草稿格式校验失败：{exc.errors()[0]['msg']}") from exc

    normalized_cards: list[dict[str, Any]] = []
    for card in validated.cards:
        stem = redact_credentials(card.stem.strip())
        if not stem:
            raise ValueError("题干不能为空")
        ans = _sanitize_answer(card.answer)
        opts = _sanitize_options(card.options)
        # 复核正式题库建题模型，确保未来采纳时必定合法。
        QuizQuestionCreateRequest(
            question_type=card.question_type,
            stem=stem,
            options=opts,
            answer=ans,
            explanation=redact_credentials(card.explanation.strip()),
            chapter_id=card.chapter_id,
            section_label=redact_credentials(card.section_label.strip()),
            is_teacher_priority=card.is_teacher_priority,
            source_origin="custom",
        )
        normalized_cards.append(
            {
                "question_type": card.question_type,
                "stem": stem,
                "options": opts,
                "answer": ans,
                "explanation": redact_credentials(card.explanation.strip()),
                "chapter_id": card.chapter_id,
                "section_label": redact_credentials(card.section_label.strip()),
                "is_teacher_priority": bool(card.is_teacher_priority),
            }
        )

    payload_dict = {"cards": normalized_cards}
    payload_json = _serialize_and_check_payload(payload_dict)
    clean_title = redact_credentials((title or "").strip())[:MAX_TITLE_CHARS] or f"AI 建议题卡（{len(normalized_cards)} 题）"
    clean_summary = redact_credentials((summary or "").strip())[:MAX_SUMMARY_CHARS] or (
        f"包含 {len(normalized_cards)} 道待审核题目，首题：{normalized_cards[0]['stem'][:60]}"
    )
    agent = _sanitize_source_agent(source_agent)

    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        ensure_course_mutable(conn, slug)
        _check_pending_quota(conn, slug)
        for card in normalized_cards:
            _require_chapter_if_given(conn, slug, card["chapter_id"])
        now = _now_iso()
        cur = conn.execute(
            """INSERT INTO agent_draft_proposals(
                   course_slug, proposal_type, source_agent, title, summary,
                   payload_json, status, created_at
               ) VALUES (?,?,?,?,?,?,'pending_review',?)""",
            (slug, "quiz_cards", agent, clean_title, clean_summary, payload_json, now),
        )
        row = conn.execute("SELECT * FROM agent_draft_proposals WHERE id=?", (cur.lastrowid,)).fetchone()
    return _row_to_dict(row)


def create_study_note_proposal(
    conn: sqlite3.Connection,
    slug: str,
    *,
    title: str,
    content_markdown: str,
    chapter_id: int | None = None,
    tags: list[str] | None = None,
    summary: str = "",
    source_agent: str = "mcp",
) -> dict[str, Any]:
    """校验课程笔记草稿并仅写入隔离表 agent_draft_proposals（status='pending_review'）。"""
    clean_tags = [
        redact_credentials(str(tag).strip())[:40]
        for tag in (tags or [])
        if str(tag).strip()
    ]
    try:
        validated = StudyNoteDraftPayload.model_validate(
            {
                "title": (title or "").strip(),
                "content_markdown": (content_markdown or "").strip(),
                "chapter_id": chapter_id,
                "tags": clean_tags,
            }
        )
    except ValidationError as exc:
        raise ValueError(f"学习笔记草稿格式校验失败：{exc.errors()[0]['msg']}") from exc

    clean_title = redact_credentials(validated.title.strip())[:MAX_TITLE_CHARS]
    clean_content = redact_credentials(validated.content_markdown.strip())
    if not clean_title or not clean_content:
        raise ValueError("笔记标题与正文均不能为空")

    payload_dict = {
        "title": clean_title,
        "content_markdown": clean_content,
        "chapter_id": validated.chapter_id,
        "tags": validated.tags,
    }
    payload_json = _serialize_and_check_payload(payload_dict)
    clean_summary = redact_credentials((summary or "").strip())[:MAX_SUMMARY_CHARS] or clean_content.splitlines()[0][:120]
    agent = _sanitize_source_agent(source_agent)

    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        ensure_course_mutable(conn, slug)
        _check_pending_quota(conn, slug)
        _require_chapter_if_given(conn, slug, validated.chapter_id)
        now = _now_iso()
        cur = conn.execute(
            """INSERT INTO agent_draft_proposals(
                   course_slug, proposal_type, source_agent, title, summary,
                   payload_json, status, created_at
               ) VALUES (?,?,?,?,?,?,'pending_review',?)""",
            (slug, "study_note", agent, clean_title, clean_summary, payload_json, now),
        )
        row = conn.execute("SELECT * FROM agent_draft_proposals WHERE id=?", (cur.lastrowid,)).fetchone()
    return _row_to_dict(row)


def list_draft_proposals(
    conn: sqlite3.Connection,
    slug: str | None = None,
    *,
    status: Literal["pending_review", "approved", "rejected", "all"] = "pending_review",
    limit: int = 50,
) -> dict[str, Any]:
    """只读列出课程或全局的 AI 草稿提案及待审核数量（兼容只读连接）。"""
    limit = max(1, min(200, int(limit)))
    if slug:
        if conn.execute("SELECT 1 FROM courses WHERE slug=?", (slug,)).fetchone() is None:
            raise KeyError("课程不存在")

    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_draft_proposals'"
    ).fetchone()
    if table_exists is None:
        return {"course_slug": slug or "", "pending_count": 0, "total": 0, "drafts": []}

    clauses: list[str] = []
    params: list[Any] = []
    if slug:
        clauses.append("course_slug = ?")
        params.append(slug)
    if status != "all":
        clauses.append("status = ?")
        params.append(status)
    where_sql = f"WHERE {' AND '.join(clauses)} " if clauses else ""

    rows = conn.execute(
        f"SELECT * FROM agent_draft_proposals {where_sql}ORDER BY id DESC LIMIT ?",
        (*params, limit),
    ).fetchall()

    if slug:
        pending_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM agent_draft_proposals WHERE course_slug=? AND status='pending_review'",
                (slug,),
            ).fetchone()[0]
        )
    else:
        pending_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM agent_draft_proposals WHERE status='pending_review'"
            ).fetchone()[0]
        )

    items = [_row_to_dict(row) for row in rows]
    return {
        "course_slug": slug or "",
        "pending_count": pending_count,
        "total": len(items),
        "drafts": items,
    }


def approve_draft_proposal(
    conn: sqlite3.Connection,
    slug: str,
    draft_id: int,
    *,
    review_note: str = "",
) -> dict[str, Any]:
    """人工审核采纳草稿：原子写入正式题库（quiz_questions+fsrs_states）或课程笔记。"""
    clean_note = redact_credentials((review_note or "").strip())[:MAX_REVIEW_NOTE_CHARS]

    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        ensure_course_mutable(conn, slug)
        row = conn.execute(
            "SELECT * FROM agent_draft_proposals WHERE id=? AND course_slug=?",
            (draft_id, slug),
        ).fetchone()
        if row is None:
            raise KeyError("该课程下不存在指定草稿")
        if row["status"] != "pending_review":
            raise DraftStatusConflictError(f"草稿 #{draft_id} 当前状态为 {row['status']}，不可重复采纳")

        payload = json.loads(row["payload_json"] or "{}")
        proposal_type = row["proposal_type"]
        result: dict[str, Any] = {}

        if proposal_type == "quiz_cards":
            raw_cards = payload.get("cards") if isinstance(payload, dict) else None
            if not isinstance(raw_cards, list) or not raw_cards:
                raise ValueError("题卡草稿内容为空，无法采纳")
            inserted_ids: list[int] = []
            for card in raw_cards:
                req = QuizQuestionCreateRequest(
                    question_type=card["question_type"],
                    stem=card["stem"],
                    options=card.get("options") or [],
                    answer=card["answer"],
                    explanation=card.get("explanation") or "",
                    chapter_id=card.get("chapter_id"),
                    section_label=card.get("section_label") or "",
                    is_teacher_priority=bool(card.get("is_teacher_priority", False)),
                    source_origin="custom",
                )
                quiz_service._require_chapter(conn, slug, req.chapter_id)
                qid = quiz_service._insert_question(
                    conn,
                    slug,
                    req,
                    origin="custom",
                    source=f"mcp_draft:{draft_id}",
                    is_teacher_priority=req.is_teacher_priority,
                )
                inserted_ids.append(int(qid))
            result = {
                "target": "quiz_questions",
                "inserted_count": len(inserted_ids),
                "inserted_question_ids": inserted_ids,
            }
        elif proposal_type == "study_note":
            note_title = redact_credentials(str(payload.get("title") or row["title"]).strip())[:MAX_TITLE_CHARS]
            note_md = redact_credentials(str(payload.get("content_markdown") or "").strip())
            chapter_id = payload.get("chapter_id")
            tags = payload.get("tags") if isinstance(payload.get("tags"), list) else []
            if not note_title or not note_md:
                raise ValueError("笔记草稿缺少标题或正文，无法采纳")
            _require_chapter_if_given(conn, slug, chapter_id)

            rel_path = f"courses/{slug}/notes/draft_{draft_id}.md"
            file_body = f"# {note_title}\n\n{note_md}\n"
            written = config.atomic_write_text(config.get_data_dir() / rel_path, file_body)
            digest = hashlib.sha256(written.read_bytes()).hexdigest()
            doc_id = f"{slug}:study_note:draft-{draft_id}"

            kb_index.upsert(
                conn,
                kb_index.KBDocument(
                    doc_id=doc_id,
                    course_slug=slug,
                    kind="study_note",
                    ref_id=f"draft-{draft_id}",
                    title=note_title,
                    rel_path=rel_path,
                    sha256=digest,
                    media_type="text/markdown",
                    chapter_id=chapter_id,
                    trust_level="note",
                    anchor=f"draft-{draft_id}",
                    content_text=note_md,
                    metadata={
                        "source_agent": row["source_agent"],
                        "draft_id": draft_id,
                        "tags": tags,
                        "original_name": f"draft_{draft_id}.md",
                    },
                ),
            )

            chapter_notes_updated = False
            if chapter_id is not None:
                crow = conn.execute(
                    "SELECT notes FROM chapters WHERE course_slug=? AND id=?",
                    (slug, chapter_id),
                ).fetchone()
                if crow is not None:
                    existing_notes = (crow["notes"] or "").strip()
                    snippet = f"【{note_title}】\n{note_md}"
                    merged_notes = f"{existing_notes}\n\n{snippet}" if existing_notes else snippet
                    conn.execute(
                        "UPDATE chapters SET notes=? WHERE course_slug=? AND id=?",
                        (merged_notes, slug, chapter_id),
                    )
                    sync_course_mirror(conn, slug)
                    chapter_notes_updated = True

            result = {
                "target": "study_note",
                "doc_id": doc_id,
                "rel_path": rel_path,
                "chapter_id": chapter_id,
                "chapter_notes_updated": chapter_notes_updated,
            }
        else:
            raise ValueError(f"不支持的草稿类型：{proposal_type}")

        now = _now_iso()
        conn.execute(
            """UPDATE agent_draft_proposals
                  SET status='approved', review_note=?, result_json=?, reviewed_at=?
                WHERE id=? AND course_slug=?""",
            (clean_note, json.dumps(result, ensure_ascii=False), now, draft_id, slug),
        )
        updated = conn.execute("SELECT * FROM agent_draft_proposals WHERE id=?", (draft_id,)).fetchone()

    return {
        "draft": _row_to_dict(updated),
        "applied": result,
    }


def reject_draft_proposal(
    conn: sqlite3.Connection,
    slug: str,
    draft_id: int,
    *,
    review_note: str = "",
) -> dict[str, Any]:
    """人工丢弃待审核草稿，不修改任何正式业务表。"""
    clean_note = redact_credentials((review_note or "").strip())[:MAX_REVIEW_NOTE_CHARS]

    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        ensure_course_mutable(conn, slug)
        row = conn.execute(
            "SELECT * FROM agent_draft_proposals WHERE id=? AND course_slug=?",
            (draft_id, slug),
        ).fetchone()
        if row is None:
            raise KeyError("该课程下不存在指定草稿")
        if row["status"] != "pending_review":
            raise DraftStatusConflictError(f"草稿 #{draft_id} 当前状态为 {row['status']}，不可重复丢弃")

        now = _now_iso()
        conn.execute(
            """UPDATE agent_draft_proposals
                  SET status='rejected', review_note=?, reviewed_at=?
                WHERE id=? AND course_slug=?""",
            (clean_note, now, draft_id, slug),
        )
        updated = conn.execute("SELECT * FROM agent_draft_proposals WHERE id=?", (draft_id,)).fetchone()

    return {"draft": _row_to_dict(updated)}

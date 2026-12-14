"""统一逻辑资产真源 kb_documents 与全局全文索引 global_kb_fts 的唯一读写入口。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from .tokens import _HAN, index_tokens, token_runs


@dataclass(slots=True)
class KBDocument:
    """统一知识库逻辑资产记录，对应 kb_documents 表的一条文档指针。"""

    doc_id: str
    course_slug: str
    kind: str
    ref_id: str = ""
    title: str = ""
    rel_path: str = ""
    sha256: str = ""
    media_type: str = "text/plain"
    chapter_id: int | None = None
    trust_level: str = "general"
    anchor: str = ""
    content_text: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


def upsert(conn: sqlite3.Connection, doc: KBDocument) -> str:
    """幂等写入 kb_documents 并同步更新 global_kb_fts 索引，返回计算后的 search_tokens。"""
    search_tokens = index_tokens(f"{doc.title}\n{doc.content_text}")
    meta_json = json.dumps(doc.metadata or {}, ensure_ascii=False)
    conn.execute(
        """INSERT INTO kb_documents(
               doc_id, course_slug, kind, ref_id, title, rel_path, sha256,
               media_type, chapter_id, trust_level, anchor, content_text,
               search_tokens, metadata_json, is_deleted
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)
           ON CONFLICT(doc_id) DO UPDATE SET
               course_slug=excluded.course_slug,
               kind=excluded.kind,
               ref_id=excluded.ref_id,
               title=excluded.title,
               rel_path=excluded.rel_path,
               sha256=excluded.sha256,
               media_type=excluded.media_type,
               chapter_id=excluded.chapter_id,
               trust_level=excluded.trust_level,
               anchor=excluded.anchor,
               content_text=excluded.content_text,
               search_tokens=excluded.search_tokens,
               metadata_json=excluded.metadata_json,
               is_deleted=0,
               updated_at=CURRENT_TIMESTAMP""",
        (
            doc.doc_id,
            doc.course_slug,
            doc.kind,
            doc.ref_id,
            doc.title,
            doc.rel_path,
            doc.sha256,
            doc.media_type,
            doc.chapter_id,
            doc.trust_level,
            doc.anchor,
            doc.content_text,
            search_tokens,
            meta_json,
        ),
    )
    conn.execute("DELETE FROM global_kb_fts WHERE doc_id = ?", (doc.doc_id,))
    conn.execute(
        """INSERT INTO global_kb_fts(
               doc_id, course_slug, kind, ref_id, chapter_id, title, content, search_tokens
           ) VALUES (?,?,?,?,?,?,?,?)""",
        (
            doc.doc_id,
            doc.course_slug,
            doc.kind,
            doc.ref_id,
            "" if doc.chapter_id is None else str(doc.chapter_id),
            doc.title,
            doc.content_text,
            search_tokens,
        ),
    )
    return search_tokens


def delete(conn: sqlite3.Connection, doc_id: str, *, soft: bool = False) -> None:
    """从 global_kb_fts 移除文档，并根据 soft 标志软标记或物理删除 kb_documents 记录。"""
    conn.execute("DELETE FROM global_kb_fts WHERE doc_id = ?", (doc_id,))
    if soft:
        conn.execute(
            "UPDATE kb_documents SET is_deleted=1, updated_at=CURRENT_TIMESTAMP WHERE doc_id = ?",
            (doc_id,),
        )
    else:
        conn.execute("DELETE FROM kb_documents WHERE doc_id = ?", (doc_id,))


def delete_by_ref(conn: sqlite3.Connection, kind: str, ref_id: str, *, soft: bool = False) -> int:
    """按资产类别与关联 ID 批量移除文档及索引条目，返回受影响文档数。"""
    rows = conn.execute(
        "SELECT doc_id FROM kb_documents WHERE kind = ? AND ref_id = ?",
        (kind, str(ref_id)),
    ).fetchall()
    for row in rows:
        delete(conn, row["doc_id"], soft=soft)
    return len(rows)


def _snippet(content: str, words: list[str], query_tokens: list[str]) -> str:
    """截取命中关键词附近的上下文片段。"""
    body = content.strip()
    if not body:
        return ""
    folded = body.casefold()
    positions = [pos for word in words if (pos := folded.find(word)) >= 0]
    if not positions:
        positions = [pos for token in query_tokens if (pos := folded.find(token)) >= 0]
    start = max(0, min(positions, default=0) - 60)
    fragment = body[start:start + 280].strip()
    return ("…" if start else "") + fragment + ("…" if len(body) > start + 280 else "")


def search(
    conn: sqlite3.Connection,
    course_slug: str | None,
    q: str,
    *,
    kind: str | None = None,
    chapter_ids: list[int] | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """使用 unicode61 + 二元中文分词短语检索 global_kb_fts（保证二字中文词必命中）。"""
    words = token_runs((q or "")[:512])
    if not words or chapter_ids == [] or limit < 1:
        return []
    limit = min(limit, 100)

    phrases: list[str] = []
    all_tokens: list[str] = []
    for word in words:
        bigrams = [word[i:i + 2] for i in range(len(word) - 1)] if len(word) > 1 and _HAN.match(word) else [word]
        phrases.append('"' + " ".join(bigrams) + '"')
        all_tokens.extend(bigrams)
    unique_tokens = list(dict.fromkeys(all_tokens))

    clauses = ["global_kb_fts MATCH ?", "d.is_deleted = 0"]
    base_params: list[Any] = []
    if course_slug:
        clauses.append("d.course_slug = ?")
        base_params.append(course_slug)
    if kind:
        clauses.append("d.kind = ?")
        base_params.append(kind)
    if chapter_ids is not None:
        clauses.append("d.chapter_id IN (" + ",".join("?" for _ in chapter_ids) + ")")
        base_params.extend(chapter_ids)

    sql = (
        "SELECT d.doc_id, d.course_slug, d.kind, d.ref_id, d.title, d.rel_path, d.sha256, "
        "d.media_type, d.chapter_id, d.trust_level, d.anchor, d.content_text, d.metadata_json, "
        "f.search_tokens "
        "FROM global_kb_fts f JOIN kb_documents d ON d.doc_id = f.doc_id "
        "WHERE " + " AND ".join(clauses) + " ORDER BY rank, f.rowid LIMIT ?"
    )

    phrase_expr = "search_tokens : (" + " AND ".join(phrases) + ")"
    rows = conn.execute(sql, [phrase_expr, *base_params, limit]).fetchall()
    if not rows and len(unique_tokens) >= 3:
        or_expr = "search_tokens : (" + " OR ".join(f'"{tok}"' for tok in unique_tokens) + ")"
        candidates = conn.execute(sql, [or_expr, *base_params, max(50, limit * 3)]).fetchall()
        scored = []
        for idx, row in enumerate(candidates):
            doc_tokens = set(row["search_tokens"].split())
            overlap = sum(1 for tok in unique_tokens if tok in doc_tokens)
            scored.append((overlap, -idx, row))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        rows = [item[2] for item in scored[:limit]]

    hits: list[dict[str, Any]] = []
    for row in rows:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        hits.append({
            "doc_id": row["doc_id"],
            "course_slug": row["course_slug"],
            "kind": row["kind"],
            "ref_id": row["ref_id"],
            "title": row["title"],
            "rel_path": row["rel_path"],
            "sha256": row["sha256"],
            "media_type": row["media_type"],
            "chapter_id": row["chapter_id"],
            "trust_level": row["trust_level"],
            "anchor": row["anchor"],
            "snippet": _snippet(row["content_text"], words, unique_tokens),
            "metadata": meta,
        })
    return hits


def reindex_all(conn: sqlite3.Connection, course_slug: str | None = None) -> dict[str, Any]:
    """从 kb_documents 全量重建 global_kb_fts 索引，保持既有文档 ID 与检索语义一致。"""
    if course_slug:
        conn.execute("DELETE FROM global_kb_fts WHERE course_slug = ?", (course_slug,))
        rows = conn.execute(
            "SELECT * FROM kb_documents WHERE is_deleted = 0 AND course_slug = ? ORDER BY doc_id",
            (course_slug,),
        ).fetchall()
    else:
        conn.execute("DELETE FROM global_kb_fts")
        rows = conn.execute("SELECT * FROM kb_documents WHERE is_deleted = 0 ORDER BY doc_id").fetchall()

    reindexed = 0
    for row in rows:
        tokens = index_tokens(f"{row['title']}\n{row['content_text']}")
        if tokens != row["search_tokens"]:
            conn.execute(
                "UPDATE kb_documents SET search_tokens = ?, updated_at = CURRENT_TIMESTAMP WHERE doc_id = ?",
                (tokens, row["doc_id"]),
            )
        conn.execute(
            """INSERT INTO global_kb_fts(
                   doc_id, course_slug, kind, ref_id, chapter_id, title, content, search_tokens
               ) VALUES (?,?,?,?,?,?,?,?)""",
            (
                row["doc_id"],
                row["course_slug"],
                row["kind"],
                row["ref_id"],
                "" if row["chapter_id"] is None else str(row["chapter_id"]),
                row["title"],
                row["content_text"],
                tokens,
            ),
        )
        reindexed += 1
    return {"reindexed_count": reindexed, "course_slug": course_slug}

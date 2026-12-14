"""真题跨源去重聚合「三源命中」服务：归一化题干 + rapidfuzz 跨源聚类与人工解除。"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from typing import Any

from rapidfuzz import fuzz

from ..database import ensure_course_mutable

_LEAD_NO = re.compile(r"^\s*(?:\d+[.．、)）]|[（(]\d+[)）]|\[[^\]]+\]|第\d+题)\s*")
_PUNCT_SPACE = re.compile(r"[\s,，.。、:：;；!！?？\"'“”‘’()（）\[\]{}【】《》<>]+")

_SOURCE_KIND_LABELS = {
    "past_exam": "往年真题",
    "teacher_must": "老师划重点",
    "homework": "日常作业",
    "ppt_example": "课件例题",
    "chaoxing": "学习通题库",
    "custom": "自建题卡",
}


def resolve_question_source_kind(row: sqlite3.Row | dict[str, Any]) -> str:
    """将 quiz_questions 记录映射为标准真实题源类别，其中 teacher_must 对应 is_teacher_priority=1。"""
    origin = (row["source_origin"] or "custom").strip().lower()
    is_priority = bool(row["is_teacher_priority"])
    hint_text = f"{row['section_label'] or ''} {row['source_file'] or ''}".lower()

    if origin == "past_exam":
        return "past_exam"
    if origin == "ppt_example" or (origin in ("custom", "seed") and ("ppt" in hint_text or "课件" in hint_text)):
        return "ppt_example"
    if is_priority and origin in ("custom", "seed", "teacher_must"):
        return "teacher_must"
    if origin in ("homework", "chaoxing"):
        return origin
    return "custom"


def effective_source_kinds(row: sqlite3.Row | dict[str, Any]) -> list[str]:
    """返回单道题覆盖的真实来源标签（若作业/课件题同时标为老师重点，保留主来源并附带 teacher_must）。"""
    primary = resolve_question_source_kind(row)
    kinds = [primary]
    if bool(row["is_teacher_priority"]) and "teacher_must" not in kinds:
        kinds.append("teacher_must")
    return kinds


def normalize_stem(text: str) -> str:
    """对题干做 NFKC、去题号前缀、去标点空白与小写归一化。"""
    cleaned = unicodedata.normalize("NFKC", text or "").strip().casefold()
    cleaned = _LEAD_NO.sub("", cleaned)
    return _PUNCT_SPACE.sub("", cleaned)


def stem_similarity(stem_a: str, stem_b: str) -> float:
    """结合字符编辑比与中文二元切片集合相似度，返回 0~100 分值。"""
    norm_a = normalize_stem(stem_a)
    norm_b = normalize_stem(stem_b)
    if not norm_a or not norm_b:
        return 0.0
    if min(len(norm_a), len(norm_b)) < 6:
        return 100.0 if norm_a == norm_b else 0.0
    if norm_a == norm_b:
        return 100.0
    char_ratio = float(fuzz.ratio(norm_a, norm_b))
    bg_a = " ".join(norm_a[i:i + 2] for i in range(max(1, len(norm_a) - 1)))
    bg_b = " ".join(norm_b[i:i + 2] for i in range(max(1, len(norm_b) - 1)))
    token_ratio = float(fuzz.token_set_ratio(bg_a, bg_b))
    return round(0.6 * char_ratio + 0.4 * token_ratio, 2)


def _unmerged_pref_key(slug: str) -> str:
    """保存人工拆分的题对索引键，避免下次重建聚合时重新粘连。"""
    return f"triple_hit_unmerged:{slug}"


def _load_unmerged_pairs(conn: sqlite3.Connection, slug: str) -> set[tuple[int, int]]:
    """读取本课已被人工解除合并的题目 ID 对。"""
    row = conn.execute(
        "SELECT pref_value FROM app_preferences WHERE pref_key=?",
        (_unmerged_pref_key(slug),),
    ).fetchone()
    if not row or not row["pref_value"]:
        return set()
    try:
        items = json.loads(row["pref_value"])
    except json.JSONDecodeError:
        return set()
    pairs: set[tuple[int, int]] = set()
    for pair in items:
        if isinstance(pair, list) and len(pair) == 2:
            a, b = int(pair[0]), int(pair[1])
            pairs.add((min(a, b), max(a, b)))
    return pairs


def _save_unmerged_pairs(conn: sqlite3.Connection, slug: str, pairs: set[tuple[int, int]]) -> None:
    """持久化本课人工解除合并的题目 ID 对。"""
    encoded = json.dumps([[a, b] for a, b in sorted(pairs)])
    conn.execute(
        """INSERT INTO app_preferences(pref_key, pref_value) VALUES (?, ?)
           ON CONFLICT(pref_key) DO UPDATE SET pref_value=excluded.pref_value, updated_at=CURRENT_TIMESTAMP""",
        (_unmerged_pref_key(slug), encoded),
    )


def _require_course(conn: sqlite3.Connection, slug: str) -> None:
    """确认课程存在。"""
    if not conn.execute("SELECT 1 FROM courses WHERE slug=?", (slug,)).fetchone():
        raise KeyError("课程不存在")


def rebuild_triple_hit_clusters(
    conn: sqlite3.Connection,
    slug: str,
    *,
    threshold: float = 78.0,
) -> dict[str, Any]:
    """扫描课程全部真实题源并跨源聚类；仅跨越 >= 2 种不同 source_kind 才生成 S 级命中簇。"""
    ensure_course_mutable(conn, slug)
    rows = conn.execute(
        """SELECT q.id, q.stem, q.source_origin, q.source_file, q.section_label,
                  q.is_teacher_priority, q.chapter_id, c.title AS chapter_title
           FROM quiz_questions q
           LEFT JOIN chapters c ON c.id = q.chapter_id
           WHERE q.course_slug = ?
           ORDER BY q.id""",
        (slug,),
    ).fetchall()

    unmerged_pairs = _load_unmerged_pairs(conn, slug)
    n = len(rows)
    parent = list(range(n))
    comp_members: dict[int, list[int]] = {i: [i] for i in range(n)}
    best_score: dict[int, float] = {i: 100.0 for i in range(n)}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra == rb:
            return
        # 防止新增中间相似题 C 通过传递闭包将人工已拆分的 (A, B) 重新连通。
        for ia in comp_members[ra]:
            q_a = int(rows[ia]["id"])
            for ib in comp_members[rb]:
                q_b = int(rows[ib]["id"])
                if (min(q_a, q_b), max(q_a, q_b)) in unmerged_pairs:
                    return
        parent[rb] = ra
        comp_members[ra].extend(comp_members.pop(rb))

    # 计算两两相似度并检查人工拆分屏蔽列表。
    adj_scores: dict[tuple[int, int], float] = {}
    for i in range(n):
        qid_i = int(rows[i]["id"])
        for j in range(i + 1, n):
            qid_j = int(rows[j]["id"])
            if (min(qid_i, qid_j), max(qid_i, qid_j)) in unmerged_pairs:
                continue
            score = stem_similarity(rows[i]["stem"], rows[j]["stem"])
            if score >= threshold:
                adj_scores[(i, j)] = score
                adj_scores[(j, i)] = score
                union(i, j)

    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        groups[find(i)].append(i)

    # 先清理当前课程旧簇，再仅落盘满足跨源 >= 2 的 S 级簇。
    conn.execute("DELETE FROM triple_hit_clusters WHERE course_slug = ?", (slug,))

    created_clusters = 0
    for indices in groups.values():
        if len(indices) < 2:
            continue
        # 校验真实主来源类别数（同类重复不算跨源命中）。
        primary_kinds = {resolve_question_source_kind(rows[idx]) for idx in indices}
        if len(primary_kinds) < 2:
            continue

        # 选取优先级最高的来源题干作为代表题干（往年真题 > 老师重点 > 作业 > 课件 > 学习通 > 自建）。
        rank_order = {"past_exam": 0, "teacher_must": 1, "homework": 2, "ppt_example": 3, "chaoxing": 4, "custom": 5}
        anchor_idx = min(indices, key=lambda idx: (rank_order.get(resolve_question_source_kind(rows[idx]), 9), idx))
        canonical_stem = rows[anchor_idx]["stem"]
        sorted_kinds = sorted(primary_kinds, key=lambda k: rank_order.get(k, 9))

        cur = conn.execute(
            """INSERT INTO triple_hit_clusters(
                   course_slug, canonical_stem, source_kinds_json, source_count, tier, is_dismissed
               ) VALUES (?,?,?,?, 'S', 0)""",
            (slug, canonical_stem, json.dumps(sorted_kinds, ensure_ascii=False), len(sorted_kinds)),
        )
        cluster_id = int(cur.lastrowid)
        created_clusters += 1

        for idx in indices:
            if idx == anchor_idx:
                sim = 100.0
            else:
                sim = adj_scores.get((anchor_idx, idx)) or max(
                    (adj_scores.get((idx, other), 0.0) for other in indices if other != idx),
                    default=threshold,
                )
            best_score[idx] = sim
            conn.execute(
                """INSERT INTO triple_hit_members(
                       cluster_id, question_id, source_kind, similarity_score, is_unmerged
                   ) VALUES (?,?,?,?,0)""",
                (cluster_id, int(rows[idx]["id"]), resolve_question_source_kind(rows[idx]), float(sim)),
            )

    return {
        "course_slug": slug,
        "scanned_questions": n,
        "cluster_count": created_clusters,
        "clusters": list_triple_hit_clusters(conn, slug),
    }


def list_triple_hit_clusters(conn: sqlite3.Connection, slug: str, *, include_dismissed: bool = False) -> list[dict[str, Any]]:
    """列出课程的三源命中簇及完整来源证据链。"""
    _require_course(conn, slug)
    clause = "course_slug = ?" if include_dismissed else "course_slug = ? AND is_dismissed = 0"
    clusters = conn.execute(
        f"SELECT * FROM triple_hit_clusters WHERE {clause} ORDER BY source_count DESC, id ASC",
        (slug,),
    ).fetchall()
    if not clusters:
        return []

    cluster_ids = [int(c["id"]) for c in clusters]
    placeholders = ",".join("?" for _ in cluster_ids)
    member_rows = conn.execute(
        f"""SELECT m.*, q.stem, q.question_type, q.source_origin, q.source_file,
                   q.section_label, q.is_teacher_priority, q.chapter_id,
                   COALESCE(ch.title, '') AS chapter_title
            FROM triple_hit_members m
            JOIN quiz_questions q ON q.id = m.question_id
            LEFT JOIN chapters ch ON ch.id = q.chapter_id
            WHERE m.cluster_id IN ({placeholders}) AND m.is_unmerged = 0
            ORDER BY m.similarity_score DESC, m.question_id ASC""",
        cluster_ids,
    ).fetchall()

    members_by_cluster: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for m in member_rows:
        members_by_cluster[int(m["cluster_id"])].append(
            {
                "id": int(m["id"]),
                "question_id": int(m["question_id"]),
                "source_kind": m["source_kind"],
                "source_label": _SOURCE_KIND_LABELS.get(m["source_kind"], m["source_kind"]),
                "similarity_score": float(m["similarity_score"]),
                "stem": m["stem"],
                "question_type": m["question_type"],
                "source_origin": m["source_origin"],
                "source_file": m["source_file"],
                "section_label": m["section_label"],
                "is_teacher_priority": bool(m["is_teacher_priority"]),
                "chapter_id": m["chapter_id"],
                "chapter_title": m["chapter_title"],
            }
        )

    result: list[dict[str, Any]] = []
    for c in clusters:
        cid = int(c["id"])
        try:
            kinds = json.loads(c["source_kinds_json"] or "[]")
        except json.JSONDecodeError:
            kinds = []
        result.append(
            {
                "id": cid,
                "course_slug": c["course_slug"],
                "canonical_stem": c["canonical_stem"],
                "source_kinds": kinds,
                "source_labels": [_SOURCE_KIND_LABELS.get(k, k) for k in kinds],
                "source_count": int(c["source_count"]),
                "tier": c["tier"],
                "is_dismissed": bool(c["is_dismissed"]),
                "members": members_by_cluster[cid],
                "created_at": c["created_at"],
                "updated_at": c["updated_at"],
            }
        )
    return result


def unmerge_cluster_member(
    conn: sqlite3.Connection,
    slug: str,
    cluster_id: int,
    question_id: int,
) -> dict[str, Any]:
    """人工解除误合并成员：标记解除、记录拆分隔离对并在跨源数不足 2 时自动取消该命中簇。"""
    ensure_course_mutable(conn, slug)
    cluster = conn.execute(
        "SELECT * FROM triple_hit_clusters WHERE course_slug=? AND id=?",
        (slug, cluster_id),
    ).fetchone()
    if cluster is None:
        raise KeyError("三源命中簇不存在")

    target = conn.execute(
        "SELECT * FROM triple_hit_members WHERE cluster_id=? AND question_id=? AND is_unmerged=0",
        (cluster_id, question_id),
    ).fetchone()
    if target is None:
        raise KeyError("该题不在此三源命中簇中或已解除")

    others = conn.execute(
        "SELECT question_id, source_kind FROM triple_hit_members WHERE cluster_id=? AND question_id<>? AND is_unmerged=0",
        (cluster_id, question_id),
    ).fetchall()

    # 记录被拆开的两两关系，确保后续 rebuild 不再把它们自动粘连。
    pairs = _load_unmerged_pairs(conn, slug)
    for row in others:
        oid = int(row["question_id"])
        pairs.add((min(question_id, oid), max(question_id, oid)))
    _save_unmerged_pairs(conn, slug, pairs)

    conn.execute(
        "UPDATE triple_hit_members SET is_unmerged=1 WHERE cluster_id=? AND question_id=?",
        (cluster_id, question_id),
    )

    remaining_kinds = sorted({row["source_kind"] for row in others})
    dismissed = 1 if len(remaining_kinds) < 2 else 0
    conn.execute(
        """UPDATE triple_hit_clusters
           SET source_kinds_json=?, source_count=?, is_dismissed=?, updated_at=CURRENT_TIMESTAMP
           WHERE id=?""",
        (json.dumps(remaining_kinds, ensure_ascii=False), len(remaining_kinds), dismissed, cluster_id),
    )

    updated_list = list_triple_hit_clusters(conn, slug, include_dismissed=True)
    updated = next(item for item in updated_list if item["id"] == cluster_id)
    return {"cluster": updated, "dismissed": bool(dismissed), "remaining_source_count": len(remaining_kinds)}

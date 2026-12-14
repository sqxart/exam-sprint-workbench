"""真题定时模考服务：严格仅从真实题源按权重组卷、自动/自评判分并一键并入 FSRS。"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from ..database import ensure_course_mutable
from . import quiz_service
from .triple_hit_service import resolve_question_source_kind

_SOURCE_WEIGHTS = {
    "past_exam": 100.0,
    "teacher_must": 90.0,
    "homework": 75.0,
    "ppt_example": 65.0,
    "chaoxing": 55.0,
    "custom": 45.0,
}


def _require_course(conn: sqlite3.Connection, slug: str) -> sqlite3.Row:
    """确认课程存在。"""
    row = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if row is None:
        raise KeyError("课程不存在")
    return row


def create_mock_exam(
    conn: sqlite3.Connection,
    slug: str,
    *,
    title: str = "",
    question_count: int = 10,
    duration_minutes: int = 60,
    source_kinds: list[str] | None = None,
) -> dict[str, Any]:
    """按真实题源权重（往年卷 > 三源命中/老师重点 > 作业 > 学习通 > 自建）抽卷生成定时模考。"""
    course = ensure_course_mutable(conn, slug)
    if question_count < 1 or duration_minutes < 5:
        raise ValueError("模考题数须 >= 1 且时长 >= 5 分钟")

    rows = conn.execute(
        """SELECT q.*, COALESCE(s.in_wrongbook, 0) AS in_wrongbook
           FROM quiz_questions q
           LEFT JOIN fsrs_states s ON s.question_id = q.id
           WHERE q.course_slug = ?
           ORDER BY q.id""",
        (slug,),
    ).fetchall()

    triple_hit_ids = {
        int(r["question_id"])
        for r in conn.execute(
            """SELECT m.question_id
               FROM triple_hit_members m
               JOIN triple_hit_clusters c ON c.id = m.cluster_id
               WHERE c.course_slug = ? AND c.is_dismissed = 0 AND m.is_unmerged = 0""",
            (slug,),
        ).fetchall()
    }

    allowed = {s.strip().lower() for s in (source_kinds or []) if s and s.strip()}
    scored_candidates: list[tuple[float, int]] = []
    for row in rows:
        sk = resolve_question_source_kind(row)
        if allowed and sk not in allowed:
            continue
        weight = _SOURCE_WEIGHTS.get(sk, 40.0)
        if int(row["id"]) in triple_hit_ids:
            weight += 30.0
        if bool(row["is_teacher_priority"]):
            weight += 15.0
        if bool(row["in_wrongbook"]):
            weight += 10.0
        scored_candidates.append((weight, int(row["id"])))

    if not scored_candidates:
        raise ValueError("当前课程暂无符合条件的真实题源，请先导入作业、往年卷或学习通题库")

    scored_candidates.sort(key=lambda item: (-item[0], item[1]))
    selected_ids = [qid for _, qid in scored_candidates[:question_count]]
    exam_title = title.strip() or f"{course['name']} · 真题定时模考（{len(selected_ids)}题）"
    started_at = datetime.now(UTC).isoformat()

    cur = conn.execute(
        """INSERT INTO mock_exam_sessions(
               course_slug, title, duration_minutes, question_ids_json,
               answers_json, self_scores_json, objective_score, total_score, status, started_at
           ) VALUES (?,?,?,?, '{}', '{}', 0.0, 0.0, 'in_progress', ?)""",
        (slug, exam_title, duration_minutes, json.dumps(selected_ids), started_at),
    )
    return get_mock_exam(conn, slug, int(cur.lastrowid))


def _serialize_session(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    include_questions: bool = True,
) -> dict[str, Any]:
    """序列化模考会话并在交卷前隐藏参考答案与解析防止剧透。"""
    qids = json.loads(row["question_ids_json"] or "[]")
    answers = json.loads(row["answers_json"] or "{}")
    self_scores = json.loads(row["self_scores_json"] or "{}")
    is_submitted = row["status"] == "submitted"

    questions: list[dict[str, Any]] = []
    if include_questions and qids:
        placeholders = ",".join("?" for _ in qids)
        q_rows = conn.execute(
            quiz_service._QUESTIONS + f" WHERE q.id IN ({placeholders})",
            qids,
        ).fetchall()
        by_id = {int(qr["id"]): quiz_service._item(qr) for qr in q_rows}
        for qid in qids:
            item = by_id.get(int(qid))
            if item is None:
                continue
            payload = item.model_dump()
            payload["source_kind"] = resolve_question_source_kind(
                {
                    "source_origin": item.source_origin,
                    "is_teacher_priority": item.is_teacher_priority,
                    "section_label": item.section_label,
                    "source_file": item.source_file,
                }
            )
            if not is_submitted:
                payload["answer"] = ""
                payload["explanation"] = ""
            questions.append(payload)

    return {
        "id": int(row["id"]),
        "course_slug": row["course_slug"],
        "title": row["title"],
        "duration_minutes": int(row["duration_minutes"]),
        "question_ids": qids,
        "question_count": len(qids),
        "answers": answers,
        "self_scores": self_scores,
        "objective_score": float(row["objective_score"]),
        "total_score": float(row["total_score"]),
        "status": row["status"],
        "started_at": row["started_at"],
        "submitted_at": row["submitted_at"],
        "created_at": row["created_at"],
        "questions": questions,
    }


def list_mock_exams(conn: sqlite3.Connection, slug: str) -> list[dict[str, Any]]:
    """列出课程历史及进行中的定时模考记录。"""
    _require_course(conn, slug)
    rows = conn.execute(
        "SELECT * FROM mock_exam_sessions WHERE course_slug=? ORDER BY id DESC",
        (slug,),
    ).fetchall()
    return [_serialize_session(conn, r, include_questions=False) for r in rows]


def get_mock_exam(conn: sqlite3.Connection, slug: str, session_id: int) -> dict[str, Any]:
    """获取单次模考详情与抽卷题目列表。"""
    _require_course(conn, slug)
    row = conn.execute(
        "SELECT * FROM mock_exam_sessions WHERE course_slug=? AND id=?",
        (slug, session_id),
    ).fetchone()
    if row is None:
        raise KeyError("模考记录不存在")
    return _serialize_session(conn, row, include_questions=True)


def submit_mock_exam(
    conn: sqlite3.Connection,
    slug: str,
    session_id: int,
    *,
    answers: dict[str, Any],
    self_scores: dict[str, int | float] | None = None,
    enqueue_wrong_to_fsrs: bool = True,
) -> dict[str, Any]:
    """提交模考答卷：自动判客观题、合并主观题自评得分并支持一键把错题并入 FSRS。"""
    ensure_course_mutable(conn, slug)
    row = conn.execute(
        "SELECT * FROM mock_exam_sessions WHERE course_slug=? AND id=?",
        (slug, session_id),
    ).fetchone()
    if row is None:
        raise KeyError("模考记录不存在")

    qids = [int(x) for x in json.loads(row["question_ids_json"] or "[]")]
    self_scores = self_scores or {}

    objective_earned = 0
    objective_total = 0
    total_points = 0.0
    max_points = float(len(qids) * 100) if qids else 100.0
    wrong_question_ids: list[int] = []
    per_question_results: list[dict[str, Any]] = []

    placeholders = ",".join("?" for _ in qids)
    q_rows = (
        conn.execute(quiz_service._QUESTIONS + f" WHERE q.id IN ({placeholders})", qids).fetchall()
        if qids
        else []
    )
    by_id = {int(qr["id"]): quiz_service._item(qr) for qr in q_rows}
    now = datetime.now(UTC)

    for qid in qids:
        item = by_id.get(qid)
        if item is None:
            continue
        qkey = str(qid)
        raw_ans = answers.get(qkey)
        is_subjective = item.question_type in ("short", "calc", "calculation")

        if is_subjective:
            raw_self = self_scores.get(qkey)
            # 自评支持 1~4 rating 或 0~100 分；默认未自评按 0 分（需要巩固）。
            if raw_self is None:
                rating = 1
                pts = 0.0
            elif 1 <= float(raw_self) <= 4 and isinstance(raw_self, int):
                rating = int(raw_self)
                pts = {1: 0.0, 2: 60.0, 3: 85.0, 4: 100.0}[rating]
            else:
                pts = max(0.0, min(100.0, float(raw_self)))
                rating = 4 if pts >= 90 else 3 if pts >= 75 else 2 if pts >= 60 else 1
            correct = rating > 1
            total_points += pts
        else:
            objective_total += 1
            if raw_ans is None or raw_ans == [] or (isinstance(raw_ans, str) and not raw_ans.strip()):
                correct = False
            else:
                given = quiz_service._answer_key(item.question_type, raw_ans)
                correct = given is not None and given == quiz_service._answer_key(item.question_type, item.answer)
            if correct:
                objective_earned += 1
                total_points += 100.0
            rating = 3 if correct else 1

        if not correct:
            wrong_question_ids.append(qid)

        # 写入作答轨迹并按需将错题直接打入 FSRS 错题池（relearning + in_wrongbook=1）。
        if enqueue_wrong_to_fsrs and (not correct or raw_ans is not None or qkey in self_scores):
            prev = conn.execute(
                "SELECT is_correct, rating FROM quiz_attempts WHERE question_id=? ORDER BY id DESC LIMIT 1",
                (qid,),
            ).fetchone()
            prev_ok = bool(prev and prev["is_correct"] and prev["rating"] != 1)
            next_state, _ = quiz_service._schedule(item.fsrs, rating, prev_ok, now)
            conn.execute(
                """INSERT INTO quiz_attempts(question_id, answer_json, is_correct, rating, attempted_at)
                   VALUES (?,?,?,?,?)""",
                (qid, json.dumps(raw_ans if raw_ans is not None else "", ensure_ascii=False), correct, rating, now.isoformat()),
            )
            conn.execute(
                """UPDATE fsrs_states
                   SET stability=:stability, difficulty=:difficulty, reps=:reps, lapses=:lapses,
                       due_at=:due_at, in_wrongbook=:in_wrongbook, state=:state, last_reviewed_at=:last_reviewed_at
                   WHERE question_id=:question_id""",
                {**next_state.model_dump(), "question_id": qid},
            )

        per_question_results.append(
            {
                "question_id": qid,
                "is_correct": correct,
                "rating": rating,
                "is_subjective": is_subjective,
                "user_answer": raw_ans,
                "correct_answer": item.answer,
                "explanation": item.explanation,
            }
        )

    objective_score = round((objective_earned / objective_total) * 100.0, 1) if objective_total else 0.0
    total_score = round((total_points / max_points) * 100.0, 1) if qids else 0.0
    submitted_at = now.isoformat()

    conn.execute(
        """UPDATE mock_exam_sessions
           SET answers_json=?, self_scores_json=?, objective_score=?, total_score=?,
               status='submitted', submitted_at=?
           WHERE id=?""",
        (
            json.dumps(answers, ensure_ascii=False),
            json.dumps(self_scores, ensure_ascii=False),
            objective_score,
            total_score,
            submitted_at,
            session_id,
        ),
    )
    session_data = get_mock_exam(conn, slug, session_id)
    session_data["results"] = per_question_results
    session_data["wrong_question_ids"] = wrong_question_ids
    session_data["synced_to_fsrs"] = bool(enqueue_wrong_to_fsrs)
    return session_data

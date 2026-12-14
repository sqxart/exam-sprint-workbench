"""10 秒 Demo 示范课幂等性、真实课程隔离与跨课 Ctrl+K 全局检索测试。"""

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.search import kb_index
from backend.app.search.kb_index import KBDocument
from backend.app.services import demo_course_service


def test_demo_course_seed_is_idempotent_and_preserves_real_courses(conn: sqlite3.Connection) -> None:
    """一键加载示范课不修改既有真实课程与文档，且重复触发幂等。"""
    with conn:
        conn.execute(
            "INSERT INTO courses(slug, name, short_name, course_type, semester) VALUES (?,?,?,?,?)",
            ("real-prob", "概率论与数理统计", "概率论", "exam_sprint", "2026-2027-1"),
        )
        kb_index.upsert(
            conn,
            KBDocument(
                doc_id="real-prob:doc:1",
                course_slug="real-prob",
                kind="inbox_material",
                title="真实概率论讲义",
                content_text="切比雪夫不等式方差估计",
            ),
        )

    client = TestClient(app)
    r1 = client.post("/api/courses/demo")
    assert r1.status_code == 200
    assert r1.json()["course_slug"] == "demo-calculus"
    quiz = client.get("/api/courses/demo-calculus/quiz/questions")
    assert quiz.status_code == 200
    assert len(quiz.json()) == 4
    exam = client.post("/api/courses/demo-calculus/mock-exams", json={"question_count": 5, "duration_minutes": 30})
    assert exam.status_code == 201
    session = exam.json()
    ids = {q["id"] for q in session["questions"]}
    assert len(ids) == 4
    scored = client.post(f"/api/courses/demo-calculus/mock-exams/{session['id']}/submit", json={"answers": {}})
    assert scored.status_code == 200
    assert {q["question_id"] for q in scored.json()["results"]} == ids

    with conn:
        deleted = max(ids)
        conn.execute("DELETE FROM fsrs_states WHERE question_id=?", (deleted,))
    r2 = client.post("/api/courses/demo")
    assert r2.status_code == 200
    assert {q["id"] for q in client.get("/api/courses/demo-calculus/quiz/questions").json()} == ids

    # 真实课程与文档完好无损
    real_doc = conn.execute("SELECT title FROM kb_documents WHERE doc_id='real-prob:doc:1'").fetchone()
    assert real_doc is not None and real_doc["title"] == "真实概率论讲义"

    # Demo 含 KaTeX + Mermaid 讲义、S 级三源命中、红线与 DDL
    demo_profile = client.get("/api/courses/demo-calculus").json()
    assert len(demo_profile["chapters"]) == 4
    th_resp = client.get("/api/courses/demo-calculus/triple-hit").json()
    assert any(c["tier"] == "S" for c in th_resp["clusters"])


def test_global_search_excludes_archived_and_matches_two_char_chinese(conn: sqlite3.Connection) -> None:
    """Ctrl+K 全局检索覆盖两字中文词并默认过滤已归档课程。"""
    with conn:
        demo_course_service.seed_demo_course(conn)
        conn.execute(
            "INSERT INTO courses(slug, name, is_archived) VALUES (?,?,?)",
            ("old-course", "已归档旧课", 1),
        )
        kb_index.upsert(
            conn,
            KBDocument(
                doc_id="old-course:doc:1",
                course_slug="old-course",
                kind="inbox_material",
                title="极限旧归档笔记",
                content_text="这是一份已归档课程的极限资料",
            ),
        )

    client = TestClient(app)
    resp = client.get("/api/search/global", params={"q": "极限"})
    assert resp.status_code == 200
    data = resp.json()
    slugs = {h["course_slug"] for h in data["hits"]}
    assert "demo-calculus" in slugs
    assert "old-course" not in slugs

    resp_all = client.get("/api/search/global", params={"q": "极限", "include_archived": "true"})
    assert "old-course" in {h["course_slug"] for h in resp_all.json()["hits"]}

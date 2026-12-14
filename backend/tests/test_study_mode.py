"""验证冲刺剪枝、排期打卡和深入伴学的考纲边界。"""

import json
from datetime import date, timedelta

import pytest

from backend.app.database import get_connection
from backend.app.services.study_mode import build_study_mode_view, toggle_sprint_task


TODAY = date(2026, 12, 2)


@pytest.fixture
def course(conn):
    """建立重要度、考频、掌握状态和授课顺序不同的四章课程。"""
    conn.execute(
        """INSERT INTO courses (slug, name, short_name, exam_date, created_at, updated_at)
           VALUES ('example','概率复习','概率','2026-12-10','2026-12-01','2026-12-01')"""
    )
    chapters = [
        ("Ch1", "一致性", "excluded", 2, 3.5, "not_started"),
        ("Ch2", "方差区间", "low_freq", 5, 2.0, "not_started"),
        ("Ch3", "事件独立性", "core", 3, 2.0, "mastered"),
        ("Ch4", "置信区间", "core", 5, 3.0, "in_progress"),
    ]
    for order, (code, title, status, importance, hours, mastery) in enumerate(chapters):
        features = [
            json.dumps([f"{title}的{kind}"], ensure_ascii=False)
            for kind in ("考点", "题型", "基础", "推导", "拓展")
        ]
        chapter_id = conn.execute(
            """INSERT INTO chapters
               (course_slug, chapter_code, title, syllabus_status, importance, sort_order,
                estimated_hours, mastery_status, key_points_json, question_patterns_json,
                deep_prerequisites_json, deep_derivations_json, deep_extensions_json)
               VALUES ('example', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (code, title, status, importance, order, hours, mastery, *features),
        ).lastrowid
        conn.execute(
            """INSERT INTO evidence_items
               (course_slug, chapter_id, source_type, source_file, locator, quote, created_at)
               VALUES ('example', ?, 'asr', '课堂.txt', '03:10', ?, '2026-12-01')""",
            (chapter_id, title),
        )
    conn.commit()
    return "example"


def test_sprint_prunes_and_prioritizes(conn, course):
    """速通仅展示应考章节，排序、节省学时、题型证据和日期均与档案一致。"""
    view = build_study_mode_view(conn, course, "sprint", TODAY)
    assert view.days_remaining == 8
    assert not view.is_past_exam
    assert [c.title for c in view.visible_chapters] == ["置信区间", "事件独立性", "方差区间"]
    assert [c.title for c in view.pruned_chapters] == ["一致性"]
    assert view.metrics.saved_hours == 3.5
    assert view.metrics.pruned_count == 1
    assert [p.chapter_title for p in view.high_freq_patterns] == ["置信区间", "事件独立性"]
    pattern = view.high_freq_patterns[0]
    assert (pattern.pattern, pattern.mastery_status, pattern.evidence_count) == (
        "置信区间的题型", "in_progress", 1,
    )
    plan = view.daily_plan
    assert [t.target_date for t in plan] == [
        (TODAY + timedelta(days=i)).isoformat() for i in range(8)
    ]
    assert all(t.focus_chapters == ["置信区间"] for t in plan[:6])
    assert [t.title for t in plan[-2:]] == ["套卷模拟", "错题清零"]
    assert all(t.action_items and t.estimated_minutes > 0 for t in plan)
    assert view.metrics.completion_rate == 0


def test_deep_route_and_persistent_progress(conn, course):
    """伴学展示全部章节及知识链，切换和重新连接后速通打卡可继续使用。"""
    sprint = build_study_mode_view(conn, course, "sprint", TODAY)
    task_id = sprint.daily_plan[0].id
    first = toggle_sprint_task(conn, course, task_id, True)
    assert first.completed and first.completed_at
    assert toggle_sprint_task(conn, course, task_id, True).completed_at == first.completed_at
    with pytest.raises(KeyError):
        toggle_sprint_task(conn, "other-course", task_id, False)
    deep = build_study_mode_view(conn, course, "deep", TODAY, regenerate_tasks=True)
    assert deep.pruned_chapters == [] and deep.metrics.saved_hours == 0
    assert [c.chapter_code for c in deep.visible_chapters] == ["Ch1", "Ch2", "Ch3", "Ch4"]
    excluded = deep.visible_chapters[0]
    assert excluded.syllabus_status == "excluded" and excluded.study_note == "本校不考·体系拓展"
    stages = [excluded.deep_prerequisites, excluded.deep_derivations, excluded.deep_extensions]
    for task, points in zip(deep.daily_plan, stages, strict=True):
        assert task.id is None
        assert "一致性" in task.focus_chapters
        assert any(points[0] in action for action in task.action_items)
    reopened = get_connection()
    try:
        resumed = build_study_mode_view(reopened, course, "sprint", date(2026, 12, 3))
        assert resumed.daily_plan[0] == first
        assert resumed.metrics.completion_rate == 12.5
        assert resumed.metrics.completed_tasks == 1 and resumed.metrics.total_tasks == 8
        undone = toggle_sprint_task(reopened, course, task_id, False)
        assert not undone.completed and undone.completed_at == ""
    finally:
        reopened.close()


@pytest.mark.parametrize(
    ("exam_date", "remaining", "expected_days"),
    [("2026-12-03", 1, 3), ("2027-01-01", 30, 14), ("2026-12-01", -1, 7), ("待定", None, 7)],
)
def test_regenerate_for_exam_date(conn, course, exam_date, remaining, expected_days):
    """显式重排依照新考期生成日程，覆盖两端钳制、考后复盘及考期待定。"""
    original = build_study_mode_view(conn, course, "sprint", TODAY)
    toggle_sprint_task(conn, course, original.daily_plan[0].id, True)
    conn.execute("UPDATE courses SET exam_date=? WHERE slug=?", (exam_date, course))
    conn.commit()
    view = build_study_mode_view(conn, course, "sprint", TODAY, regenerate_tasks=True)
    assert view.days_remaining == remaining
    assert view.is_past_exam == (remaining is not None and remaining < 0)
    assert len(view.daily_plan) == expected_days
    assert [t.day_index for t in view.daily_plan] == list(range(1, expected_days + 1))
    assert view.metrics.completion_rate == 0
    if view.is_past_exam:
        assert view.daily_plan[0].title.startswith("考后")


def test_deep_first_leaves_sprint_uninitialized(conn, course):
    """首次访问伴学时不创建冲刺任务。"""
    build_study_mode_view(conn, course, "deep", TODAY)
    assert conn.execute("SELECT COUNT(*) FROM sprint_tasks").fetchone()[0] == 0

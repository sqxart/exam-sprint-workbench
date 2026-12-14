"""验证只读导入、真实课程精选题、错题排期及两种考前速记卡。"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backend.app import config
from backend.app.database import get_connection, init_db
from backend.app.models.schemas import OfflineProfilePatchRequest, QuizQuestionCreateRequest, QuizSubmitRequest
from backend.app.services import quiz_service as quiz
from backend.app.services.bili_service import map_and_save_video
from backend.app.services.context_pack import resolve_export_path
from backend.app.services.ingestion import apply_offline_profile_patch
from backend.app.services.seed_courses import seed_real_courses


@pytest.fixture
def sample(conn):
    """在隔离库中准备一门可添加题目的课程。"""
    with conn:
        conn.execute("INSERT INTO courses(slug,name) VALUES('sample','测试课程')")
    return "sample"


@pytest.fixture
def bank_root(tmp_path, monkeypatch):
    """按真实学习通的键值选项和 correct 字段构建一份临时原件。"""
    root = tmp_path / "外部题库"
    path = root / "data" / "demo-bank" / "bank.json"
    path.parent.mkdir(parents=True)
    questions = [
        {"qid": "10", "type": "single", "stem": "选出偶数", "options": [{"key": "A", "text": "二"}], "correct": "A"},
        {"qid": None, "type": "multi", "stem": "哪些是质数", "options": ["二", "三", "四"], "correct": "AB"},
        {"qid": None, "type": "judge", "stem": "四是质数", "correct": "错"},
        {"qid": 4, "type": "blank", "stem": "填写这两个数的相反数", "correct": ["−2", "1.5"]},
        {"qid": "10", "type": "single", "stem": "同题号的新题干", "correct": "B"},
        {"qid": "60", "type": "multi", "stem": "哪些是质数", "correct": "AB"},
        {"type": "single", "stem": " ", "correct": "A"},
        {"type": "judge", "stem": "未发布参考答案", "my_answer": "对"},
        {"type": "unknown", "stem": "未识别题型", "correct": "A"},
    ]
    data = {"course": "math", "course_title": "基础练习", "stats": {"questions": 9, "sections": 1},
            "chapters": [{"title": "第一章", "sections": [
                {"section": "1.1", "section_title": "整数", "questions": questions}]}]}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8-sig")
    monkeypatch.setattr(config, "READONLY_QUIZ_ROOT", root)
    monkeypatch.setattr(config, "READONLY_ROOTS", (*config.READONLY_ROOTS, root))
    return root


def test_readonly_import_scope_limits_and_grading(conn, sample, bank_root):
    """覆盖四类原题、无答案过滤、题号及题干去重、相同上限重试与源文件不变。"""
    path = bank_root / "data" / "demo-bank" / "bank.json"
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert quiz.list_chaoxing_banks(bank_root / "离线") == []
    bank, = quiz.list_chaoxing_banks()
    assert (bank.bank_key, bank.course, bank.course_title, bank.question_count, bank.section_count) == (
        "demo-bank", "math", "基础练习", 9, 1)
    assert quiz.import_chaoxing_bank(conn, sample, bank.bank_key, 2)["imported"] == 2
    assert quiz.import_chaoxing_bank(conn, sample, bank.bank_key, 2)["skipped"] == 2
    assert quiz.import_chaoxing_bank(conn, sample, bank.bank_key) == {
        "course_slug": sample, "bank_key": "demo-bank", "imported": 3, "skipped": 6}
    assert quiz.import_chaoxing_bank(conn, sample, bank.bank_key)["imported"] == 0
    questions = quiz.list_questions(conn, sample, "due")
    assert len(questions) == 5
    for question in questions:
        assert question.source_origin == "chaoxing" and question.source_file == str(path.resolve())
        assert question.section_label == "1.1 整数"
        assert (question.fsrs.stability, question.fsrs.difficulty, question.fsrs.reps,
                question.fsrs.lapses, question.fsrs.in_wrongbook) == (1.0, 5.0, 0, 0, False)
    single, multiple, judge, blank, dup_qid_multi = sorted(questions, key=lambda q: q.id)
    assert single.options[0].text == "二" and multiple.options[1].key == "B"
    for item, answer in ((single, " ａ． "), (multiple, " ｂ、Ａ；"), (judge, " FALSE "), (blank, ["−2", "１．５"]), (dup_qid_multi, "AB")):
        assert quiz.submit_answer(conn, sample, item.id, QuizSubmitRequest(answer=answer)).is_correct
    assert not quiz.submit_answer(conn, sample, blank.id, QuizSubmitRequest(answer=["2", "1.5"])).is_correct
    assert quiz.list_questions(conn, sample, "due") == []
    with conn:
        conn.execute("INSERT INTO courses(slug,name) VALUES('other','另一门')")
    assert quiz.import_chaoxing_bank(conn, "other", bank.bank_key)["imported"] == 5
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("key", ["../data", "a/b", "a\\b", "C:bank", "大写", "UPPER"])
def test_invalid_bank_key(conn, sample, bank_root, key):
    """目录键必须是小写字母、数字、下划线和连字符组成的单段。"""
    with pytest.raises(ValueError):
        quiz.import_chaoxing_bank(conn, sample, key, quiz_root=bank_root)


def test_six_cards_per_real_course_survive_reseed(conn, tmp_path):
    """核对每门六题的考纲归属与解析，重复建卡须保留作答和排期。"""
    slugs = seed_real_courses(conn, tmp_path / "无源目录")
    assert quiz.seed_default_quiz_cards(conn)["courses"] == dict.fromkeys(slugs, 6)
    for slug in slugs:
        cards = quiz.list_questions(conn, slug)
        assert len(cards) == 6 and all(q.explanation and q.answer and q.chapter_id for q in cards)
        types = {q.question_type for q in cards}
        assert "single" in types and "judge" in types and {"short", "calculation"} & types
        assert conn.execute("""SELECT COUNT(*) FROM quiz_questions q JOIN chapters c ON c.id=q.chapter_id
            WHERE q.course_slug=? AND (c.course_slug<>? OR c.syllabus_status='excluded')""", (slug, slug)).fetchone()[0] == 0
        assert quiz.get_quiz_summary(conn, slug).due_count == 6
    first = quiz.list_questions(conn, "probability-a")[0]
    quiz.submit_answer(conn, "probability-a", first.id, QuizSubmitRequest(answer="X"))
    assert quiz.seed_default_quiz_cards(conn)["imported"] == 0
    missed, = quiz.list_questions(conn, "probability-a", "wrongbook")
    assert missed.id == first.id and missed.fsrs.lapses == 1
    assert conn.execute("SELECT COUNT(*) FROM fsrs_states").fetchone()[0] == 30


@pytest.mark.parametrize(("rating", "stability", "difficulty", "interval"),
                         [(1, 0.5, 5.8, 0.25), (2, 1.25, 5.2, 1.0), (3, 1.5, 4.9, 1.5), (4, 2.5, 4.65, 3.25)])
def test_each_fsrs_rating(conn, sample, rating, stability, difficulty, interval):
    """对照四个公式检查初次评级、UTC 时间、间隔及持久化后的状态。"""
    card = quiz.create_custom_question(conn, sample, QuizQuestionCreateRequest(
        question_type="calculation", stem="计算二加二", answer="4", explanation="两组各有两个。"))
    result = quiz.submit_answer(conn, sample, card.id, QuizSubmitRequest(rating=rating))
    assert result.is_correct == (rating > 1) and result.rating == rating
    state = result.fsrs
    assert (state.stability, state.difficulty, result.next_interval_days) == pytest.approx((stability, difficulty, interval))
    assert state.reps == int(rating > 1) and state.lapses == int(rating == 1)
    assert state.in_wrongbook == (rating == 1)
    reviewed = datetime.fromisoformat(state.last_reviewed_at)
    assert reviewed.utcoffset() == timedelta(0)
    assert datetime.fromisoformat(state.due_at) - reviewed == timedelta(days=interval)
    assert quiz.list_questions(conn, sample)[0].fsrs == state
    assert conn.execute("SELECT rating FROM quiz_attempts WHERE question_id=?", (card.id,)).fetchone()[0] == rating


def test_wrongbook_streak_and_due_summary(conn, sample):
    """错误的客观答案强制 Again，Hard 后接 Good 或单次 Easy 可以移出错题本。"""
    card = quiz.create_custom_question(conn, sample, QuizQuestionCreateRequest(question_type="judge", stem="判断题", answer="正确"))

    def answer(value, rating=None):
        """从同一题号重复提交，观察累计统计与连续作答。"""
        return quiz.submit_answer(conn, sample, card.id, QuizSubmitRequest(answer=value, rating=rating))

    assert answer("错", 4).rating == 1
    assert answer("Ｔ", 3).fsrs.in_wrongbook
    assert answer(False).fsrs.lapses == 2
    hard = answer("对", 2)
    assert hard.fsrs.reps == 2 and hard.fsrs.in_wrongbook
    good = answer(True)
    assert not good.fsrs.in_wrongbook and good.fsrs.stability == pytest.approx(hard.fsrs.stability * 1.8)
    assert answer("错误").fsrs.in_wrongbook and not answer("true", 4).fsrs.in_wrongbook
    summary = quiz.get_quiz_summary(conn, sample)
    assert (summary.attempted_questions, summary.total_questions, summary.wrongbook_count,
            summary.due_count, summary.accuracy_rate) == (1, 1, 0, 0, 57.14)
    with conn:
        conn.execute("UPDATE fsrs_states SET due_at='2000-01-01 00:00:00' WHERE question_id=?", (card.id,))
    assert [q.id for q in quiz.list_questions(conn, sample, "due")] == [card.id]
    assert quiz.get_quiz_summary(conn, sample).due_count == 1


def test_parallel_submissions_keep_attempts_and_state(conn, sample):
    """两个独立连接同时作答时，第二次更新必须看到第一次的状态。"""
    card = quiz.create_custom_question(conn, sample, QuizQuestionCreateRequest(question_type="short", stem="列式", answer="x=1"))

    def submit_once(_):
        """在线程自己的数据库连接内提交 Good。"""
        with closing(get_connection()) as db:
            return quiz.submit_answer(db, sample, card.id, QuizSubmitRequest(rating=3)).fsrs.reps

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit_once, range(2))) == [1, 2]
    assert quiz.list_questions(conn, sample)[0].fsrs.stability == pytest.approx(2.7)
    assert conn.execute("SELECT COUNT(*) FROM quiz_attempts").fetchone()[0] == 2


def test_legacy_rows_migrate_without_reset(conn, sample):
    """从旧列结构恢复历史错题、零初值和缺失排期，二次初始化保留复习成果。"""
    with conn:
        for table, fields in (("quiz_questions", ("external_qid", "section_label", "source_origin")),
                              ("fsrs_states", ("state", "last_reviewed_at", "in_wrongbook")),
                              ("quiz_attempts", ("rating",))):
            for name in fields:
                conn.execute(f"ALTER TABLE {table} DROP COLUMN {name}")
        conn.executemany("""INSERT INTO quiz_questions(id,course_slug,question_type,stem,answer_json)
                        VALUES(?,'sample','judge',?,'"对"')""", [(13, "旧错题"), (14, "无排期题目")])
        conn.execute("INSERT INTO fsrs_states VALUES(13,0,0,'2026-01-01 00:00:00',1,1)")
        conn.execute("""INSERT INTO quiz_attempts(question_id,answer_json,is_correct,attempted_at)
                        VALUES(13,'"错"',0,'2025-12-31 23:00:00')""")
    init_db()
    old, new = quiz.list_questions(conn, sample)
    assert old.fsrs.in_wrongbook and old.fsrs.due_at.startswith("2026-01-01")
    assert old.fsrs.stability == 1.0 and old.fsrs.difficulty == 5.0 and old.fsrs.reps == 1
    assert new.fsrs.state == "new"
    answered = quiz.submit_answer(conn, sample, old.id, QuizSubmitRequest(answer="对", rating=4))
    init_db()
    assert quiz.list_questions(conn, sample)[0].fsrs == answered.fsrs


def test_sheet_evidence_boundaries_videos_and_cards(conn, tmp_path):
    """核对两种成品的出处、排除项、必看链接和错题，并检查 HTML 对原文的转义。"""
    seed_real_courses(conn, tmp_path / "无源目录")
    quiz.seed_default_quiz_cards(conn)
    slug = "probability-a"
    profile = apply_offline_profile_patch(conn, slug, OfflineProfilePatchRequest(
        course={"textbook": "课程教材", "exam_format": "闭卷"},
        chapters=[{"chapter_code": "Ch1", "evidence_items": [
            {"source_file": "课堂.md", "source_type": "markdown", "locator": "L3", "quote": "先列全概率，再算后验。"}]},
                  {"chapter_code": "Ch3-X", "deep_extensions": ["仅限伴学的圆形区域作图"]}]))
    detail = {"title": "考纲讲解", "parts": [{"page": 1, "part": "贝叶斯公式", "duration": 120},
                                          {"page": 2, "part": "商的分布", "duration": 100}]}
    map_and_save_video(conn, slug, "BV13J4m137Me", fetcher=lambda _: detail)
    card = quiz.create_custom_question(conn, slug, QuizQuestionCreateRequest(
        question_type="short", stem="复核不等式 <b>标记</b>", answer="边界", explanation="先核对等号。"))
    quiz.submit_answer(conn, slug, card.id, QuizSubmitRequest(rating=1))
    for fmt in ("markdown", "html"):
        exported = quiz.export_cheatsheet(conn, slug, fmt=fmt)
        path = Path(exported.file_path)
        assert path.parent == config.get_data_dir() / "exports" and path.read_text(encoding="utf-8") == exported.content
        assert exported.download_url == "/api/exports/" + path.name
        for token in (profile.name, "课程教材", "闭卷", "不用计算器", "明确不考", "7.2 估计量的一致性", "课堂.md",
                      "L3", "先列全概率，再算后验。", "贝叶斯", "?p=1", "错题本", "先核对等号。", "精选高频题速记卡"):
            assert token in exported.content
        assert "仅限伴学的圆形区域作图" not in exported.content and "?p=2" not in exported.content
        if fmt == "html":
            assert all(s in exported.content for s in ("@media print", "size: A4", "window.print()", "&lt;b&gt;"))
            assert "<b>标记</b>" not in exported.content and "<script src=" not in exported.content
    deep = quiz.export_cheatsheet(conn, slug, "deep", "markdown", False)
    assert "仅限伴学的圆形区域作图" in deep.content
    assert "先核对等号。" not in deep.content and "## 错题本" not in deep.content and "精选高频题速记卡" not in deep.content
    assert not list(path.parent.glob("*.tmp"))


def test_export_path_name_and_resolved_directory(tmp_path, monkeypatch):
    """既检查文件名，也检查导出目录通过符号链接或 Windows 联接跳转后的实际位置。"""
    data = (tmp_path / "isolated").resolve()
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data))
    for name in ("../note.md", "nested/file.md", "nested\\file.md", "C:note.md", "a..b.md"):
        with pytest.raises(ValueError):
            resolve_export_path(name)
    sibling = data / "courses"
    sibling.mkdir(parents=True)
    exports = data / "exports"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(sibling), str(exports))
    else:
        exports.symlink_to(sibling, target_is_directory=True)
    with pytest.raises(PermissionError):
        resolve_export_path("note.md")
    assert list(sibling.iterdir()) == []

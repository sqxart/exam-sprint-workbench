"""在独立课程数据库中验证速通闯关、就地做题与选课联动。"""

import json
import math
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.main import create_app
from backend.app.models import schemas as s
from backend.app.services import bili_service as bili, quiz_service, study_mode
from backend.app.services.mirror import load_course_profile


SLUG = "sprint-demo"
BASE = f"/api/courses/{SLUG}"
MAIN, FILL, DRILL, BLOCKED = (f"BV{i:010d}" for i in range(1, 5))


@pytest.fixture
def course(conn):
    """创建热度和重要度可独立调节的课程，并设一门外课检查隔离。"""
    with conn:
        conn.executemany("INSERT INTO courses(slug,name) VALUES (?,?)", [(SLUG, "练习课"), ("other", "外课")])
        for index, (code, title, status, importance) in enumerate([
            ("cold", "时域分析", "core", 5), ("hot", "系统稳定性", "core", 2),
            ("paper", "频域分析", "core", 1), ("low", "系统校正", "low_freq", 5),
            ("omit", "非线性系统", "excluded", 5),
        ]):
            points = ["劳斯判据", "稳定条件"] if code == "hot" else [title]
            conn.execute("""INSERT INTO chapters(course_slug,chapter_code,title,sort_order,syllabus_status,
                importance,key_points_json,question_patterns_json,deep_derivations_json)
                VALUES (?,?,?,?,?,?,?,'["例题"]','["推导"]')""",
                (SLUG, code, title, index, status, importance, json.dumps(points)))
    return dict(conn.execute("SELECT chapter_code,id FROM chapters WHERE course_slug=?", (SLUG,)))


@pytest.fixture
def client(conn):
    """直接调用当前应用的 HTTP 入口，与测试数据库共用数据目录。"""
    return TestClient(create_app())


def _question(conn, chapter, stem, origin="homework", teacher=False, set_id=None):
    """通过题库的入库流程创建带初始复习状态的题目。"""
    question = s.QuizQuestionCreateRequest(chapter_id=chapter, question_type="blank", stem=stem, answer="1")
    return quiz_service._insert_question(conn, SLUG, question, origin=origin, is_teacher_priority=teacher,
                                         homework_set_id=set_id)


def _video(conn, bvid, pages, role="primary", author="教研室"):
    """用指定章节、时长和判定建分集，使预算边界精确到秒。"""
    video = conn.execute("INSERT INTO bili_videos(course_slug,bvid,title,author,role) VALUES(?,?,?,?,?)",
                         (SLUG, bvid, "讲解", author, role)).lastrowid
    for page, (chapter, duration, verdict) in enumerate(pages, 1):
        conn.execute("""INSERT INTO bili_parts(video_id,page,title,duration,chapter_id,part_verdict)
                     VALUES(?,?,?,?,?,?)""", (video, page, f"讲解{page}", duration, chapter, verdict))
    return video


@pytest.fixture
def mapped(conn, course):
    """同一主课包含被切片替代的整集和已看整集，另外提供三种视频角色。"""
    hot, cold = course["hot"], course["cold"]
    with conn:
        main = _video(conn, MAIN, [(hot, 600, "must_watch"), (hot, 67, "must_watch"),
                                   (cold, 1801, "must_watch"), (hot, 60, "optional"), (hot, 10, "skip")])
        conn.execute("UPDATE bili_parts SET watched=1 WHERE video_id=? AND page=2", (main,))
        _video(conn, FILL, [(hot, 77, "must_watch")], "gap_filler")
        _video(conn, DRILL, [(hot, 19, "must_watch")], "drill_backup")
        _video(conn, BLOCKED, [(hot, 500, "must_watch")], author="屏蔽讲师")
        conn.execute("INSERT INTO bili_up_preferences(scope,up_name,kind) VALUES(?,'屏蔽','blocked')", (SLUG,))
    return bili.create_segment(conn, SLUG, MAIN, s.BiliSegmentCreateRequest(
        page=1, start_sec=7, end_sec=108, chapter_id=hot, topic_label="劳斯判据", priority_score=15))


@pytest.fixture
def questions(conn, course):
    """建立普通题、重点题、原卷题、纯练习章节和不应进入卡片的题。"""
    with conn:
        set_id = conn.execute("INSERT INTO homework_sets(course_slug,title) VALUES(?,'第二周作业')", (SLUG,)).lastrowid
        result = {stem: _question(conn, course["hot"], stem, origin, teacher, set_id if origin == "homework" else None)
                  for stem, origin, teacher in [
                      ("常规题", "homework", False), ("稍后答错", "homework", False),
                      ("劳斯判据", "homework", True), ("真题一", "past_exam", False),
                      ("真题二", "past_exam", False)]}
        result["纸笔题"] = _question(conn, course["paper"], "纸笔题")
        _question(conn, course["hot"], "自建题", "custom")
        _question(conn, course["omit"], "考纲排除题")
    return result


def test_parts_order_and_practice(conn, course, questions):
    """核对综合权重、剪枝、无视频时的刷题估时和章内题库来源。"""
    view = study_mode.build_study_mode_view(conn, SLUG, "sprint")
    assert [c.chapter_code for c in view.sprint_parts] == ["hot", "cold", "paper", "low"]
    assert [c.part_index for c in view.sprint_parts] == [1, 2, 3, 4]
    assert [c.chapter_code for c in view.pruned_chapters] == ["omit"]
    hot = view.sprint_parts[0]
    assert hot.chapter_id == course["hot"] and hot.priority_weight == 100 + 2 * 12 + 60 + 8
    assert (hot.homework_count, hot.teacher_priority_count, hot.past_exam_count) == (3, 1, 2)
    assert hot.homework_heat == 100 and hot.heat_label
    assert hot.key_points == ["劳斯判据", "稳定条件"] and hot.question_patterns == ["例题"]
    assert not hot.has_video_coverage and hot.total_speed_seconds == 5 * 240
    assert view.sprint_summary.remaining_speed_seconds == 6 * 240
    assert not view.sprint_summary.budget_active


@pytest.mark.parametrize("speed", [1, 1.5, 2])
def test_speed_and_video_buckets(conn, course, mapped, speed):
    """逐项向上取整后再汇总，排除重复整集、已看负荷及次要视频。"""
    view = study_mode.build_study_mode_view(conn, SLUG, "sprint", speed=speed)
    hot = next(c for c in view.sprint_parts if c.chapter_code == "hot")
    summary = view.sprint_summary
    assert summary.playback_speed == view.playback_speed == speed
    assert [(i.bvid, i.page) for i in hot.must_watch_items] == [(MAIN, 1), (MAIN, 2)]
    seg, watched = hot.must_watch_items
    assert (seg.item_type, seg.item_id, seg.source, seg.start_sec, seg.end_sec) == ("segment", mapped.id, "manual", 7, 108)
    assert seg.jump_url.endswith("?p=1&t=7") and watched.jump_url.endswith("?p=2")
    assert [i.raw_seconds for i in hot.must_watch_items] == [101, 67]
    assert [(i.page, i.bvid) for i in hot.optional_items] == [(4, MAIN), (1, FILL)]
    assert [i.bvid for i in hot.drill_backup_items] == [DRILL]
    assert all(i.speed_seconds == math.ceil(i.raw_seconds / speed) and i.is_budget_selected
               for c in view.sprint_parts for i in c.must_watch_items + c.optional_items + c.drill_backup_items)
    assert watched.watched and (summary.watched_video_items, summary.total_video_items) == (1, 3)
    assert hot.remaining_video_raw_seconds == 101 and hot.raw_video_seconds == 168
    assert hot.remaining_video_speed_seconds == seg.speed_seconds
    assert hot.speed_video_seconds == hot.remaining_video_speed_seconds + watched.speed_seconds
    assert summary.total_raw_seconds == 1969 and summary.remaining_raw_seconds == 1902
    assert summary.remaining_video_speed_seconds == hot.remaining_video_speed_seconds + math.ceil(1801 / speed)
    assert summary.total_speed_seconds == summary.remaining_video_speed_seconds + watched.speed_seconds


def test_speed_api_persistence_and_validation(course, mapped, client):
    """保存倍速后可临时覆盖，其他课程、非法倍速和越界预算均不影响偏好。"""
    assert client.put(f"{BASE}/sprint-speed", json={"speed": 1.5}).json() == {"course_slug": SLUG, "speed": 1.5}
    assert client.get(f"{BASE}/study-view?speed=2").json()["playback_speed"] == 2
    for query in ["speed=0.74", "speed=3.01", "speed=nan", "budget_minutes=9", "budget_minutes=1441"]:
        assert client.get(f"{BASE}/study-view?{query}").status_code == 422
    assert client.put(f"{BASE}/sprint-speed", json={"speed": 0}).status_code == 422
    assert client.put("/api/courses/missing/sprint-speed", json={"speed": 2}).status_code == 404
    assert client.get("/api/courses/other/study-view").json()["playback_speed"] == 1
    assert client.get(f"{BASE}/study-view").json()["sprint_summary"]["playback_speed"] == 1.5


def test_inline_question_submission(course, questions, client):
    """从卡片直接提交作业和真题，刷新后在各自列表按最新错题状态排序。"""
    for stem in ["稍后答错", "真题二"]:
        response = client.post(f"{BASE}/quiz/questions/{questions[stem]}/submit", json={"answer": "0"})
        assert response.status_code == 200 and not response.json()["is_correct"]
    hot = client.get(f"{BASE}/study-view?budget_minutes=60").json()["sprint_parts"][0]
    homework, past = hot["homework_questions"], hot["past_exam_questions"]
    assert [q["stem"] for q in homework] == ["劳斯判据", "稍后答错", "常规题"]
    assert homework[1]["fsrs"]["in_wrongbook"] and homework[1]["homework_set_title"] == "第二周作业"
    assert [q["stem"] for q in past] == ["真题二", "真题一"] and past[0]["fsrs"]["in_wrongbook"]
    assert hot["budget_question_ids"] == [questions[k] for k in ("劳斯判据", "稍后答错", "真题二")]


@pytest.mark.parametrize("minutes", [30, 180])
def test_budget_selection(conn, course, mapped, questions, minutes):
    """超长高分项排首位时继续选短片，动笔配额只用于入选章节的代表题。"""
    # 令长课在两个预算下收益密度都最高，但仅在三小时方案内放得下。
    with conn:
        conn.execute("UPDATE bili_parts SET match_score=100000 WHERE chapter_id=?", (course["cold"],))
    view = study_mode.build_study_mode_view(conn, SLUG, "sprint", budget_minutes=minutes)
    summary = view.sprint_summary
    assert summary.budget_active and summary.budget_minutes == minutes
    assert summary.budget_practice_ratio == 0.25
    assert summary.budget_video_seconds + summary.budget_practice_seconds == minutes * 60
    selected = [i for c in view.sprint_parts for i in c.must_watch_items if i.is_budget_selected]
    assert len(selected) == summary.budget_selected_video_count == (1 if minutes == 30 else 2)
    assert all(not i.watched for i in selected) and sum(i.speed_seconds for i in selected) <= summary.budget_video_seconds
    assert any(i.item_type == "segment" and i.item_id == mapped.id for i in selected)
    cards = {c.chapter_code: c for c in view.sprint_parts}
    assert cards["cold"].budget_included == (minutes == 180)
    assert cards["hot"].budget_included and not cards["low"].budget_included
    assert cards["hot"].budget_question_ids[0] == questions["劳斯判据"]
    assert all(not item.is_budget_selected for c in view.sprint_parts for item in c.optional_items + c.drill_backup_items)
    assert summary.budget_selected_question_count == sum(len(c.budget_question_ids) for c in cards.values())
    assert summary.budget_selected_question_count == min(6, summary.budget_practice_seconds // 240)
    if minutes == 180:
        assert cards["paper"].budget_included and cards["paper"].budget_question_ids == [questions["纸笔题"]]
    assert str(minutes) in summary.budget_note


def test_budget_scarce_or_many_questions(conn, course):
    """无题预留整理时间，题多时提高预留比例并限制常规估时，纯练习章也能入选。"""
    empty = study_mode.build_study_mode_view(conn, SLUG, "sprint", budget_minutes=30).sprint_summary
    assert empty.budget_practice_ratio == 0.2 and empty.budget_practice_seconds == 360
    assert not empty.budget_selected_video_count and not empty.budget_selected_question_count
    with conn:
        for num in range(53):
            _question(conn, course["paper"], f"练习{num}")
    view = study_mode.build_study_mode_view(conn, SLUG, "sprint", budget_minutes=30)
    card = next(c for c in view.sprint_parts if c.chapter_code == "paper")
    assert len(card.homework_questions) == 53 and card.estimated_practice_seconds == 1500
    assert view.sprint_summary.budget_practice_ratio == 0.28
    assert card.budget_included and len(card.budget_question_ids) == 2
    with conn:
        conn.execute("UPDATE chapters SET estimated_hours=0.1 WHERE id=?", (course["paper"],))
    limited = study_mode.build_study_mode_view(conn, SLUG, "sprint")
    assert limited.sprint_summary.remaining_practice_seconds == 360


def test_budget_replays_after_all_watched(conn, course, mapped):
    """全部已看时保留未通关章的复习机会，已通关章不占预算。"""
    with conn:
        conn.execute("UPDATE bili_parts SET watched=1")
        conn.execute("UPDATE bili_segments SET watched=1")
    study_mode.toggle_sprint_part(conn, SLUG, course["cold"], True)
    view = study_mode.build_study_mode_view(conn, SLUG, "sprint", budget_minutes=30)
    assert view.sprint_summary.remaining_video_speed_seconds == 0
    selected = [i for c in view.sprint_parts for i in c.must_watch_items if i.is_budget_selected]
    assert len(selected) == 2 and all(i.watched for i in selected)
    assert all(not c.budget_included for c in view.sprint_parts if c.passed)


def test_budget_prefers_short_high_weight_clip(conn, course, questions):
    """两项各自都能放入急救方案但不能同时入选时，按收益密度挑选。"""
    with conn:
        _video(conn, MAIN, [(course["cold"], 1100, "must_watch")])
        _video(conn, FILL, [(course["hot"], 1800, "must_watch")], "gap_filler")
    clip = bili.create_segment(conn, SLUG, FILL, s.BiliSegmentCreateRequest(
        chapter_id=course["hot"], topic_label="劳斯判据", start_sec=100, end_sec=1000))
    view = study_mode.build_study_mode_view(conn, SLUG, "sprint", budget_minutes=30)
    items = [i for c in view.sprint_parts for i in c.must_watch_items]
    assert all(i.speed_seconds <= view.sprint_summary.budget_video_seconds for i in items)
    chosen, = [i for i in items if i.is_budget_selected]
    assert (chosen.item_type, chosen.item_id) == ("segment", clip.id)
    assert chosen.value_density == max(i.value_density for i in items)


def test_gap_filler_only_required_for_missing_coverage_or_suggested_targets(conn, course):
    """已有主课的章节只补指定整集和切片，缺口章保留所有必看补课项。"""
    hot, cold = course["hot"], course["cold"]
    with conn:
        _video(conn, FILL, [(hot, 37000, "must_watch"), (hot, 600, "must_watch"), (hot, 45, "must_watch"),
                            (cold, 30, "must_watch"), (cold, 40, "must_watch")], "gap_filler")
        main = _video(conn, MAIN, [(hot, 90, "must_watch"), (cold, 50, "optional")])
        targets = [{"bvid": FILL, "page": 2, "start_sec": 10}, {"bvid": FILL, "page": 3}]
        conn.execute("UPDATE bili_videos SET subtopic_gaps_json=? WHERE id=?",
                     (json.dumps([{"chapter_id": hot, "suggested_fillers": targets}]), main))
    for start in (10, 50):
        bili.create_segment(conn, SLUG, FILL, s.BiliSegmentCreateRequest(
            page=2, start_sec=start, end_sec=start + 20, topic_label="稳定条件", chapter_id=hot))
    view = study_mode.build_study_mode_view(conn, SLUG, "sprint")
    cards = {card.chapter_code: card for card in view.sprint_parts}
    assert {(i.bvid, i.page, i.start_sec) for i in cards["hot"].must_watch_items} == {
        (MAIN, 1, 0), (FILL, 2, 10), (FILL, 3, 0)}
    assert {(i.page, i.start_sec, i.part_verdict) for i in cards["hot"].optional_items} == {
        (1, 0, "optional"), (2, 50, "optional")}
    assert {i.page for i in cards["cold"].must_watch_items} == {4, 5}
    assert (view.sprint_summary.total_raw_seconds, view.sprint_summary.total_video_items) == (225, 5)


def test_segment_replaces_page_only_for_its_own_chapter(conn, course):
    """同一分集包含其他章的切片时，仍保留原章的整集学习项。"""
    with conn:
        _video(conn, MAIN, [(course["cold"], 300, "must_watch")])
    bili.create_segment(conn, SLUG, MAIN, s.BiliSegmentCreateRequest(
        chapter_id=course["hot"], start_sec=50, end_sec=80, topic_label="稳定条件"))
    view = study_mode.build_study_mode_view(conn, SLUG, "sprint")
    assert [(c.chapter_code, i.item_type) for c in view.sprint_parts for i in c.must_watch_items] == [
        ("cold", "part"), ("hot", "segment")]


def test_progress_api_and_mirrors(course, questions, mapped, client):
    """通关与撤回跨请求生效，剩余负荷和双存储镜像随同一课程状态更新。"""
    url = f"{BASE}/sprint-parts/{course['hot']}"
    folder = config.get_data_dir() / "courses" / SLUG
    assert client.patch(f"/api/courses/other/sprint-parts/{course['hot']}", json={"passed": True}).status_code == 404
    for passed, status in [(True, "mastered"), (True, "mastered"), (False, "in_progress")]:
        assert client.patch(url, json={"passed": passed}).json()["mastery_status"] == status
        prof = json.loads((folder / "profile.json").read_text("utf-8"))
        assert next(c for c in prof["chapters"] if c["id"] == course["hot"])["mastery_status"] == status
        assert "系统稳定性" in (folder / "COURSE_BRIEF.md").read_text("utf-8")
        view = client.get(f"{BASE}/study-view?speed=2&budget_minutes=30").json()
        card = view["sprint_parts"][0]
        summary = view["sprint_summary"]
        assert card["passed"] == passed and summary["completed_parts"] == int(passed)
        assert card["total_speed_seconds"] == (0 if passed else 51 + 1200)
        assert summary["remaining_speed_seconds"] == card["total_speed_seconds"] + 901 + 240
        assert card["budget_included"] != passed


def test_deep_preserves_route(course, questions, client):
    """伴学模式保留教学顺序、排除章推导和三个阶段，速通预算不生效。"""
    view = client.get(f"{BASE}/study-view?mode=deep&speed=2&budget_minutes=30").json()
    assert [c["chapter_code"] for c in view["visible_chapters"]] == ["cold", "hot", "paper", "low", "omit"]
    assert view["visible_chapters"][-1]["study_note"] == "本校不考·体系拓展"
    assert len(view["daily_plan"]) == 3 and "非线性系统：推导" in view["daily_plan"][1]["action_items"]
    assert not view["sprint_parts"] and not view["sprint_summary"]["budget_active"]


def test_generated_segment_scores(conn, course):
    """简介及字幕切片均采用真实章节热度和本段命中的作业子考点，重复映射分值稳定。"""
    detail = {"title": "例题", "parts": [{"page": 1, "part": "系统稳定性", "duration": 120, "cid": 1}],
              "description": "00:00 劳斯判据\n01:00 稳定条件"}
    with conn:
        _question(conn, course["hot"], "劳斯判据题", teacher=True)
    for _ in range(2):
        video = bili.map_and_save_video(conn, SLUG, MAIN, fetcher=lambda _: detail)
        profile = load_course_profile(conn, SLUG)
        terms = bili.build_course_term_index(conn, profile)
        for item in video.segments:
            base = bili.match_part_to_chapters(item.topic_label, profile.chapters, "sprint", terms)["match_score"]
            assert item.priority_score == base + 25 + 4 + (2 if item.topic_label == "劳斯判据" else 0)
        assert len(video.segments) == 2
    subtitle = {"items": [{"from": 10, "to": 20, "content": "劳斯判据"}]}
    result = SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "data": {"subtitle": subtitle}}))
    verified = bili.deep_verify_video(conn, SLUG, MAIN, s.BiliDeepVerifyRequest(use_videoshot=False),
                                      runner=lambda *args, **kwargs: result)
    clip, = [i for i in verified.video.segments if i.source == "subtitle"]
    assert clip.priority_score == video.segments[0].priority_score


def test_homework_changes_compose_order(conn, course):
    """给同成本的第二个缺口增加老师重点，拼课顺序随新作业即时翻转。"""
    with conn:
        _video(conn, MAIN, [(course["paper"], 100, "must_watch")], author="主讲")
        conn.execute("INSERT INTO bili_up_preferences(scope,up_name,kind) VALUES(?,'主讲','preferred')", (SLUG,))
        _video(conn, FILL, [(course["cold"], 100, "must_watch")])
        _video(conn, DRILL, [(course["hot"], 100, "must_watch")])
    req = s.BiliAutoComposeRequest()
    first = bili.auto_compose_course_videos(conn, SLUG, req)
    assert [i["bvid"] for i in first.selected_items] == [MAIN, FILL, DRILL]
    with conn:
        _question(conn, course["hot"], "劳斯判据", teacher=True)
    second = bili.auto_compose_course_videos(conn, SLUG, req)
    assert [i["bvid"] for i in second.selected_items] == [MAIN, DRILL, FILL]
    assert [v.bvid for v in second.gap_fillers] == [DRILL, FILL]

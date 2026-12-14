"""通过 FastAPI 的 HTTP 入口验证离线工作台、可读镜像与导出文件。"""

import json
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.database import get_connection
from backend.app.main import create_app
from backend.app.models.schemas import BiliSearchCandidate
from backend.app.services import byom_client
from backend.app.services.bili import client as bili_client

NUMERICAL_COURSE = "/api/courses/numerical-methods"
TEST_BVID = "BV0000000001"


@pytest.fixture
def client(tmp_path, monkeypatch):
    """在独立的数据目录启动应用，并将两个资料源和 SPA 首页指向临时目录。"""
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path / "workspace_data"))
    replay, banks = tmp_path / "回放", tmp_path / "题库"
    replay.mkdir()
    banks.mkdir()
    monkeypatch.setattr(config, "READONLY_REPLAY_ROOT", replay)
    monkeypatch.setattr(config, "READONLY_QUIZ_ROOT", banks)
    monkeypatch.setattr(config, "READONLY_ROOTS", (replay, banks))

    # 首页必须在装配路由前就位，才能检验启用 SPA 回退时的 API 响应。
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    dist = tmp_path / "frontend" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<title>临时工作台</title>", encoding="utf-8")
    with TestClient(create_app()) as session:
        yield session


def _json(response, status=200):
    """先核对 HTTP 状态，再读取业务数据。"""
    assert response.status_code == status, response.request.url.path
    return response.json()


@pytest.fixture
def course_url(client):
    """从 HTTP 入口新建一门空课，供建档、扫描及题库流程使用。"""
    fields = {"slug": "probability-lab", "name": "概率习题课"}
    course = _json(client.post("/api/courses", json=fields), 201)
    assert course["slug"] == fields["slug"] and course["name"] == fields["name"]
    return f"/api/courses/{course['slug']}"


def test_health_and_capture_guide(client):
    """健康检查反映实际课程数和资料目录，采集指南指向同一回放源。"""
    health = _json(client.get("/api/health"))
    courses = _json(client.get("/api/courses"))
    assert health["status"] == "ok"
    assert health["course_count"] == len(courses) == 5
    assert health["readonly_sources"] == {
        "replay_root": {"path": str(config.READONLY_REPLAY_ROOT), "exists": True},
        "quiz_root": {"path": str(config.READONLY_QUIZ_ROOT), "exists": True},
    }
    guide = _json(client.get("/api/settings/capture-guide"))
    assert guide["readonly_replay_root"] == health["readonly_sources"]["replay_root"]["path"]
    assert guide["steps"] and all(step["command_or_hint"] for step in guide["steps"])
    assert guide["sync_tip"]


def test_byom_settings_only_return_a_masked_key(client):
    """保存、回读和校验失败的响应都不能回显提交的密钥。"""
    url = "/api/settings/byom"
    initial = _json(client.get(url))
    assert initial["has_api_key"] is False and initial["api_key_hint"] == ""
    assert _json(client.get("/api/health"))["byom_configured"] is False

    key = f"sk-fixture-{uuid4().hex}"
    saved = client.put(url, json={"provider": "openai_compatible", "model": "test-model", "api_key": key})
    invalid = client.put(url, json={"provider": key})
    loaded = client.get(url)
    assert not any(key in response.text for response in (saved, invalid, loaded))
    assert _json(invalid, 422)["detail"]
    for response in (saved, loaded):
        public = _json(response)
        assert "api_key" not in public
        assert public["has_api_key"] is True
        assert public["api_key_hint"] == f"sk-...{key[-4:]}"
        assert (public["provider"], public["model"]) == ("openai_compatible", "test-model")
    assert _json(client.get("/api/health"))["byom_configured"] is True


def test_byom_without_credential_store_returns_safe_error(client, monkeypatch):
    """凭据库不可用时，HTTP 响应给出固定提示且不创建明文配置。"""
    monkeypatch.setattr(byom_client, "keyring", None)
    url = "/api/settings/byom"
    key = uuid4().hex
    rejected = client.put(url, json={"api_key": key})
    if key in rejected.text:
        pytest.fail("模型设置响应含完整密钥", pytrace=False)
    assert "系统凭据库不可用" in _json(rejected, 503)["detail"]
    assert _json(client.get(url))["has_api_key"] is False
    assert not (config.get_data_dir() / "settings.json").exists()


def test_quiz_stars_persist_across_clients_and_ignore_stale_ids(client, course_url):
    """分别通过两个 HTTP 客户端读写收藏，重复迁移只影响仍存在的题号。"""
    questions = course_url + "/quiz/questions"
    payload = {"question_type": "short", "stem": "说明期望的线性性质", "answer": "期望可加"}
    first = _json(client.post(questions, json=payload), 201)
    second = _json(client.post(questions, json={**payload, "stem": "说明方差的性质"}), 201)
    assert first["is_starred"] is False and second["is_starred"] is False
    first_id, second_id = first["id"], second["id"]
    star = f"/api/quiz/questions/{first_id}/star"
    assert _json(client.put(star, json={"starred": True})) == {"starred": True}

    # 复用已初始化的数据目录，避免第二个客户端重复启动后台任务。
    with closing(TestClient(client.app, base_url="http://localhost:5173")) as other_client:
        assert _json(other_client.get("/api/quiz/stars"))["starred_ids"] == [first_id]
        ids = {"question_ids": [second_id, second_id, -1, 9999999, 2**63]}
        for _ in range(2):
            assert _json(other_client.post("/api/quiz/stars/sync", json=ids))["starred_ids"] == [first_id, second_id]
        assert all(row["is_starred"] for row in _json(client.get(questions)))
        assert _json(other_client.put(star, json={"starred": False})) == {"starred": False}
        assert _json(client.get("/api/quiz/stars"))["starred_ids"] == [second_id]
        assert other_client.put("/api/quiz/questions/9999999/star", json={"starred": True}).status_code == 404

    with closing(get_connection()) as conn, conn:
        conn.execute("DELETE FROM quiz_questions WHERE id=?", (second_id,))
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert _json(client.get("/api/quiz/stars"))["starred_ids"] == []


def test_seed_indexes_new_material_and_keeps_custom_course(client, course_url):
    """启动后加入的原件在再次建档时进入预设课程，自建课程仍可在清单找到。"""
    source = config.READONLY_REPLAY_ROOT / "数值计算方法" / "补充说明.md"
    source.parent.mkdir()
    source.write_text("期末需手算牛顿迭代。", encoding="utf-8")
    assert _json(client.get(NUMERICAL_COURSE))["source_count"] == 0

    seeded = _json(client.post("/api/courses/seed"))
    assert set(seeded["seeded_slugs"]) == {
        "probability-a", "physics-a2", "marxism-basic", "discrete-math", "numerical-methods",
    }
    courses = _json(client.get("/api/courses"))
    assert seeded["course_count"] == len(courses) == 6
    assert {course["slug"] for course in courses} == set(seeded["seeded_slugs"]) | {"probability-lab"}
    profile = _json(client.get(NUMERICAL_COURSE))
    assert profile["source_count"] == 1
    assert profile["course_sources"][0]["source_file"] == str(source.resolve())
    assert profile["evidence_items"][0]["quote"] == "期末需手算牛顿迭代。"


def test_course_and_chapter_edits_update_both_mirrors(client, course_url, tmp_path):
    """课程修改、离线回填与章节修改各自发布 JSON 快照和可读简报。"""
    folder = tmp_path / "workspace_data" / "courses" / "probability-lab"

    def check_mirrors(profile, *fragments):
        """对照当前请求的档案与本次操作应写入简报的内容。"""
        assert json.loads((folder / "profile.json").read_text(encoding="utf-8")) == profile
        brief = (folder / "COURSE_BRIEF.md").read_text(encoding="utf-8")
        for fragment in fragments:
            assert fragment in brief

    original = _json(client.get(course_url))
    assert original["chapters"] == []
    check_mirrors(original, "概率习题课")

    updated = _json(client.patch(course_url, json={"textbook": "概率讲义"}))
    assert updated["textbook"] == "概率讲义"
    check_mirrors(updated, "概率讲义")

    patch = {
        "course": {"exam_format": "闭卷"},
        "chapters": [{"chapter_code": "Ch1", "title": "条件概率", "syllabus_status": "core"}],
    }
    patched = _json(client.post(f"{course_url}/offline-patch", json=patch))
    chapter, = patched["chapters"]
    assert (chapter["chapter_code"], chapter["title"]) == ("Ch1", "条件概率")
    assert patched["exam_format"] == "闭卷" and patched["textbook"] == "概率讲义"
    check_mirrors(patched, "条件概率", "闭卷")

    edited = _json(client.patch(f"{course_url}/chapters/{chapter['id']}", json={
        "mastery_status": "mastered", "notes": "先列出条件事件",
    }))
    assert edited["id"] == chapter["id"] and edited["mastery_status"] == "mastered"
    assert edited["notes"] == "先列出条件事件"
    current = _json(client.get(course_url))
    assert current["chapters"] == [edited]
    check_mirrors(current, "先列出条件事件", "条件概率", "概率讲义")


def test_scan_and_sync_replay_feed_the_offline_build_prompt(client, course_url):
    """手选扫描与按课同步都保留原文定位，离线建档提示可直接引用这两份资料。"""
    folder = config.READONLY_REPLAY_ROOT / "概率习题课"
    folder.mkdir()
    notice = folder / "考纲.md"
    notice.write_text("本周复习安排\n条件概率是必考内容。", encoding="utf-8")
    scan = _json(client.post(f"{course_url}/scan", json={"target_dirs": [str(folder)]}))
    assert (scan["scanned_files"], scan["evidence_added"], scan["errors"]) == (1, 1, [])

    replay = folder / "第二讲.txt"
    replay.write_text("== [01] 03:20 ==\n期末要会用全概率公式。", encoding="utf-8")
    synced = _json(client.post(f"{course_url}/sync-replay"))
    assert (synced["scanned_files"], synced["skipped_files"], synced["evidence_added"], synced["errors"]) == (1, 1, 1, [])
    profile = _json(client.get(course_url))
    assert {(e["source_file"], e["locator"], e["quote"]) for e in profile["evidence_items"]} == {
        (str(notice.resolve()), "L2", "条件概率是必考内容。"),
        (str(replay.resolve()), "03:20", "期末要会用全概率公式。"),
    }
    prompt = _json(client.get(f"{course_url}/offline-build-prompt"))
    assert prompt["course_slug"] == profile["slug"]
    for fragment in ("概率习题课", str(notice.resolve()), "03:20", "期末要会用全概率公式。"):
        assert fragment in prompt["prompt"]


def test_study_modes_and_persistent_sprint_check_in(client):
    """伴学展开全考纲，速通排除非考试章节，重新启动应用仍读得到冲刺打卡。"""
    url = f"{NUMERICAL_COURSE}/study-view"
    sprint = _json(client.get(url, params={"mode": "sprint"}))
    deep = _json(client.get(url, params={"mode": "deep"}))
    assert (sprint["mode"], deep["mode"]) == ("sprint", "deep")
    visible = {c["title"] for c in sprint["visible_chapters"]}
    excluded = {c["title"] for c in sprint["pruned_chapters"]}
    assert "非线性方程求根" in visible and "上机编程题" in excluded
    assert visible.isdisjoint(excluded)
    assert {c["title"] for c in deep["visible_chapters"]} == visible | excluded

    task = sprint["daily_plan"][0]
    assert task["completed"] is False
    saved = _json(client.patch(f"{NUMERICAL_COURSE}/sprint-tasks/{task['id']}", json={"completed": True}))
    assert saved["id"] == task["id"] and saved["completed"] is True and saved["completed_at"]
    with TestClient(create_app()) as reopened:
        plan = _json(reopened.get(url, params={"mode": "sprint"}))
    assert next(t for t in plan["daily_plan"] if t["id"] == task["id"]) == saved
    assert plan["metrics"]["completed_tasks"] == 1


def test_bili_search_uses_course_queries_and_returns_unique_candidates(client, monkeypatch):
    """使用伴学查询词搜索，多次命中的同一视频只占一个候选名额。"""
    url = f"{NUMERICAL_COURSE}/bili"
    suggested = _json(client.get(f"{url}/queries", params={"mode": "deep"}))
    assert (suggested["course_slug"], suggested["mode"]) == ("numerical-methods", "deep")
    terms = suggested["queries"]
    assert len(terms) >= 2 and all("数值" in term for term in terms)
    first = BiliSearchCandidate(bvid=TEST_BVID, title="牛顿法讲解")
    second = BiliSearchCandidate(bvid="BV0000000002", title="二分法例题")

    def search(query, max_results):
        """两次本地查询结果重叠，第二次补足两个不同候选。"""
        assert max_results == 2
        return {terms[0]: [first], terms[1]: [first, second]}[query]

    monkeypatch.setattr(bili_client, "run_bili_search", search)
    found = _json(client.post(f"{url}/search", json={"mode": "deep", "max_results": 2}))
    assert (found["course_slug"], found["mode"]) == ("numerical-methods", "deep")
    assert found["queries"] == terms[:2]
    assert [(c["bvid"], c["title"]) for c in found["candidates"]] == [
        (first.bvid, first.title), (second.bvid, second.title),
    ]


@pytest.fixture
def bili_video(monkeypatch):
    """替代外部视频详情，保留真实的考纲匹配、落库和镜像写入。"""
    def fetch(bvid):
        """提供一集校内考点和一集明确排除的内容。"""
        assert bvid == TEST_BVID
        return {"bvid": bvid, "title": "数值方法复习课", "parts": [
            {"page": 1, "part": "二分法与牛顿法", "duration": 120},
            {"page": 2, "part": "MATLAB 编程", "duration": 60},
        ]}

    monkeypatch.setattr(bili_client, "fetch_bili_video_detail_and_parts", fetch)
    return TEST_BVID


def test_bili_map_and_part_progress_persist(client, bili_video):
    """按考纲映射分集，分别提交观看打卡和时间戳笔记后从视频清单读回。"""
    url = f"{NUMERICAL_COURSE}/bili"
    mapped = _json(client.post(f"{url}/map", json={"bvid": bili_video, "mode": "sprint"}))
    assert (mapped["bvid"], mapped["effective_duration"], mapped["saved_duration"]) == (bili_video, 120, 60)
    assert [(p["page"], p["part_verdict"]) for p in mapped["parts"]] == [(1, "must_watch"), (2, "skip")]

    part_url = f"{url}/videos/{bili_video}/parts/1"
    watched = _json(client.patch(part_url, json={"watched": True}))
    assert watched["watched"] is True and watched["watched_at"]
    notes = [{"time_sec": 65, "time_label": "01:05", "text": "先确认初值"}]
    annotated = _json(client.patch(part_url, json={"timestamp_notes": notes}))
    assert annotated["timestamp_notes"] == notes and annotated["watched"] is True
    assert annotated["watched_at"] == watched["watched_at"]
    video, = _json(client.get(f"{url}/videos"))
    assert (video["bvid"], video["watched_count"]) == (bili_video, 1)
    assert video["parts"] == [annotated, mapped["parts"][1]]


def test_bili_import_recommended_uses_only_the_requested_course(client, bili_video):
    """从临时推荐清单中导入本课条目，通过视频列表核对来源与推荐理由。"""
    path = config.READONLY_REPLAY_ROOT / "B站网课推荐.md"
    path.write_text(f"## 数值计算方法\n1. **方程求根复习**（{bili_video}）\n"
                    "## 离散数学\n1. **图论练习**（BV0000000002）\n", encoding="utf-8")
    url = f"{NUMERICAL_COURSE}/bili"
    result = _json(client.post(f"{url}/import-recommended", json={}))
    assert result["imported_count"] == 1
    video, = result["videos"]
    assert (video["bvid"], video["source_origin"], video["recommendation_reason"]) == (
        bili_video, "recommended_md", "方程求根复习",
    )
    assert _json(client.get(f"{url}/videos")) == [video]
    assert _json(client.get("/api/courses/discrete-math/bili/videos")) == []


def test_context_pack_file_matches_course_history(client, tmp_path):
    """用目标章节和卡点生成上下文包，正文、磁盘文件和历史预览对应同一次导出。"""
    profile = _json(client.get(NUMERICAL_COURSE))
    chapter = next(c for c in profile["chapters"] if c["title"] == "非线性方程求根")
    request = {"mode": "deep", "chapter_ids": [chapter["id"]], "pain_point": "如何选择牛顿法初值？"}
    pack = _json(client.post(f"{NUMERICAL_COURSE}/context-pack", json=request))
    assert (pack["course_slug"], pack["mode"]) == (profile["slug"], "deep")
    for fragment in (chapter["title"], "上机编程题", request["pain_point"]):
        assert fragment in pack["content"]
    path = Path(pack["file_path"])
    assert path.parent == (tmp_path / "workspace_data" / "exports").resolve()
    assert path.read_text(encoding="utf-8") == pack["content"]

    entry, = _json(client.get(f"{NUMERICAL_COURSE}/context-packs"))
    assert (entry["file_path"], entry["created_at"], entry["mode"]) == (str(path), pack["created_at"], "deep")
    assert entry["preview"] and pack["content"].startswith(entry["preview"])
    assert json.loads(entry["target"]) == request


def test_chaoxing_bank_listing_and_readonly_import(client, course_url):
    """临时学习通题库可被发现和重复导入，原件内容及修改时间保持一致。"""
    path = config.READONLY_QUIZ_ROOT / "data" / "practice" / "bank.json"
    path.parent.mkdir(parents=True)
    question = {"qid": "q1", "type": "single", "stem": "哪个数是合法概率？", "options": ["2", "0.5"], "correct": "B"}
    section = {"section": "1.1", "section_title": "概率范围", "questions": [question]}
    bank = {"course": "math", "course_title": "概率小测", "stats": {"questions": 1, "sections": 1},
            "chapters": [{"sections": [section]}]}
    path.write_text(json.dumps(bank, ensure_ascii=False), encoding="utf-8")
    original = path.read_bytes(), path.stat().st_mtime_ns

    info, = _json(client.get("/api/quiz/chaoxing-banks"))
    assert info == {"bank_key": "practice", "course": "math", "course_title": "概率小测",
                    "question_count": 1, "section_count": 1}
    url = f"{course_url}/quiz"
    request = {"bank_key": info["bank_key"]}
    first = _json(client.post(f"{url}/import-chaoxing", json=request))
    repeat = _json(client.post(f"{url}/import-chaoxing", json=request))
    assert (first["imported"], first["skipped"]) == (1, 0)
    assert (repeat["imported"], repeat["skipped"]) == (0, 1)
    card, = _json(client.get(f"{url}/questions"))
    assert (card["stem"], card["answer"], card["section_label"]) == (question["stem"], "B", "1.1 概率范围")
    assert (card["source_origin"], card["source_file"]) == ("chaoxing", str(path.resolve()))
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original


def test_custom_quiz_answers_update_wrongbook_and_summary(client, course_url):
    """自建题可列出并作答，错答和订正同时反映在复习排期、错题本与课程统计中。"""
    url = f"{course_url}/quiz/questions"
    fields = {"question_type": "judge", "stem": "概率总是非负。", "answer": True, "explanation": "由概率公理可知。"}
    card = _json(client.post(url, json=fields), 201)
    assert card["stem"] == fields["stem"] and card["source_origin"] == "custom"
    assert _json(client.get(url, params={"mode": "due", "chapter_id": ""})) == [card]

    submit = f"{url}/{card['id']}/submit"
    wrong = _json(client.post(submit, json={"answer": False}))
    assert wrong["is_correct"] is False and wrong["correct_answer"] is True
    assert wrong["explanation"] == fields["explanation"] and wrong["fsrs"]["lapses"] == 1
    missed, = _json(client.get(url, params={"mode": "wrongbook"}))
    assert missed["id"] == card["id"] and missed["fsrs"] == wrong["fsrs"]

    correct = _json(client.post(submit, json={"answer": True, "rating": 4}))
    assert correct["is_correct"] is True and correct["next_interval_days"] > 0
    assert _json(client.get(url, params={"mode": "wrongbook"})) == []
    stored, = _json(client.get(url))
    assert stored["fsrs"] == correct["fsrs"]
    summary = _json(client.get(f"{course_url}/quiz/summary"))
    assert summary == {"course_slug": "probability-lab", "total_questions": 1, "attempted_questions": 1,
                       "accuracy_rate": 50, "wrongbook_count": 0, "due_count": 0}


@pytest.mark.parametrize(("fmt", "suffix", "media_type", "marker"), [
    ("markdown", ".md", "text/markdown", "# 数值计算方法"),
    ("html", ".html", "text/html", "<html"),
], ids=["markdown", "html"])
def test_cheatsheet_download_serves_the_exported_file(client, tmp_path, fmt, suffix, media_type, marker):
    """两种速记卡均能从返回的地址下载，文件字节、类型和缓存策略正确。"""
    sheet = _json(client.post(f"{NUMERICAL_COURSE}/exports/cheatsheet", json={"format": fmt, "mode": "sprint"}))
    assert (sheet["course_slug"], sheet["format"], sheet["mode"]) == ("numerical-methods", fmt, "sprint")
    path = Path(sheet["file_path"])
    assert path.parent == (tmp_path / "workspace_data" / "exports").resolve() and path.suffix == suffix
    assert sheet["download_url"] == f"/api/exports/{path.name}"
    response = client.get(sheet["download_url"])
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["content-type"].split(";")[0] == media_type
    assert response.content == path.read_bytes() == sheet["content"].encode("utf-8")
    assert marker in response.text and "非线性方程求根" in response.text


@pytest.mark.parametrize("separator", ["%2F", "%5C"], ids=["slash", "backslash"])
def test_export_download_rejects_parent_path(client, tmp_path, separator):
    """两个方向的路径分隔符都不能让下载请求越过导出目录。"""
    (tmp_path / "workspace_data" / "notes.md").write_text("临时课程笔记", encoding="utf-8")
    # 编码分隔符，避免 HTTP 客户端在发送请求前自行折叠父目录段。
    response = client.get(f"/api/exports/..{separator}notes.md")
    assert response.status_code in (400, 404)
    assert response.headers["content-type"].startswith("application/json")


def test_unknown_api_returns_json_with_spa_fallback_enabled(client):
    """页面深链能打开同一首页，未知 API 则给调用方返回 JSON 404。"""
    page = client.get("/study/today")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "<title>临时工作台</title>" in page.text

    missing = client.get("/api/not-found")
    assert missing.headers["content-type"].startswith("application/json")
    assert _json(missing, 404)["detail"]

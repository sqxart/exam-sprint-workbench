"""用本地课程、模拟 CLI 与合成关键帧验证 B 站五维精筛流程。"""

import io
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.app import config
from backend.app.main import create_app
from backend.app.models import schemas as s
from backend.app.services import bili_service as bili
from backend.app.services import bili_verify, byom_client
from backend.app.services.mirror import load_course_profile


SLUG = "control-systems"
MAIN = "BV0000000001"
FILL = "BV0000000002"
OTHER = "BV0000000003"
BASE = f"/api/courses/{SLUG}/bili"


@pytest.fixture
def control(conn):
    """创建无预置词典的课程，提供教材别名、作业热点与禁区。"""
    with conn:
        conn.execute("INSERT INTO courses(slug,name,short_name,textbook) VALUES(?,?,?,?)",
                     (SLUG, "自动控制原理", "自控", "胡寿松 自动控制原理 第5版"))
        # 刻意让教材章名和老师用词不同，以便检查动态归章。
        for code, title, status, points in [
            ("A", "时域分析", "core", ["阶跃响应", "稳态误差"]),
            ("B", "系统稳定性", "core", ["劳斯判据"]),
            ("C", "非线性系统", "excluded", ["描述函数"]),
        ]:
            conn.execute("""INSERT INTO chapters(course_slug,chapter_code,title,syllabus_status,key_points_json)
                         VALUES(?,?,?,?,?)""", (SLUG, code, title, status, json.dumps(points, ensure_ascii=False)))
        book = conn.execute("INSERT INTO course_textbooks(course_slug,title,authors,edition) VALUES(?,?,?,?)",
                            (SLUG, "自动控制原理", "胡寿松", "第5版")).lastrowid
        ids = dict(conn.execute("SELECT chapter_code,id FROM chapters WHERE course_slug=?", (SLUG,)))
        conn.execute("""INSERT INTO textbook_chapters(textbook_id,course_slug,chapter_index,title,matched_syllabus_chapter_id)
                     VALUES(?,?,?,?,?)""", (book, SLUG, 1, "过渡过程指标", ids["A"]))
        conn.execute("""INSERT INTO quiz_questions(course_slug,chapter_id,question_type,stem,answer_json,source_origin)
                     VALUES(?,?,'short','劳斯表首列变号次数','"2"','homework')""", (SLUG, ids["B"]))
        conn.execute("""INSERT INTO evidence_items(course_slug,chapter_id,source_type,source_file,locator,quote)
                     VALUES(?,?,'课件','课堂.pdf','第3页','闭环传递函数')""", (SLUG, ids["A"]))
    return ids


@pytest.fixture
def client(conn):
    """在进程内发送 HTTP 请求，与课程夹具共用同一隔离数据库。"""
    # 本组专门验证 v2 路由；默认偏好初始化另有重复启动验证。
    return TestClient(create_app())


def _detail(bvid, titles, author=""):
    """构造与分 P 适配器约定一致的本地视频详情。"""
    return {"bvid": bvid, "title": "自动控制原理", "author": author,
            "parts": [{"page": i, "part": title, "duration": 120, "cid": 100 + i}
                      for i, title in enumerate(titles, 1)], "duration_seconds": len(titles) * 120}


def _map(conn, bvid, titles, author="", **extra):
    """用确定的时长和作者保存视频，直接注入详情以保持离线。"""
    detail = _detail(bvid, titles, author) | extra
    return bili.map_and_save_video(conn, SLUG, bvid, fetcher=lambda _: detail)


def _ok(response, status=200):
    """校验响应状态，只在成功后读取结果。"""
    assert response.status_code == status, response.request.url.path
    return response.json()


def _cli_result(data):
    """返回 CLI 的成功 JSON 外壳。"""
    return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "data": data}, ensure_ascii=False))


def test_preferences_lifecycle(conn, control, client):
    """覆盖全局与课程范围的新增、列表、删除及一次性初始化。"""
    bili.seed_default_up_preferences(conn)
    url = "/api/bili/up-preferences"
    defaults = _ok(client.get(url))
    assert {p["up_name"]: p["priority"] for p in defaults} == {
        "框框老师": 20, "宋浩": 18, "蜂考": 16, "猴博士": 15,
    }
    pref = _ok(client.post(url, json={"scope": SLUG, "up_name": "教研室", "kind": "blocked"}), 201)
    assert pref["id"] not in {p["id"] for p in _ok(client.get(url))}
    assert pref["id"] in {p["id"] for p in _ok(client.get(url, params={"course_slug": SLUG}))}
    _ok(client.delete(f"{url}/{pref['id']}"))
    _ok(client.delete(f"{url}/{defaults[0]['id']}"))
    # 下次初始化时必须尊重用户刚刚做的删除。
    bili.seed_default_up_preferences(conn)
    assert len(_ok(client.get(url, params={"course_slug": SLUG}))) == 3


def test_candidate_quality_and_warnings(conn, control):
    """收藏投币率高的视频超过高播放视频，偏好加权且黑名单优先。"""
    bili.seed_default_up_preferences(conn)
    bili.add_up_preference(conn, s.BiliUpPreferenceCreateRequest(scope=SLUG, up_name="禁用频道", kind="blocked"))
    authors = {MAIN: "宋浩老师官方", FILL: "普通课堂", OTHER: "自然推荐", "BV0000000004": "宋浩禁用频道"}

    def run(args, **kwargs):
        """返回四个候选的相同标题，隔离质量与偏好因素。"""
        rows = [{"bvid": bv, "title": "自动控制原理 期末速成 例题带刷", "author": author,
                 "play": 900000 if bv == OTHER else 10000, "duration": "80:00"} for bv, author in authors.items()]
        if args[1] == "search":
            return _cli_result(rows)
        bv = args[2]
        return _cli_result({"video": {
            "title": rows[0]["title"], "owner": {"name": authors[bv]},
            "stats": {"view": 900000 if bv == OTHER else 10000, "like": 600, "coin": 300, "favorite": 1000},
            "description": "考研版，教材不同" if bv == OTHER else "胡寿松 第5版\n05:30 阶跃响应\n1:02:15 劳斯判据",
        }, "comments": [{"content": "加群试听，完整版在群里"}, {"content": "缺了第三章，只讲到第二章"},
                        {"content": "考研太深，超纲了"}, {"content": "公式勘误，少了个负号"}]})

    profile = load_course_profile(conn, SLUG)
    ranked = bili.search_and_rank_candidates(conn, profile, "sprint", "自控", runner=run)
    assert [v.bvid for v in ranked] == [MAIN, FILL, OTHER]
    first, ordinary, popular = ranked
    assert first.is_preferred_up and first.quality_score >= ordinary.quality_score + 17.9
    assert first.coin_rate == pytest.approx(0.03) and first.favorite_rate == pytest.approx(0.1)
    assert first.like_rate == pytest.approx(0.06)
    assert first.has_timestamp_toc and first.toc_count == 2
    assert "例题带刷" in first.style_tags and first.textbook_match_note
    assert popular.textbook_match_note and popular.textbook_match_note != first.textbook_match_note
    assert {w.tag for w in first.warnings} >= {"卖课/引流", "缺章", "考研太深", "公式勘误"}
    toc = bili.extract_timestamp_toc("05:30 阶跃响应", ["1:02:15 劳斯判据"], 4800)
    assert [(t["start_sec"], t["end_sec"]) for t in toc] == [(330, 3735), (3735, 4800)]


def test_dynamic_chapters_and_remap(conn, control, client):
    """教材目录参与核心章映射，排除点、微调与重映射均反映在读模型中。"""
    titles = ["过渡过程指标", "描述函数"]
    video = _map(conn, MAIN, titles)
    assert [(p.chapter_id, p.part_verdict) for p in video.parts] == [(control["A"], "must_watch"), (control["C"], "skip")]
    assert video.parts[0].cid == 101 and video.coverage.covered_core == 1 and video.coverage.total_core == 2
    url = f"{BASE}/videos/{MAIN}/parts/1"
    progress = _ok(client.patch(url, json={"watched": True}))
    assert progress["chapter_id"] == control["A"] and not progress["manual_override"]
    edit = _ok(client.patch(url, json={"chapter_id": None, "part_verdict": "skip"}))
    assert edit["manual_override"] and edit["chapter_id"] is None
    video = _map(conn, MAIN, titles)
    assert video.parts[0].watched and video.parts[0].chapter_id is None
    assert video.effective_duration == 0 and video.saved_duration == 240


def test_teacher_and_homework_terms(conn, control):
    """分章的老师原话和作业题干能够成为预置词典之外的定位依据。"""
    video = _map(conn, MAIN, ["闭环传递函数", "劳斯表首列变号次数"])
    assert [(p.chapter_id, p.part_verdict) for p in video.parts] == [
        (control["A"], "must_watch"), (control["B"], "must_watch")]


def test_preferred_uploads_and_cache(conn, control):
    """偏好检索同时发现投稿，过滤无关视频并在作者缺失时补全署名。"""
    bili.add_up_preference(conn, s.BiliUpPreferenceCreateRequest(up_name="宋浩"))
    calls = []

    def run(args, **kwargs):
        """区分搜索结果和投稿列表，校验第二次读取的缓存。"""
        calls.append(tuple(args))
        if args[1] == "user-videos":
            return _cli_result([{"bvid": MAIN, "title": "自控期末", "owner": {"name": ""}},
                                {"bvid": OTHER, "title": "周末旅行"}])
        return _cli_result([])

    profile = load_course_profile(conn, SLUG)
    ranked = bili.search_and_rank_candidates(conn, profile, "sprint", runner=run, enrich_l1=False)
    assert [(v.bvid, v.author, v.is_preferred_up) for v in ranked] == [(MAIN, "宋浩", True)]
    assert any("宋浩 自控" in args for args in calls)
    count = len(calls)
    assert len(bili.fetch_up_videos("宋浩", runner=run)) == 2 and len(calls) == count


def test_timestamp_slices_from_mapping(conn, control):
    """同一单集长视频重复映射时，目录形成无重复、能跳转的连续区间。"""
    details = {"description": "00:10 阶跃响应\n00:40 劳斯判据"}
    for _ in range(2):
        video = _map(conn, MAIN, ["时域分析"], **details)
        assert [(x.start_sec, x.end_sec, x.chapter_id, x.source) for x in video.segments] == [
            (10, 40, control["A"], "desc_comment"), (40, 120, control["B"], "desc_comment")]
        assert video.segments[0].jump_url.endswith("/?p=1&t=10")


def test_mirror_tolerates_empty_legacy_json(conn, control):
    """已迁移数据库中保留的空串和旧坏字段仍能读为完整模型，并自动补算核心章覆盖。"""
    _map(conn, MAIN, ["阶跃响应"])
    with conn:
        conn.execute("""UPDATE bili_videos SET style_tags_json='{}',warnings_json='',coverage_json='[]',
                     keyframes_json='',subtopic_gaps_json='{}' WHERE bvid=?""", (MAIN,))
        conn.execute("UPDATE bili_parts SET timestamp_notes_json='', subtopic_missing_json='{}' WHERE bvid=?", (MAIN,))
    video, = load_course_profile(conn, SLUG).bili_videos
    assert video.coverage.covered_core == 1 and video.coverage.total_core == 2
    assert video.coverage.covered_chapter_ids == [control["A"]]
    assert [m["chapter_title"] for m in video.coverage.missing_chapters] == ["系统稳定性"]
    assert not any((video.warnings, video.keyframes, video.subtopic_gaps,
                    video.parts[0].timestamp_notes, video.parts[0].subtopic_missing))


def test_segment_crud_and_mirror(conn, control, client):
    """从 HTTP 建立与微调切片，验证跳转、区间边界及落盘镜像。"""
    _map(conn, MAIN, ["阶跃响应"])
    adjusted = _ok(client.patch(f"{BASE}/videos/{MAIN}", json={
        "role": "gap_filler", "mode_tag": "deep", "recommendation_reason": "补推导步骤"}))
    assert (adjusted["role"], adjusted["mode_tag"], adjusted["recommendation_reason"]) == (
        "gap_filler", "deep", "补推导步骤")
    url = f"{BASE}/videos/{MAIN}/segments"
    item = _ok(client.post(url, json={"start_sec": 12, "end_sec": 30, "chapter_id": control["A"]}), 201)
    edit = f"{BASE}/segments/{item['id']}"
    assert item["jump_url"].endswith("/?p=1&t=12") and item["source"] == "manual"
    assert client.patch(edit, json={"end_sec": 3}).status_code == 422
    item = _ok(client.patch(edit, json={"start_sec": 15, "watched": True, "topic_label": "稳态误差"}))
    assert item["jump_url"].endswith("/?p=1&t=15") and item["watched_at"]
    mirror = json.loads((config.get_data_dir() / "courses" / SLUG / "profile.json").read_text("utf-8"))
    assert mirror["bili_videos"][0]["segments"] == [item] == _ok(client.get(url))
    _ok(client.delete(edit))
    assert _ok(client.get(url)) == []


def test_ai_refine_offline_online_and_rollback(conn, control, client, monkeypatch):
    """离线与在线精筛使用同一契约，批量回填失败时不得部分落库。"""
    _map(conn, MAIN, ["阶跃响应"])
    url = f"{BASE}/ai-refine-prompt"
    prompt = _ok(client.post(url, json={}))
    assert not prompt["used_llm"] and all(t in prompt["prompt"] for t in
        (MAIN, "时域分析", "非线性系统", "劳斯表首列变号次数", "parts", "segments", "videos"))
    patch = {"videos": [{"bvid": MAIN, "role": "drill_backup"}],
             "parts": [{"bvid": MAIN, "page": 1, "chapter_id": control["A"], "part_verdict": "optional"}],
             "segments": [{"bvid": MAIN, "page": 1, "chapter_id": control["A"], "topic_label": "超调量",
                           "start_sec": 10, "end_sec": 30}]}
    # 视频调整合法、末尾切片非法，验证整体回滚。
    invalid = patch | {"segments": [patch["segments"][0] | {"end_sec": 1}]}
    assert client.post(f"{BASE}/ai-refine-apply", json={"vidoes": patch["videos"]}).status_code == 422
    assert client.post(f"{BASE}/ai-refine-apply", json=invalid).status_code == 422
    initial = _ok(client.get(f"{BASE}/videos"))[0]
    assert initial["role"] != "drill_backup" and initial["parts"][0]["part_verdict"] == "must_watch"
    result = _ok(client.post(f"{BASE}/ai-refine-apply", json=patch))
    assert result["applied"] and result["updated_videos"] >= 1 and result["updated_segments"] == 1
    assert _ok(client.get(f"{BASE}/videos"))[0]["segments"][0]["source"] == "ai"
    monkeypatch.setattr(byom_client, "call_optional_llm", lambda *a, **kw: {"ok": True, "used_llm": True,
        "content": json.dumps({"videos": [{"bvid": MAIN, "role": "primary"}]})})
    assert _ok(client.post(url, json={"run_online": True}))["applied"]
    assert _ok(client.get(f"{BASE}/videos"))[0]["role"] == "primary"
    # 模型返回不可解析的文本时，用户仍能获得可复制的考纲提示词。
    monkeypatch.setattr(byom_client, "call_optional_llm", lambda *a, **kw: {
        "ok": True, "used_llm": True, "content": "缺少结构化数据"})
    fallback = _ok(client.post(url, json={"run_online": True}))
    assert fallback["prompt"] and not fallback["applied"]


def test_verify_subtitles_and_tiles(conn, control, client, monkeypatch):
    """两路证据同时参与验真，裁出的图块可独立显示，缺失考点能定位补课片段。"""
    _map(conn, MAIN, ["时域分析"])
    _map(conn, FILL, ["稳态误差"])
    supplement = _ok(client.post(f"{BASE}/videos/{FILL}/segments", json={
        "chapter_id": control["A"], "topic_label": "稳态误差", "start_sec": 30, "end_sec": 45}), 201)
    # 历史缓存可能没有 cid；验真时必须能单独补齐。
    with conn:
        conn.execute("UPDATE bili_parts SET cid=0 WHERE bvid=?", (MAIN,))
    calls = []
    colors = [(250, 0, 0), (0, 250, 0), (0, 0, 250), (250, 250, 0)]
    sprite = Image.new("RGB", (80, 40))
    for i, color in enumerate(colors):
        x, y = i % 2 * 40, i // 2 * 20
        sprite.paste(color, (x, y, x+40, y+20))
    binary = io.BytesIO()
    sprite.save(binary, format="PNG")

    def get(url, *, headers, timeout, params=None):
        """提供含额外零秒标记的元数据和四种颜色的合成雪碧图。"""
        calls.append(url)
        request = httpx.Request("GET", url)
        assert headers.get("Referer") and headers.get("User-Agent")
        if url.endswith("/pagelist"):
            data = [{"page": 1, "cid": 999}]
        elif url.endswith("/videoshot"):
            assert params["cid"] == 999
            data = {"img_x_len": 2, "img_y_len": 2, "img_x_size": 40, "img_y_size": 20,
                    "image": ["//i0.hdslb.com/mock.png"], "index": [0, 0, 30, 60, 90]}
        else:
            assert url == "https://i0.hdslb.com/mock.png"
            return httpx.Response(200, request=request, content=binary.getvalue())
        return httpx.Response(200, request=request, json={"code": 0, "data": data})

    def run(args, **kwargs):
        """返回两条相邻且命中同章的字幕，用于验证区间合并。"""
        assert args == ["bili", "video", MAIN, "-st", "--json"]
        return _cli_result({"subtitle": {"items": [
            {"from": 1, "to": 8, "content": "时域分析 阶跃响应"},
            {"from": 8, "to": 15, "content": "阶跃响应的计算"},
        ]}})

    original = bili_verify.deep_verify_video

    def offline(db, slug, bvid, req):
        """保持 HTTP 路由、文件及数据库路径真实，只替换外部媒体来源。"""
        return original(db, slug, bvid, req, getter=get, runner=run, ocr_runner=lambda _: "阶跃响应")

    monkeypatch.setattr(bili_verify, "deep_verify_video", offline)
    result = _ok(client.post(f"{BASE}/videos/{MAIN}/deep-verify", json={"max_frames_per_page": 4}))
    assert result["subtitle_segments"] == 1 and result["ocr_segments"] == 1 and result["keyframes_saved"] == 4
    video = result["video"]
    assert video["deep_verified"] and video["deep_verified_at"] and video["parts"][0]["cid"] == 999
    assert video["parts"][0]["subtopic_missing"] == ["稳态误差"] and video["parts"][0]["subtopic_hits"] == ["阶跃响应"]
    assert result["subtopic_gaps"][0]["suggested_fillers"][0]["jump_url"] == supplement["jump_url"]
    assert sum("mock.png" in url for url in calls) == 1
    for frame, color in zip(video["keyframes"], colors, strict=True):
        response = client.get(frame["image_url"])
        assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
        with Image.open(io.BytesIO(response.content)) as tile:
            assert tile.format == "JPEG" and tile.size == (40, 20)
            assert all(abs(a-b) < 8 for a, b in zip(tile.getpixel((0, 0)), color))
    prefix = f"/api/bili/keyframes/{SLUG}/{MAIN}/"
    for name in ("..%2Fprofile.json", "..%5Cprofile.json", "preview.png"):
        assert client.get(prefix + name).status_code in (400, 403, 422)

    def unavailable(url, **kwargs):
        """模拟上游返回了平台域名以外的预览图，验证客户端止于元数据。"""
        assert url.endswith("/videoshot")
        return httpx.Response(200, request=httpx.Request("GET", url), json={"code": 0, "data": {
            "image": ["https://example.org/tile.jpg"], "index": [0, 30]}})

    # 失败重试不应把先前的成功时间、字幕、帧图和缺口改成空结果。
    retried = original(conn, SLUG, MAIN, s.BiliDeepVerifyRequest(use_subtitle=False), getter=unavailable)
    assert retried.warnings and retried.keyframes_saved == 0
    assert retried.video.model_dump(mode="json") == video


def test_verify_only_requested_subtitle_page(conn, control, client):
    """多集视频按选中分集的 cid 查询字幕，未验证的集保留原状。"""
    _map(conn, MAIN, ["时域分析", "系统稳定性"])
    with conn:
        conn.execute("UPDATE bili_parts SET cid=352 WHERE bvid=? AND page=2", (MAIN,))

    def getter(url, *, headers, timeout, params=None):
        """根据第二集播放器接口返回对应字幕，而非 CLI 默认的第一集。"""
        request = httpx.Request("GET", url)
        if url.endswith("/player/v2"):
            assert params == {"bvid": MAIN, "cid": 352}
            data = {"code": 0, "data": {"subtitle": {"subtitles": [
                {"lan": "zh-CN", "subtitle_url": "//aisubtitle.hdslb.com/two.json"}]}}}
        else:
            assert url == "https://aisubtitle.hdslb.com/two.json"
            data = {"body": [{"from": 5, "to": 12, "content": "系统稳定性 劳斯判据"}]}
        return httpx.Response(200, request=request, json=data)

    req = s.BiliDeepVerifyRequest(pages=[2], use_videoshot=False)
    result = bili.deep_verify_video(conn, SLUG, MAIN, req, getter=getter)
    assert result.subtitle_segments == 1
    segment, = [seg for seg in result.video.segments if seg.source == "subtitle"]
    assert (segment.page, segment.start_sec, segment.end_sec, segment.chapter_id) == (2, 5, 12, control["B"])
    assert "劳斯判据" in result.video.parts[1].subtopic_hits
    assert not result.video.parts[0].subtopic_missing

def test_compose_chapters_and_subtopics(conn, control, client):
    """主课缺少一整章及一个子考点时，分别补入对应精确切片。"""
    bili.seed_default_up_preferences(conn)
    _map(conn, MAIN, ["时域分析"], "宋浩老师官方")
    _map(conn, FILL, ["稳态误差", "劳斯判据"], "教研室")
    _map(conn, OTHER, ["系统稳定性"], "屏蔽课堂")
    bili.add_up_preference(conn, s.BiliUpPreferenceCreateRequest(scope=SLUG, up_name="屏蔽", kind="blocked"))
    gap = {"chapter_id": control["A"], "chapter_title": "时域分析", "page": 1,
           "hit_points": ["阶跃响应"], "missing_points": ["稳态误差"]}
    # 保留主课标题的整章覆盖，同时模拟内容验真发现的章内缺口。
    with conn:
        conn.execute("UPDATE bili_videos SET deep_verified=1,subtopic_gaps_json=? WHERE bvid=?",
                     (json.dumps([gap], ensure_ascii=False), MAIN))
    for page, code, point in [(1, "A", "稳态误差"), (2, "B", "劳斯判据")]:
        _ok(client.post(f"{BASE}/videos/{FILL}/segments", json={
            "page": page, "chapter_id": control[code], "topic_label": point, "start_sec": 10, "end_sec": 20}), 201)
    plan = _ok(client.post(f"{BASE}/auto-compose", json={}))
    assert plan["primary_video"]["bvid"] == MAIN
    assert [v["bvid"] for v in plan["gap_fillers"]] == [FILL]
    assert OTHER not in {v["bvid"] for v in plan["drill_backups"]}
    assert plan["covered_core"] == plan["total_core"] == 2 and plan["coverage_rate"] == 1
    assert plan["total_effective_seconds"] == 140 and not plan["missing_chapters"]
    assert {item["page"] for item in plan["selected_items"] if item["bvid"] == FILL} == {1, 2}


def test_up_preference_sync_refresh_and_ocr_cleaning(conn, control):
    """增删偏好 UP 主同步已入库视频，刷新元数据保留打卡，且 OCR 切片无推广水印和导学噪声。"""
    from backend.app.services import bili_verify

    _map(conn, MAIN, ["阶跃响应"], author="框框老师课堂")
    bili.update_part_progress(conn, SLUG, MAIN, 1, s.BiliPartProgressRequest(watched=True))
    pref = bili.upsert_up_preference(conn, s.BiliUpPreferenceCreateRequest(
        scope="global", up_name="框框老师", kind="preferred", priority=20))
    video, = load_course_profile(conn, SLUG).bili_videos
    assert video.is_preferred_up is True

    refreshed = bili.refresh_course_bili_metadata(
        conn, SLUG,
        fetcher=lambda bv: {
            "author": "框框老师课堂", "play_count": 200000, "like_count": 12000, "coin_count": 8000,
            "favorite_count": 15000, "description": "期末速成 阶跃响应", "ai_summary": "",
            "comments": [{"message": "后面引流卖课，注意跳过广告"}],
        },
    )
    assert refreshed[0].quality_score > 0
    assert refreshed[0].is_preferred_up is True
    assert refreshed[0].parts[0].watched is True
    assert refreshed[0].coverage.covered_core == 1 and refreshed[0].coverage.total_core == 2
    assert any(w.tag == "卖课/引流" for w in refreshed[0].warnings)

    bili.delete_up_preference(conn, pref.id)
    after_del, = load_course_profile(conn, SLUG).bili_videos
    assert after_del.is_preferred_up is False

    profile = load_course_profile(conn, SLUG)
    terms = bili.build_course_term_index(conn, profile)
    ocr_lines = [
        (0, 30, "本课程由【蚂蚁团队研发上线】关注公众号领讲义\n大家好，本节由我来给大家讲绪论目录", ""),
        (45, 160, "关注公众号免费领讲义\n时域分析 阶跃响应 例题一：求解稳态误差 = 0", ""),
    ]
    segments = bili_verify._timeline_segments(ocr_lines, profile, "sprint", terms, "videoshot_ocr")
    assert len(segments) == 1
    assert segments[0]["start_sec"] == 45
    assert "\n" not in segments[0]["topic_label"]
    assert "讲义" not in segments[0]["topic_label"] and "公众号" not in segments[0]["topic_label"]
    assert segments[0]["topic_label"].startswith("时域分析 · ")

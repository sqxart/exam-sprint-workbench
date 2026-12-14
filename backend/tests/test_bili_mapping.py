"""离线验证适配器、旧库迁移、考纲剪枝及分集进度。"""

import json
import sqlite3
import subprocess
from types import SimpleNamespace

import httpx
import pytest

from backend.app import config
from backend.app.database import init_db
from backend.app.models.schemas import BiliPartProgressRequest, TimestampNote
from backend.app.services import bili_service as bili
from backend.app.services.mirror import load_course_profile
from backend.app.services.seed_courses import seed_real_courses

_BVID = "BV1Q126Y4Eb8"


@pytest.fixture
def courses(conn, tmp_path):
    """使用真实章节定义，并保持原件和网络隔离。"""
    seed_real_courses(conn, tmp_path / "无资料")
    return conn


def _video(titles):
    """提供时长固定且有真实分集结构的测试适配器。"""
    def fetch(bvid):
        """按测试标题组装可注入的详情。"""
        parts = [{"page": i, "part": title, "duration": i * 60} for i, title in enumerate(titles, 1)]
        return {"bvid": bvid, "title": "同步课程", "parts": parts, "duration_seconds": sum(p["duration"] for p in parts)}
    return fetch


def test_queries_and_probability_cut(courses):
    """两种模式检索意图不同，排除条款优先于通用术语。"""
    profile = load_course_profile(courses, "probability-a")
    sprint, deep = (bili.build_bili_search_queries(profile, m) for m in ("sprint", "deep"))
    assert len(set(sprint + deep)) == 6
    assert "期末速成" in sprint[0] and "慕课" in deep[0]
    fetch = _video(["随机变量", "随机变量商的分布", "7.2 一致性", "单正态置信区间", "导学与随机变量"])
    result = bili.map_and_save_video(courses, profile.slug, _BVID, fetcher=fetch)
    assert [p.part_verdict for p in result.parts] == ["must_watch", "skip", "skip", "must_watch", "optional"]
    assert [p.reason.split("本校排除依据：")[-1] for p in result.parts[1:3]] == [
        profile.chapters[3].exclusion_reason, profile.chapters[8].exclusion_reason]
    assert (result.duration, result.effective_duration, result.saved_duration, result.optional_duration) == (900, 300, 600, 300)
    assert result.parts[3].jump_url.endswith(_BVID + "?p=4")
    assert result.parts[3].match_score > 0 and "置信区间" in result.parts[3].matched_chapter_title
    brief = (config.get_data_dir() / "courses" / profile.slug / "COURSE_BRIEF.md").read_text(encoding="utf-8")
    assert "必看 2/5 P" in brief and "900 秒 → 必看 300 秒" in brief


def test_remap_preserves_progress(courses):
    """重映射、重复打卡及仅修改笔记均保留已有状态。"""
    slug = "probability-a"
    fetch = _video(["随机变量", "回归分析"])
    bili.map_and_save_video(courses, slug, _BVID, fetcher=fetch)
    req = BiliPartProgressRequest(watched=True, timestamp_notes=[TimestampNote(time_sec=12, time_label="00:12", text="条件")])
    old = bili.update_part_progress(courses, slug, _BVID, 1, req)
    result = bili.map_and_save_video(courses, slug, _BVID, "deep", fetcher=fetch)
    assert result.watched_count == 1
    assert old == result.parts[0] and old.watched_at and old.timestamp_notes == req.timestamp_notes
    assert bili.update_part_progress(courses, slug, _BVID, 1, BiliPartProgressRequest(watched=True)) == old
    assert bili.update_part_progress(courses, slug, _BVID, 1, BiliPartProgressRequest(timestamp_notes=[])).watched
    degraded = {**_video(["未取到分集"])(_BVID), "single_part_fallback": True}
    assert len(bili.map_and_save_video(courses, slug, _BVID, fetcher=lambda _: degraded).parts) == 2
    with pytest.raises(KeyError):
        bili.update_part_progress(courses, "physics-a2", _BVID, 1, req)
    assert bili.list_course_bili_videos(courses, slug)[0].parts[0].timestamp_notes == []


def test_real_part_titles_distinguish_scope(courses):
    """普通方差、随机变量和二维分布不能因共享词干而误入禁区。"""
    chapters = load_course_profile(courses, "probability-a").chapters
    for title, code in (("4.2 方差的定义", "Ch4"), ("2.3 随机变量的分布函数", "Ch2"),
                        ("第三章：二维随机变量及其分布", "Ch3"), ("第四章：随机变量的数字特征", "Ch4"),
                        ("7.4 正态总体均值与方差的区间估计", "Ch7-7.3-7.4")):
        matched = bili.match_part_to_chapters(title, chapters, "deep")
        assert matched["part_verdict"] == "must_watch"
        assert matched["chapter_id"] == next(c.id for c in chapters if c.chapter_code == code)
    for slug, titles in (("probability-a", ("方差分析", "回归分析")),
                         ("physics-a2", ("刚体力学", "热力学", "干涉衍射", "量子力学")),
                         ("marxism-basic", ("审美判断",))):
        chapters = load_course_profile(courses, slug).chapters
        for title in titles:
            assert bili.match_part_to_chapters(title, chapters, "sprint")["part_verdict"] == "skip"


def test_probability_scope_and_topic_calibration(courses):
    """核对概率论新考纲细分专题、错别字、双总体排雷及跨章消歧。"""
    chapters = load_course_profile(courses, "probability-a").chapters
    by_code = {c.chapter_code: c.id for c in chapters}
    excluded = bili.match_part_to_chapters("8.3 （一、均值的差异性检验）", chapters, "deep")
    assert excluded["part_verdict"] == "skip" and excluded["chapter_id"] == by_code["Ch8-X"]
    cases = [
        ("1.3 古典概型与几何概型", "Ch1"),
        ("2.2 概率分布", "Ch2"),
        ("2.2 泊松分布几何分布超几何分布", "Ch2"),
        ("3.1 X与Y的联合分布函数", "Ch3"),
        ("3.5 两个随机变量函数的分布（连续型）", "Ch3"),
        ("3.5 max{X,Y} min{X,Y}的分布", "Ch3"),
        ("4.1 二维随机变量函数的期望", "Ch4"),
        ("5.1 切比雪夫不等式", "Ch5"),
        ("【三大分布】大题小题全覆盖！10min速通全题型！", "Ch6"),
        ("7.1 距估计", "Ch7"),
        ("7.2 估计量的评价标准", "Ch7"),
        ("一道题带你彻底弄清楚无驻点时的最大似然估计", "Ch7"),
        ("8.1（四、两类错误）", "Ch8"),
        ("通俗统计学原理入门7 单边检验 单边假设检验 单边t检验 单尾检验 单侧检验", "Ch8"),
    ]
    for title, code in cases:
        matched = bili.match_part_to_chapters(title, chapters, "deep")
        assert matched["part_verdict"] == "must_watch", f"{title}: {matched}"
        assert matched["chapter_id"] == by_code[code], f"{title}: {matched}"
    # 题干含 min(X1,X2) 时，动态词典不得将 "10min速通" 误归至第二章。
    with courses:
        courses.execute(
            """INSERT INTO quiz_questions(course_slug,chapter_id,question_type,stem,answer_json,source_origin)
               VALUES('probability-a',?,'short','求极小值 N = min(X1,X2) 的分布函数。','"ok"','past_exam')""",
            (by_code["Ch2"],),
        )
    terms = bili.build_course_term_index(courses, load_course_profile(courses, "probability-a"))
    matched = bili.match_part_to_chapters("【三大分布】大题小题全覆盖！10min速通全题型！", chapters, "sprint", terms)
    assert matched["part_verdict"] == "must_watch" and matched["chapter_id"] == by_code["Ch6"]
    # 验证概率论内置规则已课程化挂接在档案对象上。
    prob_rules = load_course_profile(courses, "probability-a").bili_match_rules
    assert prob_rules.preset_id == "probability" and len(prob_rules.chapter_boosts) == 3


def test_import_recommendations(courses, tmp_path):
    """推荐清单包含独立课程、分行链接、重复引用和带定位的校内禁区。"""
    path = tmp_path / "B站网课推荐.md"
    source = ("## 一、数值计算方法\n1. **数值分析期末速成**\nhttps://www.bilibili.com/video/BV13J4m137Me\n"
              "## 二、离散数学\n> 复习课件不含代数系统（群环域）。\n"
              "1. **离散数学速成**（BV1Q126Y4Eb8）\nhttps://www.bilibili.com/video/BV1Q126Y4Eb8\n")
    path.write_text(source, encoding="utf-8")
    fetch = _video(["命题逻辑", "代数系统-群环域", "MATLAB 编程"])
    filtered = bili.import_recommended_md(courses, path, "numerical-methods", fetcher=fetch)
    assert len(filtered) == 1 and filtered[0].parts[2].part_verdict == "skip"
    assert not bili.list_course_bili_videos(courses, "discrete-math")
    videos = bili.import_recommended_md(courses, path, fetcher=fetch)
    assert len(videos) == 2 and videos[1].recommendation_reason == "离散数学速成"
    assert [p.part_verdict for p in videos[1].parts[:2]] == ["must_watch", "skip"]
    assert videos[1].parts[1].chapter_id and "复习课件不含代数系统" in videos[1].parts[1].reason
    assert path.read_text(encoding="utf-8") == source


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.TimeoutExpired("bili", 1)])
def test_cli_failure(conn, error, caplog):
    """缺少可执行文件或超时均降级，并留下固定分类的告警。"""
    def fail(*args, **kwargs):
        """模拟 CLI 错误。"""
        raise error
    assert bili.run_bili_search("概率论", runner=fail) == []
    assert any(record.operation == "search" for record in caplog.records)


def test_search_cache_duration_and_expiry(conn):
    """缓存命中与过期重查遵循 TTL，解析长分钟及小时格式。"""
    calls = []
    def run(args, **kwargs):
        """按本机 CLI 格式返回两条视频。"""
        calls.append((args, kwargs))
        rows = [{"bvid": _BVID, "title": "<em>课程</em>", "duration": value, "play": 5} for value in ("256:17", "2:49:45")]
        return SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "data": rows}))
    first = bili.run_bili_search("课程", 2, runner=run)
    assert [v.duration_seconds for v in first] == [15377, 10185]
    assert calls[0][0] == ["bili", "search", "--type", "video", "课程", "-n", "2", "--json"]
    assert calls[0][1]["env"]["PYTHONIOENCODING"] == "utf-8"
    assert first == bili.run_bili_search("课程", 2, runner=run) and len(calls) == 1
    mirror, = (config.get_data_dir() / "bili_cache").glob("*.json")
    assert json.loads(mirror.read_text(encoding="utf-8"))[0]["title"] == "课程"
    with conn:
        conn.execute("UPDATE bili_search_cache SET expires_at='2000-01-01'")
    bili.run_bili_search("课程", 2, runner=run)
    assert len(calls) == 2


@pytest.mark.parametrize("cli_ok,pages_ok", [(True, True), (True, False), (False, True), (False, False)])
def test_video_fallbacks(conn, cli_ok, pages_ok):
    """独立检查双适配器成功、双失败及两个方向的降级。"""
    calls = []
    def run(*args, **kwargs):
        """模拟嵌套的 CLI 详情。"""
        data = {"video": {"title": "标题", "duration_seconds": 88, "stats": {"view": 2}, "owner": {"name": "作者"}}}
        return SimpleNamespace(returncode=int(not cli_ok), stdout=json.dumps({"ok": cli_ok, "data": data}))
    def get(url, *, params, headers, timeout):
        """模拟分集与公共详情，确认请求使用公开参数。"""
        assert params["bvid"] == _BVID and headers["Referer"] == "https://www.bilibili.com"
        calls.append(url)
        if not pages_ok:
            raise httpx.ConnectError("测试离线")
        data = ([{"page": 1, "part": "逻辑", "duration": 60}, {"page": 2, "part": "代数", "duration": 28}]
                if "pagelist" in url else {"title": "标题", "owner": {"name": "作者"}, "stat": {"view": 2}})
        return httpx.Response(200, json={"code": 0, "data": data}, request=httpx.Request("GET", url))
    result = bili.fetch_bili_video_detail_and_parts(_BVID, runner=run, getter=get)
    if cli_ok or pages_ok:
        assert result["title"] == "标题" and result["duration_seconds"] == 88 and result["author"] == "作者"
        assert len(result["parts"]) == (2 if pages_ok else 1)
        assert result["single_part_fallback"] == (not pages_ok)
    else:
        assert result == {}
    if pages_ok:
        previous = len(calls)
        assert bili.fetch_bili_video_detail_and_parts(_BVID, runner=run, getter=get) == result
        assert len(calls) == previous


def test_migrate_existing_rows_twice(tmp_path, monkeypatch):
    """直接构造旧版视频表，迁移两次后校验旧主键和剪枝时长。"""
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path / "data"))
    path = config.get_db_path()
    with sqlite3.connect(path) as conn:
        conn.executescript("""
            CREATE TABLE bili_videos(id INTEGER PRIMARY KEY,course_slug TEXT,bvid TEXT,title TEXT,duration INTEGER);
            CREATE TABLE bili_parts(id INTEGER PRIMARY KEY,video_id INTEGER,page INTEGER,title TEXT,duration INTEGER,
                                    chapter_id INTEGER,part_verdict TEXT,reason TEXT);
            INSERT INTO bili_videos VALUES(9,'old','BV1Q126Y4Eb8','旧视频',60);
            INSERT INTO bili_parts VALUES(13,9,1,'旧分集',20,NULL,'must_watch','原理由');
        """)
        init_db(path)
        init_db(path)
        assert conn.execute("SELECT id,effective_duration,saved_duration FROM bili_videos").fetchone() == (9, 20, 40)
        assert conn.execute("SELECT id,bvid,reason,timestamp_notes_json FROM bili_parts").fetchone() == (13, _BVID, "原理由", "[]")
    conn.close()

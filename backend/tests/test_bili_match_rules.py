"""验证课程级 B 站分 P 匹配规则持久化、重算、离线扩词与安全边界。"""

import json
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.database import get_connection
from backend.app.main import create_app
from backend.app.models.schemas import BiliPartProgressRequest, TimestampNote
from backend.app.services import bili_service as bili
from backend.app.services.mirror import load_course_profile
from backend.app.services.seed_courses import seed_real_courses

_SLUG = "signals-systems"
_BVID = "BV1SG4y197AB"


@pytest.fixture
def client(conn):
    """使用隔离数据库的进程内 HTTP 客户端。"""
    return TestClient(create_app())


@pytest.fixture
def signals_course(conn):
    """创建不含内置学科预设的工科课程，附带教材目录、KB 文档与考纲证据。"""
    with conn:
        conn.execute(
            "INSERT INTO courses(slug, name, short_name, textbook) VALUES (?, ?, ?, ?)",
            (_SLUG, "信号与系统", "信号", "奥本海姆 信号与系统 第2版"),
        )
        chapters = [
            ("Ch1", "连续时间系统时域分析", "core", 5, ["冲激响应", "卷积积分"], ["求零状态响应"], ""),
            ("Ch2", "傅里叶变换与频域分析", "core", 5, ["频域特性", "抽样定理"], ["画幅度谱与相位谱"], ""),
            ("Ch3", "状态变量分析", "excluded", 1, ["状态方程"], ["列写状态矩阵"], "本学期明确跳过状态空间法。"),
        ]
        for order, (code, title, status, importance, points, patterns, reason) in enumerate(chapters, 1):
            conn.execute(
                """INSERT INTO chapters(course_slug, chapter_code, title, sort_order, syllabus_status,
                   importance, key_points_json, question_patterns_json, exclusion_reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    _SLUG,
                    code,
                    title,
                    order,
                    status,
                    importance,
                    json.dumps(points, ensure_ascii=False),
                    json.dumps(patterns, ensure_ascii=False),
                    reason,
                ),
            )
        ids = dict(conn.execute("SELECT chapter_code, id FROM chapters WHERE course_slug=?", (_SLUG,)))
        book_id = conn.execute(
            "INSERT INTO course_textbooks(course_slug, title, authors, edition, official_toc_json) VALUES (?, ?, ?, ?, ?)",
            (
                _SLUG,
                "信号与系统",
                "奥本海姆",
                "第2版",
                json.dumps(
                    [
                        {"chapter_code": "2", "title": "第2章 线性时不变系统"},
                        {"chapter_code": "4", "title": "第4章 连续时间傅里叶变换"},
                        {"chapter_code": "10", "title": "第10章 Z变换基础"},
                    ],
                    ensure_ascii=False,
                ),
            ),
        ).lastrowid
        conn.execute(
            """INSERT INTO textbook_chapters(textbook_id, course_slug, chapter_index, title,
               matched_syllabus_chapter_id, excerpt) VALUES (?, ?, ?, ?, ?, ?)""",
            (book_id, _SLUG, 2, "第2章 线性时不变系统与卷积和", ids["Ch1"], "单位阶跃响应与卷积性质"),
        )
        conn.execute(
            """INSERT INTO kb_documents(doc_id, course_slug, kind, title, chapter_id, content_text)
               VALUES (?, ?, 'material', ?, ?, ?)""",
            (
                "kb:sig:1",
                _SLUG,
                "2026-11-10 第4讲 频谱搬移与调制解调课件.pdf",
                ids["Ch2"],
                "# 频谱搬移与调制解调\n重点：帕塞瓦尔定理、理想低通滤波器。\n说明：本学期期末考试不考拉普拉斯双边收敛域与状态空间实现。",
            ),
        )
        conn.execute(
            """INSERT INTO kb_documents(doc_id, course_slug, kind, title, chapter_id, content_text)
               VALUES (?, ?, 'notice', ?, NULL, ?)""",
            (
                "kb:sig:2",
                _SLUG,
                "期末复习范围通知.md",
                "## 复习提醒\n离散希尔伯特变换不作要求，连续时间系统时域分析为必考核心。",
            ),
        )
        conn.execute(
            """INSERT INTO evidence_items(course_slug, chapter_id, source_type, source_file, locator, quote)
               VALUES (?, NULL, 'markdown', '通知.md', 'L2', '期末不考小波变换。')""",
            (_SLUG,),
        )
    return ids


def _video_fetcher(titles: list[str]):
    """构造离线分 P 适配器。"""
    def _fetch(bvid: str):
        parts = [{"page": i, "part": title, "duration": 120, "cid": 200 + i} for i, title in enumerate(titles, 1)]
        return {"bvid": bvid, "title": "信号与系统同步课", "parts": parts, "duration_seconds": len(parts) * 120}
    return _fetch


def test_builtin_presets_and_profile_mirror_persistence(conn, client, signals_course, tmp_path):
    """内置课程加载专属预设，新课为空白规则；保存与重置均持久落盘至 SQLite 与 profile.json。"""
    seed_real_courses(conn, tmp_path / "无资料")
    prob_resp = client.get("/api/courses/probability-a/bili/match-rules")
    assert prob_resp.status_code == 200
    prob_rules = prob_resp.json()
    assert prob_rules["preset_id"] == "probability"
    assert prob_rules["is_customized"] is False
    assert len(prob_rules["topic_groups"]) == 13
    assert len(prob_rules["exclusion_boundaries"]) == 3
    assert len(prob_rules["chapter_boosts"]) == 3

    sig_resp = client.get(f"/api/courses/{_SLUG}/bili/match-rules")
    assert sig_resp.status_code == 200
    sig_rules = sig_resp.json()
    assert sig_rules["preset_id"] == ""
    assert sig_rules["is_customized"] is False
    assert sig_rules["topic_groups"] == []
    assert sig_rules["use_builtin_defaults"] is True

    payload = {
        "topic_groups": [
            {"topic": "傅里叶变换", "synonyms": ["频谱分析", "FFT", "频谱分析"], "chapter_hint": "Ch2"},
        ],
        "exclusion_boundaries": [
            {"anchors": [], "variants": ["双边拉普拉斯", "小波变换"], "reason": "期末通知明确不考"},
        ],
        "chapter_boosts": [
            {"chapter_include": ["频域"], "chapter_exclude": [], "title_any": ["FFT"], "title_exclude": [], "bonus": 5.0},
        ],
        "noise_terms": ["速通版"],
        "use_builtin_defaults": False,
        "rescore_videos": True,
    }
    saved = client.put(f"/api/courses/{_SLUG}/bili/match-rules", json=payload)
    assert saved.status_code == 200
    body = saved.json()
    assert body["rules"]["is_customized"] is True
    assert body["rules"]["topic_groups"][0]["synonyms"] == ["频谱分析", "FFT"]

    # 重新打开数据库并核对 profile.json 镜像一致。
    with closing(get_connection()) as reopened:
        profile = load_course_profile(reopened, _SLUG)
    assert profile is not None and profile.bili_match_rules.is_customized is True
    mirror_path = config.get_data_dir() / "courses" / _SLUG / "profile.json"
    mirror_data = json.loads(mirror_path.read_text(encoding="utf-8"))
    assert mirror_data["bili_match_rules"] == profile.bili_match_rules.model_dump()

    # 恢复默认后清空自定义存储并同步镜像。
    reset = client.put(f"/api/courses/{_SLUG}/bili/match-rules", json={"reset_to_default": True, "rescore_videos": False})
    assert reset.status_code == 200
    assert reset.json()["rules"]["is_customized"] is False
    assert reset.json()["rules"]["topic_groups"] == []
    mirror_after = json.loads(mirror_path.read_text(encoding="utf-8"))
    assert mirror_after["bili_match_rules"]["is_customized"] is False


def test_custom_rules_rescore_videos_and_preserve_manual_override(conn, client, signals_course):
    """自定义主题同义词、全课超纲排除词与锚定排雷保存后立即重算分 P，同时保留人工锁定与笔记。"""
    ids = signals_course
    titles = [
        "3.2 频谱分析与 FFT 速通",
        "4.5 拉普拉斯变换收敛域精讲",
        "2.1 冲激响应与卷积例题",
        "5.1 系统状态空间与状态矩阵",
    ]
    mapped = bili.map_and_save_video(conn, _SLUG, _BVID, "sprint", fetcher=_video_fetcher(titles))
    # 初始无自定义词典时，P1/P2 缺少定位词，判为 optional。
    assert mapped.parts[0].part_verdict == "optional"
    assert mapped.parts[1].part_verdict == "optional"

    # 人工锁定 P3 并添加打卡与时间戳笔记。
    note = TimestampNote(time_sec=35, time_label="0:35", text="必背卷积表")
    bili.update_part_progress(
        conn,
        _SLUG,
        _BVID,
        3,
        BiliPartProgressRequest(watched=True, timestamp_notes=[note], part_verdict="optional"),
    )

    save_resp = client.put(
        f"/api/courses/{_SLUG}/bili/match-rules",
        json={
            "topic_groups": [
                {"topic": "傅里叶变换", "synonyms": ["频谱分析", "FFT"], "chapter_hint": "Ch2"},
            ],
            "exclusion_boundaries": [
                {"anchors": [], "variants": ["拉普拉斯变换", "收敛域"], "reason": "本学期不考拉普拉斯变换"},
                {"anchors": ["状态变量"], "variants": ["状态空间", "状态矩阵"], "reason": ""},
            ],
            "chapter_boosts": [],
            "noise_terms": [],
            "use_builtin_defaults": False,
            "rescore_videos": True,
        },
    )
    assert save_resp.status_code == 200
    summary = save_resp.json()
    assert summary["rescored_videos"] == 1
    assert summary["rescored_parts"] == 3
    assert summary["preserved_manual_parts"] == 1

    videos = client.get(f"/api/courses/{_SLUG}/bili/videos").json()
    assert len(videos) == 1
    parts = videos[0]["parts"]
    assert parts[0]["part_verdict"] == "must_watch" and parts[0]["chapter_id"] == ids["Ch2"]
    assert parts[1]["part_verdict"] == "skip" and "拉普拉斯变换" in parts[1]["reason"]
    assert parts[2]["manual_override"] is True and parts[2]["part_verdict"] == "optional"
    assert parts[2]["watched"] is True and parts[2]["timestamp_notes"][0]["text"] == "必背卷积表"
    assert parts[3]["part_verdict"] == "skip" and parts[3]["chapter_id"] == ids["Ch3"]
    assert videos[0]["effective_duration"] == 120
    assert videos[0]["saved_duration"] == 360


def test_custom_boost_and_builtin_override(conn, client, tmp_path):
    """跨章加权支持课程级配置，关闭内置默认并删除规则后旧内置排雷不再误触发。"""
    seed_real_courses(conn, tmp_path / "无资料")
    profile = load_course_profile(conn, "probability-a")
    by_code = {c.chapter_code: c.id for c in profile.chapters}

    # 自定义规则：移除方差分析/回归分析排雷，验证 use_builtin_defaults=False 时不再强制跳过。
    resp = client.put(
        "/api/courses/probability-a/bili/match-rules",
        json={
            "topic_groups": [
                {"topic": "数字特征", "synonyms": ["期望", "方差", "协方差"]},
                {"topic": "多维分布", "synonyms": ["二维随机变量", "联合分布"]},
            ],
            "exclusion_boundaries": [],
            "chapter_boosts": [
                {
                    "chapter_include": ["多维分布"],
                    "chapter_exclude": [],
                    "title_any": ["二维随机变量"],
                    "title_exclude": [],
                    "bonus": 12.0,
                }
            ],
            "noise_terms": [],
            "use_builtin_defaults": False,
            "rescore_videos": False,
        },
    )
    assert resp.status_code == 200
    custom = load_course_profile(conn, "probability-a").bili_match_rules
    # “二维随机变量的方差”同时命中多维分布与数字特征，自定义 +12 加权应优先归入 Ch3。
    boosted = bili.match_part_to_chapters("二维随机变量的方差", profile.chapters, "deep", match_rules=custom)
    assert boosted["chapter_id"] == by_code["Ch3"] and boosted["part_verdict"] == "must_watch"

    # 恢复默认后，“4.1 二维随机变量函数的期望”重新由内置概率论跨章加权归入 Ch4。
    client.put("/api/courses/probability-a/bili/match-rules", json={"reset_to_default": True, "rescore_videos": False})
    restored = load_course_profile(conn, "probability-a").bili_match_rules
    reverted = bili.match_part_to_chapters("4.1 二维随机变量函数的期望", profile.chapters, "deep", match_rules=restored)
    assert reverted["chapter_id"] == by_code["Ch4"] and reverted["part_verdict"] == "must_watch"


def test_offline_suggest_extracts_from_chapters_textbook_kb_and_evidence(conn, client, signals_course):
    """纯本地离线提取融合考纲章节、教材目录、KB 标题/摘要与不考线索，不误伤核心考点。"""
    resp = client.post(f"/api/courses/{_SLUG}/bili/match-rules/suggest", json={})
    assert resp.status_code == 200
    data = resp.json()
    assert data["sources_scanned"] == {
        "chapters": 3,
        "textbook_chapters": 1,
        "textbook_toc_entries": 3,
        "kb_documents": 2,
        "evidence_items": 1,
    }
    all_topic_terms = {
        term
        for group in data["topic_groups"]
        for term in (group["topic"], *group["synonyms"])
    }
    assert any("傅里叶变换" in t for t in all_topic_terms)
    assert any("线性时不变系统" in t or "卷积" in t for t in all_topic_terms)
    assert any("频谱搬移" in t or "帕塞瓦尔定理" in t for t in all_topic_terms)
    assert any("Z变换" in t for t in all_topic_terms)
    # 文件扩展名和日期不得混入建议词条。
    assert not any(".pdf" in t.lower() or "2026-11-10" in t for t in all_topic_terms)

    all_excl_variants = [v for b in data["exclusion_boundaries"] for v in b["variants"]]
    assert any("状态变量" in v or "状态方程" in v for v in all_excl_variants)
    assert any("拉普拉斯" in v for v in all_excl_variants)
    assert any("希尔伯特变换" in v for v in all_excl_variants)
    assert any("小波变换" in v for v in all_excl_variants)
    # 核心章节名称/考点不得被误提为超纲排除词。
    assert "连续时间系统时域分析" not in all_excl_variants
    assert "冲激响应" not in all_excl_variants


def test_security_redaction_and_archived_course_guard(conn, client, signals_course):
    """凭据类文本在保存前脱敏；归档课程可读规则但禁止写入，不存在课程返回 404。"""
    fake_secret = "sk-proj-" + "fake-test-1234567890abcdef"
    resp = client.put(
        f"/api/courses/{_SLUG}/bili/match-rules",
        json={
            "topic_groups": [{"topic": "频域分析", "synonyms": ["频谱"]}],
            "exclusion_boundaries": [{"anchors": [], "variants": ["小波变换"], "reason": f"来源 {fake_secret}"}],
            "use_builtin_defaults": False,
            "rescore_videos": False,
        },
    )
    assert resp.status_code == 200
    assert fake_secret not in json.dumps(resp.json(), ensure_ascii=False)
    mirror_text = (config.get_data_dir() / "courses" / _SLUG / "profile.json").read_text(encoding="utf-8")
    assert fake_secret not in mirror_text

    # 归档后可读但不可保存或触发 POST 建议。
    with conn:
        conn.execute("UPDATE courses SET is_archived=1 WHERE slug=?", (_SLUG,))
    assert client.get(f"/api/courses/{_SLUG}/bili/match-rules").status_code == 200
    blocked = client.put(
        f"/api/courses/{_SLUG}/bili/match-rules",
        json={"topic_groups": [], "exclusion_boundaries": [], "use_builtin_defaults": False, "rescore_videos": False},
    )
    assert blocked.status_code == 409
    blocked_suggest = client.post(f"/api/courses/{_SLUG}/bili/match-rules/suggest", json={})
    assert blocked_suggest.status_code == 409

    assert client.get("/api/courses/missing-course/bili/match-rules").status_code == 404
    assert client.post("/api/courses/missing-course/bili/match-rules/suggest", json={}).status_code == 404


def test_custom_noise_terms_and_desc_comment_segment_rescore(conn, client, signals_course):
    """自定义噪声词过滤动态术语，重算时同步刷新目录切片并保留已看打卡。"""
    ids = signals_course
    with conn:
        conn.execute(
            """INSERT INTO quiz_questions(course_slug, chapter_id, question_type, stem, answer_json, source_origin)
               VALUES (?, ?, 'short', '求解 unitstep 辅助记号与卷积响应', '"ok"', 'homework')""",
            (_SLUG, ids["Ch1"]),
        )
    detail = {
        "bvid": _BVID,
        "title": "信号与系统单P总复习",
        "duration_seconds": 600,
        "description": "00:00 频谱分析速通\n05:00 拉普拉斯变换拓展",
        "parts": [{"page": 1, "part": "信号与系统总览", "duration": 600, "cid": 301}],
    }
    mapped = bili.map_and_save_video(conn, _SLUG, _BVID, "sprint", fetcher=lambda _: detail, l1_fetcher=lambda _: {})
    assert len(mapped.segments) == 2
    first_seg = mapped.segments[0]
    with conn:
        conn.execute("UPDATE bili_segments SET watched=1, watched_at='2026-12-01T00:00:00+00:00' WHERE id=?", (first_seg.id,))

    resp = client.put(
        f"/api/courses/{_SLUG}/bili/match-rules",
        json={
            "topic_groups": [{"topic": "傅里叶变换", "synonyms": ["频谱分析"]}],
            "exclusion_boundaries": [{"anchors": [], "variants": ["拉普拉斯变换"], "reason": "超纲跳过"}],
            "noise_terms": ["unitstep"],
            "use_builtin_defaults": False,
            "rescore_videos": True,
        },
    )
    assert resp.status_code == 200
    profile = load_course_profile(conn, _SLUG)
    dynamic_terms = bili.build_course_term_index(conn, profile)
    assert "unitstep" not in dynamic_terms[ids["Ch1"]]

    segments = bili.list_segments(conn, _SLUG, _BVID)
    assert segments[0].part_verdict == "must_watch" and segments[0].chapter_id == ids["Ch2"]
    assert segments[0].watched is True and segments[0].watched_at == "2026-12-01T00:00:00+00:00"
    assert segments[1].part_verdict == "skip"


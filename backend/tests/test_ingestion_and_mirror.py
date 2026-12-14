"""验证从只读原件、离线 JSON 到数据库与双存储镜像的完整流程。"""

import json
from contextlib import closing
from pathlib import Path

import pymupdf
import pytest
from docx import Document

from backend.app import config
from backend.app.database import get_connection, init_db
from backend.app.models.schemas import OfflineProfilePatchRequest
from backend.app.services.ingestion import (
    apply_offline_profile_patch, extract_text_from_file, parse_video_manifest, scan_and_ingest_course,
)
from backend.app.services.mirror import load_course_profile, sync_course_mirror
from backend.app.services.seed_courses import seed_real_courses


def _course(conn):
    """准备只有主键和名称的最小课程。"""
    with conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES ('example', '概率论')")
    return "example"


def test_database_and_readonly_boundary(conn, tmp_path, monkeypatch):
    """重复建表保留数据；显式 DB 路径、镜像和目录初始化均受只读边界保护。"""
    slug = _course(conn)
    assert init_db() == config.get_db_path()
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    assert {r["name"] for r in tables} >= {
        "courses", "chapters", "evidence_items", "course_sources", "sprint_tasks", "bili_videos",
        "bili_parts", "bili_search_cache", "quiz_questions", "quiz_attempts", "fsrs_states", "context_packs",
        "course_textbooks", "textbook_chapters", "textbook_pages_state", "textbook_fts",
        "past_exam_papers", "past_exam_pages", "past_exam_questions",
    }
    assert load_course_profile(conn, slug).name == "概率论"
    for root in config.READONLY_ROOTS:
        with pytest.raises(PermissionError):
            config.assert_safe_write_path(root / "资料.txt")
    # 将临时源目录置于测试数据根内部，验证独立于“越出数据根”的只读保护。
    source = tmp_path / "data" / "只读原件"
    monkeypatch.setattr(config, "READONLY_ROOTS", (source,))
    with pytest.raises(PermissionError):
        get_connection(source / "new" / "db.sqlite")
    with pytest.raises(PermissionError):
        config.atomic_write_text(source / "new" / "笔记.md", "测试")
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(source))
    with pytest.raises(PermissionError):
        sync_course_mirror(conn, slug)
    assert not source.exists()


def _snapshot(folder):
    """同时比较原件内容和修改时间，且覆盖意外新建的文件。"""
    return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in folder.rglob("*") if path.is_file()}


def test_scan_source_formats_and_incremental_progress(conn, tmp_path):
    """从真实文件格式读取内容，按课程匹配清单，增量重扫保留手工笔记和掌握进度。"""
    slug = _course(conn)
    folder = tmp_path / "原件"
    folder.mkdir()
    transcript = folder / "课堂.txt"
    transcript.write_text("== [03] 15:20 ==\n期末必考条件概率。\n", encoding="utf-8")
    (folder / "考纲.md").write_text("\n不用计算器。", encoding="utf-8-sig")
    for name, content in (("课件.pdf", "考试题型为计算题。"), ("扫描.pdf", "")):
        with pymupdf.open() as doc:
            page = doc.new_page()
            if content:
                page.insert_text((50, 50), content, fontname="china-s")
            doc.save(folder / name)
    doc = Document()
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "闭卷考试。"
    doc.save(folder / "说明.docx")
    manifest = folder / "直链清单.txt"
    manifest.write_text("[概率论] 10-20 09-00-09-45\n[其他课] 09-03 09:00\n"
                        "[概率论] 20261015(示例讲次)\n[概率论] 课堂录制2026-10-12 10-00-00\n"
                        "[概率论] 10-18 09-00-09-45\n", encoding="utf-8")
    assert parse_video_manifest(manifest)["概率论"] == {"count": 4, "date_start": "10-12", "date_end": "10-20"}
    assert extract_text_from_file(folder / "扫描.pdf")[1] == {"is_scanned_pdf": True, "page_count": 1}
    original = _snapshot(folder)
    patch = OfflineProfilePatchRequest(chapters=[dict(chapter_code="1", title="条件概率",
                                                     mastery_status="in_progress", notes="复查分母")])
    apply_offline_profile_patch(conn, slug, patch)
    first = scan_and_ingest_course(conn, slug, [folder, folder], manifest)
    assert not first.errors and first.scanned_files == 6 and first.evidence_added == 4
    profile = load_course_profile(conn, slug)
    assert profile.source_count == 6
    assert {Path(e.source_file).suffix: e.locator for e in profile.evidence_items} == {
        ".txt": "15:20", ".md": "L2", ".pdf": "p1 L1", ".docx": "L1",
    }
    stats = next(s.metadata for s in profile.course_sources if s.source_type == "manifest")
    assert stats == parse_video_manifest(manifest)["概率论"]
    repeat = scan_and_ingest_course(conn, slug, [folder], manifest)
    assert (repeat.scanned_files, repeat.skipped_files, repeat.evidence_added) == (0, 6, 0)
    assert _snapshot(folder) == original
    transcript.write_text("== [04] 起点 18:00 ==\n条件概率不考。", encoding="utf-8")
    changed = scan_and_ingest_course(conn, slug, [folder], manifest)
    assert changed.scanned_files == 1 and changed.skipped_files == 5
    profile = load_course_profile(conn, slug)
    assert [e.quote for e in profile.evidence_items if e.source_type == "asr"] == ["条件概率不考。"]
    assert (profile.chapters[0].mastery_status, profile.chapters[0].notes) == ("in_progress", "复查分母")


def test_offline_patch_and_mirror(conn):
    """JSON 补丁可重放、失败整体回滚，重新打开数据库后两种镜像与档案一致。"""
    slug = _course(conn)
    patch = dict(
        course=dict(exam_date="2026-12-15", textbook="概率教材"),
        chapters=[
            dict(chapter_code="B", title="极值", sort_order=2, syllabus_status="low_freq"),
            dict(chapter_code="A", title="区间", sort_order=1, mastery_status="mastered", notes="已验算",
                 evidence_items=[dict(source_file="板书.pdf", source_type="pdf", locator="p2", quote="区间必考。")]),
            dict(chapter_code="C", title="一致性", sort_order=3, syllabus_status="excluded"),
        ],
        evidence_items=[dict(source_file="通知.md", source_type="markdown", locator="L4", quote="不用计算器。")],
    )
    first = apply_offline_profile_patch(conn, slug, OfflineProfilePatchRequest.model_validate_json(json.dumps(patch)))
    apply_offline_profile_patch(conn, slug, OfflineProfilePatchRequest(**patch))
    with pytest.raises(ValueError, match="缺少标题"):
        apply_offline_profile_patch(conn, slug, OfflineProfilePatchRequest(
            course=dict(textbook="应回滚"), chapters=[dict(chapter_code="缺少标题")]))
    with conn:
        vid = conn.execute("INSERT INTO bili_videos(course_slug,bvid,title) VALUES (?,?,?)",
                           (slug, "BVexample", "概率课")).lastrowid
        conn.execute("INSERT INTO bili_parts(video_id,page,title,part_verdict) VALUES (?,1,'双侧区间','must_watch')", (vid,))
    profile = apply_offline_profile_patch(conn, slug, OfflineProfilePatchRequest(
        chapters=[dict(chapter_code="B", title="极大与极小")]))
    assert [c.id for c in profile.chapters] == [c.id for c in first.chapters]
    assert profile.textbook == "概率教材" and profile.evidence_count == 2
    assert [c.title for c in profile.chapters] == ["区间", "极大与极小", "一致性"]
    assert profile.chapters[0].mastery_status == "mastered" and profile.chapters[0].notes == "已验算"
    assert [e.locator for e in profile.chapters[0].evidence_items] == ["p2"]
    assert [e.locator for e in profile.evidence_items] == ["L4"]
    assert profile.bili_videos[0].parts[0].part_verdict == "must_watch"
    folder = config.get_data_dir() / "courses" / slug
    with closing(get_connection()) as reopened:
        assert json.loads((folder / "profile.json").read_text(encoding="utf-8")) == load_course_profile(reopened, slug).model_dump()
    brief = (folder / "COURSE_BRIEF.md").read_text(encoding="utf-8")
    for value in ("2026-12-15", "必考核心", "选考低频", "明确不考禁区", "区间必考。", "板书.pdf",
                  "p2", "极大与极小", "一致性", "通知.md", "B站映射速览", "P1 双侧区间", "必看"):
        assert value in brief


def test_seed_five_courses_twice(conn, tmp_path):
    """验证五门预设与离线回填共存，已结课状态、关键考期和禁区均可从镜像读回。"""
    root = tmp_path / "课堂回放"
    folder = root / "音频（课堂转写稿txt）" / "马克思主义基本原理"
    folder.mkdir(parents=True)
    file = folder / "lecture_sample_01.txt"
    file.write_text("== [03] 15:20 ==\n期末考试时间示例：十二月二十四日。", encoding="utf-8")
    (root / "视频直链清单_示例.txt").write_text("[马克思主义基本原理] 10-20 09:00", encoding="utf-8")
    original = _snapshot(root)
    slugs = seed_real_courses(conn, root)
    assert set(slugs) == {"probability-a", "physics-a2", "marxism-basic", "discrete-math", "numerical-methods"}
    probability = load_course_profile(conn, "probability-a")
    with conn:
        conn.execute("UPDATE chapters SET mastery_status='mastered',notes='自己的订正' WHERE id=?", (probability.chapters[0].id,))
    assert seed_real_courses(conn, root) == slugs
    assert _snapshot(root) == original
    for slug in slugs:
        folder = config.get_data_dir() / "courses" / slug
        profile = load_course_profile(conn, slug)
        assert profile.chapters
        assert json.loads((folder / "profile.json").read_text(encoding="utf-8")) == profile.model_dump()
        assert profile.name in (folder / "COURSE_BRIEF.md").read_text(encoding="utf-8")
    prob = load_course_profile(conn, "probability-a")
    assert [c.id for c in prob.chapters] == [c.id for c in probability.chapters]
    assert prob.exam_date == "2026-12-15" and prob.chapters[0].mastery_status == "mastered"
    assert prob.chapters[0].notes == "自己的订正"
    assert {c.chapter_code for c in prob.chapters if c.syllabus_status == "excluded"} == {"Ch3-X", "Ch7-7.2", "Ch8-X"}
    marx = load_course_profile(conn, "marxism-basic")
    assert marx.exam_date == "2026-12-24" and marx.source_count == 2
    assert any(c.syllabus_status == "excluded" and "美学" in c.title for c in marx.chapters)
    assert any(e.locator == "15:20" and "十二月二十四" in e.quote for e in marx.evidence_items)
    assert load_course_profile(conn, "numerical-methods").status == "completed"

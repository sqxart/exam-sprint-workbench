"""工作台 SQLite 连接、PRAGMA user_version 迁库账本与安全建表入口。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Iterable

from .config import assert_safe_write_path, get_data_dir, get_db_path

CURRENT_SCHEMA_VERSION = 11

_V10_DIRECTIVES_SCHEMA = """
CREATE TABLE IF NOT EXISTS course_directives (
    id INTEGER PRIMARY KEY,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    category TEXT NOT NULL CHECK(category IN ('plagiarism_rule','two_step_submit','exam_shift','next_class_check')),
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL DEFAULT 'manual',
    source_file TEXT NOT NULL DEFAULT '',
    anchor TEXT NOT NULL DEFAULT '',
    quote TEXT NOT NULL DEFAULT '',
    is_manual INTEGER NOT NULL DEFAULT 0,
    is_acknowledged INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS directives_course ON course_directives(course_slug);
"""

_V11_AGENT_DRAFTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_draft_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    proposal_type TEXT NOT NULL CHECK(proposal_type IN ('quiz_cards','study_note')),
    source_agent TEXT NOT NULL DEFAULT 'mcp',
    title TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending_review'
        CHECK(status IN ('pending_review','approved','rejected')),
    review_note TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    reviewed_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS agent_draft_proposals_course
    ON agent_draft_proposals(course_slug, status, created_at);
"""


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    """先验证写入边界，再创建目录并为每次连接启用外键、30s 锁等待和 WAL。"""
    path = assert_safe_write_path(db_path or get_db_path())
    for suffix in ("-wal", "-shm", "-journal"):
        assert_safe_write_path(Path(str(path) + suffix))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn
    except sqlite3.Error:
        conn.close()
        raise


_BILI_COLUMNS = {
    "bili_videos": {
        "author": "TEXT NOT NULL DEFAULT ''", "play_count": "INTEGER NOT NULL DEFAULT 0",
        "mode_tag": "TEXT NOT NULL DEFAULT 'sprint'", "source_origin": "TEXT NOT NULL DEFAULT 'bili_cli'",
        "recommendation_reason": "TEXT NOT NULL DEFAULT ''", "effective_duration": "INTEGER NOT NULL DEFAULT 0",
        "saved_duration": "INTEGER NOT NULL DEFAULT 0", "url": "TEXT NOT NULL DEFAULT ''",
        "fetched_at": "TEXT NOT NULL DEFAULT ''",
        "like_count": "INTEGER NOT NULL DEFAULT 0",
        "coin_count": "INTEGER NOT NULL DEFAULT 0",
        "favorite_count": "INTEGER NOT NULL DEFAULT 0",
        "quality_score": "REAL NOT NULL DEFAULT 0.0",
        "style_tags_json": "TEXT NOT NULL DEFAULT '[]'",
        "textbook_match_note": "TEXT NOT NULL DEFAULT ''",
        "warnings_json": "TEXT NOT NULL DEFAULT '[]'",
        "role": "TEXT NOT NULL DEFAULT 'primary'",
        "is_preferred_up": "INTEGER NOT NULL DEFAULT 0",
        "coverage_json": "TEXT NOT NULL DEFAULT '{}'",
        "description": "TEXT NOT NULL DEFAULT ''",
        "ai_summary": "TEXT NOT NULL DEFAULT ''",
        "comments_json": "TEXT NOT NULL DEFAULT '[]'",
        "deep_verified": "INTEGER NOT NULL DEFAULT 0",
        "deep_verified_at": "TEXT NOT NULL DEFAULT ''",
        "subtopic_gaps_json": "TEXT NOT NULL DEFAULT '[]'",
        "keyframes_json": "TEXT NOT NULL DEFAULT '[]'",
    },
    "bili_parts": {
        "bvid": "TEXT NOT NULL DEFAULT ''", "matched_chapter_title": "TEXT NOT NULL DEFAULT ''",
        "match_score": "REAL NOT NULL DEFAULT 0.0", "watched": "INTEGER NOT NULL DEFAULT 0",
        "watched_at": "TEXT NOT NULL DEFAULT ''", "timestamp_notes_json": "TEXT NOT NULL DEFAULT '[]'",
        "cid": "INTEGER NOT NULL DEFAULT 0",
        "manual_override": "INTEGER NOT NULL DEFAULT 0",
        "subtopic_hits_json": "TEXT NOT NULL DEFAULT '[]'",
        "subtopic_missing_json": "TEXT NOT NULL DEFAULT '[]'",
    },
}

_QUIZ_COLUMNS = {
    "quiz_questions": {
        "section_label": "TEXT NOT NULL DEFAULT ''",
        "source_origin": "TEXT NOT NULL DEFAULT 'custom'",
        "external_qid": "TEXT NOT NULL DEFAULT ''",
        "homework_set_id": "INTEGER REFERENCES homework_sets(id) ON DELETE SET NULL",
        "is_teacher_priority": "INTEGER NOT NULL DEFAULT 0",
        "figure_urls_json": "TEXT NOT NULL DEFAULT '[]'",
    },
    "quiz_attempts": {"rating": "INTEGER CHECK(rating BETWEEN 1 AND 4)"},
    "fsrs_states": {
        "in_wrongbook": "INTEGER NOT NULL DEFAULT 0",
        "state": "TEXT NOT NULL DEFAULT 'new'",
        "last_reviewed_at": "TEXT NOT NULL DEFAULT ''",
    },
}

# 新库与旧库使用相同的列声明，防止两条初始化路径产生不同默认值。
_SCHEMA = """
CREATE TABLE IF NOT EXISTS courses (
    slug TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL, short_name TEXT NOT NULL DEFAULT '',
    textbook TEXT NOT NULL DEFAULT '', teacher TEXT NOT NULL DEFAULT '',
    exam_date TEXT NOT NULL DEFAULT '', exam_format TEXT NOT NULL DEFAULT '',
    calculator_policy TEXT NOT NULL DEFAULT '', grading TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    course_type TEXT NOT NULL DEFAULT 'exam_sprint',
    semester TEXT NOT NULL DEFAULT '',
    is_archived INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS chapters (
    id INTEGER PRIMARY KEY, course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    chapter_code TEXT NOT NULL, title TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0,
    syllabus_status TEXT NOT NULL DEFAULT 'core' CHECK(syllabus_status IN ('core','low_freq','excluded')),
    importance INTEGER NOT NULL DEFAULT 3 CHECK(importance BETWEEN 1 AND 5),
    estimated_hours REAL NOT NULL DEFAULT 0 CHECK(estimated_hours >= 0),
    mastery_status TEXT NOT NULL DEFAULT 'not_started'
        CHECK(mastery_status IN ('not_started','in_progress','mastered')),
    notes TEXT NOT NULL DEFAULT '', exclusion_reason TEXT NOT NULL DEFAULT '',
    key_points_json TEXT NOT NULL DEFAULT '[]', question_patterns_json TEXT NOT NULL DEFAULT '[]',
    deep_prerequisites_json TEXT NOT NULL DEFAULT '[]', deep_derivations_json TEXT NOT NULL DEFAULT '[]',
    deep_extensions_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE(course_slug, chapter_code), UNIQUE(course_slug, id)
);
CREATE INDEX IF NOT EXISTS chapters_order ON chapters(course_slug, sort_order);
CREATE TABLE IF NOT EXISTS evidence_items (
    id INTEGER PRIMARY KEY, course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    chapter_id INTEGER, source_type TEXT NOT NULL, source_file TEXT NOT NULL,
    locator TEXT NOT NULL, quote TEXT NOT NULL, origin TEXT NOT NULL DEFAULT 'profile',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    FOREIGN KEY(course_slug, chapter_id) REFERENCES chapters(course_slug, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS evidence_identity
    ON evidence_items(course_slug, IFNULL(chapter_id, -1), source_file, locator, quote);
CREATE TABLE IF NOT EXISTS course_sources (
    id INTEGER PRIMARY KEY, course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    source_file TEXT NOT NULL, source_type TEXT NOT NULL, size_bytes INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(course_slug, source_file)
);
CREATE TABLE IF NOT EXISTS sprint_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    day_index INTEGER NOT NULL, target_date TEXT NOT NULL, title TEXT NOT NULL,
    focus_chapters_json TEXT NOT NULL, action_items_json TEXT NOT NULL,
    estimated_minutes INTEGER NOT NULL, completed INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT NOT NULL DEFAULT '', UNIQUE(course_slug, day_index)
);
CREATE TABLE IF NOT EXISTS bili_videos (
    id INTEGER PRIMARY KEY, course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    bvid TEXT NOT NULL, title TEXT NOT NULL, duration INTEGER NOT NULL DEFAULT 0,
    {video_columns}, UNIQUE(course_slug, bvid)
);
CREATE TABLE IF NOT EXISTS bili_parts (
    id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL REFERENCES bili_videos(id) ON DELETE CASCADE,
    page INTEGER NOT NULL, title TEXT NOT NULL, duration INTEGER NOT NULL DEFAULT 0,
    chapter_id INTEGER REFERENCES chapters(id) ON DELETE SET NULL,
    part_verdict TEXT NOT NULL DEFAULT 'optional' CHECK(part_verdict IN ('must_watch','optional','skip')),
    reason TEXT NOT NULL DEFAULT '', {part_columns}, UNIQUE(video_id, page)
);
CREATE TABLE IF NOT EXISTS bili_search_cache (
    cache_key TEXT PRIMARY KEY NOT NULL, response_json TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_preferences (
    pref_key TEXT PRIMARY KEY NOT NULL, pref_value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS bili_up_preferences (
    id INTEGER PRIMARY KEY, scope TEXT NOT NULL DEFAULT 'global',
    up_name TEXT NOT NULL, uid TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK(kind IN ('preferred','blocked')), priority INTEGER NOT NULL DEFAULT 10,
    note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(scope, up_name, kind)
);
CREATE INDEX IF NOT EXISTS bili_up_prefs_scope ON bili_up_preferences(scope, kind);
CREATE TABLE IF NOT EXISTS bili_segments (
    id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL REFERENCES bili_videos(id) ON DELETE CASCADE,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE, bvid TEXT NOT NULL,
    page INTEGER NOT NULL DEFAULT 1, start_sec INTEGER NOT NULL DEFAULT 0, end_sec INTEGER NOT NULL DEFAULT 0,
    chapter_id INTEGER REFERENCES chapters(id) ON DELETE SET NULL,
    matched_chapter_title TEXT NOT NULL DEFAULT '', topic_label TEXT NOT NULL DEFAULT '',
    priority_score REAL NOT NULL DEFAULT 0.0,
    part_verdict TEXT NOT NULL DEFAULT 'must_watch' CHECK(part_verdict IN ('must_watch','optional','skip')),
    source TEXT NOT NULL DEFAULT 'manual' CHECK(source IN ('subtitle','videoshot_ocr','desc_comment','manual','ai')),
    jump_url TEXT NOT NULL DEFAULT '', watched INTEGER NOT NULL DEFAULT 0, watched_at TEXT NOT NULL DEFAULT '',
    evidence_text TEXT NOT NULL DEFAULT '', keyframe_url TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS bili_segments_course ON bili_segments(course_slug, chapter_id);
CREATE INDEX IF NOT EXISTS bili_segments_video ON bili_segments(video_id, page, start_sec);
CREATE TABLE IF NOT EXISTS homework_sets (
    id INTEGER PRIMARY KEY, course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    title TEXT NOT NULL, source_mode TEXT NOT NULL DEFAULT 'text_paste'
        CHECK(source_mode IN ('photo_scan','doc_upload','text_paste','quick_capture','chaoxing')),
    source_label TEXT NOT NULL DEFAULT '', assigned_date TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS homework_sets_course ON homework_sets(course_slug, id);
CREATE TABLE IF NOT EXISTS quiz_questions (
    id INTEGER PRIMARY KEY, course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    chapter_id INTEGER REFERENCES chapters(id) ON DELETE SET NULL, question_type TEXT NOT NULL,
    stem TEXT NOT NULL, options_json TEXT NOT NULL DEFAULT '[]', answer_json TEXT NOT NULL,
    explanation TEXT NOT NULL DEFAULT '', source_file TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS questions_course ON quiz_questions(course_slug, chapter_id);
CREATE TABLE IF NOT EXISTS quiz_attempts (
    id INTEGER PRIMARY KEY, question_id INTEGER NOT NULL REFERENCES quiz_questions(id) ON DELETE CASCADE,
    answer_json TEXT NOT NULL, is_correct INTEGER NOT NULL,
    attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS attempts_question ON quiz_attempts(question_id, attempted_at);
CREATE TABLE IF NOT EXISTS fsrs_states (
    question_id INTEGER PRIMARY KEY REFERENCES quiz_questions(id) ON DELETE CASCADE,
    stability REAL NOT NULL DEFAULT 1.0, difficulty REAL NOT NULL DEFAULT 5.0,
    due_at TEXT NOT NULL, reps INTEGER NOT NULL DEFAULT 0, lapses INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS fsrs_due ON fsrs_states(due_at);
CREATE TABLE IF NOT EXISTS context_packs (
    id INTEGER PRIMARY KEY, course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK(mode IN ('sprint','deep')), target TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL, file_path TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS packs_course ON context_packs(course_slug, created_at);
CREATE TABLE IF NOT EXISTS course_textbooks (
    id INTEGER PRIMARY KEY, course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    title TEXT NOT NULL, authors TEXT NOT NULL DEFAULT '', publisher TEXT NOT NULL DEFAULT '',
    edition TEXT NOT NULL DEFAULT '', isbn TEXT NOT NULL DEFAULT '', official_toc_json TEXT NOT NULL DEFAULT '[]',
    source_pdf_path TEXT NOT NULL DEFAULT '', source_sha256 TEXT NOT NULL DEFAULT '',
    verification_status TEXT NOT NULL DEFAULT 'unverified'
        CHECK(verification_status IN ('verified','drift_warning','skeleton_only','unverified')),
    match_score REAL NOT NULL DEFAULT 0.0, verification_report_json TEXT NOT NULL DEFAULT '{}',
    index_md_path TEXT NOT NULL DEFAULT '', total_pages INTEGER NOT NULL DEFAULT 0,
    processed_pages INTEGER NOT NULL DEFAULT 0, chunk_size INTEGER NOT NULL DEFAULT 12,
    pipeline_backend TEXT NOT NULL DEFAULT 'local_pymupdf_rapidocr', status TEXT NOT NULL DEFAULT 'locked',
    clues_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS textbooks_by_course ON course_textbooks(course_slug,id);
CREATE TABLE IF NOT EXISTS textbook_chapters (
    id INTEGER PRIMARY KEY, textbook_id INTEGER NOT NULL REFERENCES course_textbooks(id) ON DELETE CASCADE,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE, chapter_index INTEGER NOT NULL,
    chapter_code TEXT NOT NULL DEFAULT '', title TEXT NOT NULL, page_start INTEGER NOT NULL DEFAULT 1,
    page_end INTEGER NOT NULL DEFAULT 1, matched_syllabus_chapter_id INTEGER REFERENCES chapters(id) ON DELETE SET NULL,
    md_path TEXT NOT NULL DEFAULT '', excerpt TEXT NOT NULL DEFAULT '', content_md TEXT NOT NULL DEFAULT '',
    UNIQUE(textbook_id, chapter_index)
);
CREATE INDEX IF NOT EXISTS textbook_syllabus ON textbook_chapters(course_slug,matched_syllabus_chapter_id);
CREATE TABLE IF NOT EXISTS textbook_pages_state (
    textbook_id INTEGER NOT NULL REFERENCES course_textbooks(id) ON DELETE CASCADE, page_num INTEGER NOT NULL,
    page_kind TEXT NOT NULL DEFAULT 'digital', text_content TEXT NOT NULL DEFAULT '',
    images_json TEXT NOT NULL DEFAULT '[]', processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(textbook_id, page_num)
);
CREATE TABLE IF NOT EXISTS textbook_page_photos (
    textbook_id INTEGER NOT NULL REFERENCES course_textbooks(id) ON DELETE CASCADE,
    chapter_key TEXT NOT NULL, page_label TEXT NOT NULL, asset_path TEXT NOT NULL, text_content TEXT NOT NULL,
    PRIMARY KEY(textbook_id, chapter_key, page_label, asset_path)
);
CREATE VIRTUAL TABLE IF NOT EXISTS textbook_fts USING fts5(
    course_slug UNINDEXED, textbook_id UNINDEXED, chapter_index UNINDEXED, chapter_title,
    page_range UNINDEXED, content, search_tokens, tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS delete_textbook_fts AFTER DELETE ON course_textbooks
BEGIN
    DELETE FROM textbook_fts WHERE textbook_id=OLD.id;
END;
"""

_PAST_EXAM_SCHEMA = """
CREATE TABLE IF NOT EXISTS past_exam_papers (
    id INTEGER PRIMARY KEY,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    title TEXT NOT NULL, exam_year TEXT NOT NULL DEFAULT '', semester TEXT NOT NULL DEFAULT '',
    source_label TEXT NOT NULL DEFAULT '', input_format TEXT NOT NULL DEFAULT 'image',
    question_types_json TEXT NOT NULL DEFAULT '[]', page_count INTEGER NOT NULL DEFAULT 0,
    track1_pdf_path TEXT NOT NULL DEFAULT '', track2_clean_pdf_path TEXT NOT NULL DEFAULT '',
    track2_solution_pdf_path TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'uploaded',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS papers_by_course ON past_exam_papers(course_slug, id);
CREATE TABLE IF NOT EXISTS past_exam_pages (
    id INTEGER PRIMARY KEY, paper_id INTEGER NOT NULL REFERENCES past_exam_papers(id) ON DELETE CASCADE,
    page_num INTEGER NOT NULL, original_image_path TEXT NOT NULL, cleaned_image_path TEXT NOT NULL DEFAULT '',
    width INTEGER NOT NULL DEFAULT 0, height INTEGER NOT NULL DEFAULT 0,
    corners_json TEXT NOT NULL DEFAULT '[]', options_json TEXT NOT NULL DEFAULT '{}',
    native_text TEXT NOT NULL DEFAULT '', ocr_text TEXT NOT NULL DEFAULT '',
    ocr_blocks_json TEXT NOT NULL DEFAULT '[]', UNIQUE(paper_id, page_num)
);
CREATE TABLE IF NOT EXISTS past_exam_questions (
    id INTEGER PRIMARY KEY, paper_id INTEGER NOT NULL REFERENCES past_exam_papers(id) ON DELETE CASCADE,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    order_index INTEGER NOT NULL, section_title TEXT NOT NULL DEFAULT '', question_no TEXT NOT NULL DEFAULT '',
    question_type TEXT NOT NULL DEFAULT 'calc', stem TEXT NOT NULL, options_json TEXT NOT NULL DEFAULT '[]',
    answer_text TEXT NOT NULL DEFAULT '', analysis_text TEXT NOT NULL DEFAULT '',
    chapter_id INTEGER REFERENCES chapters(id) ON DELETE SET NULL, chapter_label TEXT NOT NULL DEFAULT '',
    figure_paths_json TEXT NOT NULL DEFAULT '[]', source_page INTEGER NOT NULL DEFAULT 1,
    sent_to_quiz_id INTEGER REFERENCES quiz_questions(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS questions_by_paper ON past_exam_questions(paper_id, order_index);
"""

_V3_JOBS_SCHEMA = """
CREATE TABLE IF NOT EXISTS background_jobs (
    id TEXT PRIMARY KEY NOT NULL,
    course_slug TEXT NOT NULL DEFAULT '',
    job_type TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK(status IN ('PENDING','RUNNING','COMPLETED','FAILED','INTERRUPTED','CANCELLED')),
    progress_current INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    error_text TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS background_jobs_status ON background_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS background_jobs_course ON background_jobs(course_slug, created_at);
"""

_V4_KB_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_documents (
    doc_id TEXT PRIMARY KEY NOT NULL,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    ref_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    rel_path TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT 'text/plain',
    chapter_id INTEGER REFERENCES chapters(id) ON DELETE SET NULL,
    trust_level TEXT NOT NULL DEFAULT 'general',
    anchor TEXT NOT NULL DEFAULT '',
    content_text TEXT NOT NULL DEFAULT '',
    search_tokens TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    is_deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS kb_documents_course ON kb_documents(course_slug, kind, is_deleted);
CREATE INDEX IF NOT EXISTS kb_documents_ref ON kb_documents(kind, ref_id);
CREATE VIRTUAL TABLE IF NOT EXISTS global_kb_fts USING fts5(
    doc_id UNINDEXED,
    course_slug UNINDEXED,
    kind UNINDEXED,
    ref_id UNINDEXED,
    chapter_id UNINDEXED,
    title,
    content,
    search_tokens,
    tokenize='unicode61'
);
"""

_V5_INBOX_SCHEMA = """
CREATE TABLE IF NOT EXISTS course_bindings (
    id INTEGER PRIMARY KEY,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    external_course_id TEXT NOT NULL,
    external_class_id TEXT NOT NULL DEFAULT '',
    external_course_name TEXT NOT NULL DEFAULT '',
    semester TEXT NOT NULL DEFAULT '',
    replay_folder TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(provider, external_course_id, external_class_id)
);
CREATE INDEX IF NOT EXISTS course_bindings_slug ON course_bindings(course_slug);
CREATE TABLE IF NOT EXISTS inbox_items (
    id INTEGER PRIMARY KEY,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('material','notice','assignment')),
    title TEXT NOT NULL,
    display_alias TEXT NOT NULL DEFAULT '',
    original_name TEXT NOT NULL DEFAULT '',
    folder_path TEXT NOT NULL DEFAULT '/',
    published_at TEXT NOT NULL DEFAULT '',
    published_at_raw TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    rel_path TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    body_markdown TEXT NOT NULL DEFAULT '',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    assignment_json TEXT NOT NULL DEFAULT '{}',
    provenance_json TEXT NOT NULL DEFAULT '{}',
    archive_status TEXT NOT NULL DEFAULT 'none',
    is_tombstoned INTEGER NOT NULL DEFAULT 0,
    tombstoned_at TEXT NOT NULL DEFAULT '',
    last_manifest_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(course_slug, item_id)
);
CREATE INDEX IF NOT EXISTS inbox_items_course ON inbox_items(course_slug, kind, is_tombstoned);
"""

_V6_COURSE_COLUMNS = {
    "course_type": "TEXT NOT NULL DEFAULT 'exam_sprint'",
    "semester": "TEXT NOT NULL DEFAULT ''",
    "is_archived": "INTEGER NOT NULL DEFAULT 0",
}

_V7_RADAR_SCHEMA = """
CREATE TABLE IF NOT EXISTS course_redlines (
    id INTEGER PRIMARY KEY,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    category TEXT NOT NULL DEFAULT 'assessment',
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL DEFAULT 'manual',
    source_ref TEXT NOT NULL DEFAULT '',
    is_manual INTEGER NOT NULL DEFAULT 0,
    is_resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS course_redlines_course ON course_redlines(course_slug, is_resolved, id);
CREATE TABLE IF NOT EXISTS course_deadlines (
    id INTEGER PRIMARY KEY,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    item_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'assignment',
    title TEXT NOT NULL,
    deadline_at TEXT NOT NULL DEFAULT '',
    approx_label TEXT NOT NULL DEFAULT '',
    year_inferred INTEGER NOT NULL DEFAULT 0,
    source_kind TEXT NOT NULL DEFAULT 'manual',
    source_ref TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    is_manual INTEGER NOT NULL DEFAULT 0,
    is_completed INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(course_slug, item_id)
);
CREATE INDEX IF NOT EXISTS course_deadlines_course ON course_deadlines(course_slug, is_completed, deadline_at);
"""

_V8_TRIPLE_HIT_MOCK_SCHEMA = """
CREATE TABLE IF NOT EXISTS triple_hit_clusters (
    id INTEGER PRIMARY KEY,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    canonical_stem TEXT NOT NULL,
    source_kinds_json TEXT NOT NULL DEFAULT '[]',
    source_count INTEGER NOT NULL DEFAULT 0,
    tier TEXT NOT NULL DEFAULT 'S',
    is_dismissed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS triple_hit_clusters_course ON triple_hit_clusters(course_slug, is_dismissed, source_count);
CREATE TABLE IF NOT EXISTS triple_hit_members (
    id INTEGER PRIMARY KEY,
    cluster_id INTEGER NOT NULL REFERENCES triple_hit_clusters(id) ON DELETE CASCADE,
    question_id INTEGER NOT NULL REFERENCES quiz_questions(id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL DEFAULT '',
    similarity_score REAL NOT NULL DEFAULT 0.0,
    is_unmerged INTEGER NOT NULL DEFAULT 0,
    UNIQUE(cluster_id, question_id)
);
CREATE INDEX IF NOT EXISTS triple_hit_members_question ON triple_hit_members(question_id, is_unmerged);
CREATE TABLE IF NOT EXISTS mock_exam_sessions (
    id INTEGER PRIMARY KEY,
    course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
    title TEXT NOT NULL,
    duration_minutes INTEGER NOT NULL DEFAULT 90,
    question_ids_json TEXT NOT NULL DEFAULT '[]',
    answers_json TEXT NOT NULL DEFAULT '{}',
    self_scores_json TEXT NOT NULL DEFAULT '{}',
    objective_score REAL NOT NULL DEFAULT 0.0,
    total_score REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'in_progress',
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    submitted_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS mock_exam_sessions_course ON mock_exam_sessions(course_slug, status, id);
"""


def _migrate_quiz(conn: sqlite3.Connection, legacy_reviews: bool) -> None:
    """补齐历史题卡的排期，首次升级时从作答记录恢复错题与最近复习时间。"""
    conn.execute("""INSERT INTO fsrs_states(question_id, stability, difficulty, due_at, reps, lapses)
        SELECT q.id, 1.0, 5.0, strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'),
               COUNT(CASE WHEN a.is_correct=1 THEN 1 END), COUNT(CASE WHEN a.is_correct=0 THEN 1 END)
        FROM quiz_questions q LEFT JOIN quiz_attempts a ON a.question_id=q.id
        WHERE NOT EXISTS (SELECT 1 FROM fsrs_states s WHERE s.question_id=q.id) GROUP BY q.id""")
    if legacy_reviews:
        conn.execute("""UPDATE fsrs_states SET
            stability=CASE WHEN stability<=0 THEN 1.0 ELSE stability END,
            difficulty=CASE WHEN difficulty<=0 THEN 5.0 ELSE difficulty END,
            last_reviewed_at=COALESCE((SELECT attempted_at FROM quiz_attempts
                WHERE question_id=fsrs_states.question_id ORDER BY id DESC LIMIT 1), ''),
            in_wrongbook=EXISTS(SELECT 1 FROM (SELECT is_correct FROM quiz_attempts
                WHERE question_id=fsrs_states.question_id ORDER BY id DESC LIMIT 2) WHERE is_correct=0)""")
        conn.execute("""UPDATE fsrs_states SET state=CASE WHEN in_wrongbook=1 THEN 'relearning'
            WHEN reps>0 OR last_reviewed_at<>'' THEN 'review' ELSE 'new' END""")
    conn.execute("""CREATE INDEX IF NOT EXISTS questions_source
                    ON quiz_questions(course_slug, source_file)""")


def _apply_v2_baseline(conn: sqlite3.Connection, *, set_version: bool = True) -> None:
    """在事务中执行 v2 基础建表与幂等增量补列。"""
    ddl = _SCHEMA + _PAST_EXAM_SCHEMA
    for table, marker in (("bili_videos", "{video_columns}"), ("bili_parts", "{part_columns}")):
        ddl = ddl.replace(marker, ", ".join(f"{k} {v}" for k, v in _BILI_COLUMNS[table].items()))
    conn.executescript("BEGIN IMMEDIATE;\n" + ddl)
    legacy_reviews = False
    for table, columns in (_BILI_COLUMNS | _QUIZ_COLUMNS).items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        if table == "bili_videos" and "effective_duration" not in existing:
            conn.execute("""UPDATE bili_videos SET effective_duration=(
                SELECT COALESCE(SUM(duration),0) FROM bili_parts
                WHERE video_id=bili_videos.id AND part_verdict='must_watch')""")
            conn.execute("UPDATE bili_videos SET saved_duration=MAX(0,duration-effective_duration)")
        if table == "bili_parts" and "bvid" not in existing:
            conn.execute("""UPDATE bili_parts SET bvid=(
                SELECT bvid FROM bili_videos WHERE id=video_id)""")
        if table == "fsrs_states":
            legacy_reviews = "in_wrongbook" not in existing
    _migrate_quiz(conn, legacy_reviews)
    if set_version:
        conn.execute("PRAGMA user_version = 2")
    conn.commit()


def _normalize_rel_path(raw_path: str) -> str:
    """尽量将存储路径转为相对 workspace_data 的 POSIX 路径。"""
    if not raw_path:
        return ""
    try:
        resolved = Path(raw_path).resolve()
        data_root = get_data_dir().resolve()
        if resolved.is_relative_to(data_root):
            return resolved.relative_to(data_root).as_posix()
    except (OSError, ValueError):
        pass
    return raw_path.replace("\\", "/")


def _backfill_textbook_fts_to_kb(conn: sqlite3.Connection) -> None:
    """将存量 textbook_fts 幂等同步至 kb_documents 与 global_kb_fts，保留原表不删行。"""
    rows = conn.execute(
        """SELECT f.course_slug, f.textbook_id, f.chapter_index, f.chapter_title,
                  f.page_range, f.content, f.search_tokens,
                  tc.md_path, tc.matched_syllabus_chapter_id
           FROM textbook_fts f
           LEFT JOIN textbook_chapters tc
             ON tc.textbook_id = CAST(f.textbook_id AS INTEGER)
            AND tc.chapter_index = CAST(f.chapter_index AS INTEGER)
           WHERE EXISTS (SELECT 1 FROM courses c WHERE c.slug = f.course_slug)"""
    ).fetchall()
    for row in rows:
        doc_id = f"textbook:{row['textbook_id']}:ch{row['chapter_index']}:{row['page_range']}"
        rel_path = _normalize_rel_path(row["md_path"] or "")
        chapter_id = row["matched_syllabus_chapter_id"]
        meta_json = json.dumps(
            {
                "textbook_id": int(row["textbook_id"]),
                "chapter_index": int(row["chapter_index"]),
                "page_range": row["page_range"] or "",
            },
            ensure_ascii=False,
        )
        conn.execute(
            """INSERT INTO kb_documents(
                   doc_id, course_slug, kind, ref_id, title, rel_path, sha256,
                   media_type, chapter_id, trust_level, anchor, content_text,
                   search_tokens, metadata_json, is_deleted
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)
               ON CONFLICT(doc_id) DO UPDATE SET
                   title=excluded.title,
                   rel_path=excluded.rel_path,
                   chapter_id=excluded.chapter_id,
                   anchor=excluded.anchor,
                   content_text=excluded.content_text,
                   search_tokens=excluded.search_tokens,
                   metadata_json=excluded.metadata_json,
                   updated_at=CURRENT_TIMESTAMP""",
            (
                doc_id,
                row["course_slug"],
                "textbook_page",
                str(row["textbook_id"]),
                row["chapter_title"] or "",
                rel_path,
                "",
                "text/markdown",
                chapter_id,
                "textbook",
                row["page_range"] or "",
                row["content"] or "",
                row["search_tokens"] or "",
                meta_json,
            ),
        )
        conn.execute("DELETE FROM global_kb_fts WHERE doc_id = ?", (doc_id,))
        conn.execute(
            """INSERT INTO global_kb_fts(
                   doc_id, course_slug, kind, ref_id, chapter_id, title, content, search_tokens
               ) VALUES (?,?,?,?,?,?,?,?)""",
            (
                doc_id,
                row["course_slug"],
                "textbook_page",
                str(row["textbook_id"]),
                "" if chapter_id is None else str(chapter_id),
                row["chapter_title"] or "",
                row["content"] or "",
                row["search_tokens"] or "",
            ),
        )


def _apply_step(conn: sqlite3.Connection, target_version: int, script: str, post_fn=None) -> None:
    """使用 executescript 前自动收尾并推进 PRAGMA user_version。"""
    conn.executescript("BEGIN IMMEDIATE;\n" + script)
    if post_fn is not None:
        post_fn(conn)
    conn.execute(f"PRAGMA user_version = {int(target_version)}")
    conn.commit()


def rebuild_table_safely(
    conn: sqlite3.Connection,
    table_name: str,
    new_table_sql: str,
    copy_sql: str,
    post_sqls: Iterable[str] = (),
) -> None:
    """按 SQLite 官方 12 步流程安全重建表并校验外键完整性。

    new_table_sql 需创建目标临时表（如 __rebuild_{table_name}），copy_sql 负责迁移数据；
    迁移完成后会自动执行 RENAME、重建索引触发器并校验 PRAGMA foreign_key_check 为空。
    """
    if conn.in_transaction:
        conn.commit()
    temp_name = f"__rebuild_{table_name}"
    fk_prev = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(new_table_sql)
        conn.execute(copy_sql)
        conn.execute(f"DROP TABLE {table_name}")
        conn.execute(f"ALTER TABLE {temp_name} RENAME TO {table_name}")
        for sql in post_sqls:
            if sql.strip():
                conn.execute(sql)
        # SQLite 官方 12 步流程要求在 COMMIT 之前校验外键完整性，失败时可完整回滚。
        fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise sqlite3.IntegrityError(f"重建表 {table_name} 后存在外键违例：{len(fk_violations)} 条")
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        if fk_prev:
            conn.execute("PRAGMA foreign_keys = ON")


def _apply_v6_course_columns(conn: sqlite3.Connection) -> None:
    """为既有 courses 表幂等补齐课型、学期与结课归档字段。"""
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(courses)")}
    for name, definition in _V6_COURSE_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE courses ADD COLUMN {name} {definition}")
    conn.execute("PRAGMA user_version = 6")
    conn.commit()


def _apply_v9_quiz_stars(conn: sqlite3.Connection) -> None:
    """在同一事务中为既有题卡补齐收藏字段并推进版本。"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(quiz_questions)")}
        if "is_starred" not in columns:
            conn.execute("ALTER TABLE quiz_questions ADD COLUMN is_starred INTEGER NOT NULL DEFAULT 0")
        conn.execute("PRAGMA user_version = 9")


def init_db(db_path: Path | None = None) -> Path:
    """按 PRAGMA user_version 账本幂等初始化或升级数据库，拒绝跨版本降级。"""
    path = assert_safe_write_path(db_path or get_db_path())
    with closing(get_connection(path)) as conn:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version > CURRENT_SCHEMA_VERSION:
            raise RuntimeError(
                f"数据库版本 v{version} 高于当前程序支持版本 v{CURRENT_SCHEMA_VERSION}，拒绝降级启动"
            )
        # 保留对既有 v2 表的幂等增量列修补与 fsrs_states 回填能力。
        _apply_v2_baseline(conn, set_version=(version < 2))
        if version < 2:
            version = 2
        if version < 3:
            _apply_step(conn, 3, _V3_JOBS_SCHEMA)
            version = 3
        if version < 4:
            _apply_step(conn, 4, _V4_KB_SCHEMA, _backfill_textbook_fts_to_kb)
            version = 4
        if version < 5:
            _apply_step(conn, 5, _V5_INBOX_SCHEMA)
            version = 5
        if version < 6:
            _apply_v6_course_columns(conn)
            version = 6
        if version < 7:
            _apply_step(conn, 7, _V7_RADAR_SCHEMA)
            version = 7
        if version < 8:
            _apply_step(conn, 8, _V8_TRIPLE_HIT_MOCK_SCHEMA)
            version = 8
        if version < 9:
            _apply_v9_quiz_stars(conn)
        if version < 10:
            _apply_step(conn, 10, _V10_DIRECTIVES_SCHEMA)
        if version < 11:
            _apply_step(conn, 11, _V11_AGENT_DRAFTS_SCHEMA)
    return path


class CourseArchivedError(Exception):
    """课程处于结课归档状态时拒绝内容写入操作。"""


def ensure_course_mutable(conn: sqlite3.Connection, slug: str) -> sqlite3.Row:
    """确认课程存在且未处于归档锁定态，否则分别抛出 KeyError 或 CourseArchivedError。"""
    row = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if row is None:
        raise KeyError("课程不存在")
    if int(row["is_archived"] or 0):
        raise CourseArchivedError("课程已归档，请先取消归档后再修改")
    return row


__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "CourseArchivedError",
    "ensure_course_mutable",
    "get_connection",
    "init_db",
    "rebuild_table_safely",
]

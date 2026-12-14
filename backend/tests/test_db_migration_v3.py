"""SQLite PRAGMA user_version 安全迁库、12 步表重建、滚动备份与 .esw.zip 还原回归测试。"""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.database import CURRENT_SCHEMA_VERSION, get_connection, init_db, rebuild_table_safely
from backend.app.main import create_app
from backend.app.services.backup_service import create_rolling_db_backup, export_esw_backup
from backend.app.services.quiz_service import list_starred_ids, set_question_star

IMMUTABLE_PRE_V3_DB = config.PROJECT_ROOT / "workspace_data" / "backups" / "workbench.pre-v3-immutable.db"


def _snapshot_table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """统计所有非内部与非 FTS 影子分片的真实业务表行数。"""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    counts: dict[str, int] = {}
    for row in rows:
        name = row[0]
        if name.endswith(("_data", "_idx", "_docsize", "_config", "_content")):
            continue
        counts[name] = int(conn.execute(f"SELECT COUNT(*) FROM [{name}]").fetchone()[0])
    return counts


def _build_synthetic_v2_db(target_db: Path) -> None:
    """在未提供真实快照库时构造含外键、homework_set_id 与 textbook_fts 的 v2 库。"""
    target_db.parent.mkdir(parents=True, exist_ok=True)
    init_db(target_db)
    with closing(get_connection(target_db)) as conn, conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES ('demo', '概率论')")
        conn.execute("INSERT INTO chapters(id, course_slug, chapter_code, title) VALUES (10, 'demo', 'Ch1', '随机变量')")
        conn.execute("INSERT INTO homework_sets(id, course_slug, title) VALUES (5, 'demo', '第一次作业')")
        conn.execute(
            """INSERT INTO quiz_questions(id, course_slug, chapter_id, question_type, stem, answer_json, homework_set_id, is_teacher_priority)
               VALUES (101, 'demo', 10, 'single', '方差性质题', '"A"', 5, 1)"""
        )
        conn.execute(
            """INSERT INTO fsrs_states(question_id, due_at)
               VALUES (101, '2026-12-03T00:00:00+08:00')"""
        )
        conn.execute(
            "INSERT INTO course_textbooks(id, course_slug, title) VALUES (7, 'demo', '概率论教材')"
        )
        conn.execute(
            """INSERT INTO textbook_chapters(id, textbook_id, course_slug, chapter_index, title, matched_syllabus_chapter_id, md_path)
               VALUES (20, 7, 'demo', 1, '随机变量', 10, 'courses/demo/ch1.md')"""
        )
        conn.execute(
            """INSERT INTO textbook_fts(course_slug, textbook_id, chapter_index, chapter_title, page_range, content, search_tokens)
               VALUES ('demo', '7', '1', '随机变量', '1-10', '方差与期望', '方差 期望')"""
        )
        # 模拟老库尚未设置 user_version 且不存在 v3+ 新增表（真实 v2 状态）。
        conn.execute("DROP TABLE IF EXISTS global_kb_fts")
        conn.execute("DROP TABLE IF EXISTS kb_documents")
        conn.execute("DROP TABLE IF EXISTS background_jobs")
        conn.execute("DROP TABLE IF EXISTS course_bindings")
        conn.execute("DROP TABLE IF EXISTS inbox_items")
        conn.execute("PRAGMA user_version = 0")


def test_real_snapshot_migration_zero_data_loss(tmp_path, monkeypatch):
    """基于真实预升级库快照（或等构 v2 库）执行两次 init_db，断言零丢行、外键完整且版本步进幂等。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    db_path = data_dir / "workbench.db"

    if IMMUTABLE_PRE_V3_DB.is_file():
        shutil.copyfile(IMMUTABLE_PRE_V3_DB, db_path)
    else:
        _build_synthetic_v2_db(db_path)

    with closing(sqlite3.connect(db_path)) as pre_conn:
        pre_counts = _snapshot_table_counts(pre_conn)
        pre_hw_non_null = int(
            pre_conn.execute("SELECT COUNT(*) FROM quiz_questions WHERE homework_set_id IS NOT NULL").fetchone()[0]
        )
        pre_fts_count = int(pre_conn.execute("SELECT COUNT(*) FROM textbook_fts").fetchone()[0])

    # 连续两次初始化必须完全幂等。
    init_db(db_path)
    init_db(db_path)

    with closing(get_connection(db_path)) as post_conn:
        assert int(post_conn.execute("PRAGMA user_version").fetchone()[0]) == CURRENT_SCHEMA_VERSION
        assert post_conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert str(post_conn.execute("PRAGMA integrity_check").fetchone()[0]).lower() == "ok"

        post_counts = _snapshot_table_counts(post_conn)
        for table_name, pre_count in pre_counts.items():
            assert post_counts[table_name] == pre_count, f"表 {table_name} 迁移前后行数不一致"

        post_hw_non_null = int(
            post_conn.execute("SELECT COUNT(*) FROM quiz_questions WHERE homework_set_id IS NOT NULL").fetchone()[0]
        )
        assert post_hw_non_null == pre_hw_non_null

        # 新建的 v3/v4/v5 表就位且 textbook_fts 已同步至 kb_documents 与 global_kb_fts。
        for expected_table in ("background_jobs", "kb_documents", "global_kb_fts", "course_bindings", "inbox_items"):
            assert expected_table in post_counts

        kb_count = int(
            post_conn.execute("SELECT COUNT(*) FROM kb_documents WHERE kind='textbook_page'").fetchone()[0]
        )
        fts_count = int(
            post_conn.execute("SELECT COUNT(*) FROM global_kb_fts WHERE kind='textbook_page'").fetchone()[0]
        )
        assert kb_count == pre_fts_count
        assert fts_count == pre_fts_count

        # 模拟未来高版本数据库，init_db 必须拒绝降级启动。
        post_conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION + 2}")
        post_conn.commit()
    with pytest.raises(RuntimeError, match="拒绝降级"):
        init_db(db_path)


def test_v8_to_v9_preserves_quiz_rows_and_persisted_stars(conn, tmp_path):
    """模拟原始 v8 的题表列，验证版本升级默认未收藏且重启保留星标。"""
    path = tmp_path / "data" / "workbench.db"
    with conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES ('demo', '概率论')")
        conn.execute("ALTER TABLE quiz_questions DROP COLUMN is_starred")
        conn.execute(
            "INSERT INTO quiz_questions(id, course_slug, question_type, stem, answer_json) VALUES (101, 'demo', 'short', '期望', ?)",
            ('"期望可加"',),
        )
        conn.execute("PRAGMA user_version = 8")
    init_db(path)
    with closing(get_connection(path)) as migrated:
        assert tuple(migrated.execute("SELECT id, stem, is_starred FROM quiz_questions").fetchone()) == (101, "期望", 0)
        set_question_star(migrated, 101, True)

    init_db(path)
    with closing(get_connection(path)) as reopened:
        assert reopened.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
        assert list_starred_ids(reopened) == [101]
        assert reopened.execute("PRAGMA foreign_key_check").fetchall() == []


def test_rolling_backup_keeps_latest_five_and_preserves_immutable(tmp_path, monkeypatch):
    """连续触发 8 次滚动热备仅保留最新 5 份，且不误删顶层不可变备份文件。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    db_path = init_db()
    immutable_marker = data_dir / "backups" / "workbench.pre-v3-immutable.db"
    immutable_marker.parent.mkdir(parents=True, exist_ok=True)
    immutable_marker.write_bytes(b"immutable-sentinel")

    created = [create_rolling_db_backup(db_path, keep=5) for _ in range(8)]
    assert all(path is not None for path in created)
    assert all(path.is_file() for path in created[-5:])
    assert not any(path.exists() for path in created[:-5])

    auto_files = sorted((data_dir / "backups" / "auto").glob("workbench_*.db"))
    assert len(auto_files) == 5
    assert [p.name for p in auto_files] == [p.name for p in created[-5:]]
    assert immutable_marker.read_bytes() == b"immutable-sentinel"


def test_esw_zip_export_excludes_caches_and_restores_roundtrip(tmp_path, monkeypatch):
    """验证 .esw.zip 导出排除 .preview_cache 与密钥配置，并通过 REST API 完整还原数据。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)

    # 准备干扰缓存与密钥配置，必须被排除在导出包外。
    (data_dir / "courses" / "math" / ".preview_cache").mkdir(parents=True)
    (data_dir / "courses" / "math" / ".preview_cache" / "thumb.png").write_bytes(b"cache")
    (data_dir / "courses" / "math" / "notes.md").write_text("高数笔记", encoding="utf-8")
    (data_dir / "settings.json").write_text('{"api_key": "sk-secret-do-not-export"}', encoding="utf-8")

    with TestClient(create_app()) as client:
        with closing(get_connection()) as conn, conn:
            conn.execute("INSERT INTO courses(slug, name) VALUES ('math', '高等数学')")

        exported = client.post("/api/backup/export")
        assert exported.status_code == 200
        payload = exported.json()
        assert payload["filename"].endswith(".esw.zip")

        archive_res = client.get(payload["download_url"])
        assert archive_res.status_code == 200
        zip_path = tmp_path / "downloaded.esw.zip"
        zip_path.write_bytes(archive_res.content)

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = set(zf.namelist())
            assert "workbench.db" in names
            assert "backup_meta.json" in names
            assert "courses/math/notes.md" in names
            assert not any(".preview_cache" in name for name in names)
            assert "settings.json" not in names

        # 破坏当前库数据与本地笔记后执行还原。
        with closing(get_connection()) as conn, conn:
            conn.execute("DELETE FROM courses WHERE slug='math'")
        (data_dir / "courses" / "math" / "notes.md").write_text("已被覆盖", encoding="utf-8")

        with zip_path.open("rb") as stream:
            restored = client.post("/api/backup/restore", files={"file": (zip_path.name, stream, "application/zip")})
        assert restored.status_code == 200
        assert restored.json()["restored"] is True

        with closing(get_connection()) as conn:
            row = conn.execute("SELECT name FROM courses WHERE slug='math'").fetchone()
            assert row is not None and row["name"] == "高等数学"
        assert (data_dir / "courses" / "math" / "notes.md").read_text(encoding="utf-8") == "高数笔记"


def test_esw_restore_rejects_future_schema_version(tmp_path, monkeypatch):
    """备份库 PRAGMA user_version 高于当前程序版本时必须返回 400 并保留现库完整。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)

    with TestClient(create_app()) as client:
        with closing(get_connection()) as conn, conn:
            conn.execute("INSERT INTO courses(slug, name) VALUES ('keep', '保留课程')")

        future_db = tmp_path / "future.db"
        with closing(sqlite3.connect(future_db)) as conn:
            conn.execute("CREATE TABLE dummy (id INTEGER PRIMARY KEY)")
            conn.execute(f"PRAGMA user_version = {CURRENT_SCHEMA_VERSION + 10}")
            conn.commit()

        bad_zip = tmp_path / "future.esw.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.write(future_db, "workbench.db")

        with bad_zip.open("rb") as stream:
            resp = client.post("/api/backup/restore", files={"file": ("future.esw.zip", stream, "application/zip")})
        assert resp.status_code == 400
        assert "高于当前程序" in resp.json()["detail"]

        # 确认现库未受损。
        with closing(get_connection()) as conn:
            assert conn.execute("SELECT name FROM courses WHERE slug='keep'").fetchone()["name"] == "保留课程"


def test_rebuild_table_safely_preserves_rows_and_foreign_keys(conn):
    """验证 12 步安全表重建原语在保留外键引用的前提下不丢数据且 foreign_key_check 为空。"""
    with conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES ('phys', '大学物理')")
        conn.execute("INSERT INTO chapters(id, course_slug, chapter_code, title) VALUES (1, 'phys', 'Ch1', '力学')")
        conn.execute(
            "INSERT INTO quiz_questions(id, course_slug, chapter_id, question_type, stem, answer_json) VALUES (10, 'phys', 1, 'short', '牛顿第二定律', '\"F=ma\"')"
        )

    rebuild_table_safely(
        conn,
        "quiz_questions",
        """CREATE TABLE __rebuild_quiz_questions (
            id INTEGER PRIMARY KEY,
            course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
            chapter_id INTEGER REFERENCES chapters(id) ON DELETE SET NULL,
            question_type TEXT NOT NULL,
            stem TEXT NOT NULL,
            options_json TEXT NOT NULL DEFAULT '[]',
            answer_json TEXT NOT NULL,
            explanation TEXT NOT NULL DEFAULT '',
            source_file TEXT NOT NULL DEFAULT '',
            section_label TEXT NOT NULL DEFAULT '',
            source_origin TEXT NOT NULL DEFAULT 'custom',
            external_qid TEXT NOT NULL DEFAULT '',
            homework_set_id INTEGER REFERENCES homework_sets(id) ON DELETE SET NULL,
            is_teacher_priority INTEGER NOT NULL DEFAULT 0,
            figure_urls_json TEXT NOT NULL DEFAULT '[]'
        )""",
        """INSERT INTO __rebuild_quiz_questions(
               id, course_slug, chapter_id, question_type, stem, options_json, answer_json,
               explanation, source_file, section_label, source_origin, external_qid,
               homework_set_id, is_teacher_priority, figure_urls_json
           )
           SELECT id, course_slug, chapter_id, question_type, stem, options_json, answer_json,
                  explanation, source_file, section_label, source_origin, external_qid,
                  homework_set_id, is_teacher_priority, figure_urls_json
           FROM quiz_questions""",
        post_sqls=(
            "CREATE INDEX IF NOT EXISTS questions_course ON quiz_questions(course_slug, chapter_id)",
            "CREATE INDEX IF NOT EXISTS questions_source ON quiz_questions(course_slug, source_file)",
        ),
    )

    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    row = conn.execute("SELECT stem, chapter_id FROM quiz_questions WHERE id=10").fetchone()
    assert row["stem"] == "牛顿第二定律" and row["chapter_id"] == 1

    # P1-1 回归：若重建后存在外键违例，必须在 COMMIT 前回滚并保留原表完好。
    with conn:
        conn.execute(
            "INSERT INTO quiz_questions(id, course_slug, chapter_id, question_type, stem, answer_json) VALUES (11, 'phys', 1, 'short', '待删章题', '\"ok\"')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        rebuild_table_safely(
            conn,
            "chapters",
            """CREATE TABLE __rebuild_chapters (
                id INTEGER PRIMARY KEY,
                course_slug TEXT NOT NULL REFERENCES courses(slug) ON DELETE CASCADE,
                chapter_code TEXT NOT NULL,
                title TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                syllabus_status TEXT NOT NULL DEFAULT 'core',
                importance INTEGER NOT NULL DEFAULT 3,
                estimated_hours REAL NOT NULL DEFAULT 0,
                mastery_status TEXT NOT NULL DEFAULT 'not_started',
                notes TEXT NOT NULL DEFAULT '',
                exclusion_reason TEXT NOT NULL DEFAULT '',
                key_points_json TEXT NOT NULL DEFAULT '[]',
                question_patterns_json TEXT NOT NULL DEFAULT '[]',
                deep_prerequisites_json TEXT NOT NULL DEFAULT '[]',
                deep_derivations_json TEXT NOT NULL DEFAULT '[]',
                deep_extensions_json TEXT NOT NULL DEFAULT '[]',
                UNIQUE(course_slug, chapter_code), UNIQUE(course_slug, id)
            )""",
            "INSERT INTO __rebuild_chapters SELECT * FROM chapters WHERE 0",
        )
    assert conn.execute("SELECT COUNT(*) FROM chapters WHERE id=1").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_esw_restore_blocks_when_background_job_running(tmp_path, monkeypatch):
    """P1-2 回归：存在 RUNNING 后台任务时拒绝在线还原并返回 HTTP 409。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)

    with TestClient(create_app()) as client:
        exported = client.post("/api/backup/export")
        assert exported.status_code == 200
        archive_res = client.get(exported.json()["download_url"])
        zip_path = tmp_path / "snap.esw.zip"
        zip_path.write_bytes(archive_res.content)

        with closing(get_connection()) as conn, conn:
            conn.execute(
                "INSERT INTO background_jobs(id, job_type, status) VALUES ('active-1', 'manifest_import', 'RUNNING')"
            )
        with zip_path.open("rb") as stream:
            res = client.post("/api/backup/restore", files={"file": ("snap.esw.zip", stream, "application/zip")})
        assert res.status_code == 409


@pytest.mark.parametrize("holder", ["database", "restore_lock"])
def test_esw_restore_conflicts_with_other_process(conn, tmp_path, holder):
    """其他进程写入或占用还原锁时返回 409，释放后可再次还原。"""
    conn.close()
    archive, _ = export_esw_backup()
    data = tmp_path / "data"
    code = """
import sqlite3, sys
from pathlib import Path
from contextlib import closing
from backend.app.services.backup_service import _restore_lock
data = Path(sys.argv[1])
if sys.argv[2] == 'database':
    with closing(sqlite3.connect(data / 'workbench.db')) as conn:
        conn.execute('BEGIN IMMEDIATE')
        print('ready', flush=True)
        sys.stdin.read(1)
else:
    with _restore_lock(data):
        print('ready', flush=True)
        sys.stdin.read(1)
"""
    client = TestClient(create_app())
    upload = {"file": (archive.name, archive.read_bytes())}
    with subprocess.Popen([sys.executable, "-c", code, str(data), holder], text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            # Windows WAL 活跃连接会对 -shm 字节区施加强制锁，比对主库与 WAL 文件内容即可验证未写入。
            before = {p.name: p.read_bytes() for p in data.glob("workbench.db*") if not p.name.endswith("-shm")}
            blocked = client.post("/api/backup/restore", files=upload)
            assert blocked.status_code == 409
            assert "其他进程或后台任务" in blocked.json()["detail"]
            assert {p.name: p.read_bytes() for p in data.glob("workbench.db*") if not p.name.endswith("-shm")} == before
        finally:
            child.stdin.close()
            child.wait(timeout=10)
    restored = client.post("/api/backup/restore", files=upload)
    assert restored.status_code == 200, restored.text

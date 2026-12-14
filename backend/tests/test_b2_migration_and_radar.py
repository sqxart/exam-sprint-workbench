"""B-2 阶段 Batch 1 回归测试：v5->v8 安全迁库、多课型归档防误改、水课红线雷达与 .ics 导出。"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import config
from backend.app.database import CURRENT_SCHEMA_VERSION, get_connection, init_db
from backend.app.main import create_app


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """统计除 SQLite 系统表与 FTS 影子分片外的业务表行数。"""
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


def test_v5_to_v8_migration_zero_data_loss(tmp_path, monkeypatch):
    """在 v5 快照副本上升级至 v8，断言既有表行数、homework_set_id 与 kb_documents 无损。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    db_path = data_dir / "workbench.db"

    real_db = config.PROJECT_ROOT / "workspace_data" / "workbench.db"
    if real_db.is_file():
        with closing(sqlite3.connect(f"file:{real_db}?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(db_path)) as dst:
                src.backup(dst)
    else:
        init_db(db_path)

    with closing(sqlite3.connect(db_path)) as pre_conn:
        pre_counts = _table_counts(pre_conn)
        pre_hw_non_null = int(
            pre_conn.execute("SELECT COUNT(*) FROM quiz_questions WHERE homework_set_id IS NOT NULL").fetchone()[0]
        )
        pre_kb_total = int(pre_conn.execute("SELECT COUNT(*) FROM kb_documents").fetchone()[0])

    init_db(db_path)
    init_db(db_path)

    with closing(get_connection(db_path)) as post_conn:
        assert int(post_conn.execute("PRAGMA user_version").fetchone()[0]) == CURRENT_SCHEMA_VERSION
        assert CURRENT_SCHEMA_VERSION >= 8
        assert post_conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert str(post_conn.execute("PRAGMA integrity_check").fetchone()[0]).lower() == "ok"

        post_counts = _table_counts(post_conn)
        for table_name, pre_count in pre_counts.items():
            assert post_counts[table_name] == pre_count, f"表 {table_name} 迁移前后行数变化"

        post_hw_non_null = int(
            post_conn.execute("SELECT COUNT(*) FROM quiz_questions WHERE homework_set_id IS NOT NULL").fetchone()[0]
        )
        assert post_hw_non_null == pre_hw_non_null
        assert int(post_conn.execute("SELECT COUNT(*) FROM kb_documents").fetchone()[0]) == pre_kb_total

        for new_table in (
            "course_redlines",
            "course_deadlines",
            "triple_hit_clusters",
            "triple_hit_members",
            "mock_exam_sessions",
        ):
            assert new_table in post_counts

        course_cols = {r["name"] for r in post_conn.execute("PRAGMA table_info(courses)")}
        assert {"course_type", "semester", "is_archived"} <= course_cols


def test_course_types_semester_filter_and_archive_guard(tmp_path, monkeypatch):
    """验证课型/学期建档筛选及归档态对修改操作的 409 拦截和取消归档恢复。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))

    with TestClient(create_app()) as client:
        r1 = client.post(
            "/api/courses",
            json={
                "slug": "water-art",
                "name": "当代艺术鉴赏",
                "course_type": "report_non_exam",
                "semester": "2026-2027-1",
                "grading": "平时考勤点名占30%，期末论文不少于3000字，知网查重率不超过15%。",
            },
        )
        assert r1.status_code == 201, r1.text
        assert r1.json()["course_type"] == "report_non_exam"
        assert r1.json()["semester"] == "2026-2027-1"
        assert r1.json()["is_archived"] is False

        r2 = client.post(
            "/api/courses",
            json={
                "slug": "deep-algo",
                "name": "算法设计与分析",
                "course_type": "deep_study",
                "semester": "2026-2027-1",
                "is_archived": True,
            },
        )
        assert r2.status_code == 201
        assert r2.json()["is_archived"] is True

        # 筛选未归档与课型
        active_list = client.get("/api/courses", params={"include_archived": "false"}).json()
        slugs_active = {item["slug"] for item in active_list}
        assert "water-art" in slugs_active
        assert "deep-algo" not in slugs_active

        report_list = client.get(
            "/api/courses", params={"course_type": "report_non_exam", "semester": "2026-2027-1"}
        ).json()
        assert [item["slug"] for item in report_list] == ["water-art"]

        # 已归档课程防误改：尝试改名、新增红线及各模块写接口必须一律被 409 拒绝
        blocked_patch = client.patch("/api/courses/deep-algo", json={"name": "强行改名"})
        assert blocked_patch.status_code == 409

        blocked_redline = client.post(
            "/api/courses/deep-algo/redlines",
            json={"category": "assessment", "title": "归档测试红线"},
        )
        assert blocked_redline.status_code == 409

        assert client.put("/api/courses/deep-algo/sprint-speed", json={"speed": 1.5}).status_code == 409
        assert client.get("/api/courses/deep-algo/study-view", params={"regenerate": "true"}).status_code == 409
        assert (
            client.post(
                "/api/courses/deep-algo/quiz/questions",
                json={"question_type": "short", "stem": "归档禁止建题", "answer": "禁止"},
            ).status_code
            == 409
        )
        assert (
            client.put(
                "/api/courses/deep-algo/bindings",
                json={"provider": "chaoxing", "external_course_id": "999"},
            ).status_code
            == 409
        )
        assert (
            client.post("/api/courses/deep-algo/context-pack", json={"mode": "sprint"}).status_code == 409
        )

        # 显式取消归档后恢复可写
        unarchive = client.patch("/api/courses/deep-algo", json={"is_archived": False})
        assert unarchive.status_code == 200
        assert unarchive.json()["is_archived"] is False

        allowed_redline = client.post(
            "/api/courses/deep-algo/redlines",
            json={"category": "assessment", "title": "解封后新增红线"},
        )
        assert allowed_redline.status_code == 201


def test_radar_extraction_no_year_guess_and_ics_export(tmp_path, monkeypatch):
    """验证水课红线抽取、无年份日期不乱猜、全局时间轴过滤归档课及 .ics UID 规范。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))

    with TestClient(create_app()) as client:
        assert (
            client.post(
                "/api/courses",
                json={
                    "slug": "ethics-seminar",
                    "name": "工程伦理研讨",
                    "course_type": "report_non_exam",
                    "semester": "2026-2027-1",
                    "exam_date": "2026-12-28",
                    "grading": "点名三次缺勤取消资格；期末课程论文不少于3500字，使用学院统一模板，重复率不超过20%。",
                },
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/courses",
                json={
                    "slug": "archived-history",
                    "name": "已归档历史课",
                    "exam_date": "2026-12-30",
                    "is_archived": True,
                },
            ).status_code
            == 201
        )

        # 写入真实场景风格的收件箱通知与作业：含精确时间通知 + 无年份日期通知 + 倒计时提醒
        with closing(get_connection()) as conn, conn:
            conn.execute(
                """INSERT INTO inbox_items(
                       course_slug, item_id, kind, title, body_markdown, assignment_json
                   ) VALUES (?,?,?,?,?,?)""",
                (
                    "ethics-seminar",
                    "chaoxing:notice:report-ddl",
                    "notice",
                    "关于期末调研报告提交的补充通知",
                    "请于结束时间：2026-12-20 23:00前提交PDF，逾期扣分。",
                    "{}",
                ),
            )
            conn.execute(
                """INSERT INTO inbox_items(
                       course_slug, item_id, kind, title, body_markdown, assignment_json
                   ) VALUES (?,?,?,?,?,?)""",
                (
                    "ethics-seminar",
                    "chaoxing:notice:no-year",
                    "notice",
                    "小组汇报展示通知",
                    "各组请于12月15日前提交展示PPT，不要迟交。",
                    "{}",
                ),
            )
            conn.execute(
                """INSERT INTO inbox_items(
                       course_slug, item_id, kind, title, body_markdown, assignment_json
                   ) VALUES (?,?,?,?,?,?)""",
                (
                    "ethics-seminar",
                    "chaoxing:assignment:hw1",
                    "assignment",
                    "伦理案例分析",
                    "未提交",
                    json.dumps({"status": "unsubmitted", "deadline_countdown_raw": "还有48小时结束"}),
                ),
            )
            # 归档课程的 DDL 不应出现在全局时间轴和 .ics 导出中
            conn.execute(
                """INSERT INTO course_deadlines(
                       course_slug, item_id, kind, title, deadline_at, is_manual, is_completed
                   ) VALUES ('archived-history', 'archived-item-1', 'exam', '不应导出的考试', '2026-12-30', 1, 0)"""
            )

        radar = client.post("/api/courses/ethics-seminar/radar/refresh")
        assert radar.status_code == 200, radar.text
        body = radar.json()

        categories = {item["category"] for item in body["redlines"]}
        assert {"attendance", "format_limit", "deadline_rule"} <= categories

        dl_by_id = {item["item_id"]: item for item in body["deadlines"]}
        assert dl_by_id["notice:chaoxing:notice:report-ddl"]["deadline_at"] == "2026-12-20T23:00:00+08:00"
        assert dl_by_id["notice:chaoxing:notice:report-ddl"]["year_inferred"] is False

        # 无年份日期严禁乱猜，deadline_at 必须为空且保留 approx_label
        no_year = dl_by_id["notice:chaoxing:notice:no-year"]
        assert no_year["deadline_at"] == ""
        assert "12月15日" in no_year["approx_label"]
        assert no_year["approx"] is True
        assert no_year["year_inferred"] is False

        # 手工补录并勾选完成
        manual_dl = client.post(
            "/api/courses/ethics-seminar/deadlines",
            json={"kind": "report", "title": "补充互评截止", "deadline_at": "2026-12-22"},
        )
        assert manual_dl.status_code == 201
        manual_id = manual_dl.json()["id"]
        manual_item_id = manual_dl.json()["item_id"]

        # 全局时间轴聚合未归档课程并过滤已归档课程
        timeline = client.get("/api/timeline").json()
        tl_item_ids = {item["item_id"] for item in timeline["items"]}
        assert "exam:ethics-seminar" in tl_item_ids
        assert "notice:chaoxing:notice:report-ddl" in tl_item_ids
        assert manual_item_id in tl_item_ids
        assert "archived-item-1" not in tl_item_ids

        # 导出 .ics 校验 RFC 5545 与 UID 规则
        ics_resp = client.get("/api/timeline/export.ics")
        assert ics_resp.status_code == 200
        assert "text/calendar" in ics_resp.headers["content-type"]
        ics_text = ics_resp.content.decode("utf-8")
        assert "\r\n" in ics_text
        assert "BEGIN:VCALENDAR\r\n" in ics_text
        assert "UID:exam:ethics-seminar@coursekit\r\n" in ics_text
        assert "UID:notice:chaoxing:notice:report-ddl@coursekit\r\n" in ics_text
        assert f"UID:{manual_item_id}@coursekit\r\n" in ics_text
        assert "archived-item-1" not in ics_text

        # 勾选完成该手工 DDL 后，默认时间轴与 .ics 不再包含已办项
        done_resp = client.patch(
            f"/api/courses/ethics-seminar/deadlines/{manual_id}",
            json={"is_completed": True},
        )
        assert done_resp.status_code == 200
        assert done_resp.json()["is_completed"] is True
        ics_after = client.get("/api/timeline/export.ics").content.decode("utf-8")
        assert manual_item_id not in ics_after

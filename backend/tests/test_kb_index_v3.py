"""统一逻辑资产真源 kb_documents、global_kb_fts 中文二字词与 coursehub reindex 回归测试。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from backend.app import config
from backend.app.main import create_app
from backend.app.models.schemas import OfflineProfilePatchRequest, TextbookLockRequest
from backend.app.search import kb_index
from backend.app.services import textbook_service as kb
from backend.app.services.ingestion import apply_offline_profile_patch

CLI_SCHEMA_PATH = config.PROJECT_ROOT / "contracts" / "schemas" / "cli-envelope.schema.json"


def _validate_cli_envelope(payload: dict) -> None:
    """用契约 cli-envelope.schema.json 校验 CLI 输出信封。"""
    schema = json.loads(CLI_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


def test_global_kb_fts_matches_two_char_chinese_and_reindex_is_consistent(conn, tmp_path, monkeypatch):
    """验证“极限”“方差”两字中文词在 global_kb_fts 必命中，且 coursehub reindex 重建后命中集一致。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))

    with conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES ('prob', '概率论')")
    apply_offline_profile_patch(
        conn,
        "prob",
        OfflineProfilePatchRequest(
            chapters=[dict(chapter_code="Ch1", title="极限与方差", sort_order=1)]
        ),
    )

    with conn:
        book = kb.lock_textbook_edition(
            conn,
            "prob",
            TextbookLockRequest(
                title="概率讲义",
                official_toc=[dict(chapter_code="Ch1", title="极限与方差", page_start=1)],
            ),
        )
    md_path = tmp_path / "lecture.md"
    md_path.write_text("# 第一章 极限与方差\n中心极限定理描述了随机变量之和的极限分布与方差收敛性。\n", encoding="utf-8")
    kb.ingest_textbook_file(conn, "prob", md_path, book.id, allow_small_chunks=True)

    with conn:
        kb_index.upsert(
            conn,
            kb_index.KBDocument(
                doc_id="custom:prob:note1",
                course_slug="prob",
                kind="course_note",
                ref_id="note1",
                title="考前速记：极限与方差公式",
                rel_path="courses/prob/note1.md",
                chapter_id=None,
                trust_level="teacher_official",
                anchor="第1讲",
                content_text="切比雪夫不等式刻画了随机变量偏离期望与方差的概率上界，极限分布常用正态逼近。",
            ),
        )

    before_limit = [hit["doc_id"] for hit in kb_index.search(conn, "prob", "极限")]
    before_var = [hit["doc_id"] for hit in kb_index.search(conn, "prob", "方差")]
    assert len(before_limit) >= 2
    assert len(before_var) >= 2
    assert "custom:prob:note1" in before_limit
    assert "custom:prob:note1" in before_var

    # 模拟 global_kb_fts 索引丢失后，通过真实 coursehub reindex --json 子进程重建。
    with conn:
        conn.execute("DELETE FROM global_kb_fts")
    assert kb_index.search(conn, "prob", "极限") == []

    env = {"WORKBENCH_DATA_DIR": str(data_dir)}
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "backend.app.cli", "reindex", "--course", "prob", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**dict(__import__("os").environ), **env},
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    envelope = json.loads(proc.stdout)
    _validate_cli_envelope(envelope)
    assert envelope["status"] == "ok"
    assert envelope["data"]["reindexed_count"] >= 2

    after_limit = [hit["doc_id"] for hit in kb_index.search(conn, "prob", "极限")]
    after_var = [hit["doc_id"] for hit in kb_index.search(conn, "prob", "方差")]
    assert set(after_limit) == set(before_limit)
    assert set(after_var) == set(before_var)


def test_global_kb_search_rest_endpoint(tmp_path, monkeypatch):
    """验证 /api/courses/{slug}/kb/search REST 接口对两字中文词检索有效。"""
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    with TestClient(create_app()) as client:
        with __import__("contextlib").closing(__import__("backend.app.database", fromlist=["get_connection"]).get_connection()) as conn, conn:
            conn.execute("INSERT INTO courses(slug, name) VALUES ('calc', '高等数学')")
            kb_index.upsert(
                conn,
                kb_index.KBDocument(
                    doc_id="note:calc:1",
                    course_slug="calc",
                    kind="inbox_notice",
                    ref_id="n1",
                    title="期中复习范围",
                    content_text="重点掌握数列极限与函数极限的计算方法。",
                ),
            )
        res = client.get("/api/courses/calc/kb/search", params={"q": "极限"})
        assert res.status_code == 200
        hits = res.json()
        assert len(hits) == 1 and hits[0]["doc_id"] == "note:calc:1"

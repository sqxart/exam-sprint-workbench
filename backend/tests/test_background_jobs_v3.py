"""SQLite WAL 单 Worker 后台任务队列、INTERRUPTED 重启续跑、SSE 流与重型接口异步化测试。"""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import config
from backend.app.database import get_connection, init_db
from backend.app.main import create_app
from backend.app.models.schemas import BiliDeepVerifyResult, BiliVideoMapping, TextbookLockRequest
from backend.app.services import bili_verify, textbook_service

FIXTURE_MANIFEST = config.PROJECT_ROOT / "contracts" / "fixtures" / "valid" / "manifest_chaoxing.json"


def _wait_terminal(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    """轮询等待后台任务进入终态（用于非 SSE 场景断言）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/jobs/{job_id}")
        assert res.status_code == 200
        data = res.json()
        if data["status"] in {"COMPLETED", "FAILED", "INTERRUPTED", "CANCELLED"}:
            return data
        time.sleep(0.05)
    raise TimeoutError(f"任务 {job_id} 未在 {timeout}s 内结束")


def _stage_bundle(bundle_dir: Path) -> None:
    """构造最小可用的 CourseInboxManifest v1.0 目录包。"""
    bundle_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(FIXTURE_MANIFEST.read_text(encoding="utf-8"))
    item0 = manifest["items"][0]
    pdf_bytes = b"%PDF-1.4\n% async job manifest test\n"
    sha0 = hashlib.sha256(pdf_bytes).hexdigest()
    rel0 = f"blobs/{sha0[:2]}/{sha0}.pdf"
    (bundle_dir / rel0).parent.mkdir(parents=True, exist_ok=True)
    (bundle_dir / rel0).write_bytes(pdf_bytes)
    item0["file"].update({"rel_path": rel0, "sha256": sha0, "size_bytes": len(pdf_bytes)})

    item1 = manifest["items"][1]
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    sha1 = hashlib.sha256(png_bytes).hexdigest()
    rel1 = f"blobs/{sha1[:2]}/{sha1}.png"
    (bundle_dir / rel1).parent.mkdir(parents=True, exist_ok=True)
    (bundle_dir / rel1).write_bytes(png_bytes)
    item1["attachments"][0].update({"rel_path": rel1, "sha256": sha1, "size_bytes": len(png_bytes)})

    (bundle_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def test_startup_marks_running_as_interrupted_and_resume_completes(tmp_path, monkeypatch):
    """服务重启时把遗留 RUNNING 标为 INTERRUPTED，随后可通过 /resume 续跑至 COMPLETED。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROJECT_ROOT", config.PROJECT_ROOT)

    bundle = tmp_path / "bundle_resume"
    _stage_bundle(bundle)

    db_path = init_db()
    with closing(get_connection(db_path)) as conn, conn:
        conn.execute(
            """INSERT INTO background_jobs(id, course_slug, job_type, title, status, payload_json)
               VALUES ('stale-job-1', 'probability-a', 'manifest_import', '中断任务', 'RUNNING', ?)""",
            (json.dumps({"bundle_dir": str(bundle)}),),
        )

    with TestClient(create_app()) as client:
        interrupted = client.get("/api/jobs/stale-job-1")
        assert interrupted.status_code == 200
        assert interrupted.json()["status"] == "INTERRUPTED"

        resumed = client.post("/api/jobs/stale-job-1/resume")
        assert resumed.status_code == 200
        assert resumed.json()["status"] == "PENDING"

        done = _wait_terminal(client, "stale-job-1")
        assert done["status"] == "COMPLETED"
        assert done["result"]["created"] == 3


def test_sse_stream_pushes_progress_and_done_events(tmp_path, monkeypatch):
    """SSE /api/jobs/{id}/stream 必须输出 text/event-stream 并推送 progress 与 done 事件。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROJECT_ROOT", config.PROJECT_ROOT)

    bundle = tmp_path / "bundle_sse"
    _stage_bundle(bundle)

    with TestClient(create_app()) as client:
        created = client.post(
            "/api/jobs",
            json={
                "job_type": "manifest_import",
                "course_slug": "probability-a",
                "title": "SSE 导入测试",
                "payload": {"bundle_dir": str(bundle)},
            },
        )
        assert created.status_code == 202
        job_id = created.json()["id"]

        events: list[tuple[str, dict]] = []
        with client.stream("GET", f"/api/jobs/{job_id}/stream") as stream:
            assert stream.status_code == 200
            assert stream.headers["content-type"].startswith("text/event-stream")
            current_event = "message"
            for line in stream.iter_lines():
                if line.startswith("event:"):
                    current_event = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    events.append((current_event, json.loads(line.split(":", 1)[1].strip())))

        event_names = [name for name, _ in events]
        assert "progress" in event_names
        assert event_names[-1] == "done"
        assert events[-1][1]["status"] == "COMPLETED"


def test_async_mode_heavy_endpoints_and_concurrent_enqueue(tmp_path, monkeypatch):
    """验证 4 类重型路由 async_mode=true 返回 202 且多任务顺序抢占无锁冲突。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROJECT_ROOT", config.PROJECT_ROOT)

    bundle = tmp_path / "bundle_async"
    _stage_bundle(bundle)
    md_book = tmp_path / "book.md"
    md_book.write_text("# 第一章 极限\n极限与连续性基础。\n", encoding="utf-8")

    monkeypatch.setattr(
        bili_verify,
        "deep_verify_video",
        lambda conn, slug, bvid, req: BiliDeepVerifyResult(
            bvid=bvid,
            video=BiliVideoMapping(bvid=bvid, title="打桩深验课程", deep_verified=True),
            subtitle_segments=2,
            ocr_segments=1,
            subtopic_gaps=[],
        ),
    )

    with TestClient(create_app()) as client:
        with closing(get_connection()) as conn, conn:
            conn.execute("INSERT INTO courses(slug, name) VALUES ('demo-async', '异步测试课')")
            book = textbook_service.lock_textbook_edition(
                conn,
                "demo-async",
                TextbookLockRequest(title="测试教材", official_toc=[dict(chapter_code="Ch1", title="极限", page_start=1)]),
            )
            conn.execute(
                "INSERT INTO past_exam_papers(id, course_slug, title) VALUES (99, 'demo-async', '2025期末卷')"
            )
            rel_img = "courses/demo-async/past_exams/99/p1.png"
            img = data_dir / rel_img
            img.parent.mkdir(parents=True, exist_ok=True)
            from PIL import Image
            Image.new("RGB", (200, 100), "white").save(img)
            conn.execute(
                """INSERT INTO past_exam_pages(paper_id, page_num, original_image_path, cleaned_image_path, width, height, native_text)
                   VALUES (99, 1, ?, ?, 200, 100, '1. 求数列极限。')""",
                (rel_img, rel_img),
            )

        r1 = client.post("/api/courses/import-manifest?async_mode=true", json={"bundle_dir": str(bundle)})
        r2 = client.post(
            "/api/courses/demo-async/textbook/ingest?async_mode=true",
            json={"file_path": str(md_book), "textbook_id": book.id, "chunk_size": 10},
        )
        r3 = client.post(
            "/api/courses/demo-async/bili/videos/BV1TEST9999/deep-verify?async_mode=true",
            json={"pages": [1]},
        )
        r4 = client.post(
            "/api/courses/demo-async/past-exams/99/extract-questions?async_mode=true",
            json={},
        )
        for resp in (r1, r2, r3, r4):
            assert resp.status_code == 202

        for resp in (r1, r2, r3, r4):
            done = _wait_terminal(client, resp.json()["id"])
            assert done["status"] == "COMPLETED", done

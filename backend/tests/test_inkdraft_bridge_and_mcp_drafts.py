"""CourseHub ↔ InkDraft 跨端直连桥、安全门禁与 MCP 安全草稿隔离审核回归测试。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app.database import CURRENT_SCHEMA_VERSION, get_connection, init_db
from backend.app.main import app
from backend.app.search import kb_index
from backend.app.services import assignment_packet_service, demo_course_service, inkdraft_bridge_service

REPO_ROOT = Path(__file__).resolve().parents[2]


def _seed_course_with_homework(conn: sqlite3.Connection, slug: str = "demo-bridge") -> tuple[int, int]:
    """在隔离临时库中创建课程、章节与含答案的作业批次，返回 (chapter_id, homework_set_id)。"""
    with conn:
        conn.execute(
            "INSERT INTO courses(slug, name, short_name, semester) VALUES (?, ?, ?, ?)",
            (slug, "概率论与数理统计", "概率论", "2026-春"),
        )
        chapter_id = int(
            conn.execute(
                """INSERT INTO chapters(course_slug, chapter_code, title, sort_order, syllabus_status, notes)
                   VALUES (?, 'ch01', '随机变量与分布', 1, 'core', '原有课堂笔记')""",
                (slug,),
            ).lastrowid
        )
        set_id = int(
            conn.execute(
                "INSERT INTO homework_sets(course_slug, title, source_mode) VALUES (?, ?, 'text_paste')",
                (slug, "第 1 次作业"),
            ).lastrowid
        )
        qid = int(
            conn.execute(
                """INSERT INTO quiz_questions(
                       course_slug, chapter_id, question_type, stem, options_json,
                       answer_json, explanation, source_origin, homework_set_id
                   ) VALUES (?, ?, 'calculation', ?, '[]', ?, ?, 'homework', ?)""",
                (
                    slug,
                    chapter_id,
                    "求标准正态分布 $N(0,1)$ 的数学期望 $E(X)$。",
                    json.dumps("由对称性得 $E(X) = 0$。", ensure_ascii=False),
                    "标准正态密度函数为偶函数且绝对可积。",
                    set_id,
                ),
            ).lastrowid
        )
        conn.execute(
            "INSERT INTO fsrs_states(question_id, stability, difficulty, due_at, reps, lapses, in_wrongbook) "
            "VALUES (?, 1.0, 5.0, '2026-01-01T00:00:00+00:00', 0, 0, 0)",
            (qid,),
        )
    return chapter_id, set_id


def _start_mock_inkdraft_server(received_projects: list[dict[str, Any]], *, app_name: str = "InkDraft Studio"):
    """启动仅绑定 127.0.0.1 随机端口的模拟 InkDraft Studio HTTP 服务。"""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/api/health":
                body = json.dumps(
                    {
                        "status": "ok",
                        "app": app_name,
                        "version": "1.2.3",
                        "has_frontend_dist": True,
                        "installed_fonts_count": 2,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/fonts":
                body = json.dumps(
                    {
                        "installed": [
                            {"id": "maoken", "filename": "Maoken.ttf", "recommended_for_body": True},
                            {"id": "chenyuluoyan", "filename": "ChenYuluoyan.ttf", "recommended_for_body": False},
                        ],
                        "catalog": [],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            if self.path == "/api/projects":
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                # 验证符合 InkDraft .inkdraft.json v1.0 顶层必需字段
                assert payload["schema"] == "inkdraft/project"
                assert payload["schema_version"] == "1.0"
                assert payload["mode"] == "freeform"
                assert "freeform" in payload and payload["freeform"]["markdown"].strip()
                received_projects.append(payload)
                resp = json.dumps({"project": payload}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp)
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


def test_inkdraft_status_three_modes_and_loopback_guard(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """验证 InkDraft 状态探测的 HTTP/CLI/离线三分支、服务签名鉴别与非 loopback 拦截。"""
    client = TestClient(app)

    # 1. HTTP 在线分支
    received: list[dict[str, Any]] = []
    server, base_url = _start_mock_inkdraft_server(received)
    try:
        monkeypatch.setenv("COURSEHUB_INKDRAFT_URL", base_url)
        monkeypatch.setenv("COURSEHUB_INKDRAFT_BIN", "")
        resp = client.get("/api/system/inkdraft-status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert body["mode"] == "http"
        assert body["base_url"] == base_url
        assert body["cli_path"] == ""
        assert "InkDraft Studio" in body["detail"]
    finally:
        server.shutdown()
        server.server_close()

    # 2. 非 InkDraft 服务占端口不得误判
    fake_server, fake_url = _start_mock_inkdraft_server([], app_name="OtherLocalService")
    try:
        monkeypatch.setenv("COURSEHUB_INKDRAFT_URL", fake_url)
        monkeypatch.setenv("COURSEHUB_INKDRAFT_BIN", "")
        resp_fake = client.get("/api/system/inkdraft-status")
        assert resp_fake.status_code == 200
        assert resp_fake.json()["mode"] == "none"
        assert resp_fake.json()["available"] is False
    finally:
        fake_server.shutdown()
        fake_server.server_close()

    # 3. 禁止探测非 loopback 地址（SSRF 防护）+ CLI 回退分支
    fake_cli = tmp_path / "inkdraft.exe"
    fake_cli.write_bytes(b"mock-cli")
    monkeypatch.setenv("COURSEHUB_INKDRAFT_URL", "http://192.168.1.100:8775")
    monkeypatch.setenv("COURSEHUB_INKDRAFT_BIN", str(fake_cli))
    resp_cli = client.get("/api/system/inkdraft-status")
    assert resp_cli.status_code == 200
    body_cli = resp_cli.json()
    assert body_cli["available"] is True
    assert body_cli["mode"] == "cli"
    assert body_cli["base_url"] == ""
    assert body_cli["cli_path"] == str(fake_cli.resolve())
    assert "非本机回环" in body_cli["detail"]

    # 4. 完全离线分支
    monkeypatch.setenv("COURSEHUB_INKDRAFT_URL", "")
    monkeypatch.setenv("COURSEHUB_INKDRAFT_BIN", "")
    resp_none = client.get("/api/system/inkdraft-status")
    assert resp_none.status_code == 200
    body_none = resp_none.json()
    assert body_none["available"] is False
    assert body_none["mode"] == "none"
    assert body_none["base_url"] == ""
    assert body_none["cli_path"] == ""


def test_inkdraft_handoff_blocks_unconfirmed_and_invalid_packets(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """未人工确认包、契约损坏包与越界路径必须被安全门禁拦截（403/400），绝不触发推送。"""
    _, set_id = _seed_course_with_homework(conn, "math-gate")
    client = TestClient(app)

    # 即使 InkDraft 在线，未确认包也不得发起任何推送请求
    called = False

    def _forbid_call(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("未确认包严禁到达下游推送分支")

    monkeypatch.setattr(inkdraft_bridge_service, "_handoff_via_http", _forbid_call)
    monkeypatch.setattr(inkdraft_bridge_service, "_handoff_via_cli", _forbid_call)

    # 1. 导出未人工确认作业包（questions_only）
    exported = client.post(
        "/api/courses/math-gate/assignments/export-packet",
        json={"source": "homework_set", "item_id": set_id, "human_confirmed": False},
    )
    assert exported.status_code == 200
    unconfirmed_dir = exported.json()["packet_dir"]
    resp = client.post("/api/courses/math-gate/inkdraft/handoff", json={"packet_dir": unconfirmed_dir})
    assert resp.status_code == 403
    assert "human_confirmed" in resp.json()["detail"]
    assert called is False

    # 2. 伪造 stage='solved' 但 review.human_confirmed=False，同样必须拦截 403
    pkt_json = Path(unconfirmed_dir) / "packet.json"
    tampered = json.loads(pkt_json.read_text(encoding="utf-8"))
    tampered["stage"] = "solved"
    tampered["solution_markdown"] = "## 1\n伪造未确认解答"
    tampered["questions"][0]["answer_markdown"] = "伪造未确认解答"
    tampered["review"] = {"human_confirmed": False, "confirmed_at": None}
    pkt_json.write_text(json.dumps(tampered, ensure_ascii=False, indent=2), encoding="utf-8")

    resp_tampered = client.post("/api/courses/math-gate/inkdraft/handoff", json={"packet_dir": unconfirmed_dir})
    assert resp_tampered.status_code == 403
    assert called is False

    # 3. 破坏契约字段（缺少必填 questions）-> 返回 400
    bad_dir = Path(unconfirmed_dir).parent / "packet_math-gate_bad"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "packet.json").write_text(json.dumps({"schema": "coursekit/assignment-packet"}), encoding="utf-8")
    resp_bad = client.post("/api/courses/math-gate/inkdraft/handoff", json={"packet_dir": str(bad_dir)})
    assert resp_bad.status_code == 400
    assert "契约校验失败" in resp_bad.json()["detail"]

    # 4. 越出 exports 目录的路径穿越 -> 返回 403
    outside_dir = tmp_path / "outside_packet"
    outside_dir.mkdir()
    (outside_dir / "packet.json").write_text("{}", encoding="utf-8")
    resp_escape = client.post("/api/courses/math-gate/inkdraft/handoff", json={"packet_dir": str(outside_dir)})
    assert resp_escape.status_code == 403


def test_inkdraft_handoff_http_cli_and_offline_branches(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """已确认作业包完整验证 HTTP 直推、CLI 回退渲染下载、离线指引兜底三条路径。"""
    _, set_id = _seed_course_with_homework(conn, "prob-handoff")
    client = TestClient(app)

    exported = client.post(
        "/api/courses/prob-handoff/assignments/export-packet",
        json={
            "source": "homework_set",
            "item_id": set_id,
            "human_confirmed": True,
            "include_existing_answers": True,
        },
    )
    assert exported.status_code == 200
    packet_dir = exported.json()["packet_dir"]
    packet_id = exported.json()["packet"]["packet_id"]

    # 分支 A：HTTP 直连推送
    received: list[dict[str, Any]] = []
    server, base_url = _start_mock_inkdraft_server(received)
    try:
        monkeypatch.setenv("COURSEHUB_INKDRAFT_URL", base_url)
        monkeypatch.setenv("COURSEHUB_INKDRAFT_BIN", "")
        res_http = client.post(
            "/api/courses/prob-handoff/inkdraft/handoff",
            json={"packet_id": packet_id, "paper": "grid-paper", "imaging": "clean-scan"},
        )
        assert res_http.status_code == 200, res_http.text
        data_http = res_http.json()
        assert data_http["ok"] is True
        assert data_http["mode"] == "http"
        assert data_http["status"] == "handed_off"
        assert data_http["open_url"].startswith(f"{base_url}/?project=")
        assert data_http["project_id"]
        assert len(received) == 1
        assert received[0]["body_font_id"] == "maoken"
        assert received[0]["math_font_id"] == "chenyuluoyan"
        assert received[0]["freeform"]["realism"]["paper"] == "grid-paper"
        assert "E(X) = 0" in received[0]["freeform"]["markdown"]
    finally:
        server.shutdown()
        server.server_close()

    # 分支 B：HTTP 离线 -> CLI 自动回退渲染与下载
    fake_cli = tmp_path / "inkdraft.exe"
    fake_cli.write_bytes(b"mock-cli")
    monkeypatch.setenv("COURSEHUB_INKDRAFT_URL", "")
    monkeypatch.setenv("COURSEHUB_INKDRAFT_BIN", str(fake_cli))

    captured_cmd: list[str] = []

    def _fake_cli_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmd.extend(cmd)
        out_path = Path(cmd[cmd.index("--out") + 1])
        proj_id = cmd[cmd.index("--save-project") + 1]
        out_path.write_bytes(b"%PDF-1.4\n%mock-handwritten\n")
        envelope = {
            "schema": "coursekit/cli-envelope",
            "schema_version": "1.0",
            "status": "ok",
            "exit_code": 0,
            "data": {"out_path": str(out_path), "project_id": proj_id, "page_count": 2},
            "error": None,
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(envelope, ensure_ascii=False) + "\n", stderr="")

    monkeypatch.setattr(inkdraft_bridge_service.subprocess, "run", _fake_cli_run)
    res_cli = client.post(
        "/api/courses/prob-handoff/inkdraft/handoff",
        json={"packet_dir": packet_dir, "strict": True},
    )
    assert res_cli.status_code == 200, res_cli.text
    data_cli = res_cli.json()
    assert data_cli["ok"] is True
    assert data_cli["mode"] == "cli"
    assert data_cli["status"] == "rendered_via_cli"
    assert data_cli["page_count"] == 2
    assert "--strict" in captured_cmd
    assert "--packet" in captured_cmd
    assert data_cli["download_url"].startswith("/api/courses/prob-handoff/inkdraft/renders/inkdraft_prob-handoff_")

    # 验证安全 PDF 下载及跨课程拦截
    dl_ok = client.get(data_cli["download_url"])
    assert dl_ok.status_code == 200
    assert dl_ok.content.startswith(b"%PDF-1.4")
    dl_cross = client.get(f"/api/courses/other-course/inkdraft/renders/{data_cli['output_pdf_filename']}")
    assert dl_cross.status_code == 403

    # 分支 C：HTTP 与 CLI 均不可用 -> 清晰指引与保留本地路径
    monkeypatch.setenv("COURSEHUB_INKDRAFT_URL", "")
    monkeypatch.setenv("COURSEHUB_INKDRAFT_BIN", "")
    res_offline = client.post("/api/courses/prob-handoff/inkdraft/handoff", json={"packet_dir": packet_dir})
    assert res_offline.status_code == 200
    data_off = res_offline.json()
    assert data_off["ok"] is False
    assert data_off["mode"] == "none"
    assert data_off["status"] == "offline_fallback"
    assert data_off["packet_dir"] == packet_dir
    assert "启动 InkDraft Studio" in data_off["guidance"]


def test_mcp_draft_proposals_isolation_approve_and_reject(conn: sqlite3.Connection) -> None:
    """验证真实 stdio MCP 草稿不污染正式表、体积上限保护、人工采纳入库与丢弃隔离。"""
    chapter_id, _ = _seed_course_with_homework(conn, "draft-course")
    with conn:
        demo_course_service.seed_demo_course(conn)

    # 记录提案前正式表基线计数
    before_quiz = int(conn.execute("SELECT COUNT(*) FROM quiz_questions WHERE course_slug='draft-course'").fetchone()[0])
    before_fsrs = int(
        conn.execute(
            "SELECT COUNT(*) FROM fsrs_states s JOIN quiz_questions q ON q.id=s.question_id WHERE q.course_slug='draft-course'"
        ).fetchone()[0]
    )
    before_kb = int(conn.execute("SELECT COUNT(*) FROM kb_documents WHERE course_slug='draft-course'").fetchone()[0])
    before_ch_notes = str(conn.execute("SELECT notes FROM chapters WHERE id=?", (chapter_id,)).fetchone()[0])

    data_dir = Path(os.environ["WORKBENCH_DATA_DIR"])
    env = {**os.environ, "WORKBENCH_DATA_DIR": str(data_dir), "PYTHONIOENCODING": "utf-8"}

    mcp_requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "propose_quiz_cards",
                "arguments": {
                    "course_slug": "draft-course",
                    "title": "第 1 章易错补充题",
                    "source_agent": "codex-study-helper",
                    "cards": [
                        {
                            "question_type": "single",
                            "stem": "若 $X \\sim N(\\mu, \\sigma^2)$，则 $E(X)$ 等于？",
                            "options": ["A. \\mu", "B. \\sigma^2", "C. 0", "D. 1"],
                            "answer": "A",
                            "explanation": "正态分布位置参数即为期望。附测试凭据 sk-testsecret12345678901234 须脱敏。",
                            "chapter_id": chapter_id,
                            "section_label": "1.1 正态分布",
                            "is_teacher_priority": True,
                        },
                        {
                            "question_type": "judge",
                            "stem": "方差恒非负。",
                            "answer": True,
                            "explanation": "由平方非负性可知 $D(X)=E[(X-E(X))^2]\\ge 0$。",
                        },
                    ],
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "propose_study_note",
                "arguments": {
                    "course_slug": "draft-course",
                    "title": "正态分布对称性速记",
                    "content_markdown": "核心口诀：标准化 $Z=(X-\\mu)/\\sigma$，对称轴在 $\\mu$。",
                    "chapter_id": chapter_id,
                    "tags": ["高频考点", "正态分布"],
                    "source_agent": "codex-study-helper",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "propose_quiz_cards",
                "arguments": {
                    "course_slug": "draft-course",
                    "title": "将被人工丢弃的草稿",
                    "cards": [{"question_type": "short", "stem": "待丢弃题目", "answer": "待丢弃答案"}],
                },
            },
        },
        # 超大载荷必须被拒绝
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "propose_study_note",
                "arguments": {
                    "course_slug": "draft-course",
                    "title": "超长恶意笔记",
                    "content_markdown": "超" * 30000,
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "list_draft_proposals",
                "arguments": {"course_slug": "draft-course", "status": "pending_review"},
            },
        },
    ]

    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "backend.app.mcp_server"],
        cwd=str(REPO_ROOT),
        input="\n".join(json.dumps(req, ensure_ascii=False) for req in mcp_requests) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    responses = {obj["id"]: obj for obj in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())}

    tool_names = [t["name"] for t in responses[2]["result"]["tools"]]
    for required_tool in ("list_courses", "search_kb", "propose_quiz_cards", "propose_study_note", "list_draft_proposals"):
        assert required_tool in tool_names

    assert responses[3]["result"]["isError"] is False
    quiz_draft_id = responses[3]["result"]["structuredContent"]["draft_id"]
    assert responses[3]["result"]["structuredContent"]["status"] == "pending_review"

    assert responses[4]["result"]["isError"] is False
    note_draft_id = responses[4]["result"]["structuredContent"]["draft_id"]

    assert responses[5]["result"]["isError"] is False
    reject_draft_id = responses[5]["result"]["structuredContent"]["draft_id"]

    # 超长载荷被拒绝
    assert responses[6]["result"]["isError"] is True

    # list_draft_proposals 返回 3 条待审核草稿
    listed = responses[7]["result"]["structuredContent"]
    assert listed["pending_count"] == 3
    assert len(listed["drafts"]) == 3

    # 核心安全断言：审批前正式业务表零污染！
    assert int(conn.execute("SELECT COUNT(*) FROM quiz_questions WHERE course_slug='draft-course'").fetchone()[0]) == before_quiz
    assert int(
        conn.execute(
            "SELECT COUNT(*) FROM fsrs_states s JOIN quiz_questions q ON q.id=s.question_id WHERE q.course_slug='draft-course'"
        ).fetchone()[0]
    ) == before_fsrs
    assert int(conn.execute("SELECT COUNT(*) FROM kb_documents WHERE course_slug='draft-course'").fetchone()[0]) == before_kb
    assert str(conn.execute("SELECT notes FROM chapters WHERE id=?", (chapter_id,)).fetchone()[0]) == before_ch_notes

    # 凭据脱敏验证
    raw_payload = conn.execute("SELECT payload_json FROM agent_draft_proposals WHERE id=?", (quiz_draft_id,)).fetchone()[0]
    assert "sk-testsecret12345678901234" not in raw_payload

    # HTTP 审核路由验证
    client = TestClient(app)
    get_res = client.get("/api/courses/draft-course/drafts?status=pending_review")
    assert get_res.status_code == 200
    assert get_res.json()["pending_count"] == 3

    # 1. 丢弃一条草稿 -> 正式表保持不变，且二次操作报 409
    rej_res = client.post(
        f"/api/courses/draft-course/drafts/{reject_draft_id}/reject",
        json={"review_note": "题干过于宽泛"},
    )
    assert rej_res.status_code == 200
    assert rej_res.json()["draft"]["status"] == "rejected"
    assert int(conn.execute("SELECT COUNT(*) FROM quiz_questions WHERE course_slug='draft-course'").fetchone()[0]) == before_quiz
    assert client.post(f"/api/courses/draft-course/drafts/{reject_draft_id}/approve").status_code == 409

    # 2. 采纳题卡草稿 -> 正式写入 quiz_questions + fsrs_states，且二次采纳报 409
    app_quiz = client.post(
        f"/api/courses/draft-course/drafts/{quiz_draft_id}/approve",
        json={"review_note": "核对无误"},
    )
    assert app_quiz.status_code == 200, app_quiz.text
    applied_quiz = app_quiz.json()["applied"]
    assert applied_quiz["inserted_count"] == 2
    inserted_ids = applied_quiz["inserted_question_ids"]
    assert len(inserted_ids) == 2
    assert int(conn.execute("SELECT COUNT(*) FROM quiz_questions WHERE course_slug='draft-course'").fetchone()[0]) == before_quiz + 2
    assert int(
        conn.execute(
            "SELECT COUNT(*) FROM fsrs_states s JOIN quiz_questions q ON q.id=s.question_id WHERE q.course_slug='draft-course'"
        ).fetchone()[0]
    ) == before_fsrs + 2
    assert client.post(f"/api/courses/draft-course/drafts/{quiz_draft_id}/approve").status_code == 409

    # 3. 采纳笔记草稿 -> 写入 kb_documents + global_kb_fts + 追加 chapters.notes（保留原有笔记）
    app_note = client.post(f"/api/courses/draft-course/drafts/{note_draft_id}/approve")
    assert app_note.status_code == 200, app_note.text
    applied_note = app_note.json()["applied"]
    assert applied_note["chapter_notes_updated"] is True
    assert (data_dir / applied_note["rel_path"]).is_file()
    new_ch_notes = str(conn.execute("SELECT notes FROM chapters WHERE id=?", (chapter_id,)).fetchone()[0])
    assert "原有课堂笔记" in new_ch_notes
    assert "正态分布对称性速记" in new_ch_notes
    hits = kb_index.search(conn, "draft-course", "对称性速记")
    assert any(h["doc_id"] == applied_note["doc_id"] for h in hits)

    # 全部处理后 pending_count 归零；跨课程访问报 404
    assert client.get("/api/courses/draft-course/drafts?status=pending_review").json()["pending_count"] == 0
    assert client.post(f"/api/courses/demo-calculus/drafts/{quiz_draft_id}/reject").status_code == 404


def test_v10_to_v11_agent_drafts_migration(conn: sqlite3.Connection) -> None:
    """旧 v10 数据库升级至 v11 自动创建隔离草稿表并支持课程删除级联清理。"""
    with conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES ('mig-v11', '迁移测试课')")
        conn.execute("DROP TABLE agent_draft_proposals")
        conn.execute("PRAGMA user_version = 10")

    path = init_db()
    init_db(path)
    with closing(get_connection(path)) as reopened, reopened:
        assert int(reopened.execute("PRAGMA user_version").fetchone()[0]) == CURRENT_SCHEMA_VERSION
        reopened.execute(
            """INSERT INTO agent_draft_proposals(course_slug, proposal_type, title, payload_json)
               VALUES ('mig-v11', 'study_note', '测试', '{}')"""
        )
        assert int(reopened.execute("SELECT COUNT(*) FROM agent_draft_proposals").fetchone()[0]) == 1
        reopened.execute("DELETE FROM courses WHERE slug='mig-v11'")
        assert int(reopened.execute("SELECT COUNT(*) FROM agent_draft_proposals").fetchone()[0]) == 0
        assert reopened.execute("PRAGMA foreign_key_check").fetchall() == []


def test_cross_course_handoff_and_archived_draft_guards(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跨课程交接返回 403；超量题卡/跨课章节/归档课程提案与审核全部被拦截。"""
    ch_a, set_a = _seed_course_with_homework(conn, "course-a")
    ch_b, _ = _seed_course_with_homework(conn, "course-b")
    client = TestClient(app)

    # 1. 导出 course-a 已确认包，尝试用 course-b 路由交接必须返回 403
    exported = client.post(
        "/api/courses/course-a/assignments/export-packet",
        json={"source": "homework_set", "item_id": set_a, "human_confirmed": True, "include_existing_answers": True},
    )
    assert exported.status_code == 200
    packet_dir_a = exported.json()["packet_dir"]
    monkeypatch.setenv("COURSEHUB_INKDRAFT_URL", "")
    monkeypatch.setenv("COURSEHUB_INKDRAFT_BIN", "")
    cross_res = client.post("/api/courses/course-b/inkdraft/handoff", json={"packet_dir": packet_dir_a})
    assert cross_res.status_code == 403
    assert "不属于当前课程" in cross_res.json()["detail"]

    # 2. MCP 校验：单次超过 20 张题卡被拒，绑定其他课程章节被拒
    from backend.app.mcp_server import handle_rpc_request

    too_many = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "propose_quiz_cards",
                "arguments": {
                    "course_slug": "course-a",
                    "cards": [
                        {"question_type": "short", "stem": f"题 {i}", "answer": f"答 {i}"}
                        for i in range(21)
                    ],
                },
            },
        }
    )
    assert too_many is not None and too_many["result"]["isError"] is True

    wrong_chapter = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "propose_study_note",
                "arguments": {
                    "course_slug": "course-a",
                    "title": "跨课章节测试",
                    "content_markdown": "内容",
                    "chapter_id": ch_b,
                },
            },
        }
    )
    assert wrong_chapter is not None and wrong_chapter["result"]["isError"] is True

    # 3. 正常提交一条待审核草稿后归档课程：归档态禁止新提案且禁止 approve/reject（409）
    created = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "propose_study_note",
                "arguments": {
                    "course_slug": "course-a",
                    "title": "归档前草稿",
                    "content_markdown": "待审核内容",
                    "chapter_id": ch_a,
                },
            },
        }
    )
    assert created is not None and created["result"]["isError"] is False
    draft_id = created["result"]["structuredContent"]["draft_id"]

    with conn:
        conn.execute("UPDATE courses SET is_archived=1 WHERE slug='course-a'")

    archived_propose = handle_rpc_request(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "propose_study_note",
                "arguments": {
                    "course_slug": "course-a",
                    "title": "归档后禁止提交",
                    "content_markdown": "不应入池",
                },
            },
        }
    )
    assert archived_propose is not None and archived_propose["result"]["isError"] is True
    assert client.post(f"/api/courses/course-a/drafts/{draft_id}/approve").status_code == 409
    assert client.post(f"/api/courses/course-a/drafts/{draft_id}/reject").status_code == 409
    # 已归档课程只读查询草稿与只读交接已确认作业包保持放行
    assert client.get("/api/courses/course-a/drafts").status_code == 200
    assert client.post("/api/courses/course-a/inkdraft/handoff", json={"packet_dir": packet_dir_a}).status_code == 200

"""coursehub CLI 全子命令、0~9 退出码、AssignmentPacket 与 PromptRender 黄金测试。"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import jsonschema
import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from backend.app import cli
from backend.app.main import app
from backend.app.services import assignment_packet_service, demo_course_service

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_DIR = REPO_ROOT / "contracts"


def _validate_cli_envelope(payload: dict) -> None:
    schema = json.loads((CONTRACTS_DIR / "schemas" / "cli-envelope.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


def _validate_assignment_packet(payload: dict) -> None:
    schema = json.loads((CONTRACTS_DIR / "schemas" / "assignment-packet.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


def test_cli_prompt_render_matches_golden_byte_for_byte(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """coursehub prompt-render 必须与 contracts 黄金样本逐字节一致，并拒绝含 api_key 信封。"""
    golden_bytes = (CONTRACTS_DIR / "fixtures" / "prompt-envelope" / "prompt_explain.expected.md").read_bytes()
    out_md = tmp_path / "rendered.md"

    code = cli.main(
        [
            "prompt-render",
            "--envelope",
            str(CONTRACTS_DIR / "fixtures" / "valid" / "prompt_explain.json"),
            "--out",
            str(out_md),
        ]
    )
    assert code == 0
    assert out_md.read_bytes() == golden_bytes
    captured = capsys.readouterr()
    assert captured.out.encode("utf-8") == golden_bytes

    sub = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "backend.app.cli",
            "prompt-render",
            "--envelope",
            str(CONTRACTS_DIR / "fixtures" / "valid" / "prompt_explain.json"),
        ],
        capture_output=True,
        check=False,
    )
    assert sub.returncode == 0
    assert sub.stdout == golden_bytes

    # 含 api_key 的非法信封退码 6 (CONTRACT_INVALID)
    bad_code = cli.main(
        [
            "prompt-render",
            "--envelope",
            str(CONTRACTS_DIR / "fixtures" / "invalid" / "prompt_contains_api_key.json"),
            "--json",
        ]
    )
    assert bad_code == 6
    bad_env = json.loads(capsys.readouterr().out)
    _validate_cli_envelope(bad_env)
    assert bad_env["error"]["type"] == "CONTRACT_INVALID"


def test_cli_doctor_search_compose_and_exit_codes(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证 doctor / search / compose / argparse USAGE(2) / strict 缺依赖(8)。"""
    with conn:
        demo_course_service.seed_demo_course(conn)

    # 1. doctor --json 且不含用户私路径
    assert cli.main(["doctor", "--json"]) == 0
    doc_env = json.loads(capsys.readouterr().out)
    _validate_cli_envelope(doc_env)
    assert len(doc_env["data"]["items"]) == 5
    serialized = json.dumps(doc_env, ensure_ascii=False)
    assert "C:\\Users\\" not in serialized

    # 2. search 二字中文词
    assert cli.main(["search", "极限", "--course", "demo-calculus", "--json"]) == 0
    search_env = json.loads(capsys.readouterr().out)
    _validate_cli_envelope(search_env)
    assert search_env["data"]["total"] >= 1

    # 3. compose 正常导出 md
    out_md = tmp_path / "cli_out.md"
    assert (
        cli.main(
            [
                "compose",
                "--course",
                "demo-calculus",
                "--plan",
                "demo-calculus:material:lecture-limits",
                "--format",
                "md",
                "--out",
                str(out_md),
                "--json",
            ]
        )
        == 0
    )
    comp_env = json.loads(capsys.readouterr().out)
    _validate_cli_envelope(comp_env)
    assert out_md.is_file()

    # 4. compose --strict 缺 typst 退码 8
    monkeypatch.setenv("COURSEHUB_TYPST_BIN", "")
    code_8 = cli.main(
        [
            "compose",
            "--course",
            "demo-calculus",
            "--plan",
            "demo-calculus:material:lecture-limits",
            "--format",
            "pdf",
            "--out",
            str(tmp_path / "strict.pdf"),
            "--strict",
            "--json",
        ]
    )
    assert code_8 == 8
    err_8 = json.loads(capsys.readouterr().out)
    _validate_cli_envelope(err_8)
    assert err_8["error"]["type"] == "DEPENDENCY_MISSING"

    # 5. argparse 参数错误 + --json 退码 2
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "backend.app.cli", "search", "--unknown-flag", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 2
    err_2 = json.loads(proc.stdout)
    _validate_cli_envelope(err_2)
    assert err_2["error"]["type"] == "USAGE"


def test_cli_and_api_export_assignment_packet(
    conn: sqlite3.Connection, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """验证 AssignmentPacket 导出：默认 questions_only、未解答确认退码 7、已核对出稿 solved。"""
    with conn:
        demo_info = demo_course_service.seed_demo_course(conn)
        set_id = demo_info["homework_set_id"]

    # 1. 默认 questions_only
    pkt_dir_1 = tmp_path / "pkt_qonly"
    assert (
        cli.main(
            [
                "export-assignment",
                "--course",
                "demo-calculus",
                "--source",
                "homework_set",
                "--id",
                str(set_id),
                "--out",
                str(pkt_dir_1),
                "--json",
            ]
        )
        == 0
    )
    env_1 = json.loads(capsys.readouterr().out)
    _validate_cli_envelope(env_1)
    pkt_1 = json.loads((pkt_dir_1 / "packet.json").read_text(encoding="utf-8"))
    _validate_assignment_packet(pkt_1)
    assert pkt_1["stage"] == "questions_only"
    assert pkt_1["review"]["human_confirmed"] is False

    # 2. 未传解答却强行 --human-confirmed -> 退码 7 (PACKET_NOT_READY)
    pkt_dir_2 = tmp_path / "pkt_not_ready"
    code_7 = cli.main(
        [
            "export-assignment",
            "--course",
            "demo-calculus",
            "--source",
            "homework_set",
            "--id",
            str(set_id),
            "--out",
            str(pkt_dir_2),
            "--human-confirmed",
            "--json",
        ]
    )
    assert code_7 == 7
    env_7 = json.loads(capsys.readouterr().out)
    _validate_cli_envelope(env_7)
    assert env_7["error"]["type"] == "PACKET_NOT_READY"

    # 3. 传入 --solved-from 且 --human-confirmed -> solved
    solved_file = tmp_path / "solved.md"
    solved_file.write_text("## 1.\n解：泰勒展开得 1/6。\n\n## 2.\n由罗尔定理选 A。", encoding="utf-8")
    pkt_dir_3 = tmp_path / "pkt_solved"
    assert (
        cli.main(
            [
                "export-assignment",
                "--course",
                "demo-calculus",
                "--source",
                "homework_set",
                "--id",
                str(set_id),
                "--out",
                str(pkt_dir_3),
                "--solved-from",
                str(solved_file),
                "--human-confirmed",
                "--json",
            ]
        )
        == 0
    )
    _ = capsys.readouterr()
    pkt_3 = json.loads((pkt_dir_3 / "packet.json").read_text(encoding="utf-8"))
    _validate_assignment_packet(pkt_3)
    assert pkt_3["stage"] == "solved"
    assert pkt_3["review"]["human_confirmed"] is True
    assert pkt_3["review"]["confirmed_at"]

    # 4. REST 接口导出 + 下载 zip
    client = TestClient(app)
    resp = client.post(
        "/api/courses/demo-calculus/assignments/export-packet",
        json={
            "source": "homework_set",
            "item_id": set_id,
            "human_confirmed": True,
            "include_existing_answers": True,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["stage"] == "solved"
    assert data["human_confirmed"] is True
    dl = client.get(data["download_url"])
    assert dl.status_code == 200
    assert dl.content[:2] == b"PK"

    # 5. P1-3 回归：answer_json='null' 不可绕过未解答确认校验
    with conn:
        null_set_id = conn.execute(
            "INSERT INTO homework_sets(course_slug, title, source_mode) VALUES (?,?,?)",
            ("demo-calculus", "空答案批次", "text_paste"),
        ).lastrowid
        conn.execute(
            """INSERT INTO quiz_questions(course_slug, question_type, stem, answer_json, homework_set_id, explanation)
               VALUES (?,?,?,?,?,?)""",
            ("demo-calculus", "short", "无答案题目测试", "null", null_set_id, "仅提供解析"),
        )
    null_resp = client.post(
        "/api/courses/demo-calculus/assignments/export-packet",
        json={"source": "homework_set", "item_id": null_set_id, "human_confirmed": True, "include_existing_answers": True},
    )
    assert null_resp.status_code == 409

    # 6. P1-1 回归：HTTP solved_markdown 传入本地路径字符串不得读取文件内容
    lfi_resp = client.post(
        "/api/courses/demo-calculus/assignments/export-packet",
        json={
            "source": "homework_set",
            "item_id": set_id,
            "human_confirmed": True,
            "solved_markdown": str(REPO_ROOT / "README.md"),
        },
    )
    assert lfi_resp.status_code == 409
    assert "题号 1, 2" in lfi_resp.json()["detail"]

    # 7. P1-4 回归：含冒号的 inbox_item item_id 可正常导出并下载 zip
    with conn:
        conn.execute(
            """INSERT INTO inbox_items(course_slug, item_id, kind, title, body_markdown)
               VALUES (?,?,?,?,?)""",
            ("demo-calculus", "chaoxing:work:90112233", "assignment", "带冒号作业", "请推导公式"),
        )
    colon_resp = client.post(
        "/api/courses/demo-calculus/assignments/export-packet",
        json={"source": "inbox_item", "item_id": "chaoxing:work:90112233", "human_confirmed": False},
    )
    assert colon_resp.status_code == 200, colon_resp.text
    assert client.get(colon_resp.json()["download_url"]).status_code == 200


def test_packet_deadline_missing_assets_and_concurrent_reexport(conn, tmp_path):
    """每次导出只携带本次资产，保留真实截止日，缺件时阻止发布。"""
    with conn:
        conn.execute("INSERT INTO courses(slug,name) VALUES ('packets','作业导出课')")
        for i in (1, 2):
            filename = f"attachment-{i}.png"
            source = tmp_path / "data" / filename
            source.write_bytes(f"fixture-{i}".encode())
            conn.execute(
                """INSERT INTO inbox_items(course_slug,item_id,kind,title,body_markdown,published_at,assignment_json,attachments_json)
                   VALUES ('packets',?,'assignment','作业',?,?,?,?)""",
                (f"item-{i}", f"![配图]({filename})", "2026-11-01T10:00:00+08:00",
                 json.dumps({"deadline_at": "2026-11-15T20:00:00+08:00", "due_at": "2026-11-14T20:00:00+08:00"} if i == 1 else {}),
                 json.dumps([{"rel_path": filename, "original_name": filename}])),
            )

    db_path = tmp_path / "data" / "workbench.db"
    target = tmp_path / "packet"

    def export(i):
        with closing(sqlite3.connect(db_path)) as connection, connection:
            connection.row_factory = sqlite3.Row
            return assignment_packet_service.export_assignment_packet(
                connection, "packets", source="inbox_item", item_id=f"item-{i}", out_dir=target, create_zip=True,
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(export, (1, 2))
    assert first["packet"]["deadline_at"] == "2026-11-15T20:00:00+08:00"
    assert second["packet"]["deadline_at"] is None
    for i, result in enumerate((first, second), 1):
        asset = f"assets/attachment-{i}.png"
        with zipfile.ZipFile(result["zip_path"]) as archive:
            assert set(archive.namelist()) == {"packet.json", asset}
            assert json.loads(archive.read("packet.json")) == result["packet"]
            assert archive.read(asset) == f"fixture-{i}".encode()
    export(2)
    assert [p.name for p in (target / "assets").iterdir()] == ["attachment-2.png"]
    previous = (target / "packet.json").read_bytes()
    (tmp_path / "data" / "attachment-1.png").unlink()
    with pytest.raises(assignment_packet_service.PacketNotReadyError, match=r"1 .*attachment-1\.png"):
        export(1)
    assert (target / "packet.json").read_bytes() == previous


def test_cli_blocks_readonly_root_output(
    conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-5 回归：CLI --out 禁止写入 READONLY_ROOTS 目录。"""
    from backend.app import config

    with conn:
        demo_course_service.seed_demo_course(conn)
    ro_dir = tmp_path / "readonly_replay"
    ro_dir.mkdir()
    monkeypatch.setenv("COURSEHUB_REPLAY_ROOT", str(ro_dir))
    config.reload_readonly_roots()
    try:
        rc = cli.main(
            [
                "compose",
                "--course",
                "demo-calculus",
                "--plan",
                "demo-calculus:material:lecture-limits",
                "--format",
                "md",
                "--out",
                str(ro_dir / "evil.md"),
                "--json",
            ]
        )
        assert rc != 0
        assert not (ro_dir / "evil.md").exists()
    finally:
        monkeypatch.delenv("COURSEHUB_REPLAY_ROOT", raising=False)
        config.reload_readonly_roots()

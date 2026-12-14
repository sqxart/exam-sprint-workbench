"""只读 stdio MCP Server 子进程握手、白名单零写工具断言与能力体检测试。"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.mcp_server import READONLY_TOOL_SCHEMAS
from backend.app.services import capabilities_service, demo_course_service

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_mcp_stdio_subprocess_handshake_and_readonly_whitelist(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """启动真实子进程验证 stdio MCP 握手、只读工具调用及写操作彻底隔离。"""
    with conn:
        demo_course_service.seed_demo_course(conn)

    data_dir = Path(os.environ["WORKBENCH_DATA_DIR"])
    env = {**os.environ, "WORKBENCH_DATA_DIR": str(data_dir), "PYTHONIOENCODING": "utf-8"}

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_courses", "arguments": {}}},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "search_kb", "arguments": {"query": "极限", "course_slug": "demo-calculus"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "read_kb_document",
                "arguments": {"course_slug": "demo-calculus", "doc_id": "demo-calculus:material:lecture-limits"},
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "get_course_radar", "arguments": {"course_slug": "demo-calculus"}},
        },
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "get_timeline", "arguments": {}}},
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "render_prompt_envelope",
                "arguments": {
                    "course_slug": "demo-calculus",
                    "doc_id": "demo-calculus:material:lecture-limits",
                    "task_kind": "explain",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "import_manifest", "arguments": {"bundle_dir": "C:/evil"}},
        },
    ]

    stdin_payload = "\n".join(json.dumps(req, ensure_ascii=False) for req in requests) + "\n"
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "backend.app.mcp_server"],
        cwd=str(REPO_ROOT),
        input=stdin_payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    responses = {
        obj["id"]: obj
        for obj in (json.loads(line) for line in proc.stdout.splitlines() if line.strip())
    }

    assert responses[1]["result"]["serverInfo"]["name"] == "coursehub-mcp"
    listed_tools = [t["name"] for t in responses[2]["result"]["tools"]]
    expected_tools = [t["name"] for t in READONLY_TOOL_SCHEMAS]
    assert listed_tools == expected_tools
    for forbidden in ("import", "delete", "restore", "write", "update", "crawl", "backup"):
        assert all(forbidden not in name for name in listed_tools)

    assert responses[3]["result"]["isError"] is False
    assert responses[3]["result"]["structuredContent"]["courses"][0]["slug"] == "demo-calculus"
    assert responses[4]["result"]["structuredContent"]["total"] >= 1
    assert "第一重要极限" in responses[5]["result"]["structuredContent"]["content_text"]
    assert len(responses[6]["result"]["structuredContent"]["redlines"]) >= 2
    assert responses[7]["result"]["structuredContent"]["total"] >= 2
    prompt_res = responses[8]["result"]["structuredContent"]
    assert "api_key" not in json.dumps(prompt_res).lower()
    assert "# 任务指令（explain）" in prompt_res["rendered_markdown"]
    # 非白名单写操作被拒绝
    assert responses[9]["result"]["isError"] is True

    # P2-6 回归：畸形 params 返回 -32602 而不崩溃
    from backend.app.mcp_server import handle_rpc_request

    malformed = handle_rpc_request({"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": "invalid"})
    assert malformed is not None and malformed["error"]["code"] == -32602


def test_capabilities_api_and_privacy(monkeypatch: pytest.MonkeyPatch) -> None:
    """能力体检接口返回 5 项工具状态与降级说明，且绝不暴露用户路径或 WindowsApps 别名。"""
    monkeypatch.setenv("COURSEHUB_BILI_BIN", "")
    monkeypatch.setenv("SEVEN_ZIP_PATH", r"C:\Users\demo\AppData\Local\Microsoft\WindowsApps\7z.exe")
    monkeypatch.setenv("COURSEHUB_PANDOC_BIN", "")
    monkeypatch.setenv("COURSEHUB_TYPST_BIN", "")
    monkeypatch.setenv("COURSEHUB_SOFFICE_BIN", "")

    client = TestClient(app)
    resp = client.get("/api/system/capabilities")
    assert resp.status_code == 200
    body = resp.json()
    assert body["core_ready"] is True
    assert len(body["items"]) == 5
    assert body["summary"]["red"] == 5
    serialized = json.dumps(body, ensure_ascii=False)
    assert "C:\\Users\\demo" not in serialized
    bili_item = next(i for i in body["items"] if i["id"] == "bili")
    assert "BV 号" in bili_item["fallback_strategy"]


@pytest.mark.parametrize("outcome", ["logged_in", "timeout", "not_logged_in"])
def test_bili_login_probe(monkeypatch: pytest.MonkeyPatch, outcome: str) -> None:
    """验证登录校验的等待时间及三种探测结果的提示。"""
    monkeypatch.delenv("COURSEHUB_BILI_BIN", raising=False)
    monkeypatch.setattr(capabilities_service.shutil, "which", lambda name: name)

    def run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """模拟版本查询和登录态探测，避免调用本机 CLI。"""
        if args == ["bili", "--version"]:
            return subprocess.CompletedProcess(args, 0, stdout="bili 1.0\n")
        assert args == ["bili", "whoami", "--json"]
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(args, 12)
        if outcome == "logged_in":
            assert kwargs["timeout"] == 12
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"ok": outcome == "logged_in"}))

    monkeypatch.setattr(capabilities_service.subprocess, "run", run)
    item = capabilities_service._probe_bili_cli()

    if outcome == "logged_in":
        assert item["status"] == "green"
        assert item["logged_in"] is True
    else:
        assert item["status"] == "yellow"
        assert item["logged_in"] is False
        assert "bili login" in item["install_guide"]
        if outcome == "timeout":
            assert "超时" in item["version"]
            assert "超时" in item["install_guide"]
            assert "刷新凭据提速" in item["install_guide"]
            assert any("暂未确认" in feature for feature in item["affected_features"])
        else:
            assert "未登录" in item["version"]
            assert "扫码登录" in item["install_guide"]
            assert "全网关键词自动搜课可能受限" in item["affected_features"]

"""验证知识库附件、归档阅览与外部同步桥接的实际接口。"""

from __future__ import annotations

import hashlib
import json
import shlex
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.main import create_app
from backend.app.search import kb_index
from backend.app.services import archive_service, inbox_service, sync_bridge_service

SLUG = "probability-a"
KB_URL = f"/api/courses/{SLUG}/kb/documents"
SYNC_URL = f"/api/courses/{SLUG}/inbox/sync"
CONFIG_URL = "/api/inbox/sync-config"
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"


def _manifest() -> dict:
    """读取随仓库分发的契约样本，以本地测试生产者替换来源。"""
    path = config.resolve_resource_path("contracts", "fixtures", "valid", "manifest_chaoxing.json")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["producer"]["name"] = "sync-test"
    return manifest


def _blob(bundle: Path, name: str, data: bytes, media_type: str) -> dict:
    """写入本地测试附件，并生成匹配内容的契约元数据。"""
    digest = hashlib.sha256(data).hexdigest()
    relative = f"blobs/{digest[:2]}/{digest}{Path(name).suffix}"
    path = bundle / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"rel_path": relative, "original_name": name, "media_type": media_type,
            "sha256": digest, "size_bytes": len(data)}


@pytest.fixture
def client(conn, tmp_path, monkeypatch):
    """启动使用临时数据库的 HTTP 客户端及真实后台 Worker。"""
    monkeypatch.delenv("COURSEHUB_SYNC_COMMAND", raising=False)
    monkeypatch.setattr(config, "READONLY_REPLAY_ROOT", tmp_path / "unused-replays")
    monkeypatch.setattr(config, "READONLY_QUIZ_ROOT", tmp_path / "unused-quiz")
    with conn:
        conn.execute("INSERT INTO courses(slug,name,semester) VALUES(?,?,?)", (SLUG, "测试课程", "2026-1"))
    with TestClient(create_app()) as test_client:
        yield test_client


def test_kb_attachment_preview_and_download(client, conn, tmp_path, monkeypatch):
    """覆盖真实清单导入、中文排序、归档子文件关联及安全附件流。"""
    bundle = tmp_path / "incoming"
    manifest = _manifest()
    material, notice, assignment = manifest["items"]
    archive = tmp_path / "source.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("图十.png", PNG)
        stream.writestr("图二.png", PNG)
    material.update(title="课堂资料.zip", file=_blob(bundle, "课堂资料.zip", archive.read_bytes(), "application/zip"))
    unresolved = {"status": "unresolved", "original_name": None, "reason": "Cookie: fixture-secret"}
    notice.update(body_markdown="通知第一行\r通知第二行", attachments=[unresolved], published_at=None)
    assignment.update(item_id="test:assignment:$one", title="习题一", published_at="2026-12-03T08:00:00+08:00")
    assignment["attachments"] = [_blob(bundle, "插图一.png", PNG, "image/png"), unresolved,
                                 _blob(bundle, "插图二.png", PNG + b"2", "image/png")]
    manifest["items"] += [dict(assignment, item_id=f"test:assignment:{index}", title=f"习题{number}", attachments=[])
                          for index, number in enumerate(("十", "二", "十二", "七", "21", "九十九"))]
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # 固定缺少外部解压器的路径，再补入两条模拟解压索引，测试无需依赖机器安装的 7-Zip。
    monkeypatch.setattr(archive_service, "resolve_seven_zip_path", lambda: None)
    with conn:
        inbox_service.import_manifest_bundle(conn, bundle, course_slug_override=SLUG)
        conn.execute("UPDATE inbox_items SET archive_status='extracted' WHERE course_slug=? AND item_id=?",
                     (SLUG, material["item_id"]))
        for index, title in enumerate(("图十.png", "图二.png")):
            kb_index.upsert(conn, kb_index.KBDocument(
                doc_id=f"test:extracted:{index}", course_slug=SLUG, kind="inbox_extracted",
                ref_id=f"{SLUG}:{material['item_id']}", title=title, media_type="text/plain", anchor=f"课堂资料.zip/{title}",
            ))
        row = conn.execute("SELECT attachments_json FROM inbox_items WHERE course_slug=? AND item_id=?",
                           (SLUG, assignment["item_id"])).fetchone()
        attachments = json.loads(row["attachments_json"])
        (tmp_path / "outside.png").write_bytes(PNG)
        attachments.extend([{"rel_path": "../outside.png", "original_name": "越界.png"},
                            {"rel_path": "gone.png", "original_name": "缺失.png"}])
        conn.execute("UPDATE inbox_items SET attachments_json=? WHERE course_slug=? AND item_id=?",
                     (json.dumps(attachments), SLUG, assignment["item_id"]))

    items = client.get(KB_URL).json()["items"]
    assert items[0]["kind"] == "inbox_material" and items[0]["preview_kind"] == "archive"
    assert items[-1]["kind"] == "inbox_notice" and items[-1]["attachment_count"] == 1
    assignments = [item for item in items if item["kind"] == "inbox_assignment"]
    assert [item["title"] for item in assignments] == [f"习题{value}" for value in ("一", "二", "七", "十", "十二", "21", "九十九")]
    assert (assignments[0]["attachment_count"], assignments[0]["ready_attachment_count"]) == (5, 4)

    doc_url = f"{KB_URL}/{quote(assignments[0]['doc_id'], safe='')}"
    assert "%3A" in doc_url and "%24" in doc_url
    detail = client.get(doc_url).json()
    assert detail["doc_id"] == assignments[0]["doc_id"]
    assert detail["assignment_meta"]["score"] == 95 and detail["published_at"] == assignment["published_at"]
    assert detail["download_url"] == "" and detail["extracted_children"] == []
    attachments = detail["attachments"]
    assert [entry["index"] for entry in attachments] == list(range(5))
    assert [entry["status"] for entry in attachments] == ["ready", "unresolved", "ready", "unresolved", "unresolved"]
    assert attachments[0]["preview_kind"] == "image" and attachments[1]["reason"] == "[REDACTED]"
    assert attachments[4]["reason"] == "本地附件文件暂不可用"
    inline = client.get(attachments[0]["file_url"])
    assert inline.content == PNG and inline.headers["content-type"] == "image/png"
    assert inline.headers["content-disposition"] == "inline"
    downloaded = client.get(attachments[2]["download_url"])
    assert downloaded.content == PNG + b"2"
    assert downloaded.headers["content-disposition"] == f"attachment; filename=\"asset.png\"; filename*=UTF-8''{quote('插图二.png')}"
    for index in (1, 3, 4, 8, -1):
        assert client.get(f"{doc_url}/attachments/{index}").status_code == 404

    archive_detail = client.get(f"{KB_URL}/{quote(items[0]['doc_id'], safe='')}").json()
    assert archive_detail["archive_status"] == "extracted"
    assert [entry["title"] for entry in archive_detail["extracted_children"]] == ["图二.png", "图十.png"]
    assert {entry["preview_kind"] for entry in archive_detail["extracted_children"]} == {"image"}
    assert archive_detail["download_url"] == f"{archive_detail['file_url']}?download=1"
    assert client.get(archive_detail["download_url"]).headers["content-disposition"].startswith("attachment;")
    notice_detail = client.get(f"{KB_URL}/{quote(items[-1]['doc_id'], safe='')}").json()
    assert notice_detail["content_text"] == notice["body_markdown"]
    assert notice_detail["published_at"] == notice["published_at_raw"]
    assert notice_detail["assignment_meta"] is None and notice_detail["attachments"][0]["file_url"] == ""


def test_sync_config_preserves_byom_and_redacts_environment(client, tmp_path, monkeypatch):
    """经 HTTP 保存配置，拒绝非法模板，并验证环境变量覆盖和脱敏。"""
    assert client.get(CONFIG_URL).json() == {
        "command_template": "", "provider": "chaoxing", "timeout_seconds": 180,
        "require_7z": False, "env_overridden": False,
    }
    byom = {"provider": "openai_compatible", "base_url": "http://127.0.0.1:9999/v1", "model": "fixture-model"}
    assert client.put("/api/settings/byom", json=byom).status_code == 200
    settings = tmp_path / "data" / "settings.json"
    previous = json.loads(settings.read_text(encoding="utf-8"))
    valid = {"command_template": "fixture-executable {out_dir}", "provider": "test_provider", "timeout_seconds": 30}
    assert client.put(CONFIG_URL, json=valid).status_code == 200
    current = json.loads(settings.read_text(encoding="utf-8"))
    assert current.pop("external_sync") == valid | {"require_7z": False}
    assert current == previous
    for template in ("fixture-executable", "fixture {out_dir};next", "fixture {out_dir} && next",
                     "fixture {out_dir} --token=fixture-secret", "fixture {out_dir} {unknown}", "fixture\n{out_dir}"):
        failure = client.put(CONFIG_URL, json={"command_template": template})
        assert failure.status_code == 422 and "fixture-secret" not in failure.text
    assert client.get(CONFIG_URL).json()["command_template"] == valid["command_template"]
    monkeypatch.setenv("COURSEHUB_SYNC_COMMAND", "other-executable {out_dir} --cookie=fixture-secret")
    cfg = client.get(CONFIG_URL).json()
    assert cfg["env_overridden"] and cfg["credential_notice"]
    assert cfg["command_template"].startswith("other-executable") and "fixture-secret" not in str(cfg)


@pytest.fixture
def configure_sync(client, tmp_path):
    """生成在本地暂存目录写清单的 Python 假同步器，并返回配置入口。"""
    manifest = _manifest()
    item = next(item for item in manifest["items"] if item["kind"] == "notice")
    item.update(title="同步验证通知", body_markdown="桥接验证关键词", attachments=[])
    manifest["items"] = [item]
    script = tmp_path / "fixture sync.py"
    script.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "out, code, course, cls, slug, semester, provider = sys.argv[1:]\n"
        "root = Path(out)\nassert root == Path.cwd()\n"
        "path = root / 'package'\npath.mkdir()\n"
        f"payload = json.loads({json.dumps(manifest)!r})\n"
        "payload['course_ref']['external'] = {'provider': provider, 'course_id': course, 'class_id': cls}\n"
        "payload['course_ref'].update(course_slug=slug, semester=semester)\n"
        "(path / 'manifest.json').write_text(json.dumps(payload), encoding='utf-8')\n"
        "print('fixture stdout')\n"
        "print(json.dumps({'data': {'bundle_dir': 'package'}, 'error': {'message': 'token=fixture-secret', 'remediation': 'check fixture'}}))\n"
        "sys.exit(int(code))\n",
        encoding="utf-8",
    )

    def configure(code: int) -> str:
        """保存指向本地假程序的命令，参数走实际占位符替换路径。"""
        argv = [sys.executable, "-X", "utf8", str(script), "{out_dir}", str(code),
                "{course_id}", "{class_id}", "{course_slug}", "{semester}", "{provider}"]
        template = " ".join(f'"{arg}"' for arg in argv) if sys.platform == "win32" else shlex.join(argv)
        response = client.put(CONFIG_URL, json={"command_template": template})
        assert response.status_code == 200, response.text
        return template

    return configure


def test_sync_preflight_import_and_background_job(client, conn, tmp_path, monkeypatch, configure_sync):
    """验证无法执行的任务不会入队，并走通同步和后台任务的完整导入链路。"""
    assert client.post(SYNC_URL, json={}).json()["detail"]["error_type"] == "NOT_CONFIGURED"
    configure_sync(0)
    missing = client.post(SYNC_URL, json={})
    assert missing.status_code == 422 and missing.json()["detail"]["error_type"] == "NO_BINDING"
    assert conn.execute("SELECT COUNT(*) FROM background_jobs").fetchone()[0] == 0
    response = client.post(f"{SYNC_URL}?async_mode=false", json={"external_course_id": "fixture", "external_class_id": "class-a"})
    assert response.status_code == 200, response.text
    assert response.json()["created"] == 1 and response.json()["sync_exit_code"] == 0
    assert response.json()["partial_from_sync"] is False
    assert client.get(KB_URL, params={"q": "桥接验证关键词"}).json()["items"][0]["title"] == "同步验证通知"
    staging = tmp_path / "data" / ".sync_staging"
    assert list(staging.iterdir()) == []

    # 覆盖环境模板应在后台实际生效，退出码 9 仍导入已有资料并标记部分完成。
    override = configure_sync(9)
    configure_sync(0)
    monkeypatch.setenv("COURSEHUB_SYNC_COMMAND", override)
    response = client.post(SYNC_URL, json={})
    assert response.status_code == 202, response.text
    job_url = f"/api/jobs/{response.json()['id']}"
    for _ in range(200):
        job = client.get(job_url).json()
        if job["status"] not in {"PENDING", "RUNNING"}:
            break
        time.sleep(0.025)
    assert job["status"] == "COMPLETED", job
    assert (job["progress_current"], job["progress_total"]) == (2, 2)
    assert job["result"]["skipped"] == 1 and job["result"]["partial_from_sync"] is True
    assert list(staging.iterdir()) == []


@pytest.mark.parametrize(("exit_code", "http_status", "error_type"), [
    (3, 401, "AUTH_CHALLENGE"), (4, 429, "ANTI_SPIDER"), (2, 502, "SYNC_FAILED"),
])
def test_sync_exit_errors_do_not_import(client, tmp_path, configure_sync, exit_code, http_status, error_type):
    """同步器即使写出资料包，错误退出也会停止导入并清空暂存。"""
    configure_sync(exit_code)
    response = client.post(f"{SYNC_URL}?async_mode=false", json={"external_course_id": "fixture"})
    assert response.status_code == http_status
    error = response.json()["detail"]
    assert (error["error_type"], error["exit_code"]) == (error_type, exit_code)
    assert "fixture-secret" not in error["message"]
    if exit_code == 2:
        assert "[REDACTED]" in error["message"] and "check fixture" in error["message"]
    assert client.get(KB_URL).json()["total"] == 0
    assert list((tmp_path / "data" / ".sync_staging").iterdir()) == []


def test_sync_argv_replaces_values_without_splitting():
    """替换后的课程值保留为同一个参数，且不会递归展开其中的花括号。"""
    template = 'fixture "{out_dir}" {course_id}'
    tokens = sync_bridge_service.parse_command_template(template)
    argv = sync_bridge_service.render_sync_argv(tokens, {"out_dir": "path with spaces", "course_id": "a & {provider}"})
    assert argv == ["fixture", "path with spaces", "a & {provider}"]

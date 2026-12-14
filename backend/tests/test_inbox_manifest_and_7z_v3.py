"""CourseInboxManifest v1.0 幂等导入、课程认亲、7-Zip 安全解压与 CLI 退出码测试。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from backend.app import config
from backend.app.database import get_connection
from backend.app.main import create_app
from backend.app.search import kb_index
from backend.app.services import archive_service, inbox_service

FIXTURE_MANIFEST = config.PROJECT_ROOT / "contracts" / "fixtures" / "valid" / "manifest_chaoxing.json"
CLI_SCHEMA_PATH = config.PROJECT_ROOT / "contracts" / "schemas" / "cli-envelope.schema.json"
SEVEN_ZIP_EXE = Path(r"C:\Program Files\7-Zip\7z.exe")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _validate_cli_envelope(payload: dict) -> None:
    schema = json.loads(CLI_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(payload)


def _stage_fixture_bundle(bundle_dir: Path) -> dict:
    """基于契约官方 fixture manifest_chaoxing.json 构造带真实 blobs/ 的测试包。"""
    bundle_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(FIXTURE_MANIFEST.read_text(encoding="utf-8"))

    # 为 fixture 中声明的每个 blob 生成对应内容并同步 sha256 与 size_bytes。
    item0 = manifest["items"][0]
    pdf_bytes = b"%PDF-1.4\n% minimal fake pdf content for variance and limit\n"
    item0_rel = "blobs/aa/" + _sha256_bytes(pdf_bytes) + ".pdf"
    p0 = bundle_dir / item0_rel
    p0.parent.mkdir(parents=True, exist_ok=True)
    p0.write_bytes(pdf_bytes)
    item0["file"].update({"rel_path": item0_rel, "sha256": _sha256_bytes(pdf_bytes), "size_bytes": len(pdf_bytes)})

    item1 = manifest["items"][1]
    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    att_rel = "blobs/bb/" + _sha256_bytes(png_bytes) + ".png"
    p1 = bundle_dir / att_rel
    p1.parent.mkdir(parents=True, exist_ok=True)
    p1.write_bytes(png_bytes)
    item1["attachments"][0].update({"rel_path": att_rel, "sha256": _sha256_bytes(png_bytes), "size_bytes": len(png_bytes)})

    (bundle_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def test_manifest_idempotent_import_tombstone_and_alias(conn, tmp_path, monkeypatch):
    """连续两次导入同一 Manifest 第 2 次新增 0 条；删源包后本地可用；支持 tombstone 与首行标题别名。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    bundle_dir = tmp_path / "bundle_1"
    _stage_fixture_bundle(bundle_dir)

    with conn:
        first = inbox_service.import_manifest_bundle(conn, bundle_dir)
    assert first["course_slug"] == "probability-a"
    assert first["created"] == 3 and first["updated"] == 0 and first["skipped"] == 0

    with conn:
        second = inbox_service.import_manifest_bundle(conn, bundle_dir)
    assert second["created"] == 0 and second["updated"] == 0 and second["skipped"] == 3

    # 删除源 bundle 目录后，内容寻址拷贝进 workspace_data 的文件依然完整可查。
    shutil.rmtree(bundle_dir)
    rows = inbox_service.list_inbox_items(conn, "probability-a")
    assert len(rows) == 3
    for row in rows:
        if row["rel_path"]:
            local_blob = data_dir / row["rel_path"]
            assert local_blob.is_file()

    # 无意义文件名首行标题提取 + tombstone 软标记测试。
    bundle2 = tmp_path / "bundle_2"
    bundle2.mkdir(parents=True, exist_ok=True)
    txt_bytes = "拉格朗日中值定理精讲\n本讲重点推导中值定理与洛必达法则。".encode("utf-8")
    txt_sha = _sha256_bytes(txt_bytes)
    txt_rel = f"blobs/{txt_sha[:2]}/{txt_sha}.md"
    (bundle2 / txt_rel).parent.mkdir(parents=True, exist_ok=True)
    (bundle2 / txt_rel).write_bytes(txt_bytes)

    manifest2 = json.loads(FIXTURE_MANIFEST.read_text(encoding="utf-8"))
    manifest2["manifest_id"] = "m-22222222-3333-4444-8555-666666666666"
    manifest2["items"] = [
        {
            "item_id": "chaoxing:material:999001",
            "kind": "material",
            "title": "未命名123.md",
            "folder_path": "/lectures",
            "published_at": None,
            "published_at_raw": None,
            "file": {
                "rel_path": txt_rel,
                "original_name": "未命名123.md",
                "size_bytes": len(txt_bytes),
                "sha256": txt_sha,
                "media_type": "text/markdown",
            },
            "body_markdown": None,
            "attachments": [],
            "tags": ["lecture"],
            "assignment": None,
            "provenance": {"external_id": "999001", "fetched_at": "2026-12-03T18:00:00+08:00"},
        }
    ]
    manifest2["tombstones"] = ["chaoxing:notice:notice-demo-01"]
    (bundle2 / "manifest.json").write_text(json.dumps(manifest2, ensure_ascii=False, indent=2), encoding="utf-8")

    with conn:
        res2 = inbox_service.import_manifest_bundle(conn, bundle2)
    assert res2["created"] == 1 and res2["tombstoned"] == 1

    aliased = conn.execute(
        "SELECT display_alias, original_name FROM inbox_items WHERE item_id='chaoxing:material:999001'"
    ).fetchone()
    assert aliased["display_alias"] == "拉格朗日中值定理精讲"
    assert aliased["original_name"] == "未命名123.md"

    # 被 tombstone 的通知已从有效列表与全局检索移除。
    active_ids = {r["item_id"] for r in inbox_service.list_inbox_items(conn, "probability-a")}
    assert "chaoxing:notice:notice-demo-01" not in active_ids
    assert kb_index.search(conn, "probability-a", "答疑") == []
    assert not any(h["ref_id"] == "chaoxing:notice:notice-demo-01" for h in kb_index.search(conn, "probability-a", "随机过程"))


def test_manifest_rejects_conflicting_tombstone_and_updates_dates(conn, tmp_path):
    """活动条目与墓碑互斥，单独调整任一发布时间字段也触发更新。"""
    bundle = tmp_path / "bundle"
    payload = _stage_fixture_bundle(bundle)
    path = bundle / "manifest.json"
    item = next(item for item in payload["items"] if item["kind"] == "notice")
    payload["tombstones"] = [item["item_id"]]
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(inbox_service.ContractValidationError, match=item["item_id"]):
        inbox_service.import_manifest_bundle(conn, bundle)
    assert conn.execute("SELECT COUNT(*) FROM courses").fetchone()[0] == 0

    payload["tombstones"] = []
    path.write_text(json.dumps(payload), encoding="utf-8")
    with conn:
        inbox_service.import_manifest_bundle(conn, bundle)
        for key, value in (("published_at", "2026-12-04T12:30:00+08:00"), ("published_at_raw", "12月4日 12:30")):
            item[key] = value
            path.write_text(json.dumps(payload), encoding="utf-8")
            assert inbox_service.import_manifest_bundle(conn, bundle)["updated"] == 1
    row = conn.execute("SELECT published_at,published_at_raw FROM inbox_items WHERE item_id=?", (item["item_id"],)).fetchone()
    assert tuple(row) == (item["published_at"], item["published_at_raw"])


@pytest.mark.parametrize(("incoming", "semesters", "bind_existing"), [
    ("2026-1", ["2026-1"], True), ("2026-2", ["2026-1"], False), (None, ["2026-1"], False),
    ("2026-1", ["2026-1", "2026-2"], False), ("2026-1", ["2026-1", "2026-1"], False),
])
def test_name_binding_requires_unique_course_and_matching_semester(conn, incoming, semesters, bind_existing):
    """同名课程仅在全局唯一且学期明确一致时自动绑定。"""
    with conn:
        conn.executemany("INSERT INTO courses(slug,name,semester) VALUES(?,'同名课',?)",
                         [(f"existing-{index}", semester) for index, semester in enumerate(semesters)])
        slug = inbox_service.resolve_course_slug_for_manifest(conn, {
            "course_name": "同名课", "semester": incoming,
            "external": {"provider": "chaoxing", "course_id": "course-demo-02"},
        })
    assert (slug == "existing-0") is bind_existing
    assert conn.execute("SELECT semester FROM courses WHERE slug=?", (slug,)).fetchone()[0] == (incoming or "")


def test_seven_zip_security_guards_and_dependency_missing(conn, tmp_path, monkeypatch):
    """验证 WindowsApps 拦截、缺失 7z 降级提示、路径穿越拦截、嵌套深度与加密包跳过。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))

    # 1. WindowsApps 路径必须拒绝。
    monkeypatch.setenv("SEVEN_ZIP_PATH", r"C:\Users\demo\AppData\Local\Microsoft\WindowsApps\7z.exe")
    assert archive_service.resolve_seven_zip_path() is None

    # 2. 缺失 7z 时作普通附件入库并返回 DEPENDENCY_MISSING 告警。
    monkeypatch.setenv("SEVEN_ZIP_PATH", str(tmp_path / "no_such_7z.exe"))
    bundle = tmp_path / "bundle_arc"
    bundle.mkdir(parents=True, exist_ok=True)
    zip_path = bundle / "blobs" / "pack.zip"
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("notes.md", "# 泰勒展开\n麦克劳林公式")
    zip_bytes = zip_path.read_bytes()
    zip_sha = _sha256_bytes(zip_bytes)

    manifest = json.loads(FIXTURE_MANIFEST.read_text(encoding="utf-8"))
    manifest["manifest_id"] = "m-33333333-4444-4555-8666-777777777777"
    manifest["items"] = [
        {
            "item_id": "chaoxing:material:zip01",
            "kind": "material",
            "title": "资料包.zip",
            "folder_path": "/zip",
            "published_at": None,
            "published_at_raw": None,
            "file": {
                "rel_path": "blobs/pack.zip",
                "original_name": "资料包.zip",
                "size_bytes": len(zip_bytes),
                "sha256": zip_sha,
                "media_type": "application/zip",
            },
            "body_markdown": None,
            "attachments": [],
            "tags": ["archive"],
            "assignment": None,
            "provenance": {"external_id": "zip01", "fetched_at": "2026-12-03T18:00:00+08:00"},
        }
    ]
    manifest["tombstones"] = []
    (bundle / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    with conn:
        res_missing = inbox_service.import_manifest_bundle(conn, bundle)
    assert res_missing["created"] == 1
    assert res_missing["dependency_missing"] is True
    assert any("7-Zip" in w for w in res_missing["warnings"])

    # P1-4 回归：装回可用 7-Zip 后重跑同一 Manifest，不得被幂等跳过，应补解压成功。
    if SEVEN_ZIP_EXE.is_file():
        monkeypatch.setenv("SEVEN_ZIP_PATH", str(SEVEN_ZIP_EXE))
        with conn:
            res_recovered = inbox_service.import_manifest_bundle(conn, bundle)
        assert res_recovered["updated"] == 1 and res_recovered["archives_extracted"] == 1
        assert len(kb_index.search(conn, "probability-a", "麦克")) >= 1
        monkeypatch.setenv("SEVEN_ZIP_PATH", str(tmp_path / "no_such_7z.exe"))

    # 3. 路径穿越拦截（构造含 ../evil.txt 的归档预检输出）。
    monkeypatch.delenv("SEVEN_ZIP_PATH", raising=False)
    fake_7z = tmp_path / "7z.exe"
    fake_7z.write_bytes(b"fake")
    monkeypatch.setenv("SEVEN_ZIP_PATH", str(fake_7z))
    monkeypatch.setattr(
        archive_service,
        "_run_7z",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=[], returncode=0, stdout="Path = ../evil.txt\nSize = 12\nEncrypted = -\n\n", stderr=""
        ),
    )
    unsafe = archive_service.extract_archive_safely(zip_path, tmp_path / "out_unsafe")
    assert unsafe.status == "rejected_unsafe"

    # P1-3 回归：-mcp=936 重试失败不得因目录已被清空抛出 FileNotFoundError，应返回 failed。
    def fake_7z_mojibake_then_fail(args, *, timeout):
        if args[1] == "l":
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="Path = ok.txt\nSize = 4\nEncrypted = -\n\n", stderr="")
        if "-mcp=936" in args:
            return subprocess.CompletedProcess(args=args, returncode=2, stdout="", stderr="decode failed")
        out_dir = Path([a[2:] for a in args if a.startswith("-o")][0])
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "├╬╨.txt").write_bytes(b"data")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(archive_service, "_run_7z", fake_7z_mojibake_then_fail)
    retry_failed = archive_service.extract_archive_safely(zip_path, tmp_path / "out_mojibake_fail")
    assert retry_failed.status == "failed"

    # 4. 真实 7-Zip 存在时：验证正常嵌套 2 层解压与加密包跳过。
    if SEVEN_ZIP_EXE.is_file():
        monkeypatch.undo()
        monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
        inner_zip = tmp_path / "inner.zip"
        with zipfile.ZipFile(inner_zip, "w") as zf:
            zf.writestr("deep_note.txt", "内部笔记")
        outer_zip = tmp_path / "outer.zip"
        with zipfile.ZipFile(outer_zip, "w") as zf:
            zf.write(inner_zip, "inner.zip")
        res_ok = archive_service.extract_archive_safely(outer_zip, tmp_path / "out_nested")
        assert res_ok.status == "ok"
        assert any(p.name == "deep_note.txt" for p in res_ok.files)

        enc_7z = tmp_path / "secret.7z"
        plain = tmp_path / "secret.txt"
        plain.write_text("top secret", encoding="utf-8")
        subprocess.run(
            [str(SEVEN_ZIP_EXE), "a", "-pPass123", "-mhe=on", str(enc_7z), str(plain)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
        )
        res_enc = archive_service.extract_archive_safely(enc_7z, tmp_path / "out_enc")
        assert res_enc.status == "encrypted"
        assert res_enc.skipped_encrypted == ["secret.7z"]


def test_import_manifest_http_and_cli_exit_codes(tmp_path, monkeypatch):
    """验证 /api/courses/import-manifest HTTP 路由与 CLI --json 退出码 0/2/6/8/9 契约。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))
    monkeypatch.setattr(config, "PROJECT_ROOT", config.PROJECT_ROOT)

    bundle = tmp_path / "bundle_cli"
    _stage_fixture_bundle(bundle)

    # 1. HTTP 接口校验：非法 manifest 返回 422；合法导入与认亲查询返回 200。
    bad_bundle = tmp_path / "bad_bundle"
    bad_bundle.mkdir()
    (bad_bundle / "manifest.json").write_text('{"schema": "bad"}', encoding="utf-8")
    with TestClient(create_app()) as client:
        assert client.post("/api/courses/import-manifest", json={"bundle_dir": str(bad_bundle)}).status_code == 422
        ok = client.post("/api/courses/import-manifest", json={"bundle_dir": str(bundle)})
        assert ok.status_code == 200 and ok.json()["created"] == 3
        bindings = client.get("/api/courses/probability-a/bindings")
        assert bindings.status_code == 200 and len(bindings.json()["bindings"]) == 1

    # 2. CLI exit_code = 0 (ok)
    env = {**os.environ, "WORKBENCH_DATA_DIR": str(data_dir)}
    def run_cli(*cli_args: str, extra_env: dict[str, str] | None = None) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "backend.app.cli", *cli_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**env, **(extra_env or {})},
            stdin=subprocess.DEVNULL,
            check=False,
        )
        payload = json.loads(proc.stdout)
        _validate_cli_envelope(payload)
        return proc.returncode, payload

    code0, env0 = run_cli("import-manifest", str(bundle), "--json")
    assert code0 == 0 and env0["status"] == "ok" and env0["data"]["skipped"] == 3

    # 3. CLI exit_code = 2 (USAGE 参数错误)
    code2, env2 = run_cli("import-manifest", "--unknown-flag", "--json")
    assert code2 == 2 and env2["status"] == "error" and env2["error"]["type"] == "USAGE"

    # 4. CLI exit_code = 6 (CONTRACT_INVALID)
    code6, env6 = run_cli("import-manifest", str(bad_bundle), "--json")
    assert code6 == 6 and env6["status"] == "error" and env6["error"]["type"] == "CONTRACT_INVALID"

    # 5. CLI exit_code = 8 (DEPENDENCY_MISSING with --require-7z)
    zip_bundle = tmp_path / "zip_bundle"
    zip_bundle.mkdir()
    zb = zip_bundle / "blobs" / "a.zip"
    zb.parent.mkdir(parents=True)
    with zipfile.ZipFile(zb, "w") as zf:
        zf.writestr("a.txt", "hello")
    zbytes = zb.read_bytes()
    m_zip = json.loads(FIXTURE_MANIFEST.read_text(encoding="utf-8"))
    m_zip["manifest_id"] = "m-44444444-5555-4666-8777-888888888888"
    m_zip["items"] = [{
        "item_id": "chaoxing:material:need7z",
        "kind": "material",
        "title": "a.zip",
        "folder_path": "/zip",
        "published_at": None,
        "published_at_raw": None,
        "file": {
            "rel_path": "blobs/a.zip",
            "original_name": "a.zip",
            "size_bytes": len(zbytes),
            "sha256": _sha256_bytes(zbytes),
            "media_type": "application/zip",
        },
        "body_markdown": None,
        "attachments": [],
        "tags": ["zip"],
        "assignment": None,
        "provenance": {"external_id": "need7z", "fetched_at": "2026-12-03T18:00:00+08:00"},
    }]
    m_zip["tombstones"] = []
    (zip_bundle / "manifest.json").write_text(json.dumps(m_zip, ensure_ascii=False, indent=2), encoding="utf-8")

    code8, env8 = run_cli(
        "import-manifest", str(zip_bundle), "--require-7z", "--json",
        extra_env={"SEVEN_ZIP_PATH": str(tmp_path / "missing_7z.exe")},
    )
    assert code8 == 8 and env8["status"] == "error" and env8["error"]["type"] == "DEPENDENCY_MISSING"

    # 6. CLI exit_code = 9 (PARTIAL：同包部分成功部分非法条目)
    bad_zip_bundle = tmp_path / "partial_bundle"
    bad_zip_bundle.mkdir()
    pzb = bad_zip_bundle / "blobs" / "trav.zip"
    pzb.parent.mkdir(parents=True)
    with zipfile.ZipFile(pzb, "w") as zf:
        zf.writestr("../escape.txt", "evil")
    pz_bytes = pzb.read_bytes()
    m_part = json.loads(FIXTURE_MANIFEST.read_text(encoding="utf-8"))
    m_part["manifest_id"] = "m-55555555-6666-4777-8888-999999999999"
    m_part["items"] = [
        {
            "item_id": "chaoxing:material:travzip",
            "kind": "material",
            "title": "trav.zip",
            "folder_path": "/zip",
            "published_at": None,
            "published_at_raw": None,
            "file": {
                "rel_path": "blobs/trav.zip",
                "original_name": "trav.zip",
                "size_bytes": len(pz_bytes),
                "sha256": _sha256_bytes(pz_bytes),
                "media_type": "application/zip",
            },
            "body_markdown": None,
            "attachments": [],
            "tags": ["zip"],
            "assignment": None,
            "provenance": {"external_id": "travzip", "fetched_at": "2026-12-03T18:00:00+08:00"},
        }
    ]
    m_part["tombstones"] = []
    (bad_zip_bundle / "manifest.json").write_text(json.dumps(m_part, ensure_ascii=False, indent=2), encoding="utf-8")
    code9, env9 = run_cli("import-manifest", str(bad_zip_bundle), "--json")
    assert code9 == 9 and env9["status"] == "partial" and env9["error"]["type"] == "PARTIAL"

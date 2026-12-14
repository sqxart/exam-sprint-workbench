"""课程外部认亲绑定 (course_bindings) 与 CourseInboxManifest v1.0 幂等导入服务。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

import jsonschema
import pymupdf
from docx import Document
from jsonschema import Draft202012Validator, FormatChecker

from .. import config
from ..database import ensure_course_mutable
from ..search import kb_index
from . import archive_service
from .mirror import sync_course_mirror

_MEANINGLESS_STEM = re.compile(
    r"^(?:新建(?:文本文档|文档|表格|演示文稿|microsoft.*)?|未命名.*|无标题.*|文档\d*|附件\d*|"
    r"download(?:s)?(?:[-_\s]?\d+)?|file[-_]?\d*|image[-_]?\d*|[0-9a-f]{8,}|[0-9_-]{4,})$",
    re.I,
)
_TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".csv", ".json", ".rst"}


class ContractValidationError(ValueError):
    """Manifest 或契约载荷未通过 coursekit-contracts JSON Schema 校验。"""


class DependencyMissingError(RuntimeError):
    """严格模式下缺少必需的外部运行时依赖（如 7-Zip）。"""


def _manifest_schema_path() -> Path:
    """定位随包分发的收件清单 Schema。"""
    return config.resolve_resource_path("contracts", "schemas", "course-inbox-manifest.schema.json")


def validate_manifest_payload(payload: dict[str, Any]) -> None:
    """严格按 course-inbox-manifest.schema.json 校验清单对象。"""
    schema = json.loads(_manifest_schema_path().read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    try:
        validator.validate(payload)
    except jsonschema.ValidationError as exc:
        raise ContractValidationError(f"Manifest 契约校验失败：{exc.message}") from exc


def list_course_bindings(conn: sqlite3.Connection, course_slug: str) -> list[dict[str, Any]]:
    """列出指定课程关联的外部教学平台绑定记录。"""
    if not conn.execute("SELECT 1 FROM courses WHERE slug = ?", (course_slug,)).fetchone():
        raise KeyError("课程不存在")
    rows = conn.execute(
        "SELECT * FROM course_bindings WHERE course_slug = ? ORDER BY id",
        (course_slug,),
    ).fetchall()
    return [dict(r) for r in rows]


def upsert_course_binding(
    conn: sqlite3.Connection,
    course_slug: str,
    provider: str,
    external_course_id: str,
    external_class_id: str | None = "",
    external_course_name: str | None = "",
    semester: str | None = "",
    replay_folder: str | None = "",
) -> dict[str, Any]:
    """创建或更新 course_slug 与外部课程 ID / 班级 ID / 回放目录的认亲绑定。"""
    if not conn.execute("SELECT 1 FROM courses WHERE slug = ?", (course_slug,)).fetchone():
        raise KeyError("课程不存在")
    cls_id = (external_class_id or "").strip()
    row = conn.execute(
        """INSERT INTO course_bindings(
               course_slug, provider, external_course_id, external_class_id,
               external_course_name, semester, replay_folder
           ) VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(provider, external_course_id, external_class_id) DO UPDATE SET
               course_slug=excluded.course_slug,
               external_course_name=CASE WHEN excluded.external_course_name<>'' THEN excluded.external_course_name ELSE course_bindings.external_course_name END,
               semester=CASE WHEN excluded.semester<>'' THEN excluded.semester ELSE course_bindings.semester END,
               replay_folder=CASE WHEN excluded.replay_folder<>'' THEN excluded.replay_folder ELSE course_bindings.replay_folder END,
               updated_at=CURRENT_TIMESTAMP
           RETURNING *""",
        (
            course_slug,
            provider.strip(),
            external_course_id.strip(),
            cls_id,
            (external_course_name or "").strip(),
            (semester or "").strip(),
            (replay_folder or "").strip(),
        ),
    ).fetchone()
    return dict(row)


def _derive_slug(course_ref: dict[str, Any], conn: sqlite3.Connection) -> str:
    """为尚未建档的外部课程生成唯一本地 slug。"""
    raw_slug = (course_ref.get("course_slug") or "").strip()
    if raw_slug and re.fullmatch(r"[a-z0-9][a-z0-9-]*", raw_slug):
        candidate = raw_slug
    else:
        ext = course_ref["external"]
        digest = hashlib.sha1(f"{ext['provider']}:{ext['course_id']}:{ext.get('class_id') or ''}".encode("utf-8")).hexdigest()[:8]
        candidate = f"{ext['provider']}-{ext['course_id']}-{digest}".lower()
        candidate = re.sub(r"[^a-z0-9-]+", "-", candidate).strip("-") or f"course-{digest}"

    base = candidate
    suffix = 1
    while conn.execute("SELECT 1 FROM courses WHERE slug = ?", (candidate,)).fetchone():
        suffix += 1
        candidate = f"{base}-{suffix}"
    return candidate


def resolve_course_slug_for_manifest(
    conn: sqlite3.Connection,
    course_ref: dict[str, Any],
    *,
    course_slug_override: str | None = None,
) -> str:
    """按显式覆盖 -> course_bindings -> course_slug -> course_name 顺序认亲或自动建课。"""
    ext = course_ref["external"]
    provider = ext["provider"]
    ext_course_id = ext["course_id"]
    ext_class_id = ext.get("class_id") or ""
    course_name = course_ref["course_name"]
    semester = (course_ref.get("semester") or "").strip()

    slug: str | None = None
    if course_slug_override:
        if not conn.execute("SELECT 1 FROM courses WHERE slug = ?", (course_slug_override,)).fetchone():
            raise KeyError(f"指定的目标课程不存在：{course_slug_override}")
        slug = course_slug_override
    else:
        bound = conn.execute(
            """SELECT course_slug FROM course_bindings
               WHERE provider = ? AND external_course_id = ? AND external_class_id = ?""",
            (provider, ext_course_id, ext_class_id),
        ).fetchone()
        if bound:
            slug = bound["course_slug"]
        elif course_ref.get("course_slug"):
            existing = conn.execute(
                "SELECT slug FROM courses WHERE slug = ?",
                (course_ref["course_slug"],),
            ).fetchone()
            if existing:
                slug = existing["slug"]
        if slug is None and semester:
            by_name = conn.execute(
                "SELECT slug, semester FROM courses WHERE name = ? LIMIT 2",
                (course_name,),
            ).fetchall()
            if len(by_name) == 1 and (by_name[0]["semester"] or "").strip() == semester:
                slug = by_name[0]["slug"]
        if slug is None:
            slug = _derive_slug(course_ref, conn)
            conn.execute("INSERT INTO courses(slug, name, semester) VALUES (?, ?, ?)", (slug, course_name, semester))
            sync_course_mirror(conn, slug)

    upsert_course_binding(
        conn,
        slug,
        provider,
        ext_course_id,
        ext_class_id,
        course_name,
        semester,
    )
    return slug


def _resolve_bundle_blob(bundle_dir: Path, rel_path: str) -> Path:
    """校验清单内相对路径安全并定位到 bundle_dir 内的真实文件。"""
    if not rel_path or "\\" in rel_path or rel_path.startswith("/") or ":" in rel_path:
        raise ValueError(f"非法 blob 相对路径：{rel_path}")
    posix = PurePosixPath(rel_path)
    if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
        raise ValueError(f"blob 路径包含越界目录段：{rel_path}")
    bundle_root = bundle_dir.resolve()
    src = (bundle_root / Path(*posix.parts)).resolve()
    if not src.is_relative_to(bundle_root):
        raise ValueError(f"blob 路径逃逸出 manifest 包根目录：{rel_path}")
    if not src.is_file():
        raise FileNotFoundError(f"缺失 blob 文件：{rel_path}")
    return src


def _copy_blob_content_addressed(
    src_file: Path,
    slug: str,
    expected_sha256: str,
    original_name: str,
) -> tuple[str, str, int]:
    """将源文件按 SHA-256 内容寻址复制进 workspace_data，返回 (workspace_rel_path, sha256, size_bytes)。"""
    with src_file.open("rb") as stream:
        actual_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    if expected_sha256 and actual_sha != expected_sha256.lower():
        raise ValueError(f"blob SHA-256 校验失败：{original_name} (expected={expected_sha256}, actual={actual_sha})")

    suffix = Path(original_name).suffix.lower() or src_file.suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,12}", suffix):
        suffix = ""
    data_dir = config.get_data_dir()
    dst = config.assert_safe_write_path(
        data_dir / "courses" / slug / "inbox" / "blobs" / actual_sha[:2] / f"{actual_sha}{suffix}"
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not dst.is_file():
        tmp = config.assert_safe_write_path(dst.with_name(f".copy_{dst.name}.tmp"))
        try:
            shutil.copyfile(src_file, tmp)
            os.replace(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)
    rel = dst.resolve().relative_to(data_dir.resolve()).as_posix()
    return rel, actual_sha, dst.stat().st_size


def _copy_local_file_content_addressed(src_file: Path, slug: str, original_name: str) -> tuple[str, str, int]:
    """将解压出的本地文件按自身 SHA-256 内容寻址复制进 workspace_data。"""
    with src_file.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return _copy_blob_content_addressed(src_file, slug, digest, original_name)


def _extract_text_from_file(path: Path, max_chars: int = 20000) -> str:
    """从常见资料文件（Markdown/TXT/PDF/DOCX）提取纯文本供标题推断与全局检索。"""
    suffix = path.suffix.lower()
    try:
        if suffix in _TEXT_EXTENSIONS:
            raw = path.read_bytes()[:max_chars * 4]
            for encoding in ("utf-8", "utf-8-sig", "gb18030"):
                try:
                    return raw.decode(encoding)[:max_chars]
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", errors="replace")[:max_chars]
        if suffix == ".pdf":
            with pymupdf.open(path) as doc:
                parts = []
                for page in doc:
                    parts.append(page.get_text("text"))
                    if sum(len(p) for p in parts) >= max_chars:
                        break
                return "\n".join(parts)[:max_chars]
        if suffix == ".docx":
            doc = Document(str(path))
            return "\n".join(p.text for p in doc.paragraphs if p.text.strip())[:max_chars]
    except Exception:
        return ""
    return ""


def _is_meaningless_filename(name: str) -> bool:
    """判断文件名是否无可读语义（如纯哈希、纯数字、新建文档、未命名等）。"""
    stem = Path(name).stem.strip()
    return not stem or bool(_MEANINGLESS_STEM.fullmatch(stem))


def _infer_display_alias(original_name: str, extracted_text: str) -> str:
    """当原文件名无意义时，尝试从文件正文首行提取可读展示别名（保留原名溯源）。"""
    if not _is_meaningless_filename(original_name) or not extracted_text.strip():
        return ""
    for line in extracted_text.splitlines()[:10]:
        cleaned = re.sub(r"^[#\s>\-*•\d.、]+", "", line).strip()
        if len(cleaned) >= 2 and not _MEANINGLESS_STEM.fullmatch(cleaned):
            return cleaned[:60]
    return ""


def _resolve_workspace_file(rel_path: str) -> Path:
    """将相对 workspace_data 的路径解析为受边界保护的真实 Path。"""
    return config.assert_safe_write_path(config.get_data_dir() / Path(*PurePosixPath(rel_path).parts))


def _item_fingerprint(item: dict[str, Any]) -> str:
    """计算清单条目的内容摘要，用于判定重复导入是否完全幂等。"""
    file_blob = item.get("file") or {}
    attach_sigs = []
    for att in item.get("attachments") or []:
        if "sha256" in att:
            attach_sigs.append(f"{att['sha256']}:{att.get('original_name', '')}")
        else:
            attach_sigs.append(f"unresolved:{att.get('original_name') or ''}")
    payload = {
        "kind": item["kind"],
        "title": item["title"],
        "folder_path": item["folder_path"],
        "file_sha": file_blob.get("sha256", ""),
        "body": item.get("body_markdown") or "",
        "published_at": item.get("published_at"),
        "published_at_raw": item.get("published_at_raw"),
        "attachments": attach_sigs,
        "assignment": item.get("assignment"),
        "tags": item.get("tags") or [],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


@contextmanager
def _archive_workspace():
    """在本地数据目录暂存解压产物，继承父目录权限。"""
    root = config.assert_safe_write_path(config.get_data_dir() / ".locks" / f"inbox-{uuid4().hex}")
    root.mkdir(parents=True)
    try:
        yield root
    finally:
        shutil.rmtree(root)


def import_manifest_bundle(
    conn: sqlite3.Connection,
    bundle_dir: Path,
    *,
    course_slug_override: str | None = None,
    require_7z: bool = False,
) -> dict[str, Any]:
    """幂等导入 CourseInboxManifest v1.0 目录包，复制 blobs 至本地并写入统一检索索引。"""
    bundle_root = Path(bundle_dir).resolve()
    manifest_path = bundle_root / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"清单目录缺少 manifest.json：{bundle_root}")

    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    validate_manifest_payload(payload)
    conflicts = {item["item_id"] for item in payload["items"]}.intersection(payload["tombstones"])
    if conflicts:
        raise ContractValidationError(f"活动条目与墓碑包含相同 ID：{', '.join(sorted(conflicts))}")

    slug = resolve_course_slug_for_manifest(
        conn, payload["course_ref"], course_slug_override=course_slug_override
    )
    ensure_course_mutable(conn, slug)
    manifest_id = payload["manifest_id"]

    created = 0
    updated = 0
    skipped = 0
    tombstoned = 0
    archives_extracted = 0
    warnings: list[str] = []
    errors: list[dict[str, str]] = []
    dependency_missing = False

    for item in payload["items"]:
        item_id = item["item_id"]
        file_obj = item.get("file")
        new_sha = file_obj["sha256"].lower() if file_obj else ""
        fingerprint = _item_fingerprint(item)

        existing = conn.execute(
            "SELECT * FROM inbox_items WHERE course_slug = ? AND item_id = ?",
            (slug, item_id),
        ).fetchone()
        if existing and not existing["is_tombstoned"]:
            try:
                old_prov = json.loads(existing["provenance_json"] or "{}")
            except json.JSONDecodeError:
                old_prov = {}
            if (
                existing["sha256"] == new_sha
                and old_prov.get("_fingerprint") == fingerprint
                and existing["archive_status"] not in ("dependency_missing", "rejected_unsafe", "failed")
            ):
                skipped += 1
                continue

        rel_path = ""
        original_name = item["title"]
        media_type = "text/markdown"
        size_bytes = 0
        extracted_text = item.get("body_markdown") or ""
        archive_status = "none"
        extracted_records: list[dict[str, Any]] = []

        if file_obj:
            src_blob = _resolve_bundle_blob(bundle_root, file_obj["rel_path"])
            original_name = file_obj["original_name"]
            media_type = file_obj["media_type"]
            rel_path, new_sha, size_bytes = _copy_blob_content_addressed(
                src_blob, slug, file_obj["sha256"], original_name
            )
            local_blob = _resolve_workspace_file(rel_path)
            if Path(original_name).suffix.lower() in archive_service.SUPPORTED_ARCHIVE_SUFFIXES:
                with _archive_workspace() as tmp_dir:
                    arc_res = archive_service.extract_archive_safely(local_blob, tmp_dir)
                    warnings.extend(arc_res.warnings)
                    if arc_res.status == "dependency_missing":
                        dependency_missing = True
                        archive_status = "dependency_missing"
                        if require_7z:
                            raise DependencyMissingError(arc_res.message)
                    elif arc_res.status == "encrypted":
                        archive_status = "encrypted"
                    elif arc_res.status == "rejected_unsafe":
                        archive_status = "rejected_unsafe"
                        errors.append({"item_id": item_id, "reason": arc_res.message})
                    elif arc_res.status == "ok":
                        archive_status = "extracted"
                        archives_extracted += 1
                        for idx, extracted_file in enumerate(arc_res.files, 1):
                            ext_rel, ext_sha, ext_size = _copy_local_file_content_addressed(
                                extracted_file, slug, extracted_file.name
                            )
                            ext_local = _resolve_workspace_file(ext_rel)
                            ext_text = _extract_text_from_file(ext_local)
                            ext_alias = _infer_display_alias(extracted_file.name, ext_text)
                            extracted_records.append({
                                "idx": idx,
                                "rel_path": ext_rel,
                                "sha256": ext_sha,
                                "size_bytes": ext_size,
                                "original_name": extracted_file.name,
                                "display_alias": ext_alias,
                                "text": ext_text,
                            })
            else:
                file_text = _extract_text_from_file(local_blob)
                if file_text:
                    extracted_text = (extracted_text + "\n\n" + file_text).strip()

        stored_attachments: list[dict[str, Any]] = []
        for att in item.get("attachments") or []:
            if "rel_path" in att and "sha256" in att:
                att_src = _resolve_bundle_blob(bundle_root, att["rel_path"])
                att_rel, att_sha, att_size = _copy_blob_content_addressed(
                    att_src, slug, att["sha256"], att["original_name"]
                )
                att_local = _resolve_workspace_file(att_rel)
                att_text = _extract_text_from_file(att_local)
                if att_text:
                    extracted_text = (extracted_text + "\n\n" + att_text).strip()
                stored_attachments.append({
                    "rel_path": att_rel,
                    "original_name": att["original_name"],
                    "size_bytes": att_size,
                    "sha256": att_sha,
                    "media_type": att["media_type"],
                })
            else:
                stored_attachments.append(att)

        display_alias = _infer_display_alias(original_name, extracted_text) or _infer_display_alias(item["title"], extracted_text)
        effective_title = display_alias or item["title"]
        prov = dict(item["provenance"])
        prov["_fingerprint"] = fingerprint

        conn.execute(
            """INSERT INTO inbox_items(
                   course_slug, item_id, kind, title, display_alias, original_name, folder_path,
                   published_at, published_at_raw, sha256, rel_path, media_type, size_bytes,
                   body_markdown, attachments_json, tags_json, assignment_json, provenance_json,
                   archive_status, is_tombstoned, tombstoned_at, last_manifest_id
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,'',?)
               ON CONFLICT(course_slug, item_id) DO UPDATE SET
                   kind=excluded.kind,
                   title=excluded.title,
                   display_alias=excluded.display_alias,
                   original_name=excluded.original_name,
                   folder_path=excluded.folder_path,
                   published_at=excluded.published_at,
                   published_at_raw=excluded.published_at_raw,
                   sha256=excluded.sha256,
                   rel_path=excluded.rel_path,
                   media_type=excluded.media_type,
                   size_bytes=excluded.size_bytes,
                   body_markdown=excluded.body_markdown,
                   attachments_json=excluded.attachments_json,
                   tags_json=excluded.tags_json,
                   assignment_json=excluded.assignment_json,
                   provenance_json=excluded.provenance_json,
                   archive_status=excluded.archive_status,
                   is_tombstoned=0,
                   tombstoned_at='',
                   last_manifest_id=excluded.last_manifest_id,
                   updated_at=CURRENT_TIMESTAMP""",
            (
                slug,
                item_id,
                item["kind"],
                item["title"],
                display_alias,
                original_name,
                item["folder_path"],
                item.get("published_at") or "",
                item.get("published_at_raw") or "",
                new_sha,
                rel_path,
                media_type,
                size_bytes,
                item.get("body_markdown") or "",
                json.dumps(stored_attachments, ensure_ascii=False),
                json.dumps(item.get("tags") or [], ensure_ascii=False),
                json.dumps(item.get("assignment") or {}, ensure_ascii=False),
                json.dumps(prov, ensure_ascii=False),
                archive_status,
                manifest_id,
            ),
        )

        # 写入全局统一知识库索引（skip 加密/被拒绝且无正文条目则保留元数据）。
        kb_index.upsert(conn, kb_index.KBDocument(
            doc_id=f"inbox:{slug}:{item_id}",
            course_slug=slug,
            kind=f"inbox_{item['kind']}",
            ref_id=item_id,
            title=effective_title,
            rel_path=rel_path,
            sha256=new_sha,
            media_type=media_type,
            trust_level="teacher_official" if item["kind"] in ("notice", "assignment") else "course_inbox",
            anchor=item["folder_path"],
            content_text=extracted_text or item["title"],
            metadata={
                "item_id": item_id,
                "original_name": original_name,
                "display_alias": display_alias,
                "archive_status": archive_status,
            },
        ))
        kb_index.delete_by_ref(conn, "inbox_extracted", f"{slug}:{item_id}")
        for ext_rec in extracted_records:
            kb_index.upsert(conn, kb_index.KBDocument(
                doc_id=f"inbox_ext:{slug}:{item_id}:{ext_rec['idx']}",
                course_slug=slug,
                kind="inbox_extracted",
                ref_id=f"{slug}:{item_id}",
                title=ext_rec["display_alias"] or ext_rec["original_name"],
                rel_path=ext_rec["rel_path"],
                sha256=ext_rec["sha256"],
                media_type="text/plain",
                trust_level="course_inbox",
                anchor=f"{original_name}/{ext_rec['original_name']}",
                content_text=ext_rec["text"] or ext_rec["original_name"],
                metadata={
                    "parent_item_id": item_id,
                    "original_name": ext_rec["original_name"],
                    "display_alias": ext_rec["display_alias"],
                },
            ))

        if existing is None:
            created += 1
        else:
            updated += 1

    for tid in payload["tombstones"]:
        row = conn.execute(
            "SELECT is_tombstoned FROM inbox_items WHERE course_slug = ? AND item_id = ?",
            (slug, tid),
        ).fetchone()
        if row and not row["is_tombstoned"]:
            conn.execute(
                """UPDATE inbox_items SET is_tombstoned=1, tombstoned_at=CURRENT_TIMESTAMP,
                       last_manifest_id=?, updated_at=CURRENT_TIMESTAMP
                   WHERE course_slug = ? AND item_id = ?""",
                (manifest_id, slug, tid),
            )
            kb_index.delete(conn, f"inbox:{slug}:{tid}", soft=True)
            kb_index.delete_by_ref(conn, "inbox_extracted", f"{slug}:{tid}", soft=True)
            tombstoned += 1

    return {
        "course_slug": slug,
        "manifest_id": manifest_id,
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "tombstoned": tombstoned,
        "archives_extracted": archives_extracted,
        "dependency_missing": dependency_missing,
        "warnings": list(dict.fromkeys(warnings)),
        "errors": errors,
    }


def list_inbox_items(
    conn: sqlite3.Connection,
    course_slug: str,
    *,
    include_tombstoned: bool = False,
) -> list[dict[str, Any]]:
    """列出课程收件箱中已导入的增量资料、通知与作业。"""
    if not conn.execute("SELECT 1 FROM courses WHERE slug = ?", (course_slug,)).fetchone():
        raise KeyError("课程不存在")
    clause = "course_slug = ?" if include_tombstoned else "course_slug = ? AND is_tombstoned = 0"
    rows = conn.execute(f"SELECT * FROM inbox_items WHERE {clause} ORDER BY id DESC", (course_slug,)).fetchall()
    return [dict(r) for r in rows]

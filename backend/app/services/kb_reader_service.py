"""统一知识库阅览室服务：5 类格式预览适配与 PromptEnvelope v1.0 契约生成校验。"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import jsonschema
import pymupdf
from jsonschema import Draft202012Validator, FormatChecker

from .. import __version__, config
from .ingestion import redact_credentials
from .soffice_preview import convert_office_to_pdf_or_fallback

_CATEGORY_MAP = {
    "textbook_page": ("textbook", "指定教材"),
    "inbox_material": ("material", "课程资料"),
    "inbox_extracted": ("extracted", "归档解压"),
    "inbox_notice": ("notice", "课程通知"),
    "inbox_assignment": ("assignment", "课程作业"),
    "replay_transcript": ("replay", "回放转写"),
    "course_ppt": ("material", "课堂课件"),
}

_OFFICE_EXTS = {".docx", ".pptx", ".xlsx", ".doc", ".ppt", ".xls"}
_ARCHIVE_EXTS = {".zip", ".rar", ".7z"}
_ARCHIVE_MEDIA_TYPES = {"application/zip", "application/x-rar-compressed", "application/vnd.rar", "application/x-7z-compressed"}
_INBOX_ITEM_KINDS = {"inbox_material", "inbox_notice", "inbox_assignment"}
_READING_PRIORITY = {
    "inbox_material": 0, "course_ppt": 0, "course_source": 0, "textbook_page": 1,
    "inbox_extracted": 2, "inbox_assignment": 3, "inbox_notice": 4, "replay_transcript": 5,
}
_CHINESE_DIGITS = "零一二三四五六七八九"
_TITLE_NUMBER = re.compile(r"([0-9]+|[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九])")
_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"}
_CODE_LANGS = {
    ".ipynb": "ipynb",
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".sql": "sql",
    ".c": "c",
    ".cpp": "cpp",
    ".h": "c",
    ".hpp": "cpp",
    ".java": "java",
    ".go": "go",
    ".rs": "rust",
    ".html": "html",
    ".css": "css",
    ".sh": "bash",
    ".ps1": "powershell",
}
_MARKDOWN_EXTS = {".md", ".markdown", ".txt", ".csv", ".rst", ".log"}

_TRUST_MAP = {
    "past_exam": "past_exam",
    "teacher_must": "teacher_must",
    "teacher_official": "teacher_must",
    "homework": "homework",
    "ppt_example": "ppt_example",
    "chaoxing": "chaoxing",
    "custom": "custom",
    "textbook": "textbook",
    "replay": "replay",
    "course_inbox": "note",
    "general": "note",
    "note": "note",
}


def _require_course(conn: sqlite3.Connection, slug: str) -> sqlite3.Row:
    """确认课程存在并返回基础记录。"""
    row = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if row is None:
        raise KeyError("课程不存在")
    return row


def _prompt_schema_path() -> Path:
    """定位随包分发的提示词信封 Schema。"""
    return config.resolve_resource_path("contracts", "schemas", "prompt-envelope.schema.json")


def _infer_extension(rel_path: str, title: str, anchor: str, metadata: dict[str, Any]) -> str:
    """优先从真实路径、原始文件名与锚点识别扩展名（修复 inbox_extracted 统一标记 text/plain 的问题）。"""
    candidates = [
        rel_path,
        str(metadata.get("original_name") or ""),
        anchor,
        title,
    ]
    for cand in candidates:
        ext = Path(cand).suffix.lower()
        if ext and len(ext) <= 12:
            return ext
    return ""


def infer_preview_kind(
    rel_path: str,
    media_type: str,
    *,
    title: str = "",
    anchor: str = "",
    metadata: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """识别资产的阅览类型和代码语言。"""
    ext = _infer_extension(rel_path, title, anchor, metadata or {})
    if ext in _ARCHIVE_EXTS or media_type.split(";", 1)[0].strip().lower() in _ARCHIVE_MEDIA_TYPES:
        return "archive", ""
    if ext == ".pdf" or media_type == "application/pdf":
        return "pdf", ""
    if ext in _OFFICE_EXTS or "wordprocessingml" in media_type or "presentationml" in media_type or "spreadsheetml" in media_type:
        return "office", ""
    if ext in _IMAGE_EXTS or media_type.startswith("image/"):
        return "image", ""
    if ext in _CODE_LANGS:
        return "code_notebook", _CODE_LANGS[ext]
    if ext in _MARKDOWN_EXTS or media_type.startswith("text/"):
        return "markdown_text", ""
    return "markdown_text", ""


def _resolve_workspace_rel_path(rel_path: str) -> Path | None:
    """仅允许解析到当前 WORKBENCH_DATA_DIR 内部的真实存在文件。"""
    if not rel_path or "\\" in rel_path or rel_path.startswith("/") or ":" in rel_path:
        return None
    posix = PurePosixPath(rel_path)
    if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
        return None
    data_dir = config.get_data_dir().resolve()
    try:
        target = (data_dir / Path(*posix.parts)).resolve()
        return target if target.is_relative_to(data_dir) and target.is_file() else None
    except (OSError, ValueError, RuntimeError):
        # 损坏路径与循环链接同样视为不可用。
        return None


def _resolve_readonly_source_file(raw_path: str) -> Path | None:
    """将 course_sources 中的路径解析为位于只读回放目录或数据目录内的可读文件。"""
    if not raw_path:
        return None
    try:
        candidate = Path(raw_path).resolve()
    except OSError:
        return None
    allowed_roots = [config.get_data_dir().resolve(), config.READONLY_REPLAY_ROOT.resolve()]
    if any(candidate.is_relative_to(root) for root in allowed_roots) and candidate.is_file():
        return candidate
    return None


def _read_text_safe(path: Path, max_chars: int = 200000) -> str:
    """安全读取 UTF-8 / GB18030 文本并执行凭据脱敏。"""
    raw = path.read_bytes()[: max_chars * 4]
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return redact_credentials(raw.decode(enc)[:max_chars])
        except UnicodeDecodeError:
            continue
    return redact_credentials(raw.decode("utf-8", errors="replace")[:max_chars])


def _natural_title_key(title: str) -> tuple[str | tuple[int, str], ...]:
    """按文本与数字交替分段排序，统一中文和阿拉伯序号。"""
    parts = _TITLE_NUMBER.split(title.casefold())
    key: list[str | tuple[int, str]] = [parts[0]]
    for number, text in zip(parts[1::2], parts[2::2]):
        if number.isascii():
            # 保留任意长度数字的自然序，避免超长标题触发 int 的位数限制。
            digits = number.lstrip("0") or "0"
        else:
            left, separator, right = number.partition("十")
            value = (_CHINESE_DIGITS.index(left or "一") * 10 + _CHINESE_DIGITS.index(right or "零")
                     if separator else _CHINESE_DIGITS.index(left))
            digits = str(value)
        key.extend(((len(digits), digits), text))
    return tuple(key)


def _load_json_field(raw: str | None, container: type[dict] | type[list]) -> Any:
    """读取数据库 JSON 字段，兼容旧记录的空值和损坏数据。"""
    try:
        value = json.loads(raw or "null")
    except json.JSONDecodeError:
        return container()
    return value if isinstance(value, container) else container()


def _get_inbox_item(conn: sqlite3.Connection, slug: str, rec: dict[str, Any]) -> sqlite3.Row | None:
    """查找文档关联的有效收件箱条目，避免其他来源的同名引用串联。"""
    if rec["kind"] not in _INBOX_ITEM_KINDS:
        return None
    return conn.execute(
        "SELECT * FROM inbox_items WHERE course_slug=? AND item_id=? AND is_tombstoned=0",
        (slug, rec["ref_id"]),
    ).fetchone()


def list_kb_documents(
    conn: sqlite3.Connection,
    slug: str,
    *,
    category: str | None = None,
    q: str | None = None,
) -> dict[str, Any]:
    """列出课程统一知识库全部可阅览文档与左栏树分类计数（含回放转写只读来源）。"""
    _require_course(conn, slug)

    if q and q.strip():
        from ..search import kb_index

        hits = kb_index.search(conn, slug, q.strip(), limit=100)
        matched_ids = {h["doc_id"]: h["snippet"] for h in hits}
    else:
        matched_ids = None

    rows = conn.execute(
        """SELECT doc_id, course_slug, kind, ref_id, title, rel_path, sha256,
                  media_type, chapter_id, trust_level, anchor, content_text, metadata_json, updated_at
           FROM kb_documents
           WHERE course_slug = ? AND is_deleted = 0""",
        (slug,),
    ).fetchall()

    # 单次查询附件摘要，清单中无需检查每个附件的磁盘文件。
    attachment_counts = {}
    for row in conn.execute(
        "SELECT item_id, attachments_json FROM inbox_items WHERE course_slug=? AND is_tombstoned=0",
        (slug,),
    ):
        attachments = _load_json_field(row["attachments_json"], list)
        ready = sum(bool(att.get("rel_path")) and att.get("status") != "unresolved"
                    for att in attachments if isinstance(att, dict))
        attachment_counts[row["item_id"]] = (len(attachments), ready)

    items: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for row in rows:
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        cat_key, cat_label = _CATEGORY_MAP.get(row["kind"], ("other", row["kind"]))
        preview_kind, code_lang = infer_preview_kind(
            row["rel_path"],
            row["media_type"],
            title=row["title"],
            anchor=row["anchor"],
            metadata=meta,
        )
        counts[cat_key] = counts.get(cat_key, 0) + 1

        if matched_ids is not None and row["doc_id"] not in matched_ids:
            continue
        if category and category != "all" and cat_key != category:
            continue

        snippet = (
            matched_ids[row["doc_id"]]
            if matched_ids is not None
            else (row["content_text"] or "").strip()[:140]
        )
        attachment_count, ready_attachment_count = (0, 0)
        if row["kind"].startswith("inbox_"):
            attachment_count, ready_attachment_count = attachment_counts.get(row["ref_id"], (0, 0))
        items.append(
            {
                "doc_id": row["doc_id"],
                "course_slug": row["course_slug"],
                "kind": row["kind"],
                "category": cat_key,
                "category_label": cat_label,
                "ref_id": row["ref_id"],
                "title": row["title"] or Path(row["rel_path"] or "未命名文档").name,
                "rel_path": row["rel_path"],
                "sha256": row["sha256"],
                "media_type": row["media_type"],
                "preview_kind": preview_kind,
                "code_language": code_lang,
                "chapter_id": row["chapter_id"],
                "trust_level": row["trust_level"],
                "anchor": row["anchor"],
                "snippet": redact_credentials(snippet),
                "metadata": meta,
                "updated_at": row["updated_at"],
                "attachment_count": attachment_count,
                "ready_attachment_count": ready_attachment_count,
            }
        )

    # 补充 course_sources 中的回放转写（asr）和独立课件 PDF，确保未导入 manifest 的老课程也能在阅览室查看。
    source_rows = conn.execute(
        """SELECT id, source_file, source_type, size_bytes, metadata_json
           FROM course_sources
           WHERE course_slug = ? AND source_type IN ('asr', 'markdown')
           ORDER BY source_file""",
        (slug,),
    ).fetchall()
    q_lower = q.strip().casefold() if q and q.strip() else ""
    for srow in source_rows:
        doc_id = f"source:{srow['id']}"
        name = Path(srow["source_file"]).name
        cat_key, cat_label = ("replay", "回放转写") if srow["source_type"] == "asr" else ("material", "扫描文档")
        counts[cat_key] = counts.get(cat_key, 0) + 1
        if category and category != "all" and cat_key != category:
            continue
        if q_lower and q_lower not in name.casefold():
            continue
        items.append(
            {
                "doc_id": doc_id,
                "course_slug": slug,
                "kind": "replay_transcript" if srow["source_type"] == "asr" else "course_source",
                "category": cat_key,
                "category_label": cat_label,
                "ref_id": str(srow["id"]),
                "title": name,
                "rel_path": "",
                "sha256": "",
                "media_type": "text/plain" if srow["source_type"] == "asr" else "text/markdown",
                "preview_kind": "markdown_text",
                "code_language": "",
                "chapter_id": None,
                "trust_level": "replay" if srow["source_type"] == "asr" else "note",
                "anchor": name,
                "snippet": f"课堂只读来源（{srow['source_type']}）",
                "metadata": {"source_id": int(srow["id"]), "size_bytes": int(srow["size_bytes"])},
                "updated_at": "",
                "attachment_count": 0,
                "ready_attachment_count": 0,
            }
        )

    items.sort(key=lambda item: (
        _READING_PRIORITY.get(item["kind"], 6), _natural_title_key(item["title"]), item["doc_id"],
    ))
    return {
        "course_slug": slug,
        "total": len(items),
        "categories": counts,
        "items": items,
    }


def _resolve_doc_record(conn: sqlite3.Connection, slug: str, doc_id: str) -> tuple[dict[str, Any], Path | None]:
    """读取 kb_documents 或 course_sources 虚拟文档并返回 (元数据字典, 安全本地文件路径)。"""
    _require_course(conn, slug)
    if doc_id.startswith("source:"):
        try:
            source_id = int(doc_id.split(":", 1)[1])
        except ValueError as exc:
            raise KeyError("文档标识无效") from exc
        srow = conn.execute(
            "SELECT * FROM course_sources WHERE course_slug=? AND id=?",
            (slug, source_id),
        ).fetchone()
        if srow is None:
            raise KeyError("知识库文档不存在")
        file_path = _resolve_readonly_source_file(srow["source_file"])
        text = _read_text_safe(file_path) if file_path else ""
        return (
            {
                "doc_id": doc_id,
                "course_slug": slug,
                "kind": "replay_transcript" if srow["source_type"] == "asr" else "course_source",
                "ref_id": str(source_id),
                "title": Path(srow["source_file"]).name,
                "rel_path": "",
                "sha256": "",
                "media_type": "text/plain" if srow["source_type"] == "asr" else "text/markdown",
                "chapter_id": None,
                "trust_level": "replay" if srow["source_type"] == "asr" else "note",
                "anchor": Path(srow["source_file"]).name,
                "content_text": text,
                "metadata": {"source_id": source_id, "readonly": True},
            },
            file_path,
        )

    row = conn.execute(
        "SELECT * FROM kb_documents WHERE course_slug=? AND doc_id=? AND is_deleted=0",
        (slug, doc_id),
    ).fetchone()
    if row is None:
        raise KeyError("知识库文档不存在")
    try:
        meta = json.loads(row["metadata_json"] or "{}")
    except json.JSONDecodeError:
        meta = {}
    file_path = _resolve_workspace_rel_path(row["rel_path"])
    record = {
        "doc_id": row["doc_id"],
        "course_slug": row["course_slug"],
        "kind": row["kind"],
        "ref_id": row["ref_id"],
        "title": row["title"],
        "rel_path": row["rel_path"],
        "sha256": row["sha256"],
        "media_type": row["media_type"],
        "chapter_id": row["chapter_id"],
        "trust_level": row["trust_level"],
        "anchor": row["anchor"],
        "content_text": redact_credentials(row["content_text"] or ""),
        "metadata": meta,
    }
    return record, file_path


def _parse_ipynb_cells(raw_text: str) -> list[dict[str, Any]]:
    """结构化解析 Jupyter Notebook (.ipynb) 的 Markdown / Code / Output 单元。"""
    try:
        nb = json.loads(raw_text)
    except json.JSONDecodeError:
        return [{"cell_type": "raw", "source": raw_text, "outputs": []}]
    cells: list[dict[str, Any]] = []
    for cell in nb.get("cells") or []:
        ctype = cell.get("cell_type") or "code"
        src = cell.get("source") or []
        source_text = "".join(src) if isinstance(src, list) else str(src)
        outputs_text: list[str] = []
        for out in cell.get("outputs") or []:
            otype = out.get("output_type")
            if otype == "stream":
                txt = out.get("text") or []
                outputs_text.append("".join(txt) if isinstance(txt, list) else str(txt))
            elif otype in ("execute_result", "display_data"):
                data = out.get("data") or {}
                txt = data.get("text/plain") or ""
                if txt:
                    outputs_text.append("".join(txt) if isinstance(txt, list) else str(txt))
            elif otype == "error":
                outputs_text.append(f"{out.get('ename', 'Error')}: {out.get('evalue', '')}")
        cells.append(
            {
                "cell_type": ctype,
                "source": redact_credentials(source_text),
                "outputs": [redact_credentials(o) for o in outputs_text if o],
            }
        )
    return cells


def get_kb_document_detail(conn: sqlite3.Connection, slug: str, doc_id: str) -> dict[str, Any]:
    """返回文档预览载荷、收件箱附件和归档子文件。"""
    rec, file_path = _resolve_doc_record(conn, slug, doc_id)
    preview_kind, code_lang = infer_preview_kind(
        rec["rel_path"],
        rec["media_type"],
        title=rec["title"],
        anchor=rec["anchor"],
        metadata=rec["metadata"],
    )
    cat_key, cat_label = _CATEGORY_MAP.get(rec["kind"], ("other", rec["kind"]))
    encoded_id = quote(doc_id, safe="")
    document_url = f"/api/courses/{slug}/kb/documents/{encoded_id}"
    file_url = f"{document_url}/file" if file_path else ""

    published_at = archive_status = ""
    assignment_meta = None
    attachments = []
    extracted_children = []
    inbox_item = _get_inbox_item(conn, slug, rec)
    if inbox_item is not None:
        published_at = inbox_item["published_at"] or inbox_item["published_at_raw"] or ""
        archive_status = inbox_item["archive_status"] or ""
        if rec["kind"] == "inbox_assignment":
            assignment_meta = _load_json_field(inbox_item["assignment_json"], dict) or None
        for index, raw_att in enumerate(_load_json_field(inbox_item["attachments_json"], list)):
            # URL 使用原数组下标，缺失或损坏的条目也保留位置。
            att = raw_att if isinstance(raw_att, dict) else {}
            rel_path = att.get("rel_path") or ""
            ready = isinstance(rel_path, str) and _resolve_workspace_rel_path(rel_path) is not None
            att_url = f"{document_url}/attachments/{index}" if ready else ""
            preview, language = ("", "")
            reason = str(att.get("reason") or "")
            if ready:
                preview, language = infer_preview_kind(
                    rel_path, att.get("media_type") or "", title=att.get("original_name") or "",
                )
            elif att.get("status") != "unresolved":
                reason = f"{reason}；本地附件文件暂不可用" if reason else "本地附件文件暂不可用"
            attachments.append({
                **att,
                "index": index,
                "status": "ready" if ready else "unresolved",
                "reason": redact_credentials(reason),
                "preview_kind": preview,
                "code_language": language,
                "file_url": att_url,
                "download_url": f"{att_url}?download=1" if att_url else "",
            })

    if preview_kind == "archive" or archive_status == "extracted":
        rows = conn.execute(
            """SELECT doc_id, title, media_type, anchor, rel_path, metadata_json FROM kb_documents
               WHERE course_slug=? AND kind='inbox_extracted' AND ref_id=? AND is_deleted=0 ORDER BY doc_id""",
            (slug, f"{slug}:{rec['ref_id']}"),
        )
        for row in rows:
            child_preview, _ = infer_preview_kind(
                row["rel_path"], row["media_type"], title=row["title"], anchor=row["anchor"],
                metadata=_load_json_field(row["metadata_json"], dict),
            )
            child = {key: row[key] for key in ("doc_id", "title", "media_type", "anchor")}
            extracted_children.append(child | {"preview_kind": child_preview})
        extracted_children.sort(key=lambda child: _natural_title_key(child["title"]))

    pages: list[dict[str, Any]] = []
    notebook_cells: list[dict[str, Any]] = []
    office_preview_url = ""
    full_text = rec["content_text"]

    if preview_kind == "pdf" and file_path is not None:
        try:
            with pymupdf.open(file_path) as pdf_doc:
                for idx, page in enumerate(pdf_doc, start=1):
                    pages.append({"page_num": idx, "text": redact_credentials(page.get_text("text") or "")})
                    if idx >= 120:
                        break
        except Exception:
            pages = []
        if pages and not full_text.strip():
            full_text = "\n\n".join(f"[第 {p['page_num']} 页]\n{p['text']}" for p in pages if p["text"].strip())
    elif preview_kind == "office" and file_path is not None:
        office_preview_url = f"/api/courses/{slug}/kb/documents/{encoded_id}/office-preview"
    elif preview_kind == "code_notebook":
        raw_code = _read_text_safe(file_path) if file_path is not None else full_text
        full_text = raw_code
        if code_lang == "ipynb":
            notebook_cells = _parse_ipynb_cells(raw_code)
    elif preview_kind == "markdown_text" and file_path is not None:
        ext = file_path.suffix.lower()
        if ext in _MARKDOWN_EXTS:
            full_text = _read_text_safe(file_path)

    return {
        **rec,
        "category": cat_key,
        "category_label": cat_label,
        "preview_kind": preview_kind,
        "code_language": code_lang,
        "has_file": file_path is not None,
        "file_url": file_url,
        "download_url": f"{file_url}?download=1" if file_url else "",
        "published_at": published_at,
        "archive_status": archive_status,
        "assignment_meta": assignment_meta,
        "attachments": attachments,
        "extracted_children": extracted_children,
        "office_preview_url": office_preview_url,
        "content_text": full_text,
        "pages": pages,
        "notebook_cells": notebook_cells,
    }


def get_kb_document_attachment_file(
    conn: sqlite3.Connection, slug: str, doc_id: str, att_index: int,
) -> tuple[Path, str, str]:
    """按原始下标读取本地附件，并返回文件路径、媒体类型和文件名。"""
    rec, _ = _resolve_doc_record(conn, slug, doc_id)
    inbox_item = _get_inbox_item(conn, slug, rec)
    attachments = _load_json_field(inbox_item["attachments_json"], list) if inbox_item is not None else []
    if not 0 <= att_index < len(attachments) or not isinstance(attachments[att_index], dict):
        raise KeyError("该文档没有指定下标的附件")
    att = attachments[att_index]
    rel_path = att.get("rel_path")
    if not isinstance(rel_path, str) or not rel_path:
        raise FileNotFoundError("该附件没有本地文件")
    # 与详情共享路径解析，禁止父路径和通过链接访问数据目录之外的文件。
    file_path = _resolve_workspace_rel_path(rel_path)
    if file_path is None:
        raise FileNotFoundError("本地附件文件暂不可用")
    filename = att.get("original_name") or file_path.name
    guessed, _ = mimetypes.guess_type(filename)
    return file_path, guessed or att.get("media_type") or "application/octet-stream", filename


def get_kb_document_file(conn: sqlite3.Connection, slug: str, doc_id: str) -> tuple[Path, str, str]:
    """定位文档原始本地文件并返回 (Path, media_type, download_filename)。"""
    rec, file_path = _resolve_doc_record(conn, slug, doc_id)
    if file_path is None:
        raise FileNotFoundError("该文档没有关联的本地原件")
    guessed, _ = mimetypes.guess_type(rec["metadata"].get("original_name") or file_path.name)
    media_type = guessed or rec["media_type"] or "application/octet-stream"
    if media_type == "text/plain" and file_path.suffix.lower() == ".pdf":
        media_type = "application/pdf"
    filename = rec["metadata"].get("original_name") or rec["title"] or file_path.name
    return file_path, media_type, filename


def get_kb_office_preview(
    conn: sqlite3.Connection,
    slug: str,
    doc_id: str,
    *,
    warmup_timeout: float = 120.0,
    normal_timeout: float = 45.0,
    soffice_bin: str | None = None,
) -> dict[str, Any]:
    """执行 Office 文档安全转 PDF 预览或自动降级 Markdown 简化预览。"""
    rec, file_path = _resolve_doc_record(conn, slug, doc_id)
    if file_path is None:
        raise FileNotFoundError("该 Office 文档没有关联的本地原件")
    res = convert_office_to_pdf_or_fallback(
        file_path,
        sha256=rec["sha256"],
        warmup_timeout=warmup_timeout,
        normal_timeout=normal_timeout,
        soffice_bin=soffice_bin,
    )
    encoded_id = quote(doc_id, safe="")
    if res["mode"] == "pdf":
        res["pdf_url"] = f"/api/courses/{slug}/kb/documents/{encoded_id}/office-preview?raw=1"
    return res


def build_prompt_envelope(
    conn: sqlite3.Connection,
    slug: str,
    *,
    task_kind: str = "explain",
    instruction_markdown: str = "",
    doc_id: str | None = None,
    question_id: int | None = None,
    max_chars: int = 8000,
) -> dict[str, Any]:
    """按 PromptEnvelope v1.0 契约组装无密钥 AI 上下文信封并经 JSON Schema 严格校验。"""
    course = _require_course(conn, slug)
    context_items: list[dict[str, Any]] = []
    assets: list[dict[str, str]] = []

    if doc_id:
        detail = get_kb_document_detail(conn, slug, doc_id)
        raw_body = detail["content_text"] or detail["title"]
        truncated = len(raw_body) > max_chars
        body = redact_credentials(raw_body[:max_chars])
        trust = _TRUST_MAP.get(detail["trust_level"], "note")
        context_items.append(
            {
                "ref_id": detail["doc_id"],
                "title": redact_credentials(detail["title"] or detail["doc_id"]),
                "trust": trust,
                "locator": {
                    "page": 1 if detail["pages"] else None,
                    "timestamp_ms": None,
                    "anchor": redact_credentials(detail["anchor"] or detail["rel_path"] or "") or None,
                },
                "content_markdown": body,
                "truncated": truncated,
            }
        )
        rel_path = detail["rel_path"]
        sha = (detail["sha256"] or "").lower()
        if rel_path and len(sha) == 64 and all(ch in "0123456789abcdef" for ch in sha):
            assets.append(
                {
                    "rel_path": rel_path,
                    "media_type": detail["media_type"] or "application/octet-stream",
                    "sha256": sha,
                }
            )

    if question_id is not None:
        qrow = conn.execute(
            "SELECT * FROM quiz_questions WHERE course_slug=? AND id=?",
            (slug, question_id),
        ).fetchone()
        if qrow is None:
            raise KeyError("题目不存在")
        from .triple_hit_service import resolve_question_source_kind

        trust = _TRUST_MAP.get(resolve_question_source_kind(qrow), "custom")
        q_body = f"题型：{qrow['question_type']}\n题干：{qrow['stem']}\n答案：{qrow['answer_json']}\n解析：{qrow['explanation']}"
        context_items.append(
            {
                "ref_id": f"quiz:{question_id}",
                "title": redact_credentials(f"题目 #{question_id} ({qrow['section_label'] or trust})"),
                "trust": trust,
                "locator": {"page": None, "timestamp_ms": None, "anchor": redact_credentials(qrow["section_label"] or "") or None},
                "content_markdown": redact_credentials(q_body[:max_chars]),
                "truncated": len(q_body) > max_chars,
            }
        )

    # 补充课程考纲边界提示，避免外部 AI 超纲展开。
    excluded = [
        r["title"]
        for r in conn.execute(
            "SELECT title FROM chapters WHERE course_slug=? AND syllabus_status='excluded' ORDER BY sort_order",
            (slug,),
        ).fetchall()
    ]
    default_instruction = (
        f"请基于所附《{course['name']}》真实课程资料作答。"
        + (f"严禁引入以下本校不考章节：{', '.join(excluded)}。" if excluded else "")
        + "严禁编造未提供的真题或引用来源。"
    )
    instruction = redact_credentials((instruction_markdown or "").strip() or default_instruction)

    total_chars = sum(len(item["content_markdown"]) for item in context_items) + len(instruction)
    envelope = {
        "schema": "coursekit/prompt-envelope",
        "schema_version": "1.0",
        "envelope_id": f"env_{uuid4().hex[:16]}",
        "created_at": datetime.now(UTC).isoformat(),
        "producer": {"name": "coursehub", "version": __version__},
        "task": {
            "kind": task_kind,
            "instruction_markdown": instruction,
            "output_contract": {
                "format": "markdown",
                "json_schema_ref": None,
                "max_chars": max_chars,
            },
        },
        "context": context_items,
        "assets": assets,
        "constraints": {
            "language": "zh-CN",
            "cite_sources": True,
            "forbid_fabricated_questions": True,
        },
        "budget": {
            "est_tokens": max(1, total_chars // 2),
            "truncation_policy": "drop_low_trust_first",
        },
        "delivery": {
            "mode": "clipboard",
            "provider": None,
            "model": None,
        },
        "privacy": {
            "redaction_profile": "v1",
            "contains_personal_data": False,
        },
    }

    schema = json.loads(_prompt_schema_path().read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    try:
        validator.validate(envelope)
    except jsonschema.ValidationError as exc:
        raise ValueError(f"PromptEnvelope 契约校验失败：{exc.message}") from exc

    prompt_lines = [
        f"# {course['name']} · CourseKit AI 上下文信封",
        "",
        "## 任务指令",
        instruction,
        "",
        "## 约束",
        "- 仅依据下文真实课堂资料回答并标注来源锚点；严禁编造题目或引用。",
    ]
    for item in context_items:
        prompt_lines.extend(
            [
                "",
                f"### [{item['trust']}] {item['title']}",
                f"- 定位：{item['locator']['anchor'] or item['ref_id']}",
                "",
                item["content_markdown"],
            ]
        )
    prompt_lines.extend(
        [
            "",
            "---",
            "```json",
            json.dumps(envelope, ensure_ascii=False, indent=2),
            "```",
        ]
    )

    return {
        "envelope": envelope,
        "formatted_prompt": "\n".join(prompt_lines),
    }

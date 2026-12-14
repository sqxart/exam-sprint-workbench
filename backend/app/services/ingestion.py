"""只读扫描课堂资料，维护来源索引并将原文和离线补丁归入课程档案。"""

import json
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from zipfile import BadZipFile

import pymupdf
from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from lxml.etree import XMLSyntaxError

from ..database import CourseArchivedError, ensure_course_mutable
from ..models.schemas import CourseProfile, EvidenceItem, OfflineProfilePatchRequest, ScanDirectoryResult
from .mirror import load_course_profile, sync_course_mirror

_MANIFEST_ROW = re.compile(
    r"^\s*\[([^\]]+)\]\s+(?:课堂录制\s*)?(?:(\d{4})-?)?(\d{2})-?(\d{2})(?!\d)"
)
_TIMESTAMP = re.compile(r"^\s*==\s*\[\d+\]\s*(?:起点\s*)?(\d{1,2}:\d{2}(?::\d{2})?)\s*==\s*")
_EXAM = re.compile(r"考试|期末|考纲|必考|不考|不[会用]考|会考|考点|重点|考查|考察|题型|计算器|开卷|闭卷")
_SENTENCE = re.compile(r"[^。！？!?]+[。！？!?]*")
_CREDENTIAL = re.compile(
    r"\bcookie[ \t]*[:：][ \t]*[^\r\n。！？]*|"
    r"\bauthorization[ \t]*[:：][ \t]*[^\r\n。！？]*|"
    r"\bbearer[ \t]+[a-z0-9._~+/=-]+|"
    r"(?<![a-z0-9_-])sk-[a-z0-9_.-]+|"
    r"(?<![a-z0-9_-])(?:x[-_]?)?(?:api[-_]?key|access[-_]?token|secret[-_]?key|auth[-_]?token)[ \t]*[:：=][ \t]*(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s&;,，；。！？]+)",
    re.I | re.ASCII,
)
_TYPES = {".txt": "asr", ".md": "markdown", ".pdf": "pdf", ".docx": "docx",
          ".ppt": "ppt", ".pptx": "ppt", ".jpg": "image", ".jpeg": "image", ".png": "image"}


def redact_credentials(text: str) -> str:
    """将材料中的认证头、密钥和 Cookie 整段替换为公开占位符。"""
    return _CREDENTIAL.sub("[REDACTED]", text)


_redact = redact_credentials


def _read_text(path: Path) -> str:
    """读取带或不带 BOM 的 UTF-8 原文，兼容旧版 Windows 中文文本。"""
    data = path.read_bytes()
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("gb18030")


def parse_video_manifest(manifest_path: Path) -> dict[str, dict]:
    """按课次标题统计数量与起止日期，忽略视频地址。"""
    dates = {}
    for line in _read_text(manifest_path).splitlines():
        match = _MANIFEST_ROW.match(line)
        if match:
            name, year, month, day = match.groups()
            dates.setdefault(name.strip(), []).append((year, f"{month}-{day}"))
    courses = {}
    for name, sessions in dates.items():
        # 简写课次没有年份，混合清单统一按月日比较，避免猜测年份。
        full_dates = all(year for year, _ in sessions)
        ordered = [f"{year}-{day}" if full_dates else day for year, day in sessions]
        courses[name] = {"count": len(ordered), "date_start": min(ordered), "date_end": max(ordered)}
    return courses


def extract_text_from_file(path: Path) -> tuple[str, dict]:
    """提取文本；PDF 以换页符保留页界，纯扫描件保留页数供人工核对。"""
    suffix = path.suffix.lower()
    if suffix in (".txt", ".md"):
        return _read_text(path), {}
    if suffix == ".pdf":
        with pymupdf.open(path) as doc:
            pages = [page.get_text() for page in doc]
        text = "\f".join(pages)
        return text, {"page_count": len(pages), "is_scanned_pdf": not bool(text.strip())}
    if suffix == ".docx":
        blocks = []
        for block in Document(path).iter_inner_content():
            if isinstance(block, Table):
                blocks.extend("\t".join(cell.text for cell in row.cells) for row in block.rows)
            else:
                blocks.append(block.text)
        return "\n".join(blocks), {}
    raise ValueError(f"不支持的文本格式：{suffix}")


def located_lines(text: str, source_type: str) -> Iterator[tuple[str, str]]:
    """逐行恢复转写时间戳、PDF 页码或原始行号。"""
    for page, content in enumerate(text.split("\f"), start=1):
        timestamp = ""
        for number, line in enumerate(content.splitlines(), start=1):
            match = _TIMESTAMP.match(line)
            if match:
                timestamp = match[1]
                line = line[match.end():]
            locator = f"p{page} L{number}" if source_type == "pdf" else timestamp or f"L{number}"
            if line.strip():
                yield locator, line.strip()


def extract_exam_evidence_from_text(
    text: str, source_file: str, source_type: str, max_items: int = 8,
) -> list[dict]:
    """截取含考试信息的完整原句，同一句在同一定位只记录一次。"""
    items = []
    seen = set()
    for locator, line in located_lines(text, source_type):
        if len(items) >= max_items:
            break
        if not _EXAM.search(line):
            continue
        for match in _SENTENCE.finditer(_redact(line)):
            quote = match[0].strip()
            if not _EXAM.search(quote) or (locator, quote) in seen:
                continue
            seen.add((locator, quote))
            items.append(dict(source_file=source_file, source_type=source_type, locator=locator, quote=quote))
            if len(items) == max_items:
                break
    return items


def _store_evidence(conn, slug, chapter_id, item: EvidenceItem, origin="profile") -> int:
    """利用数据库唯一约束对带或不带章节的证据去重。"""
    source, locator, quote = map(_redact, (item.source_file, item.locator, item.quote))
    values = (slug, chapter_id, _redact(item.source_type), source, locator, quote, origin)
    cursor = conn.execute(
        """INSERT INTO evidence_items(course_slug, chapter_id, source_type, source_file, locator, quote, origin)
           VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""", values,
    )
    if cursor.rowcount == 0 and origin == "profile":
        # 明确导入的证据独立于扫描缓存，后续重扫仍保留。
        conn.execute("""UPDATE evidence_items SET origin='profile' WHERE course_slug=?
                        AND chapter_id IS ? AND source_file=? AND locator=? AND quote=? AND origin='scan'""",
                     (slug, chapter_id, source, locator, quote))
    return cursor.rowcount


def _scan_file(conn, slug, path, kind, course, incremental, result):
    """对一份已变化的文件重建来源统计与扫描证据。"""
    stat = path.stat()
    filename = _redact(str(path))
    previous = conn.execute(
        "SELECT size_bytes, mtime_ns, source_type FROM course_sources WHERE course_slug=? AND source_file=?",
        (slug, filename),
    ).fetchone()
    if incremental and previous and tuple(previous) == (stat.st_size, stat.st_mtime_ns, kind):
        result.skipped_files += 1
        return
    items = []
    metadata = {}
    if kind == "manifest":
        stats = parse_video_manifest(path)
        metadata = next((stats[key] for key in (course["name"], course["short_name"], slug) if key in stats), {})
        if not metadata and not previous:
            return
    elif kind in ("pdf", "asr", "docx", "markdown"):
        text, metadata = extract_text_from_file(path)
        items = extract_exam_evidence_from_text(text, filename, kind)
    # 解析成功后再写数据库；修改原文时清除已经失效的自动摘录。
    fresh = {(item["locator"], item["quote"]) for item in items}
    old = conn.execute("""SELECT id, locator, quote FROM evidence_items
                          WHERE course_slug=? AND source_file=? AND origin='scan'""", (slug, filename))
    conn.executemany("DELETE FROM evidence_items WHERE id=?",
                     [(r["id"],) for r in old if (r["locator"], r["quote"]) not in fresh])
    conn.execute(
        """INSERT INTO course_sources(course_slug, source_file, source_type, size_bytes, mtime_ns, metadata_json)
           VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(course_slug, source_file) DO UPDATE SET
           source_type=excluded.source_type, size_bytes=excluded.size_bytes,
           mtime_ns=excluded.mtime_ns, metadata_json=excluded.metadata_json""",
        (slug, filename, kind, stat.st_size, stat.st_mtime_ns, json.dumps(metadata, ensure_ascii=False)),
    )
    for item in items:
        result.evidence_added += _store_evidence(conn, slug, None, EvidenceItem(**item), "scan")
    result.scanned_files += 1


def scan_and_ingest_course(
    conn: sqlite3.Connection, slug: str, target_dirs: list[Path], manifest_path: Path | None = None,
    incremental: bool = True,
) -> ScanDirectoryResult:
    """只读枚举资料；单份原件损坏时报告文件名，保留上次成功读取的版本。"""
    course = ensure_course_mutable(conn, slug)
    result = ScanDirectoryResult(course_slug=slug)
    files = {}
    for root in target_dirs:
        if root.is_file():
            candidates = [root]
        elif root.is_dir():
            candidates = root.rglob("*")
        else:
            result.errors.append(f"找不到资料目录：{root}")
            continue
        for path in candidates:
            kind = _TYPES.get(path.suffix.lower())
            if kind and path.is_file() and not path.name.startswith("~$"):
                files[path.resolve()] = kind
    if manifest_path is not None:
        files[manifest_path.resolve()] = "manifest"
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        for path, kind in sorted(files.items()):
            try:
                _scan_file(conn, slug, path, kind, course, incremental, result)
            except (OSError, UnicodeError, pymupdf.FileDataError, PackageNotFoundError,
                    BadZipFile, XMLSyntaxError, KeyError, ValueError) as exc:
                result.errors.append(f"{redact_credentials(str(path))}（{type(exc).__name__}）")
        if result.scanned_files:
            conn.execute("UPDATE courses SET updated_at=CURRENT_TIMESTAMP WHERE slug=?", (slug,))
    sync_course_mirror(conn, slug)
    return result


def _apply_patch(conn, slug: str, patch: OfflineProfilePatchRequest) -> None:
    """在调用方事务内按稳定章节编号局部更新，仅使用模型已验证的列名。"""
    current = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if current is None:
        raise KeyError(f"课程不存在：{slug}")
    raw_course = patch.course.model_dump(exclude_unset=True)
    if int(current["is_archived"] or 0) == 1:
        # 已归档课程仅允许显式传 is_archived=False 解除归档，其余写操作一律拦截。
        if patch.chapters or patch.evidence_items or raw_course.get("is_archived") is not False:
            raise CourseArchivedError("课程已归档，请先取消归档后再修改")
    before = conn.total_changes
    course = {}
    for key, value in raw_course.items():
        if key == "is_archived":
            db_val = 1 if value else 0
            if int(current[key] or 0) != db_val:
                course[key] = db_val
        elif current[key] != value:
            course[key] = value
    if course:
        columns = ", ".join(f"{key}=?" for key in course)
        conn.execute(f"UPDATE courses SET {columns} WHERE slug=?", (*course.values(), slug))
    for chapter in patch.chapters:
        row = conn.execute("SELECT * FROM chapters WHERE course_slug=? AND chapter_code=?",
                           (slug, chapter.chapter_code)).fetchone()
        fields = chapter.model_dump(exclude_unset=True, exclude={"chapter_code", "evidence_items"})
        values = {}
        for key, value in fields.items():
            if isinstance(value, list):
                values[key + "_json"] = json.dumps(value, ensure_ascii=False)
            else:
                values[key] = value
        if row is None:
            if "title" not in values:
                raise ValueError(f"新增章节 {chapter.chapter_code} 缺少标题")
            values.update(course_slug=slug, chapter_code=chapter.chapter_code)
            placeholders = ", ".join("?" for _ in values)
            chapter_id = conn.execute(
                f"INSERT INTO chapters({', '.join(values)}) VALUES ({placeholders})", tuple(values.values()),
            ).lastrowid
        else:
            chapter_id = row["id"]
            if any(row[key] != value for key, value in values.items()):
                columns = ", ".join(f"{key}=?" for key in values)
                conn.execute(f"UPDATE chapters SET {columns} WHERE id=?", (*values.values(), chapter_id))
        for item in chapter.evidence_items:
            _store_evidence(conn, slug, chapter_id, item)
    for item in patch.evidence_items:
        _store_evidence(conn, slug, item.chapter_id, item)
    if conn.total_changes != before:
        conn.execute("UPDATE courses SET updated_at=CURRENT_TIMESTAMP WHERE slug=?", (slug,))


def apply_offline_profile_patch(
    conn: sqlite3.Connection, slug: str, patch: OfflineProfilePatchRequest,
) -> CourseProfile:
    """原子应用外部 AI 返回的课程补丁，发布镜像并返回最新档案。"""
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        _apply_patch(conn, slug, patch)
    sync_course_mirror(conn, slug)
    return load_course_profile(conn, slug)

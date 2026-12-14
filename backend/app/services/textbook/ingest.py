"""教材章节入库、补页和全文检索。"""

import gc
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import ExitStack, contextmanager
from itertools import islice
from pathlib import Path

import pymupdf

from ... import config
from ...models.schemas import (
    TextbookChapterDetail, TextbookChapterSummary, TextbookIngestResult, TextbookSearchHit,
)
from ...search import kb_index
from ...search.tokens import _HAN, _index_tokens, _token_runs
from . import converters
from .clues import _book_row, get_textbook_chapter
from .converters import (
    _CHAPTER_HEADING, _CONVERTERS, _LOCAL_BACKEND, _chapter_numbers, _compact, _source_pages,
    _title_affinity,
)


def _match_course_chapter(conn, slug: str, chapter_code: str, title: str) -> sqlite3.Row | None:
    """按章名匹配本校章节，用相同章码区分近似标题并兼容合并章。"""
    best, best_score = None, 0.0
    codes = _chapter_numbers(chapter_code)
    for chapter in conn.execute("SELECT * FROM chapters WHERE course_slug=? ORDER BY sort_order,id", (slug,)):
        same_code = chapter["chapter_code"].casefold() == chapter_code.casefold() and bool(chapter_code)
        same_number = bool(codes.intersection(_chapter_numbers(chapter["chapter_code"])))
        score = _title_affinity(title, chapter["title"])
        if score >= 0.57 or same_code or same_number:
            rank = (score if score >= 0.57 else 0) + (0.12 if same_code or same_number else 0)
            if rank > best_score:
                best, best_score = chapter, rank
    return best


def _atomic_bytes(path: Path, content: bytes) -> Path:
    """在白名单目录中写临时文件，并以一次替换发布图片。"""
    target = config.assert_safe_write_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            file.write(content)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def _artifact_path(slug: str, *parts) -> Path:
    """按课程限定教材写入范围，拒绝经目录链接或文件链接重定向产物。"""
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) is None:
        raise ValueError("课程标识无效")
    root = config.get_data_dir() / "courses" / slug / "textbook"
    target = root.joinpath(*parts)
    resolved = config.assert_safe_write_path(target)
    if not target.is_relative_to(root) or ".." in target.parts or resolved != target:
        raise PermissionError("教材写入路径须位于该课程的教材目录内，且不能经链接重定向")
    return resolved


def _book_folder(conn, book) -> Path:
    """首本书使用课程教材根目录，同课其他版本使用独立目录。"""
    slug = book["course_slug"]
    root = _artifact_path(slug)
    first = conn.execute("SELECT MIN(id) FROM course_textbooks WHERE course_slug=?",
                         (book["course_slug"],)).fetchone()[0]
    alternate = root / f"book-{book['id']}"
    folder = root if book["id"] == first else alternate
    if book["index_md_path"]:
        folder = Path(book["index_md_path"]).parent
    folder = _artifact_path(slug, folder)
    if folder != alternate and not (book["id"] == first and folder == root):
        raise ValueError("教材输出目录与当前课程不符")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@contextmanager
def _write_transaction(conn):
    """串行提交一个可独立恢复的分片或一次章节发布。"""
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        yield


def _boundaries(conn, book, toc, total, *, skeleton=False):
    """按书签、官方目录和正文标题依次确定真实章节起页。"""
    official = json.loads(book["official_toc_json"])
    boundaries = []
    valid = [(level, title.strip(), page) for level, title, page in toc if 1 <= page <= total]
    if valid:
        chapter_levels = [level for level, title, _ in valid if _CHAPTER_HEADING.fullmatch(title)]
        level_used = min(chapter_levels or [level for level, _, _ in valid])
        for level, title, page in valid:
            if level == level_used:
                heading = _CHAPTER_HEADING.fullmatch(title)
                code = heading["code"] if heading else ""
                name = (heading["title"].strip() or title) if heading else title
                boundaries.append((page, code, name))
    elif official:
        boundaries = [(entry["page_start"], entry.get("chapter_code", ""), entry["title"]) for entry in official
                      if skeleton or entry["page_start"] <= total]
        if skeleton:
            # 无页码的目录经常将多章起页都记为 1，仍须逐条保留目录顺序。
            return boundaries
    if skeleton and not boundaries:
        chapters = conn.execute("SELECT chapter_code,title FROM chapters WHERE course_slug=? ORDER BY sort_order,id",
                                (book["course_slug"],))
        return [(i, row["chapter_code"], row["title"]) for i, row in enumerate(chapters, 1)]
    if not boundaries and not skeleton:
        rows = conn.execute("SELECT page_num,text_content FROM textbook_pages_state WHERE textbook_id=? "
                            "ORDER BY page_num", (book["id"],))
        seen = set()
        for row in rows:
            # 目录页同时列出多章，不能用它代替正文起页。
            headings = [match for line in row["text_content"].splitlines()[:10]
                        if (match := _CHAPTER_HEADING.fullmatch(line))]
            if len(headings) == 1 and headings[0]["code"] not in seen:
                match = headings[0]
                seen.add(match["code"])
                boundaries.append((row["page_num"], match["code"], match["title"].strip() or match["code"]))
    # PDF 书签有时将多项指向同页；实际转换的最小粒度是一页。
    ordered = {}
    for page, code, title in sorted(boundaries, key=lambda item: item[0]):
        ordered.setdefault(page, (page, code, title))
    if not skeleton and 1 not in ordered:
        ordered[1] = (1, "", "前置页" if ordered else "正文")
    return [ordered[p] for p in sorted(ordered)]


def _index_block(conn, book, index, title, label, anchor, text,
                 *, chapter_id: int | None = None, rel_path: str = "", doc_suffix: str = ""):
    """以单页或一条课堂证据为索引单位，保留精确来源锚点并双写 kb_documents/global_kb_fts。"""
    content = anchor + "\n" + text
    conn.execute("""INSERT INTO textbook_fts(course_slug,textbook_id,chapter_index,chapter_title,
                    page_range,content,search_tokens) VALUES(?,?,?,?,?,?,?)""",
                 (book["course_slug"], book["id"], index, title, label, content,
                  _index_tokens(title + "\n" + text)))
    doc_id = f"textbook:{book['id']}:ch{index}:{label}{doc_suffix}"
    kb_index.upsert(conn, kb_index.KBDocument(
        doc_id=doc_id,
        course_slug=book["course_slug"],
        kind="textbook_page",
        ref_id=str(book["id"]),
        title=title or "",
        rel_path=rel_path,
        media_type="text/markdown",
        chapter_id=chapter_id,
        trust_level="textbook",
        anchor=label or anchor,
        content_text=content,
        metadata={"textbook_id": int(book["id"]), "chapter_index": int(index), "page_range": label},
    ))


def _chapter_key(title: str, code: str) -> str:
    """归一化中英文章码与目录标题，避免同名章节复用别章照片。"""
    numbers = _chapter_numbers(code)
    normalized = str(next(iter(numbers))) if len(numbers) == 1 else _compact(code)
    return normalized + "/" + _compact(title)


def _photo_block(book, photo):
    """构造实拍页的可点击图片引用与文字来源。"""
    label = photo["page_label"]
    anchor = f"[来源: {book['title']} 实拍补页 P.{label}]"
    asset = Path(photo["asset_path"]).name
    text = photo["text_content"]
    return anchor, f"{anchor}\n\n{text}\n\n![实拍补页](assets/{asset})"


def _chapter_blocks(conn, book, index, title, code, chapter_id, start, end, skeleton):
    """逐条输出章节来源与正文，并用同一段原文建立页级检索索引。"""
    if skeleton:
        evidence = conn.execute("SELECT * FROM evidence_items WHERE course_slug=? AND chapter_id=? ORDER BY id",
                                (book["course_slug"], chapter_id))
        has_evidence = False
        for seq, row in enumerate(evidence, 1):
            has_evidence = True
            anchor = f"[来源: 课堂材料 {row['source_file']} {row['locator']}]"
            _index_block(conn, book, index, title, row["locator"], anchor, row["quote"],
                         chapter_id=chapter_id, doc_suffix=f":ev{seq}")
            yield anchor + "\n\n" + row["quote"]
        if not has_evidence:
            _index_block(conn, book, index, title, "", "[来源: 章节目录]", title, chapter_id=chapter_id)
            yield "暂无本章原文，可补充例题照片。"
    else:
        pages = conn.execute("""SELECT page_num,text_content FROM textbook_pages_state
                                WHERE textbook_id=? AND page_num BETWEEN ? AND ? ORDER BY page_num""",
                             (book["id"], start, end))
        for page in pages:
            label = f"P.{page['page_num']}"
            anchor = f"[来源: {book['title']} {label}]"
            _index_block(conn, book, index, title, label, anchor, page["text_content"], chapter_id=chapter_id)
            yield anchor + "\n\n" + page["text_content"]
    photos = conn.execute("SELECT * FROM textbook_page_photos WHERE textbook_id=? AND chapter_key=? ORDER BY rowid",
                          (book["id"], _chapter_key(title, code)))
    for seq, photo in enumerate(photos, 1):
        anchor, block = _photo_block(book, photo)
        _index_block(conn, book, index, title, photo["page_label"], anchor, photo["text_content"],
                     chapter_id=chapter_id, doc_suffix=f":photo{seq}")
        yield block


def _publish(conn, book, folder, boundaries, total, processed, backend, chunk_size,
             *, skeleton=False, fallback_from=None) -> TextbookIngestResult:
    """以章为单位生成 Markdown、页级索引与摘要，最后发布总目录。"""
    book_id, slug = book["id"], book["course_slug"]
    status = "skeleton_only" if skeleton else "ready" if total == processed else "partial"
    index_lines = [f"# {book['title']}", "", "仅有目录与课堂材料" if skeleton else
                   f"已转换 {processed} / {total} 页", ""]
    previous = {Path(row[0]) for row in conn.execute(
        "SELECT md_path FROM textbook_chapters WHERE textbook_id=?", (book_id,)) if row[0]}
    conn.execute("DELETE FROM textbook_fts WHERE textbook_id=?", (book_id,))
    kb_index.delete_by_ref(conn, "textbook_page", str(book_id))
    for index, (start, code, title) in enumerate(boundaries, 1):
        end = max(start, boundaries[index][0] - 1) if index < len(boundaries) else max(start, total)
        matched = _match_course_chapter(conn, slug, code, title)
        chapter_id = matched["id"] if matched is not None else None
        header = " ".join(filter(None, (code, title))) if code != title else title
        path = _artifact_path(slug, folder / f"ch{index:02}.md")
        excerpt = ""
        with ExitStack() as cleanup, tempfile.NamedTemporaryFile(dir=folder, delete=False) as chapter_file:
            cleanup.callback(Path(chapter_file.name).unlink, missing_ok=True)
            chapter_file.write(f"# {header}".encode())
            for block in _chapter_blocks(conn, book, index, title, code, chapter_id, start, end, skeleton):
                chapter_file.write(b"\n\n")
                chapter_file.write(block.encode())
                if len(excerpt) < 500:
                    excerpt = (excerpt + ("\n\n" if excerpt else "") + block[:500])[:500]
            chapter_file.write(b"\n")
            size = chapter_file.tell()
            chapter_file.flush()
            # SQLite 保留 TEXT 列契约；按 UTF-8 字节流写入，避免再构造一份整章字符串。
            row = conn.execute("""INSERT INTO textbook_chapters(textbook_id,course_slug,chapter_index,chapter_code,
                    title,page_start,page_end,matched_syllabus_chapter_id,md_path,excerpt,content_md)
                    VALUES(?,?,?,?,?,?,?,?,?,?,CAST(zeroblob(?) AS TEXT)) ON CONFLICT(textbook_id,chapter_index)
                    DO UPDATE SET chapter_code=excluded.chapter_code,title=excluded.title,page_start=excluded.page_start,
                    page_end=excluded.page_end,matched_syllabus_chapter_id=excluded.matched_syllabus_chapter_id,
                    md_path=excluded.md_path,excerpt=excluded.excerpt,content_md=excluded.content_md RETURNING id""",
                    (book_id, slug, index, code, title, start, end, chapter_id, str(path), excerpt, size)).fetchone()
            chapter_file.seek(0)
            with conn.blobopen("textbook_chapters", "content_md", row[0]) as dest:
                shutil.copyfileobj(chapter_file, dest, length=64 * 1024)
            chapter_file.close()
            os.replace(chapter_file.name, path)
        previous.discard(path)
        index_lines.append(f"- [{header}]({path.name})" + ("" if skeleton else f" · P.{start}–{end}"))
    conn.execute("DELETE FROM textbook_chapters WHERE textbook_id=? AND chapter_index>?", (book_id, len(boundaries)))
    for old in previous:
        if old.parent == folder and re.fullmatch(r"ch\d+\.md", old.name):
            _artifact_path(slug, old).unlink(missing_ok=True)
    index_path = config.atomic_write_text(_artifact_path(slug, folder / "INDEX.md"), "\n".join(index_lines) + "\n")
    conn.execute("""UPDATE course_textbooks SET status=?,index_md_path=?,total_pages=?,processed_pages=?,
                    pipeline_backend=?,chunk_size=?,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                 (status, str(index_path), total, processed, backend, chunk_size, book_id))
    rows = conn.execute("""SELECT id,textbook_id,course_slug,chapter_index,chapter_code,title,page_start,page_end,
                           matched_syllabus_chapter_id,md_path,excerpt FROM textbook_chapters
                           WHERE textbook_id=? ORDER BY chapter_index""", (book_id,))
    summaries = [TextbookChapterSummary(**dict(row)) for row in rows]
    return TextbookIngestResult(textbook_id=book_id, total_pages=total, processed_pages=processed, status=status,
                                index_md_path=str(index_path), backend=backend, chunk_size=chunk_size,
                                fallback_from=fallback_from, chapters=summaries)


def _start_source(conn, book, path, digest, total, chunk_size):
    """首片转换成功后切换断点，旧的章节与索引交由发布步骤替换。"""
    previous = book["source_sha256"]
    if previous and previous != digest:
        conn.execute("DELETE FROM textbook_pages_state WHERE textbook_id=?", (book["id"],))
    verification = json.loads(book["verification_report_json"])
    if verification.get("sha256") == digest:
        conn.execute("UPDATE course_textbooks SET verification_status=?,match_score=? WHERE id=?",
                     (verification["verification_status"], verification["match_score"], book["id"]))
    elif book["verification_status"] != "unverified" or verification:
        conn.execute("""UPDATE course_textbooks SET verification_status='unverified',match_score=0,
                        verification_report_json='{}' WHERE id=?""", (book["id"],))
    conn.execute("""UPDATE course_textbooks SET source_pdf_path=?,source_sha256=?,total_pages=?,
                    chunk_size=?,processed_pages=(SELECT COUNT(*) FROM textbook_pages_state WHERE textbook_id=?),
                    status='processing',updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                 (str(path), digest, total, chunk_size, book["id"], book["id"]))


def _check_source(conn, book_id, digest):
    """分片提交前确认另一请求没有切换到另一份教材文件。"""
    row = conn.execute("SELECT source_sha256 FROM course_textbooks WHERE id=?", (book_id,)).fetchone()
    if row is None or row[0] != digest:
        raise ValueError("本教材的来源已被另一请求更新，请重新读取教材详情")


def ingest_textbook_file(conn, slug: str, file_path: str | Path, textbook_id: int | None = None,
                         chunk_size: int = 12, max_pages: int | None = None,
                         backend: str = _LOCAL_BACKEND, *, allow_small_chunks: bool = False) -> TextbookIngestResult:
    """逐页转换教材，只对尚未入库的页用额度；每片提交后立即释放内存。"""
    if backend not in _CONVERTERS:
        raise ValueError("未知的教材转换后端")
    if max_pages is not None and max_pages < 1:
        raise ValueError("单次处理页数至少为一页")
    chunk_size = max(1 if allow_small_chunks else 10, min(chunk_size, 15))
    path = Path(file_path).resolve(strict=True)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    converter = _CONVERTERS[backend]
    fallback = None
    if backend != _LOCAL_BACKEND and (path.suffix.lower() != ".pdf" or not converter.available()):
        converter, fallback = _CONVERTERS[_LOCAL_BACKEND], backend

    with _source_pages(path) as (total, toc, pages, document):
        if not total:
            raise ValueError("教材中没有可读取的页面")
        with _write_transaction(conn):
            book = _book_row(conn, slug, textbook_id)
            book_id = book["id"]
            folder = _book_folder(conn, book)
            existing = {row[0] for row in conn.execute(
                "SELECT page_num FROM textbook_pages_state WHERE textbook_id=?", (book_id,))} if (
                    book["source_sha256"] == digest) else set()
        remaining = islice(((n, page) for n, page in enumerate(pages, 1) if n not in existing), max_pages)
        first_chunk = True
        while True:
            chunk = []
            for number, page_data in islice(remaining, chunk_size):
                if document is None:
                    kind, text = "digital", page_data
                else:
                    page = document[page_data]
                    try:
                        kind, text = converter.convert(page, folder)
                    except Exception:
                        if converter.name == _LOCAL_BACKEND:
                            raise
                        converter, fallback = _CONVERTERS[_LOCAL_BACKEND], backend
                        kind, text = converter.convert(page, folder)
                    del page
                chunk.append((book_id, number, kind, text))
            if not chunk and not first_chunk:
                break
            with _write_transaction(conn):
                if first_chunk:
                    current = _book_row(conn, slug, book_id)
                    if current["source_sha256"] not in (book["source_sha256"], digest):
                        raise ValueError("转换期间教材来源已被另一请求更新")
                    _start_source(conn, current, path, digest, total, chunk_size)
                    first_chunk = False
                else:
                    _check_source(conn, book_id, digest)
                conn.executemany("""INSERT OR IGNORE INTO textbook_pages_state(textbook_id,page_num,page_kind,text_content)
                                    VALUES(?,?,?,?)""", chunk)
                conn.execute("""UPDATE course_textbooks SET processed_pages=(SELECT COUNT(*) FROM textbook_pages_state
                                WHERE textbook_id=?),updated_at=CURRENT_TIMESTAMP WHERE id=?""", (book_id, book_id))
            if document is not None:
                pymupdf.TOOLS.store_shrink(100)
            if len(chunk) < chunk_size:
                break
            del chunk
            gc.collect()
        with _write_transaction(conn):
            _check_source(conn, book_id, digest)
            book = _book_row(conn, slug, book_id)
            boundaries = _boundaries(conn, book, toc, total)
            return _publish(conn, book, folder, boundaries, total, book["processed_pages"], converter.name,
                            chunk_size, fallback_from=fallback)


def build_skeleton_kb(conn, slug: str, textbook_id: int) -> TextbookIngestResult:
    """从官方目录或课程章节、课堂证据和已有补页生成无整书知识库。"""
    with _write_transaction(conn):
        book = _book_row(conn, slug, textbook_id)
        if book["processed_pages"]:
            raise ValueError("该教材已有转换页，请使用已生成的章节或追加实拍页")
        boundaries = _boundaries(conn, book, [], 0, skeleton=True)
        if not boundaries:
            raise ValueError("请先录入官方目录或课程章节")
        folder = _book_folder(conn, book)
        conn.execute("""UPDATE course_textbooks SET verification_status='skeleton_only',match_score=0,
                        verification_report_json='{}' WHERE id=?""", (textbook_id,))
        return _publish(conn, book, folder, boundaries, 0, 0, _LOCAL_BACKEND, book["chunk_size"], skeleton=True)


def supplement_page_photo(conn, slug: str, textbook_id: int, chapter_index: int, page_label: str,
                          image_bytes: bytes, filename: str, ocr_runner=None) -> TextbookChapterDetail:
    """保存拍摄原图和识别文字，按内容指纹识别重复补页并同步更新章节及索引。"""
    from PIL import Image, UnidentifiedImageError

    label = page_label.strip()
    if not label or len(label) > 80 or any(c in label for c in "\r\n[]"):
        raise ValueError("补页页码须为不含换行或方括号的简短文字")
    # 依据真实图片格式命名，客户端文件名不参与输出路径拼接。
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            suffix = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp",
                      "TIFF": ".tif", "BMP": ".bmp"}.get(image.format)
    except (OSError, UnidentifiedImageError) as exc:
        raise ValueError("无法读取补页图片") from exc
    if suffix is None:
        raise ValueError("不支持此图片格式")
    get_textbook_chapter(conn, slug, textbook_id, chapter_index)
    recognized = converters._ocr_image(image_bytes, ocr_runner)
    with _write_transaction(conn):
        book = _book_row(conn, slug, textbook_id)
        chapter = get_textbook_chapter(conn, slug, textbook_id, chapter_index)
        folder = _book_folder(conn, book)
        digest = hashlib.sha256(image_bytes).hexdigest()
        asset = _artifact_path(slug, folder / "assets" / (digest + suffix))
        key = _chapter_key(chapter.title, chapter.chapter_code)
        if not asset.exists():
            _atomic_bytes(asset, image_bytes)
        inserted = conn.execute("""INSERT OR IGNORE INTO textbook_page_photos(textbook_id,chapter_key,page_label,
                                   asset_path,text_content) VALUES(?,?,?,?,?)""",
                                (textbook_id, key, label, str(asset), recognized))
        if inserted.rowcount:
            anchor, block = _photo_block(book, {"page_label": label, "asset_path": str(asset),
                                                "text_content": recognized})
            content = chapter.content_md.rstrip() + "\n\n" + block + "\n"
            path = _artifact_path(slug, folder / f"ch{chapter_index:02}.md")
            if path != Path(chapter.md_path):
                raise ValueError("章节文件与所属教材目录不符")
            config.atomic_write_text(path, content)
            conn.execute("UPDATE textbook_chapters SET content_md=?,excerpt=? WHERE id=?",
                         (content, content.partition("\n\n")[2][:500], chapter.id))
            _index_block(conn, book, chapter_index, chapter.title, label, anchor, recognized,
                         chapter_id=chapter.matched_syllabus_chapter_id, doc_suffix=f":photo:{label}")
        return get_textbook_chapter(conn, slug, textbook_id, chapter_index)


def _search_snippet(content: str, words: list[str], tokens: list[str]) -> str:
    """把来源锚点和关键词附近的字符一起返回，长页也能直接定位命中处。"""
    anchor, _, body = content.partition("\n")
    folded = body.casefold()
    positions = [folded.find(word) for word in words if word in folded]
    if not positions:
        positions = [folded.find(word) for word in tokens if word in folded]
    start = max(0, min(positions, default=0) - 65)
    fragment = body[start:start + 310].strip()
    return anchor + "\n" + ("…" if start else "") + fragment + ("…" if len(body) > start + 310 else "")


def search_textbook_fts(conn, slug: str, q: str, limit: int = 10, *,
                        chapter_ids: list[int] | None = None) -> list[TextbookSearchHit]:
    """优先检索连续二元词短语，长句无精确命中时再按多个重叠词及 BM25 排序。"""
    words = _token_runs(q[:512])
    if not words or chapter_ids == [] or limit < 1:
        return []
    phrases, all_tokens = [], []
    for word in words:
        tokens = ([word[i:i+2] for i in range(len(word) - 1)]
                  if len(word) > 1 and _HAN.match(word) else [word])
        phrases.append('"' + " ".join(tokens) + '"')
        all_tokens.extend(tokens)
    tokens = list(dict.fromkeys(all_tokens))
    where = ""
    args = [slug]
    if chapter_ids is not None:
        where = " AND c.matched_syllabus_chapter_id IN (" + ",".join("?" for _ in chapter_ids) + ")"
        args.extend(chapter_ids)
    sql = """SELECT f.textbook_id,f.chapter_index,f.chapter_title,f.page_range,f.content,
             c.matched_syllabus_chapter_id,b.index_md_path FROM textbook_fts f
             JOIN textbook_chapters c ON c.textbook_id=f.textbook_id AND c.chapter_index=f.chapter_index
             JOIN course_textbooks b ON b.id=c.textbook_id WHERE textbook_fts MATCH ? AND f.course_slug=?""" + where
    order = " ORDER BY rank,f.rowid LIMIT ?"
    limit = min(limit, 100)
    rows = conn.execute(sql + order, ["search_tokens : (" + " AND ".join(phrases) + ")", *args, limit]).fetchall()
    if not rows and len(tokens) >= 3:
        # FTS 按相关性缩小候选集，再用命中二元词数消除问题措辞造成的噪声。
        expression = "search_tokens : (" + " OR ".join(f'"{token}"' for token in tokens) + ")"
        candidates = conn.execute(sql + order, [expression, *args, max(50, limit * 3)])
        ranked = []
        for row in candidates:
            body = row["chapter_title"].casefold() + "\n" + row["content"].partition("\n")[2].casefold()
            score = sum(token in body for token in tokens)
            if score >= 2:
                ranked.append((score, row))
        rows = [row for _, row in sorted(ranked, key=lambda item: -item[0])[:limit]]
    return [TextbookSearchHit(**dict(row), snippet=_search_snippet(row["content"], words, tokens)) for row in rows]

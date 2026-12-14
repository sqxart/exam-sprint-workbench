"""教材线索、版本核对和获取渠道。"""

import hashlib
import json
import re
import sqlite3
import unicodedata
from difflib import SequenceMatcher
from glob import escape as glob_escape
from pathlib import Path
from urllib.parse import quote

import pymupdf

from ... import config
from ...models.schemas import (
    AcquisitionLink, MatchedTextbookChapter, PdfVerificationReport, TextbookAcquisitionGuide,
    TextbookChapterDetail, TextbookChapterSummary, TextbookClue, TextbookDetail, TextbookLockRequest,
)
from ..ingestion import extract_text_from_file, located_lines
from ..mirror import sync_course_mirror
from . import converters
from .converters import (
    _CHAPTER_PREFIX, _NUMERAL, _chapter_numbers, _compact, _number, _title_affinity,
    list_converter_backends,
)


def _course_row(conn: sqlite3.Connection, slug: str) -> sqlite3.Row:
    """读取指定课程的教材线索和名称，拒绝未知的课程标识。"""
    course = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if course is None:
        raise KeyError(f"课程不存在：{slug}")
    return course


def _book_row(conn: sqlite3.Connection, slug: str, textbook_id: int | None = None) -> sqlite3.Row:
    """按课程限定教材，省略编号时使用该课程最近锁定的教材。"""
    if textbook_id is None:
        row = conn.execute("""SELECT b.* FROM course_textbooks b JOIN courses c ON b.course_slug=c.slug
            WHERE c.slug=? ORDER BY c.textbook=(b.title ||
                CASE WHEN b.edition<>'' THEN ' ' || b.edition ELSE '' END ||
                CASE WHEN b.isbn<>'' THEN '（ISBN ' || b.isbn || '）' ELSE '' END) DESC,
            b.updated_at DESC,b.id DESC LIMIT 1""", (slug,)).fetchone()
    else:
        row = conn.execute("SELECT * FROM course_textbooks WHERE course_slug=? AND id=?",
                           (slug, textbook_id)).fetchone()
    if row is None:
        raise KeyError("课程未锁定该教材")
    return row


def get_textbook_chapter(conn, slug, textbook_id, chapter_index) -> TextbookChapterDetail:
    """读取属于本课及指定教材的完整章节。"""
    row = conn.execute("""SELECT * FROM textbook_chapters
        WHERE course_slug=? AND textbook_id=? AND chapter_index=?""",
        (slug, textbook_id, chapter_index)).fetchone()
    if row is None:
        raise KeyError("教材章节不存在")
    return TextbookChapterDetail(**dict(row))


def _book_detail(conn, row) -> TextbookDetail:
    """组装版次、目录、验真记录及章节摘要，避免列表接口加载教材全文。"""
    fields = dict(row)
    for name in ("clues", "official_toc", "verification_report"):
        fields[name] = json.loads(fields.pop(name + "_json"))
    chapters = conn.execute("""SELECT id,textbook_id,course_slug,chapter_index,chapter_code,title,
        page_start,page_end,matched_syllabus_chapter_id,md_path,excerpt FROM textbook_chapters
        WHERE textbook_id=? ORDER BY chapter_index""", (row["id"],))
    return TextbookDetail(**fields, chapters=[TextbookChapterSummary(**dict(c)) for c in chapters],
                          backends=list_converter_backends())


def list_textbooks(conn, slug: str) -> list[TextbookDetail]:
    """列出此课程锁定的教材及各自的转换进度。"""
    _course_row(conn, slug)
    rows = conn.execute("SELECT * FROM course_textbooks WHERE course_slug=? ORDER BY id", (slug,))
    return [_book_detail(conn, row) for row in rows]


_CLUE_WORDS = re.compile(r"教材|课本|主编|编著|出版社|第\s*[零〇一二两三四五六七八九十百\d]+\s*版|ISBN", re.I)


def _course_aliases(course) -> tuple[str, ...]:
    """提取可用于关联课程资料的课程名、简称和标识。"""
    return tuple(filter(None, (course["name"], course["short_name"], course["slug"])))


def _read_clue_files(course, registered) -> dict[Path, tuple[str, bool]]:
    """汇集前两讲转写、课程情报和推荐清单，标记需要按课程筛选的共享资料。"""
    aliases = _course_aliases(course)
    root = config.READONLY_REPLAY_ROOT
    transcripts = set()
    files = {}
    for row in registered:
        path = Path(row["source_file"])
        if path.suffix.lower() == ".txt" and row["source_type"] == "asr":
            transcripts.add(path)
        if path.suffix.lower() == ".md":
            files[path] = ("markdown", path.parent == root)
    for folder in root.glob("音频*"):
        for alias in aliases:
            if (folder / alias).is_dir():
                transcripts.update((folder / alias).rglob("*.txt"))
    for alias in aliases:
        for folder in root.glob(glob_escape(alias) + "*"):
            if folder.is_dir():
                for path in folder.rglob("*.md"):
                    files[path] = ("markdown", False)
                for path in folder.rglob("*.txt"):
                    location = str(path.relative_to(folder)).casefold()
                    if any(token in location for token in ("asr", "转写", "字幕", "讲")):
                        transcripts.add(path)
    for path in [root / "B站网课推荐.md", *root.glob("*情报*.md")]:
        files[path] = ("markdown", True)
    for path in sorted(transcripts, key=_lecture_order)[:2]:
        files[path] = ("asr", False)
    return files


def _lecture_order(path: Path) -> tuple:
    """按文件名内日期、课次的自然顺序选取最早的转写。"""
    return tuple((1, int(s)) if s.isdigit() else (0, s.casefold())
                 for s in re.split(r"(\d+)", path.name))


def mine_textbook_clues(conn, slug: str) -> list[TextbookClue]:
    """在建档信息和原始资料中摘取定版原话，保留行号或课堂时间戳。"""
    course = _course_row(conn, slug)
    clues = {}
    if course["textbook"]:
        path = config.get_data_dir() / "courses" / slug / "profile.json"
        clues[str(path), "textbook", course["textbook"]] = None
    for item in conn.execute("SELECT source_file,locator,quote FROM evidence_items WHERE course_slug=?", (slug,)):
        if _CLUE_WORDS.search(item["quote"]):
            clues[tuple(item)] = None
    registered = conn.execute("SELECT source_file,source_type FROM course_sources WHERE course_slug=?", (slug,))
    aliases = _course_aliases(course)
    for path, (kind, shared) in _read_clue_files(course, registered).items():
        if not path.is_file():
            continue
        try:
            data, _ = extract_text_from_file(path)
        except (OSError, UnicodeError):
            continue
        section_matches = False
        for locator, line in located_lines(data, kind):
            mentions_course = any(alias in line for alias in aliases)
            if re.match(r"^#{1,2}\s", line):
                section_matches = mentions_course
            if _CLUE_WORDS.search(line) and (not shared or section_matches or mentions_course):
                clues[str(path), locator, line] = None
    return [TextbookClue(source_file=path, locator=loc, quote=words) for path, loc, words in clues]


_ISBN_CANDIDATE = re.compile(
    r"(?<![\dX])(?:97[89](?:[ \t\-]*\d){10}|\d(?:[ \t\-]*\d){8}[ \t\-]*[\dX])(?![\dX])", re.I)


def _clean_isbn(value: str) -> str:
    """统一全角字符和 ISBN 分隔符，保留十位编号末尾的 X。"""
    return re.sub(r"[\s\-‐‑–—]", "", unicodedata.normalize("NFKC", value)).upper()


def _valid_isbn(isbn: str) -> bool:
    """按 ISBN-13 加权模十或 ISBN-10 加权模十一计算校验位。"""
    if re.fullmatch(r"97[89]\d{10}", isbn):
        return sum(int(digit) * (1 if i % 2 == 0 else 3) for i, digit in enumerate(isbn)) % 10 == 0
    if re.fullmatch(r"\d{9}[\dX]", isbn):
        return sum((10 - i) * (10 if digit == "X" else int(digit)) for i, digit in enumerate(isbn)) % 11 == 0
    return False


def _isbn_identity(isbn: str) -> str:
    """转换有效十位书号为其等价的 978 书号，以便比对不同时期的版权页。"""
    if len(isbn) != 10 or not _valid_isbn(isbn):
        return isbn
    prefix = "978" + isbn[:9]
    check = -sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(prefix)) % 10
    return prefix + str(check)


def _isbn_candidates(text: str) -> list[str]:
    """列出版权页或条码图片内的候选，优先采用通过校验的编号。"""
    normalized = unicodedata.normalize("NFKC", text)
    normalized = re.sub(r"[-‐‑–—]", "-", normalized)
    normalized = re.sub(r"ISBN\s*[-:]?\s*(?:10|13)\s*[:：]", "ISBN ", normalized, flags=re.I)
    candidates = dict.fromkeys(_clean_isbn(m[0]) for m in _ISBN_CANDIDATE.finditer(normalized))
    return sorted(candidates, key=lambda isbn: (_valid_isbn(isbn), len(isbn)), reverse=True)


def parse_isbn_from_image(image_bytes: bytes, ocr_runner=None) -> dict:
    """从封底图提取书号，返回编号、校验结果及可供核对的 OCR 原文。"""
    raw = converters._ocr_image(image_bytes, ocr_runner)
    candidates = _isbn_candidates(raw)
    isbn = candidates[0] if candidates else ""
    return {"isbn": isbn, "valid": _valid_isbn(isbn), "raw_text": raw}


def lock_textbook_edition(conn, slug: str, req: TextbookLockRequest) -> TextbookDetail:
    """按 ISBN 或书名和版次锁定教材，保留来源线索并同步课程档案镜像。"""
    clues = mine_textbook_clues(conn, slug)
    isbn = _clean_isbn(req.isbn)
    if isbn and not _valid_isbn(isbn):
        raise ValueError("ISBN 校验位错误")
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if req.textbook_id is not None:
            row = _book_row(conn, slug, req.textbook_id)
        else:
            row = conn.execute("""SELECT * FROM course_textbooks WHERE course_slug=? AND
                ((isbn<>'' AND isbn=?) OR (title=? AND edition=? AND (isbn='' OR ?='' OR isbn=?)))
                ORDER BY id DESC LIMIT 1""", (slug, isbn, req.title, req.edition, isbn, isbn)).fetchone()
        values = req.model_dump(exclude={"textbook_id", "official_toc"}, exclude_unset=row is not None)
        if "isbn" in values:
            values["isbn"] = isbn
        if row is None or "official_toc" in req.model_fields_set:
            values["official_toc_json"] = json.dumps([i.model_dump() for i in req.official_toc], ensure_ascii=False)
        values["clues_json"] = json.dumps([c.model_dump() for c in clues], ensure_ascii=False)
        if row is None:
            values["course_slug"] = slug
            cursor = conn.execute(f"INSERT INTO course_textbooks({','.join(values)}) "
                                  f"VALUES ({','.join('?' for _ in values)})", tuple(values.values()))
            book_id = cursor.lastrowid
        else:
            book_id = row["id"]
            changed = any(k in values and values[k] != row[k] for k in ("title", "isbn", "edition", "official_toc_json"))
            if changed:
                if (row["processed_pages"] or row["index_md_path"]) and any(
                    k in values and values[k] != row[k] and row[k] for k in ("title", "isbn", "edition")
                ):
                    raise ValueError("该版本已建库，请用新教材记录保存其他版本")
                values.update(verification_status="unverified", match_score=0.0, verification_report_json="{}")
            conn.execute(f"UPDATE course_textbooks SET {','.join(k+'=?' for k in values)}, "
                         "updated_at=strftime('%Y-%m-%d %H:%M:%f','now') WHERE id=?",
                         (*values.values(), book_id))
        stored = _book_row(conn, slug, book_id)
        label = stored["title"] + (" " + stored["edition"] if stored["edition"] else "")
        if stored["isbn"]:
            label += f"（ISBN {stored['isbn']}）"
        conn.execute("UPDATE courses SET textbook=?,updated_at=CURRENT_TIMESTAMP WHERE slug=?", (label, slug))
        sync_course_mirror(conn, slug)
    return _book_detail(conn, _book_row(conn, slug, book_id))


_EDITION = re.compile(rf"第\s*({_NUMERAL})\s*版|\b(\d+)(?:st|nd|rd|th)\s+edition\b", re.I)
_THEOREM = re.compile(r"(定义|定理|definition|theorem)\s*(\d+)\s*[.．]\s*(\d+)", re.I)


def _sample_pdf(path: Path, official: list[dict]) -> tuple[str, list[str], str]:
    """核对版权页、目录和官方起页附近的原文；无目录时从数字页提取章标题。"""
    if path.suffix.lower() != ".pdf" or not path.is_file():
        raise ValueError("请选择存在的 PDF 文件")
    front, sample, headings = [], [], {}
    try:
        with pymupdf.open(path) as doc:
            if not doc.is_pdf or doc.needs_pass or not len(doc):
                raise ValueError("无法读取空白或加密的 PDF")
            bookmarks = doc.get_toc()
            for _, heading, _ in bookmarks:
                if heading.strip():
                    headings[heading.strip()] = None
            windows = {}
            if not bookmarks:
                for entry in official:
                    start = entry["page_start"] - 1
                    if 0 <= start < len(doc):
                        for i in range(max(0, start - 1), min(len(doc), start + 2)):
                            windows.setdefault(i, "")
            first_pages = range(min(35, len(doc)))
            indices = sorted(set(first_pages) | windows.keys()) if bookmarks or windows else range(len(doc))
            for i in indices:
                page = doc[i]
                body = page.get_text()
                if (i in windows or i < 8 or (i in first_pages and i % 5 == 0)) and len(_compact(body)) < 30 and (
                    not body.strip() or page.get_images()
                ):
                    body += "\n" + converters._ocr_image(converters._page_png(page, 100))
                if i < 8:
                    front.append(body)
                if i in first_pages or i in windows:
                    sample.append(body)
                if i in windows:
                    windows[i] = body
                lines = [line.strip(" \t#") for line in body.splitlines() if line.strip()]
                for k, line in enumerate(lines):
                    match = _CHAPTER_PREFIX.match(line)
                    if match and len(line) <= 140:
                        if not line[match.end():].strip() and k + 1 < len(lines):
                            line += " " + lines[k + 1][:100]
                        headings[line] = None
            # 起页只提供寻址线索。必须在窗口内找到实文，不能把录入的目录当作命中。
            for entry in official if windows else ():
                start = entry["page_start"] - 1
                if start not in windows:
                    continue
                nearby = [windows[i] for i in (start, start - 1, start + 1) if i in windows]
                if any(_CHAPTER_PREFIX.match(line.strip()) for body in nearby for line in body.splitlines()):
                    continue  # 有编号时以实文为准，以便报告编号偏移。
                title = _CHAPTER_PREFIX.sub("", entry["title"]).strip()
                terms = {_compact(part) for part in re.split(r"[、，,与及和：:（）()]", title)}
                terms = {term for term in terms if len(term) >= 2}
                for body in nearby:
                    compact = _compact(body)
                    if (len(_compact(title)) >= 2 and _compact(title) in compact
                            or sum(term in compact for term in terms) >= 2):
                        headings[f"{entry['chapter_code']} {title}".strip()] = None
                        break
    except (pymupdf.FileDataError, pymupdf.EmptyFileError) as exc:
        raise ValueError("PDF 文件损坏或内容无法读取") from exc
    return "\n".join(front), list(headings), "\n".join(sample)



def _edition_number(edition: str) -> int | None:
    """统一『第二版』、『第2版』和单独填写的版次数值。"""
    found = re.search(_NUMERAL, unicodedata.normalize("NFKC", edition))
    return _number(found[0]) if found else None


def _reference_marks(text: str) -> set[tuple[str, int, int]]:
    """提取课堂证据或 PDF 中的定义、定理编号，保留各自类别。"""
    return {(kind.casefold(), int(ch), int(item)) for kind, ch, item in _THEOREM.findall(text)}


def _chapter_report(conn, slug, headings):
    """按实文章号和主题对照本校考纲，合并章节按已核实的成员比例计算。"""
    matched, warnings, fractions = [], [], []
    core_drift = False
    for chapter in conn.execute("SELECT * FROM chapters WHERE course_slug=? ORDER BY sort_order,id", (slug,)):
        if chapter["syllabus_status"] == "excluded":
            continue
        codes = _chapter_numbers(chapter["chapter_code"])
        candidates, members = [], {}
        for heading in headings:
            prefix = _CHAPTER_PREFIX.match(heading)
            pdf_codes = _chapter_numbers(prefix[0]) if prefix else set()
            similarity = _title_affinity(heading, chapter["title"])
            if similarity >= 0.57:
                candidates.append((similarity, bool(codes & pdf_codes), heading, pdf_codes))
            if codes & pdf_codes:
                subject = _compact(_CHAPTER_PREFIX.sub("", heading))
                syllabus_title = _compact(chapter["title"])
                common = SequenceMatcher(None, subject, syllabus_title).find_longest_match().size
                if similarity >= 0.57 or common >= 3:
                    for number in codes & pdf_codes:
                        if number not in members or similarity > members[number][0]:
                            members[number] = (similarity, heading)
        label = f"{chapter['chapter_code']} {chapter['title']}"
        heading, status = "", "missing"
        if members:
            heading = "、".join(dict.fromkeys(members[n][1] for n in sorted(members)))
            status = "matched" if members.keys() == codes else "partial"
        elif candidates:
            _, _, heading, pdf_codes = max(candidates, key=lambda item: item[:2])
            status = "shifted" if codes and pdf_codes and not codes.intersection(pdf_codes) else "matched"
        fractions.append(len(members) / len(codes) if members else float(status == "matched"))
        if status == "shifted":
            warnings.append(f"章节编号偏移：本校「{label}」，PDF 为「{heading}」。")
        elif status == "missing":
            warnings.append(f"目录与抽样页中缺失本校章节「{label}」。")
        elif status == "partial":
            warnings.append(f"本校「{label}」仅部分匹配 PDF「{heading}」，尚未核实整章。")
        if status != "matched" and chapter["syllabus_status"] == "core":
            core_drift = True
        matched.append(MatchedTextbookChapter(pdf_heading=heading, course_chapter=label, status=status))
    return matched, warnings, core_drift, sum(fractions) / len(fractions) if fractions else 0.0


def verify_candidate_pdf(conn, slug: str, file_path, textbook_id: int | None = None) -> PdfVerificationReport:
    """交叉比对版权页书号与版次、本校章序和课堂编号指纹，保存对应文件的验真结论。"""
    book = _book_row(conn, slug, textbook_id)
    path = Path(file_path).resolve()
    if not path.is_file():
        raise ValueError("请选择存在的 PDF 文件")
    before = path.stat()
    front, headings, sample = _sample_pdf(path, json.loads(book["official_toc_json"]))
    detected = [i for i in _isbn_candidates(front) if _valid_isbn(i)]
    isbn = next((value for value in detected if _isbn_identity(value) == _isbn_identity(book["isbn"])),
                next(iter(detected), ""))
    ed = _EDITION.search(unicodedata.normalize("NFKC", front))
    edition = ed[0] if ed else ""
    matched, warnings, blocked, coverage = _chapter_report(conn, slug, headings)
    title_hit = _compact(book["title"]) in _compact(front)
    factors = [(0.12, float(title_hit))]
    if matched:
        factors.append((0.80, coverage))
    isbn_hit = bool(book["isbn"] and _isbn_identity(isbn) == _isbn_identity(book["isbn"]))
    edition_hit = False
    if book["isbn"] and isbn:
        factors.append((0.40, float(isbn_hit)))
        if isbn and not isbn_hit:
            blocked = True
            warnings.append(f"ISBN 冲突：锁定 {book['isbn']}，PDF 检出 {isbn}。")
    if book["edition"] and edition:
        edition_hit = bool(edition) and _edition_number(edition) == _edition_number(book["edition"])
        factors.append((0.18, float(edition_hit)))
        if edition and not edition_hit:
            blocked = True
            warnings.append(f"版次冲突：锁定「{book['edition']}」，PDF 检出「{edition}」。")
    if (book["edition"] or book["isbn"]) and not (isbn_hit or edition_hit):
        blocked = True
        warnings.append("抽样页未能印证锁定书号或版次。")
    evidence = [r[0] for r in conn.execute("SELECT quote FROM evidence_items WHERE course_slug=?", (slug,))]
    expected_marks = _reference_marks("\n".join(evidence))
    sample_marks = _reference_marks(sample)
    if expected_marks:
        overlap = expected_marks.intersection(sample_marks)
        factors.append((0.04, len(overlap) / len(expected_marks)))
        if not overlap:
            warnings.append("抽样页未找到课堂证据中的定义或定理编号。")
    slide_quotes = set()
    for row in conn.execute("""SELECT quote FROM evidence_items WHERE course_slug=?
            AND lower(source_type) IN ('ppt','pptx','slide','pdf')""", (slug,)):
        phrase = _compact(_THEOREM.sub("", row[0]))
        if len(phrase) >= 8:
            slide_quotes.add(phrase)
    if slide_quotes:
        body = _compact(sample)
        factors.append((0.04, sum(quote in body for quote in slide_quotes) / len(slide_quotes)))
    score = round(sum(weight * match for weight, match in factors) / sum(weight for weight, _ in factors), 4)
    if not (isbn_hit or (title_hit and (edition_hit or any(c.status == "matched" for c in matched)))):
        blocked = True
        warnings.append("书名、版次或章节缺少足够的交叉印证。")
    if score < 0.55:
        warnings.append("匹配度低于 0.55，请核对版权页与官方目录。")
    report = PdfVerificationReport(verification_status="drift_warning" if blocked or score < 0.55 else "verified",
                                   match_score=score, detected_isbn=isbn, detected_edition=edition,
                                   matched_chapters=matched, drift_warnings=warnings)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    stat = path.stat()
    if (before.st_size, before.st_mtime_ns) != (stat.st_size, stat.st_mtime_ns):
        raise ValueError("验真期间 PDF 发生变化，请重新选择文件")
    payload = report.model_dump() | dict(candidate_path=str(path), size_bytes=stat.st_size,
                                         mtime_ns=stat.st_mtime_ns, sha256=digest)
    # 已发布的原文只能关联自身的验真结果，比较其他候选时仅返回报告。
    with conn:
        conn.execute("""UPDATE course_textbooks SET
            verification_status=CASE WHEN verification_status='skeleton_only' THEN verification_status ELSE ? END,
            match_score=CASE WHEN verification_status='skeleton_only' THEN match_score ELSE ? END,
            verification_report_json=? WHERE id=? AND course_slug=? AND
            (source_sha256=? OR source_pdf_path='')
            AND title=? AND edition=? AND isbn=?""",
            (report.verification_status, score, json.dumps(payload, ensure_ascii=False), book["id"], slug,
             digest, book["title"], book["edition"], book["isbn"]))
    return report


def _library_search_links(title: str, isbn: str) -> list[AcquisitionLink]:
    """生成检索卡。馆藏查询依赖机构会话时，附上官方入口和可复制的检索词。"""
    term = isbn or title
    templates = [
        ("超星汇雅电子图书", "https://www.sslibrary.com/book/search?field=all&sw=", title),
        ("读秀学术搜索", "https://book.duxiu.com/search?channel=search&Field=all&ecode=utf-8&sw=", term),
        ("科学文库", "https://book.sciencereading.cn/shop/book/Booksimple/list.do?showQueryModel.nameIsbnAuthor=", term),
        ("CADAL 大学数字图书馆", "https://cadal.edu.cn/cadalinfo/search?searchType=sw&searchContent=", title),
        ("国家高等教育智慧教育平台", "https://higher.smartedu.cn/search?keyword=", title),
    ]
    links = [AcquisitionLink(name=name, url=url + quote(word, safe=""), keyword=word,
                             platform_url=url.split("?")[0]) for name, url, word in templates]
    cadal = links[3]
    cadal.post_url = cadal.platform_url
    cadal.post_content_type = "application/x-www-form-urlencoded"
    cadal.post_fields = {"searchType": "sw", "searchContent": title}
    # 这两个馆藏平台通过会话内检索。链接直接检索公开书目；完整馆藏由本校入口提供。
    platforms = [
        ("畅想之星电子书", "www.cxstar.com", "https://www.cxstar.com/Home/Default"),
        ("可知正版电子书", "www.keledge.com", "https://www.keledge.com/wrap/index"),
    ]
    for name, domain, portal in platforms:
        url = "https://www.bing.com/search?q=" + quote(f"site:{domain} {term}", safe="")
        links.append(AcquisitionLink(name=name, keyword=term, platform_url=portal, url=url,
            hint="此链接检索该平台已公开收录的书目。完整馆藏请从平台入口使用学校身份登录，按检索词查询。"))
    cxstar = links[-2]
    cxstar.post_url = "https://www.cxstar.com/esapi/Book/AdvancedSearch"
    cxstar.post_content_type = "application/json"
    cxstar.post_fields = {
        "searchType": 0, "page": 1, "size": 20, "aggs": True,
        "sortField": "ORDERNO", "sortType": "ASC", "pinst": "",
        "searchData": {"isbn": isbn, "clauses": [
            {"field": "Title", "value1": title, "value2": "", "operator": "AND",
             "type": "Contain", "outOperator": "DEFAULT"},
        ]},
    }
    return links


def _local_candidates(conn, course, aliases, inbox, custom_dirs) -> list[str]:
    """关联课堂回放的课程目录，只读枚举主动指定的书库和收件箱。"""
    supported = {".md", ".docx", ".pdf"}
    paths = {Path(r[0]) for r in conn.execute(
        "SELECT source_file FROM course_sources WHERE course_slug=?", (course["slug"],))}
    replay = config.READONLY_REPLAY_ROOT
    if replay.is_dir():
        for folder, dirs, names in replay.walk():
            relative = str(folder.relative_to(replay))
            related = any(a.casefold() in relative.casefold() for a in aliases)
            # 视频和本地推理模型不含教材，无需遍历其大型资源目录。
            if folder == replay:
                dirs[:] = [d for d in dirs if d not in {"class_replay_h264", "asr_model", "asr_tools", "__pycache__"}]
            paths.update(folder / name for name in names
                         if Path(name).suffix.lower() in supported and
                         (related or any(a.casefold() in name.casefold() for a in aliases)))
    for root in [inbox, *(Path(p) for p in custom_dirs or [])]:
        if root.is_dir():
            paths.update(path for path in root.rglob("*") if path.suffix.lower() in supported)
        elif root.is_file():
            paths.add(root)
    return sorted({str(p.resolve()) for p in paths if p.suffix.lower() in supported and p.is_file()})


def get_acquisition_guide(conn, slug: str, custom_dirs: list[str] | None = None) -> TextbookAcquisitionGuide:
    """汇总本地候选、七个图书馆教参库、收件箱、开放课程和无 PDF 建库入口。"""
    course = _course_row(conn, slug)
    try:
        book = _book_row(conn, slug)
    except KeyError:
        book = {"title": course["textbook"] or course["name"], "isbn": ""}
    keyword = book["isbn"] or book["title"]
    title_query = quote(book["title"], safe="")
    inbox = config.assert_safe_write_path(config.get_data_dir() / "textbook_inbox")
    inbox.mkdir(exist_ok=True)
    aliases = tuple(filter(None, (*_course_aliases(course), book["title"], book["isbn"])))
    return TextbookAcquisitionGuide(course_slug=slug, inbox_path=str(inbox),
        local_files=_local_candidates(conn, course, aliases, inbox, custom_dirs),
        library_links=_library_search_links(book["title"], book["isbn"]),
        inbox_guide=(f"将已取得的教材拖入 {inbox}，刷新本向导即可发现新文件。"
                     "选定 PDF 后先核对版本，再把文件路径或上传文件交给 ingest。"
                     f"使用校外图书馆前请完成本校认证，检索词为「{keyword}」。"),
        open_links=[
            AcquisitionLink(name="GitHub 开源高校课程笔记", url="https://github.com/search?type=repositories&q="
                            + title_query + "%20" + quote("课程笔记")),
            AcquisitionLink(name="中国大学 MOOC 教参", url="https://www.icourse163.org/search.htm?search=" + title_query),
        ],
        skeleton_guide="填写官方目录后生成章节骨架，按章归入课堂 PPT 和 ASR 证据；重点例题可拍摄 2～3 页，按原书页码补入。")

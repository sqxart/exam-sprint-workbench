"""通过课程建档、教材入库和 HTTP 入口检验离线教材工作流。"""

import hashlib
import json
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit

import cv2
import numpy as np
import pymupdf
import pytest
from docx import Document
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.database import init_db
from backend.app.main import create_app
from backend.app.models.schemas import ContextPackRequest, OfflineProfilePatchRequest, TextbookLockRequest
from backend.app.services import textbook_service as kb
from backend.app.services.context_pack import generate_context_pack
from backend.app.services.ingestion import apply_offline_profile_patch
from backend.app.services.seed_courses import DISCRETE
from backend.app.services.textbook import converters as textbook_converters


SLUG = "electrostatics"
TITLE = "电磁学教程"
ISBN = "9780306406157"
CORE = "静电场"
EXCLUDED = "电介质"
CORE_TEXT = "高斯定理关联电通量与包围的电荷。"
EXCLUDED_TEXT = "禁考专属材料：铁电畴翻转的路径积分。"
REAL_PDF = config.READONLY_REPLAY_ROOT / "学习通资料（老师官方复习材料）" / "离散数学" / "复习.pdf"


@pytest.fixture
def course(conn):
    """建立带有课堂 PPT 原话、必考与不考章节的本校课程。"""
    with conn:
        conn.execute("INSERT INTO courses(slug,name,textbook) VALUES(?,?,?)", (SLUG, "静电学", TITLE))
    return apply_offline_profile_patch(conn, SLUG, OfflineProfilePatchRequest(chapters=[
        dict(chapter_code="Ch1", title=CORE, sort_order=1, evidence_items=[
            dict(source_type="slide", source_file="静电学/01.pptx", locator="P.9",
                 quote="定理 1.2 适用于任意闭合曲面。")]),
        dict(chapter_code="Ch2", title=EXCLUDED, sort_order=2, syllabus_status="excluded",
             exclusion_reason="卷面只考真空中的场。"),
    ]))


def _lock(conn, **changes):
    """写入附带可核实书号的指定教材。"""
    fields = dict(title=TITLE, authors="张明", edition="第2版", isbn=ISBN, official_toc=[
        dict(chapter_code="Ch1", title=CORE, page_start=1),
        dict(chapter_code="Ch2", title=EXCLUDED, page_start=8),
    ])
    return kb.lock_textbook_edition(conn, SLUG, TextbookLockRequest(**(fields | changes)))


def _pdf(path, *, bookmarks=True, drift=0, edition="第2版"):
    """生成十七页数字 PDF，首章七页，第二章含明确不考的独有材料。"""
    with pymupdf.open() as doc:
        for n in range(1, 18):
            page = doc.new_page()
            if n in (1, 8):
                number, title = (1 + drift, CORE) if n == 1 else (2 + drift, EXCLUDED)
                page.insert_text((45, 45), f"第{number}章 {title}", fontname="china-s")
            if n == 1:
                page.insert_text((45, 70), f"{TITLE} {edition} 张明主编", fontname="china-s")
                page.insert_text((45, 95), f"ISBN {ISBN}")
                page.insert_text((45, 119), "定理 1.2 适用于任意闭合曲面。", fontname="china-s")
            page.insert_text((45, 150), CORE_TEXT if n < 8 else EXCLUDED_TEXT, fontname="china-s")
            page.insert_text((45, 172), f"Printed material for page {n}. This is a digital text layer.")
        if bookmarks:
            doc.set_toc([[1, f"第{1 + drift}章 {CORE}", 1], [1, f"第{2 + drift}章 {EXCLUDED}", 8]])
        doc.save(path)
    return path


def _jpeg():
    """生成可由 OpenCV 解码的测试 JPEG，与 OCR 返回值独立。"""
    ok, encoded = cv2.imencode(".jpg", np.full((32, 128, 3), 240, dtype=np.uint8))
    assert ok
    return encoded.tobytes()


def _ocr(text):
    """模拟 RapidOCR 推理结果，确保服务传入解码后的图像。"""
    def run(image):
        """记录识别过程的输入类型并返回一行文字。"""
        assert isinstance(image, np.ndarray) and image.size
        return [[[[0, 0], [100, 0], [100, 20], [0, 20]], text, 0.99]], [0.01, 0.01, 0.01]
    return run


def test_textbook_schema_and_fts_persist_across_startup(conn, course):
    """重启建表保留原课程、教材记录和可执行 MATCH 查询的 FTS5 虚表。"""
    book = _lock(conn)
    init_db()
    tables = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='table'"))
    assert {"course_textbooks", "textbook_chapters", "textbook_pages_state", "textbook_fts"} <= tables.keys()
    assert "using fts5" in tables["textbook_fts"].lower()
    assert "search_tokens" in {row["name"] for row in conn.execute("PRAGMA table_info(textbook_fts)")}
    assert conn.execute("SELECT COUNT(*) FROM textbook_fts WHERE textbook_fts MATCH '高斯'").fetchone()[0] == 0
    assert [b.id for b in kb.list_textbooks(conn, SLUG)] == [book.id]


def test_clues_and_lock_mirrors(conn, course, tmp_path, monkeypatch):
    """归集前两讲、课程情报和跨课推荐清单的定位，同时核对定版双镜像。"""
    root = tmp_path / "课堂回放"
    folder = root / course.name
    folder.mkdir(parents=True)
    monkeypatch.setattr(config, "READONLY_REPLAY_ROOT", root)
    lectures = ["这门课教材为电磁学教程。", "老师要求使用张明主编的版本。", "教材换用第三讲专用书。"]
    for i, quote in enumerate(lectures, 1):
        path = folder / f"0{i}.txt"
        path.write_text(f"== [01] 03:10 ==\n{quote}", encoding="utf-8")
        with conn:
            conn.execute("INSERT INTO course_sources(course_slug,source_file,source_type,size_bytes,mtime_ns) "
                         "VALUES(?,?,?,?,?)", (SLUG, str(path), "asr", path.stat().st_size, 1))
    intel = root / "期末备考情报汇总.md"
    intel.write_text("## 静电学\n教材由甲出版社出版。\n", encoding="utf-8")
    rec = root / "B站网课推荐.md"
    rec.write_text("## 静电学\n静电学采用第2版。\n## 外国语\n外国语采用外语专用教材。", encoding="utf-8")
    clues = kb.mine_textbook_clues(conn, SLUG)
    quotes = [clue.quote for clue in clues]
    for quote in (TITLE, *lectures[:2], "甲出版社", "静电学采用第2版"):
        assert any(quote in text for text in quotes)
    assert all(clue.source_file and clue.locator for clue in clues)
    assert any(clue.locator == "03:10" and clue.quote == lectures[0] for clue in clues)
    assert not any("外语专用教材" in text or "第三讲专用书" in text for text in quotes)
    book = _lock(conn)
    revised = _lock(conn, textbook_id=book.id, publisher="甲出版社")
    assert revised.id == book.id and revised.publisher == "甲出版社" and revised.isbn == ISBN
    assert len(kb.list_textbooks(conn, SLUG)) == 1
    course_dir = config.get_data_dir() / "courses" / SLUG
    stored = conn.execute("SELECT textbook FROM courses WHERE slug=?", (SLUG,)).fetchone()[0]
    assert TITLE in stored and json.loads((course_dir / "profile.json").read_text("utf-8"))["textbook"] == stored
    assert TITLE in (course_dir / "COURSE_BRIEF.md").read_text("utf-8")


@pytest.mark.parametrize(("printed", "expected", "valid"), [
    ("ISBN 978-0-306-40615-7", ISBN, True),
    ("ISBN 0-8044-2957-X", "080442957X", True),
    ("ISBN 978-0-306-40615-8", "9780306406158", False),
])
def test_back_cover_isbn(printed, expected, valid):
    """实际解码封底图，再按两种书号规范验证校验位。"""
    result = kb.parse_isbn_from_image(_jpeg(), ocr_runner=_ocr(printed))
    assert result["valid"] is valid and printed in result["raw_text"]
    if valid:
        assert result["isbn"] == expected


def test_pdf_version_and_heading_drift(conn, course, tmp_path):
    """同书名和书号的样本仍须通过校内编号与版次交叉核对。"""
    book = _lock(conn)
    good = kb.verify_candidate_pdf(conn, SLUG, _pdf(tmp_path / "同版.pdf"), book.id)
    assert good.verification_status == "verified" and good.match_score >= 0.55
    assert good.detected_isbn == ISBN and good.detected_edition
    assert good.matched_chapters and not good.drift_warnings
    for name, kwargs in (("编号偏移", {"drift": 1}), ("版次冲突", {"edition": "第3版"})):
        report = kb.verify_candidate_pdf(conn, SLUG, _pdf(tmp_path / f"{name}.pdf", **kwargs), book.id)
        assert report.verification_status == "drift_warning"
        assert report.drift_warnings
        warnings = " ".join(report.drift_warnings)
        assert (CORE in warnings or "章" in warnings) if name == "编号偏移" else ("版" in warnings)


def test_replaced_candidate_never_reuses_prior_book_pages(conn, course, tmp_path):
    """验真其他候选保留已发布结论；同名文件被替换后续转不得混用原书页面。"""
    book = _lock(conn)
    original = _pdf(tmp_path / "候选.pdf")
    report = kb.verify_candidate_pdf(conn, SLUG, original, book.id)
    assert report.verification_status == "verified"
    kb.ingest_textbook_file(conn, SLUG, original, book.id, max_pages=4)
    saved = kb.list_textbooks(conn, SLUG)[0]
    assert saved.verification_status == "verified" and saved.processed_pages == 4

    replacement = tmp_path / "另一本.pdf"
    with pymupdf.open() as doc:
        for _ in range(6):
            page = doc.new_page()
            page.insert_text((45, 50), "第3版", fontname="china-s")
            page.insert_text((45, 90), "Only the revised candidate contains this distinct phrase.")
        doc.save(replacement)
    for candidate in (replacement, original):
        if candidate == original:
            replacement.replace(original)
        check = kb.verify_candidate_pdf(conn, SLUG, candidate, book.id)
        assert check.verification_status == "drift_warning"
        still = kb.list_textbooks(conn, SLUG)[0]
        assert still.verification_report == saved.verification_report
        assert still.verification_status == "verified" and still.processed_pages == 4

    result = kb.ingest_textbook_file(conn, SLUG, original, book.id)
    assert result.total_pages == result.processed_pages == 6
    pages = conn.execute("SELECT text_content FROM textbook_pages_state WHERE textbook_id=?", (book.id,)).fetchall()
    assert len(pages) == 6 and all("revised candidate" in row[0] for row in pages)
    assert kb.list_textbooks(conn, SLUG)[0].verification_status != "verified"
    assert not kb.search_textbook_fts(conn, SLUG, "高斯定理")


def test_five_acquisition_routes_read_only(conn, course, tmp_path, monkeypatch):
    """来源目录保持原样，各高校检索直链均传递本书的书名或书号。"""
    _lock(conn)
    root = tmp_path / "课堂回放"
    class_dir = root / course.name
    class_dir.mkdir(parents=True)
    custom = tmp_path / "自选书库"
    custom.mkdir()
    inbox = config.get_data_dir() / "textbook_inbox"
    inbox.mkdir(exist_ok=True)
    paths = [class_dir / "同步讲义.md", custom / f"{TITLE}.docx", inbox / f"{ISBN}.pdf"]
    for path in paths:
        path.write_bytes("示例".encode())
    unrelated = root / "其他课程" / "无关讲义.md"
    unrelated.parent.mkdir()
    unrelated.write_text("其他课程", encoding="utf-8")
    monkeypatch.setattr(config, "READONLY_REPLAY_ROOT", root)
    monkeypatch.setattr(config, "READONLY_ROOTS", (root, custom))

    def snapshot():
        """记录所有候选目录及原件指纹，以发现建索引时产生的副作用。"""
        return {p: (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for folder in (root, custom, inbox) for p in folder.rglob("*")}

    before = snapshot()
    guide = kb.get_acquisition_guide(conn, SLUG, [str(custom)])
    assert snapshot() == before
    assert {str(p.resolve()) for p in paths} <= set(guide.local_files)
    assert str(unrelated.resolve()) not in guide.local_files
    assert Path(guide.inbox_path) == inbox and guide.inbox_guide and guide.skeleton_guide
    names = " ".join(item.name for item in guide.library_links)
    assert len(guide.library_links) == 7
    for platform in ("超星", "读秀", "畅想之星", "可知", "科学文库", "CADAL", "国家高等教育智慧教育平台"):
        assert platform.lower() in names.lower()
    for link in guide.library_links:
        assert urlsplit(link.url).netloc
        decoded = unquote_plus(link.url)
        assert ISBN in decoded or TITLE in decoded
    assert {"github.com", "www.icourse163.org"} <= {urlsplit(link.url).netloc for link in guide.open_links}


def test_chunk_resume_and_real_bookmarks(conn, course, tmp_path):
    """通过数据库写入拦截证明已处理页没有重写，并核实书签优先于过期目录。"""
    book = _lock(conn, official_toc=[dict(chapter_code="Ch1", title=CORE, page_start=1),
                                    dict(chapter_code="Ch2", title=EXCLUDED, page_start=9)])
    source = _pdf(tmp_path / "教材.pdf")
    first = kb.ingest_textbook_file(conn, SLUG, source, book.id, max_pages=4)
    assert (first.total_pages, first.processed_pages) == (17, 4)
    # BEFORE INSERT 也会在 INSERT OR REPLACE / IGNORE 时触发，覆盖常见的伪续跑。
    for event, side in (("INSERT", "NEW"), ("UPDATE", "OLD"), ("DELETE", "OLD")):
        conn.execute(f"""CREATE TEMP TRIGGER keep_checkpoint_{event} BEFORE {event} ON textbook_pages_state
                         WHEN {side}.textbook_id = {book.id} AND {side}.page_num <= 4
                         BEGIN SELECT RAISE(ABORT, '重写已有页'); END""")
    done = kb.ingest_textbook_file(conn, SLUG, source, book.id, chunk_size=100)
    assert done.processed_pages == done.total_pages == 17 and done.chunk_size == 15
    assert conn.execute("SELECT COUNT(*) FROM textbook_pages_state WHERE textbook_id=?", (book.id,)).fetchone()[0] == 17
    index = Path(done.index_md_path)
    assert index == config.get_data_dir() / "courses" / SLUG / "textbook" / "INDEX.md"
    contents = index.read_text("utf-8")
    assert CORE in contents and EXCLUDED in contents
    chapters = [kb.get_textbook_chapter(conn, SLUG, book.id, i) for i in (1, 2)]
    assert [(c.page_start, c.page_end) for c in chapters] == [(1, 7), (8, 17)]
    for i, chapter in enumerate(chapters):
        file = index.parent / f"ch{i+1:02}.md"
        assert chapter.matched_syllabus_chapter_id == course.chapters[i].id
        assert file.read_text("utf-8") == chapter.content_md
        for n in range(chapter.page_start, chapter.page_end + 1):
            assert chapter.content_md.count(f"[来源: {TITLE} P.{n}]") == 1
    assert CORE_TEXT in chapters[0].content_md and EXCLUDED_TEXT not in chapters[0].content_md


def test_official_toc_without_bookmarks(conn, course, tmp_path):
    """没有书签时使用官方目录页码，即使正文没有篇章标题。"""
    book = _lock(conn, official_toc=[dict(chapter_code="Ch1", title=CORE, page_start=1),
                                    dict(chapter_code="Ch2", title=EXCLUDED, page_start=3)])
    path = tmp_path / "未编入书签.pdf"
    with pymupdf.open() as pdf:
        for _ in range(4):
            pdf.new_page().insert_text((60, 60), "A page of material without any chapter headings.")
        pdf.save(path)
    done = kb.ingest_textbook_file(conn, SLUG, path, book.id)
    assert [(c.page_start, c.page_end) for c in done.chapters] == [(1, 2), (3, 4)]


def test_interrupted_scan_uses_committed_chunks(conn, course, tmp_path, monkeypatch):
    """模拟第二片 OCR 中断，验证首片已提交，恢复时补做扫描页并保留原页号。"""
    book = _lock(conn)
    path = tmp_path / "扫描页混排.pdf"
    with pymupdf.open() as pdf:
        for n in range(1, 14):
            page = pdf.new_page(width=180, height=90)
            if n == 13:
                page.insert_image(page.rect, stream=_jpeg())
            else:
                page.insert_text((5, 20), "First twelve pages have an embedded text layer.", fontsize=6)
        pdf.save(path)

    def fail_once(*_args):
        """在第一片提交后模拟本次识别被用户终止。"""
        raise InterruptedError("识别中断")

    monkeypatch.setattr(textbook_converters, "_ocr_image", fail_once)
    with pytest.raises(InterruptedError):
        kb.ingest_textbook_file(conn, SLUG, path, book.id)
    assert conn.execute("SELECT COUNT(*) FROM textbook_pages_state WHERE textbook_id=?", (book.id,)).fetchone()[0] == 12

    def scan(image_bytes, *_args):
        """核对 160 DPI 的实际光栅尺寸，并返回可检索的模拟识别文字。"""
        image = cv2.imdecode(np.frombuffer(image_bytes, dtype="uint8"), cv2.IMREAD_GRAYSCALE)
        assert image.shape == (200, 400)
        return "扫描例题的极板电荷"

    monkeypatch.setattr(textbook_converters, "_ocr_image", scan)
    done = kb.ingest_textbook_file(conn, SLUG, path, book.id)
    assert done.processed_pages == 13
    row = conn.execute("SELECT page_kind,text_content FROM textbook_pages_state WHERE textbook_id=? AND page_num=13",
                       (book.id,)).fetchone()
    assert row["page_kind"] != "digital" and "极板电荷" in row["text_content"]


@pytest.mark.parametrize("extension", ["md", "docx"])
def test_local_text_formats_and_heading_boundaries(conn, course, tmp_path, extension):
    """两种非 PDF 来源均保留中文内容，并可按正文中英文章标题拆分。"""
    book = _lock(conn, official_toc=[])
    path = tmp_path / f"讲义.{extension}"
    paragraphs = ["第一章 静电场", CORE_TEXT, "Chapter 2 电介质", EXCLUDED_TEXT]
    if extension == "md":
        path.write_text("\n\n".join(paragraphs), encoding="utf-8")
    else:
        doc = Document()
        for para in paragraphs:
            doc.add_paragraph(para)
        doc.save(path)
    done = kb.ingest_textbook_file(conn, SLUG, path, book.id)
    assert len(done.chapters) == 2
    first, second = (kb.get_textbook_chapter(conn, SLUG, book.id, n) for n in (1, 2))
    assert CORE_TEXT in first.content_md and EXCLUDED_TEXT not in first.content_md
    assert EXCLUDED_TEXT in second.content_md and CORE_TEXT not in second.content_md


def test_skeleton_photograph_and_chinese_retrieval(conn, course):
    """把不含整本教材的骨架与课堂原话相连，并检查补页图片及二字切词。"""
    book = _lock(conn, official_toc=[])
    skeleton = kb.build_skeleton_kb(conn, SLUG, book.id)
    assert Path(skeleton.index_md_path).is_file()
    assert kb.list_textbooks(conn, SLUG)[0].verification_status == "skeleton_only"
    first = kb.get_textbook_chapter(conn, SLUG, book.id, 1)
    assert "定理 1.2 适用于任意闭合曲面。" in first.content_md
    image = _jpeg()
    supplement = kb.supplement_page_photo(conn, SLUG, book.id, 1, "45", image, "示例照片.jpg",
                                          ocr_runner=_ocr("例题：在高斯定理的应用中求电荷。"))
    anchor = f"[来源: {TITLE} 实拍补页 P.45]"
    assert anchor in supplement.content_md and "高斯定理" in supplement.content_md
    assert Path(supplement.md_path).read_text("utf-8") == supplement.content_md
    assets = Path(supplement.md_path).parent / "assets"
    assert any(f.read_bytes() == image for f in assets.iterdir() if f.is_file())
    for concept in ("高斯定理", "斯定"):
        hit, = kb.search_textbook_fts(conn, SLUG, concept)
        assert (hit.textbook_id, hit.chapter_index) == (book.id, 1)
        assert "高斯定理" in hit.snippet and anchor in hit.snippet


def test_injected_textbook_scope_and_pain_point(conn, course, tmp_path):
    """检索卡点时排除不考正文，引用保持页码，索引列入外部代理的可读路径。"""
    book = _lock(conn)
    done = kb.ingest_textbook_file(conn, SLUG, _pdf(tmp_path / "引用.pdf"), book.id)
    requested = [c.id for c in course.chapters]
    for pain in ("高斯定理", "铁电畴翻转"):
        pack = generate_context_pack(conn, SLUG, ContextPackRequest(chapter_ids=requested, pain_point=pain))
        assert "## 【指定教材验真原文与公式定义】" in pack.content and CORE_TEXT in pack.content
        assert f"[来源: {TITLE} P." in pack.content and done.index_md_path in pack.agent_paths
        assert EXCLUDED_TEXT not in pack.content


def _ok(response):
    """核对 HTTP 响应状态，并在失败时提供实际返回的业务错误。"""
    assert response.is_success, (response.request.url.path, response.text)
    return response.json()


def test_textbook_rest_endpoints(conn, course, tmp_path, monkeypatch):
    """通过路由实际提交 JSON、表单与文件上传，并从课程检索和单章端点回读。"""
    monkeypatch.setattr(textbook_converters, "_ocr_image", lambda *_args, **_kwargs: f"ISBN {ISBN} 高斯定理")
    path = _pdf(tmp_path / "完整教材.pdf")
    payload = path.read_bytes()
    base = f"/api/courses/{SLUG}/textbook"
    with TestClient(create_app()) as client:
        backends = _ok(client.get("/api/textbook/backends"))
        assert {b["name"] for b in backends} == {"local_pymupdf_rapidocr", "mineru", "pix2text", "byom_vlm"}
        assert any(b["name"] == "local_pymupdf_rapidocr" and b["available"] for b in backends)
        assert _ok(client.get(base + "/clues"))
        assert _ok(client.get(base)) == []
        book = _ok(client.post(base + "/lock", json=dict(title=TITLE, edition="第2版", isbn=ISBN)))
        key = book["id"]
        assert _ok(client.get(base))[0]["backends"] and book["chapters"] == []
        assert len(_ok(client.get(base + "/acquisition-guide"))["library_links"]) == 7
        image = ("拍照.jpg", _jpeg(), "image/jpeg")
        parsed = _ok(client.post(base + "/parse-isbn-image", files={"file": image}))
        assert parsed["isbn"] == ISBN and parsed["valid"]
        skeleton = _ok(client.post(f"{base}/{key}/build-skeleton"))
        assert skeleton["chapters"]
        uploaded = ("完整教材.pdf", payload, "application/pdf")
        for kwargs in ({"json": {"file_path": str(path), "textbook_id": key}},
                       {"data": {"textbook_id": key}, "files": {"file": uploaded}}):
            assert _ok(client.post(base + "/verify-pdf", **kwargs))["verification_status"] == "verified"
        partial = _ok(client.post(base + "/ingest", json=dict(file_path=str(path), textbook_id=key,
                                                              max_pages=3, backend="byom_vlm")))
        assert partial["fallback_from"] == "byom_vlm" and partial["processed_pages"] == 3
        complete = _ok(client.post(base + "/ingest", data={"textbook_id": key, "chunk_size": 10},
                                   files={"file": uploaded}))
        assert complete["processed_pages"] == 17
        photo = _ok(client.post(f"{base}/{key}/supplement-photo", files={"file": image},
                                data={"chapter_index": 1, "page_label": "5a"}))
        assert f"[来源: {TITLE} 实拍补页 P.5a]" in photo["content_md"]
        search = _ok(client.get(base + "/search", params={"q": "高斯定理", "limit": 1}))
        assert len(search) == 1 and search[0]["textbook_id"] == key
        chapter = _ok(client.get(f"{base}/{key}/chapters/1"))
        assert chapter["content_md"] == photo["content_md"]
        assert client.get(f"/api/courses/no-such-course/textbook/{key}/chapters/1").status_code == 404


@pytest.mark.skipif(not REAL_PDF.is_file(), reason="本机未挂载离散数学复习 PDF")
def test_real_discrete_math_first_24_pages(conn):
    """使用真实离散数学课程档案验证候选讲义，原件只读，转换结果存于隔离目录。"""
    slug = "discrete-math"
    # 优先使用工作台实际档案；独立克隆只挂载课堂资料时，沿用内置的本校考纲。
    candidates = [ancestor / "workspace_data" / "courses" / slug / "profile.json"
                  for ancestor in (config.PROJECT_ROOT, *config.PROJECT_ROOT.parents)
                  if ancestor.name in {"wt-textbook-kb", "exam-sprint-workbench"}]
    mirror = next((p for p in candidates if p.is_file()), None)
    if mirror:
        profile = json.loads(mirror.read_text("utf-8"))
        chapters = [dict(chapter_code=c["chapter_code"], title=c["title"], syllabus_status=c["syllabus_status"],
                         evidence_items=[{k: e[k] for k in ("source_file", "source_type", "locator", "quote")}
                                         for e in c["evidence_items"]]) for c in profile["chapters"]]
    else:
        chapters = [dict(chapter_code=c.code, title=c.title, syllabus_status=c.status) for c in DISCRETE]
    with conn:
        conn.execute("INSERT INTO courses(slug,name) VALUES(?,?)", (slug, "离散数学"))
    apply_offline_profile_patch(conn, slug, OfflineProfilePatchRequest(chapters=chapters))
    starts = [(2, "命题逻辑基本概念"), (22, "命题逻辑等值演算"), (51, "命题逻辑的推理理论"),
              (74, "一阶逻辑的基本概念"), (91, "一阶逻辑等值演算与推理"), (115, "集合代数"), (151, "二元关系")]
    book = kb.lock_textbook_edition(conn, slug, TextbookLockRequest(
        title="离散数学", edition="第2版", authors="屈婉玲、耿素云、张立昂",
        official_toc=[dict(chapter_code=f"Ch{n}", title=title, page_start=start)
                      for n, (start, title) in enumerate(starts, 1)]))
    with REAL_PDF.open("rb") as original:
        before = (REAL_PDF.stat().st_mtime_ns, hashlib.file_digest(original, "sha256").hexdigest())
    report = kb.verify_candidate_pdf(conn, slug, REAL_PDF, book.id)
    covered = {item.course_chapter.split()[0]: item for item in report.matched_chapters}
    assert all(covered[code].status == "matched" for code in ("Ch1-3", "Ch4-5", "Ch6", "Ch7"))
    assert all(title in " ".join(item.pdf_heading for item in covered.values()) for _, title in starts)
    assert covered["Ch14-17"].status == "missing" and any("图论" in w for w in report.drift_warnings)
    assert report.match_score >= 0.65 and report.verification_status == "drift_warning"
    done = kb.ingest_textbook_file(conn, slug, REAL_PDF, book.id, chunk_size=12, max_pages=24)
    assert done.processed_pages == 24 and done.total_pages == 223 and Path(done.index_md_path).is_file()
    pages = dict(conn.execute("SELECT page_num,text_content FROM textbook_pages_state WHERE textbook_id=?",
                              (book.id,)).fetchall())
    assert set(pages) == set(range(1, 25))
    assert "命题" in pages[3] and "真值表" in pages[24]
    assert any("[来源: 离散数学 P.24]" in Path(c.md_path).read_text("utf-8") for c in done.chapters)
    with REAL_PDF.open("rb") as original:
        assert (REAL_PDF.stat().st_mtime_ns, hashlib.file_digest(original, "sha256").hexdigest()) == before
    print(f"离散数学/复习.pdf：{report.verification_status}，匹配度 {report.match_score:.4f}，"
          f"已转换 {done.processed_pages}/{done.total_pages} 页。"
          f"验真提示：{'；'.join(report.drift_warnings)}")

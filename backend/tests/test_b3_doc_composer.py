"""doc_composer 双轨汇编导出、字体探测、缺工具降级与后端路由测试。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.services import demo_course_service
from doc_composer import (
    ComposeItem,
    ComposeOptions,
    DependencyMissingError,
    compose_bundle,
    detect_cjk_font,
    parse_page_ranges,
    probe_composer_tools,
)


def _make_sample_pdf(path: Path, prefix: str, pages: int) -> None:
    """生成带中文文本与书签的多页测试 PDF。"""
    doc = pymupdf.open()
    try:
        for i in range(1, pages + 1):
            page = doc.new_page(width=595.28, height=841.89)
            page.insert_textbox(
                pymupdf.Rect(50, 60, 540, 760),
                f"{prefix} 第 {i} 页\n核心定理与例题内容 {prefix}-{i}",
                fontsize=12,
                fontname="china-s",
            )
        doc.set_toc([[1, f"{prefix} 章节", 1]])
        doc.save(path)
    finally:
        doc.close()


def test_parse_page_ranges_valid_and_invalid() -> None:
    """校验页码范围解析与越界拦截。"""
    assert parse_page_ranges("", 4) == [0, 1, 2, 3]
    assert parse_page_ranges("1-2, 4", 5) == [0, 1, 3]
    with pytest.raises(ValueError):
        parse_page_ranges("3-1", 5)
    with pytest.raises(ValueError):
        parse_page_ranges("6", 5)


def test_track1_md_and_offline_html(tmp_path: Path) -> None:
    """轨道 1 导出 Markdown 与零 CDN 自包含离线 HTML。"""
    items = [
        ComposeItem(
            item_id="doc-1",
            title="极限与连续精讲",
            kind="markdown",
            content_markdown="# 核心结论\n\n- 第一重要极限：$\\lim_{x\\to 0}\\frac{\\sin x}{x}=1$\n\n```python\nprint('ok')\n```",
            anchor="ch01#p1",
            source_label="teacher_must",
        ),
        ComposeItem(
            item_id="doc-2",
            title="罗尔定理笔记",
            kind="markdown",
            content_markdown="> 构造辅助函数 $F(x)=e^x f(x)$。",
        ),
    ]
    md_res = compose_bundle(items, ComposeOptions(title="高数汇编", output_format="md"), tmp_path / "out.md")
    assert md_res.output_path.is_file()
    assert md_res.metadata_path.is_file()
    assert "极限与连续精讲" in md_res.output_path.read_text(encoding="utf-8")

    html_res = compose_bundle(items, ComposeOptions(title="高数汇编", output_format="html"), tmp_path / "out.html")
    html_text = html_res.output_path.read_text(encoding="utf-8")
    assert "<!doctype html>" in html_text.lower()
    assert "http://" not in html_text and "https://" not in html_text
    assert "罗尔定理笔记" in html_text


def test_missing_pandoc_and_typst_degrade_and_strict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """缺少 pandoc/typst 时非严格模式降级为 MD/HTML，strict=True 抛 DependencyMissingError。"""
    monkeypatch.setenv("COURSEHUB_PANDOC_BIN", "")
    monkeypatch.setenv("COURSEHUB_TYPST_BIN", "")

    items = [ComposeItem(item_id="n1", title="测试片段", content_markdown="正文内容包含中文与公式。")]

    res_docx = compose_bundle(items, ComposeOptions(output_format="docx", strict=False), tmp_path / "a.docx")
    assert res_docx.degraded is True
    assert res_docx.actual_format == "md"
    assert res_docx.output_path.suffix == ".md"
    assert res_docx.metadata["degraded"] is True

    res_pdf = compose_bundle(items, ComposeOptions(output_format="pdf", strict=False), tmp_path / "b.pdf")
    assert res_pdf.degraded is True
    assert res_pdf.actual_format == "html"
    assert res_pdf.output_path.suffix == ".html"

    with pytest.raises(DependencyMissingError):
        compose_bundle(items, ComposeOptions(output_format="docx", strict=True), tmp_path / "strict.docx")
    with pytest.raises(DependencyMissingError):
        compose_bundle(items, ComposeOptions(output_format="pdf", strict=True), tmp_path / "strict.pdf")


def test_typst_pdf_and_pandoc_docx_when_installed(tmp_path: Path) -> None:
    """本机已安装 Typst/Pandoc 时验证真机导出、显式字体路径与元数据版本记录。"""
    tools = probe_composer_tools()
    items = [
        ComposeItem(
            item_id="d1",
            title="概率论核心讲义",
            content_markdown="## 切比雪夫不等式\n\n只考均值与方差上界估计，公式：$\\lim_{x\\to 0} x$。\n\n```python\nprint(123)\n```",
            anchor="ch04#p118",
        )
    ]
    if tools["typst_available"]:
        font = detect_cjk_font()
        assert font.family
        pdf_res = compose_bundle(items, ComposeOptions(title="Typst 实测", output_format="pdf"), tmp_path / "real.pdf")
        assert pdf_res.degraded is False
        assert pdf_res.output_path.read_bytes()[:4] == b"%PDF"
        assert pdf_res.metadata["tools"]["typst_version"]
        with pymupdf.open(pdf_res.output_path) as doc:
            full_txt = "".join(p.get_text("text") for p in doc)
            assert "概率论核心讲义" in full_txt

    if tools["pandoc_available"]:
        docx_res = compose_bundle(items, ComposeOptions(title="Pandoc 实测", output_format="docx"), tmp_path / "real.docx")
        assert docx_res.degraded is False
        assert docx_res.output_path.is_file() and docx_res.output_path.stat().st_size > 1000
        assert docx_res.metadata["tools"]["pandoc_version"]


def test_track2_merge_pdf_with_ranges_toc_and_office_bridge(tmp_path: Path) -> None:
    """轨道 2 按页码范围拼装 PDF，验证树形书签 TOC、统一页码与 Office 转换回调。"""
    pdf1 = tmp_path / "a.pdf"
    pdf2 = tmp_path / "b.pdf"
    office_src = tmp_path / "slides.pptx"
    office_converted = tmp_path / "slides_converted.pdf"
    _make_sample_pdf(pdf1, "讲义A", 3)
    _make_sample_pdf(pdf2, "真题B", 2)
    _make_sample_pdf(office_converted, "课件C", 1)
    office_src.write_bytes(b"fake-pptx")

    called_office: list[Path] = []

    def fake_office_converter(p: Path) -> Path:
        called_office.append(p)
        return office_converted

    items = [
        ComposeItem(item_id="1", title="讲义A精选", kind="pdf", source_path=pdf1, page_ranges="1,3"),
        ComposeItem(item_id="2", title="真题B第2页", kind="pdf", source_path=pdf2, page_ranges="2"),
        ComposeItem(item_id="3", title="课件C", kind="office", source_path=office_src),
    ]
    out_pdf = tmp_path / "merged.pdf"
    res = compose_bundle(
        items,
        ComposeOptions(title="拼装总集", output_format="merge_pdf", office_converter=fake_office_converter),
        out_pdf,
    )
    assert called_office == [office_src]
    assert res.output_path.is_file()
    with pymupdf.open(res.output_path) as doc:
        assert doc.page_count == 4
        toc = doc.get_toc(simple=True)
        assert any("讲义A精选" in row[1] and row[2] == 1 for row in toc)
        assert any("真题B第2页" in row[1] and row[2] == 3 for row in toc)
        assert any("课件C" in row[1] and row[2] == 4 for row in toc)
        assert "第 1 页 / 共 4 页" in doc[0].get_text("text")
        assert "第 4 页 / 共 4 页" in doc[3].get_text("text")


def test_compose_api_and_download_route(conn: sqlite3.Connection) -> None:
    """验证 /api/courses/{slug}/compose 与下载接口（含已归档课程放行只读导出）。"""
    with conn:
        demo_course_service.seed_demo_course(conn)

    client = TestClient(app)
    resp = client.post(
        "/api/courses/demo-calculus/compose",
        json={
            "output_format": "merge_pdf",
            "title": "示范课原件合订本",
            "items": [
                {"type": "kb_doc", "doc_id": "demo-calculus:material:formula-card-pdf", "page_ranges": "1-2"},
                {"type": "kb_doc", "doc_id": "demo-calculus:material:lecture-limits"},
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["download_url"].startswith("/api/courses/demo-calculus/compose/download/compose_demo-calculus_")

    dl = client.get(payload["download_url"])
    assert dl.status_code == 200
    assert dl.content[:4] == b"%PDF"

    # 归档课程后仍允许只读汇编导出
    with conn:
        conn.execute("UPDATE courses SET is_archived=1 WHERE slug='demo-calculus'")
    archived_resp = client.post(
        "/api/courses/demo-calculus/compose",
        json={
            "output_format": "html",
            "items": [{"type": "kb_doc", "doc_id": "demo-calculus:material:lecture-limits"}],
        },
    )
    assert archived_resp.status_code == 200
    font_meta = archived_resp.json()["metadata"]["font"]
    assert "font_path" not in font_meta
    assert "C:\\Users\\" not in json.dumps(archived_resp.json(), ensure_ascii=False)

    # P2-7 回归：缺省 chapter_id 返回 422 而非 500
    bad_req = client.post(
        "/api/courses/demo-calculus/compose",
        json={"output_format": "md", "items": [{"type": "chapter"}]},
    )
    assert bad_req.status_code == 422

    # P1-2 回归：HTML 文档流强制 attachment + sandbox + nosniff
    from backend.app import config
    from backend.app.search import kb_index
    from backend.app.search.kb_index import KBDocument

    html_rel = "courses/demo-calculus/demo_assets/evil.html"
    html_file = config.get_data_dir() / html_rel
    html_file.parent.mkdir(parents=True, exist_ok=True)
    html_file.write_text("<script>alert(1)</script>", encoding="utf-8")
    with conn:
        kb_index.upsert(
            conn,
            KBDocument(
                doc_id="demo-calculus:material:evil-html",
                course_slug="demo-calculus",
                kind="inbox_material",
                title="evil.html",
                rel_path=html_rel,
                media_type="text/html",
            ),
        )
    file_resp = client.get("/api/courses/demo-calculus/kb/documents/demo-calculus%3Amaterial%3Aevil-html/file")
    assert file_resp.status_code == 200
    assert file_resp.headers.get("x-content-type-options") == "nosniff"
    assert "attachment" in (file_resp.headers.get("content-disposition") or "").lower()
    assert "sandbox" in (file_resp.headers.get("content-security-policy") or "").lower()

"""验证三套备考预设的真实产物、降级及 REST / CLI 入口。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from zipfile import ZipFile

import pymupdf
import pytest
from docx import Document
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from backend.app import cli
from backend.app.main import app
from backend.app.services import demo_course_service
from doc_composer import ComposeItem, ComposeOptions, DependencyMissingError, compose_bundle, probe_composer_tools


@pytest.fixture
def installed_typst() -> None:
    """优先验收实际 PDF，缺 Typst 的环境仍运行降级用例。"""
    if not probe_composer_tools()["typst_available"]:
        pytest.skip("当前环境缺少 Typst")


@pytest.fixture
def plan(conn: sqlite3.Connection) -> list[dict]:
    """通过真实数据库检验结构化题型、答案和章节外键。"""
    with conn:
        demo_course_service.seed_demo_course(conn)
        ids = {row[0]: row[1] for row in conn.execute(
            "SELECT chapter_code,id FROM chapters WHERE course_slug='demo-calculus'"
        )}
        choices = [{"key": "A", "text": "连续"}, {"key": "B", "text": "处处可导"}]
        cases = [
            ("ch01", "single", "可导函数必然具有哪项性质？", choices, "A"),
            ("ch02", "judge", "可导函数一定连续。", ["正确", "错误"], "正确"),
            ("ch02", "judge", "连续函数必然可导。", ["正确", "错误"], False),
            ("ch01", "blank", "自然对数的底数为____。", [], ["e"]),
        ]
        items = []
        for chapter, kind, stem, options, answer in cases:
            qid = conn.execute(
                """INSERT INTO quiz_questions(course_slug,chapter_id,question_type,stem,options_json,answer_json,explanation)
                   VALUES ('demo-calculus',?,?,?,?,?,?)""",
                (ids[chapter], kind, stem, json.dumps(options, ensure_ascii=False), json.dumps(answer, ensure_ascii=False), "重复解析"),
            ).lastrowid
            items.append({"type": "question", "question_id": qid})
    items.append({
        "type": "markdown", "title": "Ch02 补充题", "content_markdown": """# 前言
冗余前言
## 目录
1. [第一题](#question1)
## 1. [多选题] 下列哪些数为素数？
> 来源：某讲义
> 定位：第二页
- A. 2
- B. 4
- C. 5
**参考答案**：A、C
答案：AC
解析：重复解析
## 2. 【判断题】所有素数均为奇数。
- A. 对
- B. 错
答案：错误
""",
    })
    return items


def _pdf_text(path: str | Path) -> str:
    """按页读取 PDF 文本层。"""
    with pymupdf.open(path) as doc:
        return "\n".join(page.get_text() for page in doc)


def _assert_clean_quiz(text: str) -> None:
    """校验题序、勾选、判断题与唯一的填空答案。"""
    for redundant in ("冗余前言", "目录", "生成时间", "某讲义", "定位", "参考答案", "重复解析"):
        assert redundant not in text
    assert "[✓] A." in text and "[ ] B." in text and "[✓] C." in text
    assert "1. [单选]" in text and "5. [多选]" in text
    assert "可导函数一定连续。【对】" in text and "连续函数必然可导。【错】" in text
    assert "所有素数均为奇数。【错】" in text
    assert "A. 对" not in text and "B. 错" not in text
    assert text.count("答案：") == 1 and "答案：e" in text


def test_concise_quiz_word_and_pdf(plan: list[dict], installed_typst, monkeypatch: pytest.MonkeyPatch) -> None:
    """同次请求生成可阅读的 Word 与 Typst PDF，无需 Pandoc。"""
    monkeypatch.setenv("COURSEHUB_PANDOC_BIN", "")
    with TestClient(app) as client:
        response = client.post("/api/courses/demo-calculus/compose", json={"items": plan, "preset": "concise-quiz"})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["actual_format"] == "docx" and not result["degraded"]
    assert [artifact["kind"] for artifact in result["extra_artifacts"]] == ["pdf"]
    _assert_clean_quiz("\n".join(p.text for p in Document(result["output_path"]).paragraphs))
    _assert_clean_quiz(_pdf_text(result["extra_artifacts"][0]["path"]))


def test_mobile_pdf_format(tmp_path: Path, installed_typst) -> None:
    """校验真实页面尺寸、字体大小、正文颜色及长内容换页。"""
    items = [ComposeItem("note", "中值定理", content_markdown=
                         "## 核心口令\n端点连续，区间内可导。\n\n" + "精炼笔记：检查定理的全部前提。\n" * 35)]
    result = compose_bundle(items, ComposeOptions(preset="mobile-commute"), tmp_path / "mobile.pdf")
    assert result.actual_format == "pdf" and not result.degraded
    with pymupdf.open(result.output_path) as pdf:
        assert len(pdf) > 1
        assert pdf[0].rect.width == pytest.approx(105 * 72 / 25.4, abs=0.5)
        assert pdf[0].rect.height == pytest.approx(186 * 72 / 25.4, abs=0.5)
        spans = [span for b in pdf[0].get_text("dict")["blocks"] for line in b.get("lines", []) for span in line["spans"]]
        assert any("端点连续" in span["text"] and span["size"] == pytest.approx(13.5) and span["color"] == 0x141414
                   for span in spans)
        assert any("核心口令" in span["text"] for span in spans)
        assert sum(page.get_text().count("精炼笔记") for page in pdf) == 35


@pytest.mark.parametrize("fallback", [False, True])
def test_chapter_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: bool) -> None:
    """验证原件选页、稳定归章、逐题书签的实际页码，以及 ZIP 文件清单。"""
    if fallback:
        monkeypatch.setenv("COURSEHUB_TYPST_BIN", "")
    elif not probe_composer_tools()["typst_available"]:
        pytest.skip("当前环境缺少 Typst")
    source_path = tmp_path / "source.pdf"
    with pymupdf.open() as source:
        for index in range(1, 4):
            source.new_page(width=595.28, height=841.89).insert_text((70, 90), f"Original {index}")
        source.save(source_path)
    items = [
        ComposeItem("1", "原卷选页", anchor="ch02#p3", source_path=source_path, page_ranges="3,1"),
        ComposeItem("2", "第一章讲义", content_markdown="开篇正文。\n" + "第一页长正文。\n" * 90 + "## 2. [判断] 本题须定位到后续页。"),
        ComposeItem("3", "第二章补充题", content_markdown="补充正文。"),
        ComposeItem("4", "附加资料", content_markdown="未分章正文。"),
    ]
    result = compose_bundle(items, ComposeOptions(preset="chapter-split-bundle"), tmp_path / "book.pdf")
    assert result.actual_format == "merge_pdf" and result.degraded == fallback
    chapters = [Path(artifact["path"]) for artifact in result.extra_artifacts if artifact["kind"] == "pdf"]
    assert len(chapters) == 3 and all(path.read_bytes().startswith(b"%PDF") for path in chapters)
    chapter_pages = []
    for path in chapters:
        with pymupdf.open(path) as chapter:
            chapter_pages.append(len(chapter))
    assert chapter_pages[0] == 3 and chapter_pages[1] > 1 and chapter_pages[2] == 1
    with pymupdf.open(result.output_path) as book:
        assert len(book) == sum(chapter_pages)
        toc = book.get_toc()
        assert [entry for entry in toc if entry[0] == 1] == [
            [1, "第2章", 1], [1, "第1章", 4], [1, "未分章资料", 4 + chapter_pages[1]],
        ]
        assert [2, "原卷选页", 1] in toc and [2, "第二章补充题", 3] in toc
        question = next(entry for entry in toc if "本题须定位到后续页" in entry[1])
        assert question[0] == 2 and question[2] > 4
        assert "本题须定位到后续页" in book[question[2] - 1].get_text()
        assert "Original 3" in book[0].get_text() and "Original 1" in book[1].get_text()
        assert "Original 2" not in "".join(page.get_text() for page in book)
        assert f"第 {len(book)} 页 / 共 {len(book)} 页" in book[-1].get_text()
    with ZipFile(result.extra_artifacts[-1]["path"]) as zipped:
        assert zipped.namelist() == [path.name for path in [*chapters, result.output_path]]


@pytest.mark.parametrize("preset,main_kind,extras", [
    ("concise-quiz", "docx", ["html"]),
    ("mobile-commute", "html", []),
    ("chapter-split-bundle", "merge_pdf", ["pdf", "pdf", "zip"]),
])
def test_preset_api_and_cli_without_typst(
    plan: list[dict], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    preset: str, main_kind: str, extras: list[str],
) -> None:
    """无 Typst 时验证 HTTP 下载、元数据、CLI 契约及严格模式。"""
    monkeypatch.setenv("COURSEHUB_TYPST_BIN", "")
    monkeypatch.setenv("COURSEHUB_PANDOC_BIN", "")
    route = "/api/courses/demo-calculus/compose"
    with TestClient(app) as client:
        response = client.post(route, json={"preset": preset, "items": plan})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["degraded"] and result["actual_format"] == main_kind
        assert result["metadata"]["preset"] == preset
        assert result["metadata"]["extra_artifacts"] == result["extra_artifacts"]
        stored = json.loads(Path(result["metadata_path"]).read_text(encoding="utf-8"))
        assert stored["extra_artifacts"] == result["extra_artifacts"]
        assert [artifact["kind"] for artifact in result["extra_artifacts"]] == extras
        for artifact in [result, *result["extra_artifacts"]]:
            assert artifact["filename"].startswith("compose_demo-calculus_")
            fetched = client.get(artifact["download_url"])
            assert fetched.status_code == 200
            if artifact["filename"].endswith(".zip"):
                assert fetched.headers["content-type"] == "application/zip" and fetched.content.startswith(b"PK")
            if artifact["filename"].endswith(".pdf"):
                assert fetched.content.startswith(b"%PDF")
            if artifact["filename"].endswith(".html"):
                assert "https://" not in fetched.text and "http://" not in fetched.text
                if preset == "mobile-commute":
                    assert "max-width: 420px" in fetched.text and "13.5pt" in fetched.text and "#141414" in fetched.text
                else:
                    _assert_clean_quiz(fetched.text)
        assert client.post(route, json={"preset": preset, "items": plan, "strict": True}).status_code == 424

    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    args = ["compose", "--course", "demo-calculus", "--plan", str(plan_path), "--preset", preset,
            "--out", str(tmp_path / "cli-output.pdf"), "--json"]
    assert cli.main(args) == 0
    envelope = json.loads(capsys.readouterr().out)
    schema_path = Path(__file__).resolve().parents[2] / "contracts" / "schemas" / "cli-envelope.schema.json"
    Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8")), format_checker=FormatChecker()).validate(envelope)
    assert envelope["exit_code"] == 0 and envelope["data"]["actual_format"] == main_kind
    assert all(Path(artifact["path"]).parent == tmp_path for artifact in envelope["data"]["extra_artifacts"])
    assert cli.main([*args, "--strict"]) == 8


def test_explicit_format_and_strict_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """指定 HTML 时无需 Typst，严格 PDF 失败时不发布配套 Word。"""
    monkeypatch.setenv("COURSEHUB_TYPST_BIN", "")
    items = [ComposeItem("1", "复习笔记", content_markdown="核心考点：检查定理的前提。")]
    result = compose_bundle(items, ComposeOptions(preset="mobile-commute", output_format="html", strict=True), tmp_path / "note.html")
    assert not result.degraded and 'class="highlight"' in result.output_path.read_text(encoding="utf-8")
    with pytest.raises(DependencyMissingError):
        compose_bundle(items, ComposeOptions(preset="concise-quiz", strict=True), tmp_path / "strict.docx")
    assert not (tmp_path / "strict.docx").exists()

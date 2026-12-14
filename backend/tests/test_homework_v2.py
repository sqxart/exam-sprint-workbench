"""通过真实文档、合成扫描图和 HTTP 请求验收作业库。"""

import io
import json
from pathlib import Path

import cv2
import numpy as np
import pymupdf
import pytest
import rapidocr_onnxruntime
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls
from fastapi.testclient import TestClient

from backend.app import config
from backend.app.main import create_app
from backend.app.models.schemas import HomeworkCommitRequest, HomeworkDraftQuestion, QuizQuestionCreateRequest
from backend.app.services import homework_service as homework, quiz_service as quiz

SLUG = "geometry-homework"
OTHER = "other-homework"
BASE = f"/api/courses/{SLUG}/homework"
OTHER_BASE = f"/api/courses/{OTHER}/homework"
QUIZ = f"/api/courses/{SLUG}/quiz/questions"


@pytest.fixture
def chapters(conn):
    """用独立数据库准备两门课和四个可区分的章节。"""
    with conn:
        conn.executemany("INSERT INTO courses(slug,name) VALUES(?,?)", ((SLUG, "平面几何"), (OTHER, "另一门课")))
        result = {}
        for slug, code, title, points, status in (
            (SLUG, "A", "平面面积", ["三角形", "平行四边形"], "core"),
            (SLUG, "B", "圆周长", ["圆周长"], "low_freq"),
            (SLUG, "C", "空间体积", ["棱柱"], "excluded"),
            (OTHER, "D", "外课章节", [], "core"),
        ):
            result[code] = conn.execute("""INSERT INTO chapters(course_slug,chapter_code,title,key_points_json,
                syllabus_status,sort_order) VALUES(?,?,?,?,?,?)""",
                (slug, code, title, json.dumps(points, ensure_ascii=False), status, len(result))).lastrowid
    return result


@pytest.fixture
def client(chapters):
    """使用已初始化的测试库直接验证 ASGI 路由。"""
    return TestClient(create_app())


def _ok(response, status=200):
    """验证 HTTP 状态并返回 JSON 内容。"""
    assert response.status_code == status, response.text
    return response.json()


def _png(image):
    """将合成作业或截图编码为可上传的 PNG。"""
    success, data = cv2.imencode(".png", image)
    assert success
    return data.tobytes()


def _triangle_image():
    """构造独立三角形线图，供文档内嵌和手写配图测试使用。"""
    pixels = np.full((190, 300, 3), 255, dtype=np.uint8)
    cv2.polylines(pixels, [np.int32([(18, 14), (18, 165), (270, 165)])], True, (0, 0, 0), 5)
    return pixels


def _photo_image():
    """将带红笔迹和独立线图的作业页斜拍到灰色桌面。"""
    page = np.full((900, 690, 3), 255, dtype=np.uint8)
    page[280:470, 120:420] = _triangle_image()
    cv2.line(page, (465, 330), (580, 426), (0, 0, 230), 12)
    cv2.putText(page, "1. Area", (70, 155), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (0, 0, 0), 2)
    cv2.putText(page, "2. Perimeter", (70, 690), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (0, 0, 0), 2)
    source = np.float32([(0, 0), (689, 0), (689, 899), (0, 899)])
    target = np.float32([(68, 38), (754, 78), (720, 994), (32, 944)])
    return cv2.warpPerspective(page, cv2.getPerspectiveTransform(source, target), (800, 1040),
                               borderValue=(55, 55, 55))


def _blocks(rows):
    """生成 RapidOCR 兼容的识别框，坐标使用同一张页图的像素。"""
    return [([[x, y], [x + w, y], [x + w, y + 32], [x, y + 32]], text, 0.98)
            for x, y, w, text in rows], None


def test_photo_scan_cleans_segments_and_serves_assets(conn, client, chapters, monkeypatch):
    """验证透视去红、带图切题、答案页 OCR 回填、自动入库和静态路径约束。"""
    image = _photo_image()
    read_files = []

    def recognize(path):
        """返回清洗后的主作业和答案页坐标文字，记录实际读图次数。"""
        name = Path(path).name
        read_files.append(name)
        if name == "answer_1.png":
            return _blocks([(60, 90, 540, "第1题 解：24 平方厘米 解析：底乘高除以二。"),
                            (60, 150, 460, "（2）答案：16 厘米")])
        return _blocks([(62, 118, 510, "【1】如图求三角形面积。"),
                        (62, 665, 500, "2) 计算圆周长。")])

    monkeypatch.setattr(rapidocr_onnxruntime, "RapidOCR", lambda: recognize)
    preview = _ok(client.post(f"{BASE}/import/photo",
        files=[("files", ("斜拍.png", _png(image))), ("answer_files", ("答案.png", _png(image)))],
        data={"title": "第一次手写作业", "auto_commit": "true"}))
    assert read_files == ["page_1.png", "answer_1.png"]
    assert preview["source_mode"] == "photo_scan" and preview["draft_bucket"].startswith("draft_")
    page, = preview["page_previews"]
    assert page["page_num"] == 1 and "三角形面积" in page["ocr_text_preview"]
    first, second = preview["questions"]
    assert (first["question_no"], first["answer"], first["explanation"], first["chapter_id"]) == (
        "1", "24 平方厘米", "底乘高除以二。", chapters["A"])
    assert (second["question_no"], second["answer"], second["chapter_id"]) == ("2", "16 厘米", chapters["B"])
    assert second["figure_urls"] == []
    figure_url, = first["figure_urls"]

    page_response = client.get(page["cleaned_image_url"])
    assert page_response.status_code == 200 and page_response.headers["content-type"] == "image/png"
    cleaned = cv2.imdecode(np.frombuffer(page_response.content, np.uint8), cv2.IMREAD_COLOR)
    # 校正后的纸面比原图小，原来可见的大片红色像素已被清除。
    assert cleaned.shape[0] < image.shape[0] - 30 and cleaned.shape[1] < image.shape[1] - 30
    assert np.count_nonzero((image[:, :, 2] > 150) & (image[:, :, 1] < 70)) > 500
    assert np.count_nonzero((cleaned[:, :, 2] > 150) & (cleaned[:, :, 1] < 70)) == 0

    asset = client.get(figure_url)
    filename = figure_url.rsplit("/", 1)[1]
    bucket = preview["draft_bucket"]
    assert asset.status_code == 200 and asset.headers["content-type"] == "image/png"
    stored = config.get_data_dir() / "courses" / SLUG / "homework" / bucket
    assert (stored / filename).read_bytes() == asset.content
    assert not (stored / "answer_1.png").exists()
    for suffix in (f"{bucket}/..%5Cpage_1.png", f"{bucket}/..%2Fpage_1.png",
                   f"{bucket}/NUL.png", "private/page_1.png", f"{bucket}/workbench.db"):
        assert client.get(f"/api/homework/assets/{SLUG}/{suffix}").status_code in (404, 422)
    with pytest.raises(ValueError):
        homework.asset_path("../geometry-homework", bucket, filename)
    detail = _ok(client.get(f"{BASE}/sets/{preview['committed_set_id']}"))
    assert detail["title"] == "第一次手写作业" and detail["question_count"] == 2
    assert detail["questions"][0]["figure_urls"] == [figure_url]
    assert conn.execute("SELECT COUNT(*) FROM fsrs_states").fetchone()[0] >= 2


def _word_document():
    """创建带公式和按题定位线图的真实 Word 练习。"""
    document = Document()
    document.add_paragraph("一、计算题")
    question = document.add_paragraph("第1题 计算三角形面积，已知底边 ")
    question._p.append(parse_xml(f'<m:oMath {nsdecls("m")}><m:r><m:t>b=6</m:t></m:r></m:oMath>'))
    document.add_picture(io.BytesIO(_png(_triangle_image())))
    document.add_paragraph("二、判断题")
    document.add_paragraph("（2）同圆内的圆周长相同。")
    target = io.BytesIO()
    document.save(target)
    return target.getvalue()


def _pdf_document(scanned=False):
    """创建原生文本加插图的 PDF，或不带文字层的扫描 PDF。"""
    with pymupdf.open() as document:
        page = document.new_page(width=480, height=660)
        if scanned:
            page.insert_image(page.rect, stream=_png(_photo_image()))
        else:
            page.insert_text((30, 45), "1. 计算三角形面积。", fontname="china-s")
            page.insert_image(pymupdf.Rect(30, 65, 280, 230), stream=_png(_triangle_image()))
            page.insert_text((30, 275), "2. 计算圆周长。", fontname="china-s")
            page = document.new_page(width=480, height=660)
            page.insert_text((30, 40), "参考答案", fontname="china-s")
            page.insert_text((30, 70), "1. 24  2. 8π", fontname="china-s")
        return document.tobytes()


def test_word_and_text_answer_files_commit(client, chapters):
    """从真实 DOCX 提取公式、题面和线图，按编号合并 UTF-8 BOM 答案。"""
    answer = "第1题 24\n解析：按底和高计算。\n【2】正确答案：对\n思路：半径都相等。".encode("utf-8-sig")
    preview = _ok(client.post(f"{BASE}/import/doc", data={"auto_commit": "true"}, files={
        "file": ("平面几何.docx", _word_document()), "answer_file": ("参考.txt", answer),
    }))
    assert preview["source_mode"] == "doc_upload"
    first, second = preview["questions"]
    assert "b=6" in first["stem"] and first["chapter_id"] == chapters["A"]
    assert first["question_type"] == "calculation" and first["answer"] == "24" and "底和高" in first["explanation"]
    assert second["question_type"] == "judge" and second["answer"] == "对" and "半径" in second["explanation"]
    assert second["chapter_id"] == chapters["B"] and not second["figure_urls"]
    figure_url, = first["figure_urls"]
    assert client.get(figure_url).headers["content-type"] == "image/png"
    detail = _ok(client.get(f"{BASE}/sets/{preview['committed_set_id']}"))
    assert detail["source_label"] == "平面几何.docx" and detail["question_count"] == 2
    assert detail["questions"][0]["external_qid"] == "1"


@pytest.mark.parametrize("suffix", ["md", "txt", "pdf"])
def test_document_formats_inline_answers_and_pdf_figures(client, chapters, suffix):
    """从 Markdown、文本及原生 PDF 读取页内题面和文末参考答案。"""
    text = "# 一、计算题\n**1.** 计算三角形面积。\n2、计算圆周长。\n\n## 参考答案\n1. 24  2. 8π"
    data = _pdf_document() if suffix == "pdf" else text.encode("utf-8-sig")
    preview = _ok(client.post(f"{BASE}/import/doc", files={"file": (f"练习.{suffix}", data)}))
    assert preview["committed_set_id"] is None
    first, second = preview["questions"]
    assert [first["answer"], second["answer"]] == ["24", "8π"]
    assert [first["chapter_id"], second["chapter_id"]] == [chapters["A"], chapters["B"]]
    assert first["source_page"] == second["source_page"] == 1
    if suffix == "pdf":
        assert len(preview["page_previews"]) == 2
        assert len(first["figure_urls"]) == 1 and not second["figure_urls"]
        assert client.get(first["figure_urls"][0]).status_code == 200


@pytest.mark.parametrize("mode", ["photo", "doc"])
def test_scanned_pdf_uses_positioned_ocr(conn, chapters, mode):
    """无文字层 PDF 在两条导入路径上都可用注入 OCR 识别和归章。"""
    def recognize(path):
        """提供同一行独立的题号与正文识别框。"""
        assert Path(path).is_file()
        return _blocks([(80, 85, 55, "1."), (145, 88, 400, "求三角形面积。")])

    uploaded = ("扫描.pdf", _pdf_document(scanned=True))
    if mode == "photo":
        result = homework.import_photo_homework(conn, SLUG, [uploaded], ocr_runner=recognize)
    else:
        result = homework.import_doc_homework(conn, SLUG, uploaded, ocr_runner=recognize)
    question, = result.questions
    assert question.stem == "求三角形面积。" and question.chapter_id == chapters["A"]
    assert result.page_previews[0]["cleaned_image_url"].endswith(".png")


def test_pasted_groups_inline_choices_and_preview_commit(client, chapters):
    """解析群消息的多类题型、同行选项和重复题号，并将人工校订写回题库。"""
    text = """一、单选题
1. 三角形有几条边？ A. 两条 B. 三条 C. 四条
解析：逐条数三角形的边。
二、多选题
【1】哪些属于三角形？ Ａ. 等边  B. 直角
C. 圆  D. 正方形
三、计算题
第2题：计算圆周长。
解：周长为 2π。
四、填空题
3) 平行四边形的对边 ___。
正确答案：平行
五、判断题
（4）正方形有四条边。
答案：对
六、简答题
五、说明证明过程。
思路：先画辅助线。

## 参考答案
一、单选题
1、B
二、多选题
(1) A、B
"""
    preview = _ok(client.post(f"{BASE}/import/text-parse", json={
        "raw_text": text, "title": "群作业", "answer_text": "第2题 答案：2π。 解析：代入半径。",
        "default_teacher_priority": True,
    }))
    questions = preview["questions"]
    assert [(item["question_no"], item["question_type"], item["answer"]) for item in questions] == [
        ("1", "single", "B"), ("1", "multi", "AB"), ("2", "calculation", "2π。"),
        ("3", "blank", "平行"), ("4", "judge", "对"), ("5", "short", "待补充参考答案"),
    ]
    assert len(questions[1]["options"]) == 4 and questions[1]["options"][0] == {"key": "A", "text": "等边"}
    assert questions[0]["explanation"] == "逐条数三角形的边。" and questions[2]["explanation"] == "代入半径。"
    assert questions[2]["chapter_id"] == chapters["B"] and questions[5]["explanation"] == "先画辅助线。"
    questions[0]["stem"] = "校订后的三角形题干"
    questions[0]["is_teacher_priority"] = False
    committed = _ok(client.post(f"{BASE}/commit", json={
        "title": preview["suggested_title"], "assigned_date": "2026-12-02", "notes": "课堂补充",
        "questions": list(reversed(questions)),
    }), 201)
    assert committed["assigned_date"] == "2026-12-02" and committed["notes"] == "课堂补充"
    assert committed["teacher_priority_count"] == 5
    assert committed["questions"][0]["stem"] == "校订后的三角形题干"
    assert all(card["homework_set_title"] == "群作业" and card["fsrs"]["state"] == "new"
               for card in committed["questions"])


def test_unnumbered_text_preserves_paragraphs_and_math():
    """没有题号时以空行保留全部题干，题首小数和公式不拆成题号。"""
    first, second = homework.split_homework_text(
        "0.5 米是给定的长度\n请说明选用的公式。\n\n求三角形面积，保留 x^2 + 1。")
    assert first.stem == "0.5 米是给定的长度\n请说明选用的公式。"
    assert second.stem == "求三角形面积，保留 x^2 + 1。" and second.question_type == "calculation"
    only, = homework.split_homework_text("无序号的题面", "答案：数值 4")
    assert only.answer == "数值 4"
    only, = homework.split_homework_text("1. 求三角形面积。\n参考答案\n解：第1题 计算得 4")
    assert only.answer == "计算得 4"


def test_quick_capture_ocr_reuses_set_and_rejects_invalid_figures(client, chapters, monkeypatch):
    """剪贴板图片可直接入库，两次速录可共用批次，非法 URL 和无题干请求被拒绝。"""
    def recognize(path):
        """核对待识别内容已按服务器生成的名称保存为 PNG。"""
        assert Path(path).suffix == ".png" and Path(path).read_bytes().startswith(b"\x89PNG")
        return _blocks([(30, 30, 120, "板书三角形例题")])

    monkeypatch.setattr(rapidocr_onnxruntime, "RapidOCR", lambda: recognize)
    upload = ("剪贴板.png", _png(_triangle_image()))
    clip = _ok(client.post(f"{BASE}/ocr-image", files={"file": upload}))
    assert clip["ocr_text"] == "板书三角形例题" and clip["bucket"].startswith("clip_")
    assert clip["image_url"].endswith(f"/{clip['bucket']}/{clip['filename']}")
    assert client.get(clip["image_url"]).content.startswith(b"\x89PNG")
    first = _ok(client.post(f"{BASE}/quick-capture", json={
        "stem": clip["ocr_text"], "figure_urls": [clip["image_url"]], "chapter_id": chapters["A"],
        "question_type": "single", "options": ["A. 正确", "B. 错误"], "answer": "A", "set_title": "课堂板书",
    }), 201)
    assert first["homework_set_title"] == "课堂板书" and first["is_teacher_priority"]
    assert first["figure_urls"] == [clip["image_url"]] and first["chapter_id"] == chapters["A"]
    assert first["options"][0] == {"key": "A", "text": "正确"}
    assert not first["fsrs"]["in_wrongbook"] and first["fsrs"]["reps"] == 0
    second = _ok(client.post(f"{BASE}/quick-capture", json={
        "figure_urls": [clip["image_url"]], "set_title": "课堂板书",
    }), 201)
    assert first["homework_set_id"] == second["homework_set_id"]
    assert second["stem"] == "见题干截图（PPT/板书原题）"
    third = _ok(client.post(f"{BASE}/quick-capture", json={"stem": "另一个例题"}), 201)
    assert third["homework_set_title"] == "老师自编题与板书例题"
    for url in (clip["image_url"].replace(SLUG, OTHER), clip["image_url"] + "?x=1",
                "https://example.test/p.png", f"/api/homework/assets/{SLUG}/{clip['bucket']}/..%5Cphoto.png"):
        assert client.post(f"{BASE}/quick-capture", json={"figure_urls": [url]}).status_code == 422
    assert client.post(f"{BASE}/quick-capture", json={"stem": "  "}).status_code == 422
    assert client.post(f"{BASE}/ocr-image", files={"file": ("坏图.png", b"fake")}).status_code == 422
    assert client.post(f"{OTHER_BASE}/quick-capture", json={
        "stem": "跨课", "homework_set_id": first["homework_set_id"],
    }).status_code == 404


def test_multipart_total_is_bounded(client, monkeypatch):
    """上传题面及答案的总大小受同一个上传预算限制。"""
    monkeypatch.setattr(homework, "MAX_UPLOAD_BYTES", 500)
    response = client.post(f"{BASE}/import/doc", files={
        "file": ("题.txt", b"1. " + b"a" * 300), "answer_file": ("答.txt", b"1. " + b"b" * 300),
    })
    assert response.status_code == 413
    assert _ok(client.get(f"{BASE}/sets")) == []


def test_quiz_source_filters_and_homework_review(conn, client, chapters):
    """来源筛选保留旧题卡，并让作业题的答错记录直接进入错题复习。"""
    committed = homework.commit_homework_set(conn, SLUG, HomeworkCommitRequest(
        title="每周作业", questions=[HomeworkDraftQuestion(
            stem="三角形的边数", question_type="single", answer="B", chapter_id=chapters["A"])]))
    first, = committed.questions
    request = QuizQuestionCreateRequest(stem="旧题", question_type="short", answer="答案", chapter_id=chapters["A"])
    with conn:
        for origin in ("past_exam", "chaoxing", "seed", "custom"):
            quiz._insert_question(conn, SLUG, request, origin=origin)
        # 历史题的损坏 JSON 与 JSON 非列表均回退为空配图。
        conn.execute("UPDATE quiz_questions SET figure_urls_json='{' WHERE source_origin='seed'")
        conn.execute("UPDATE quiz_questions SET figure_urls_json='[null]' WHERE source_origin='custom'")
    for source, expected in (
        ("homework", {"homework"}), ("past_exam", {"past_exam"}), ("chaoxing", {"chaoxing"}),
        ("custom", {"seed", "custom"}), ("all", {"homework", "past_exam", "chaoxing", "seed", "custom"}),
        ("", {"homework", "past_exam", "chaoxing", "seed", "custom"}),
    ):
        cards = _ok(client.get(QUIZ, params={"source_origin": source, "chapter_id": chapters["A"]}))
        assert {card["source_origin"] for card in cards} == expected
        assert all(card["figure_urls"] == [] for card in cards)
    with pytest.raises(ValueError, match="题目来源筛选值无效"):
        quiz.list_questions(conn, SLUG, source_origin="unknown")
    assert client.get(QUIZ, params={"source_origin": "unknown"}).status_code == 422
    submitted = _ok(client.post(f"{QUIZ}/{first.id}/submit", json={"answer": "A"}))
    assert not submitted["is_correct"] and submitted["fsrs"]["lapses"] == 1
    wrong, = _ok(client.get(QUIZ, params={"mode": "wrongbook", "source_origin": "homework"}))
    assert wrong["id"] == first.id and wrong["fsrs"]["in_wrongbook"] and wrong["homework_set_id"] == committed.id


def test_chapter_weights_deduplicate_linked_exam_cards(conn, client, chapters):
    """核对老师重点加权、原卷与题库去重、热度和每题一次的子考点计数。"""
    blank = _ok(client.get(f"{BASE}/weights"))
    assert len(blank) == 3 and all(weight["homework_heat"] == 0 for weight in blank)
    homework.commit_homework_set(conn, SLUG, HomeworkCommitRequest(title="考点练习", questions=[
        HomeworkDraftQuestion(stem="三角形和三角形面积", chapter_id=chapters["A"], is_teacher_priority=True),
        HomeworkDraftQuestion(stem="平行四边形", chapter_id=chapters["A"]),
        HomeworkDraftQuestion(stem="计算圆周长", chapter_id=chapters["B"]),
        HomeworkDraftQuestion(stem="未归章的圆周长"),
    ]))
    with conn:
        linked = quiz._insert_question(conn, SLUG, QuizQuestionCreateRequest(
            stem="三角形题库副本", question_type="short", answer="答案", chapter_id=chapters["A"]), origin="past_exam")
        quiz._insert_question(conn, SLUG, QuizQuestionCreateRequest(
            stem="圆周长独立真题", question_type="short", answer="答案", chapter_id=chapters["B"]), origin="past_exam")
        paper_id = conn.execute("INSERT INTO past_exam_papers(course_slug,title) VALUES(?,?)",
                                (SLUG, "历年卷")).lastrowid
        conn.executemany("""INSERT INTO past_exam_questions(paper_id,course_slug,order_index,stem,chapter_id,
            sent_to_quiz_id) VALUES(?,?,?,?,?,?)""", [
            (paper_id, SLUG, 1, "原卷三角形题", chapters["A"], linked),
            (paper_id, SLUG, 2, "原卷含平行四边形", chapters["A"], None),
        ])
    hot, warm, cold = _ok(client.get(f"{BASE}/weights"))
    assert (hot["homework_count"], hot["teacher_priority_count"], hot["past_exam_count"]) == (2, 1, 2)
    assert hot["weighted_score"] == pytest.approx(5.9) and hot["homework_heat"] == 100
    assert hot["subtopic_hits"] == {"三角形": 2, "平行四边形": 2}
    assert hot["heat_label"] == "作业高频 · 老师重点 1 题"
    assert warm["weighted_score"] == 2.2 and warm["homework_heat"] == pytest.approx(2.2 / 5.9 * 100, abs=0.01)
    assert warm["heat_label"] == "作业 1 题 · 真题 1 题" and warm["subtopic_hits"] == {"圆周长": 2}
    assert cold["weighted_score"] == cold["homework_heat"] == 0 and cold["syllabus_status"] == "excluded"


def test_set_atomicity_patch_and_delete_scopes(conn, client, chapters):
    """跨课写入与非法批次整体回滚，局部校订和批次删除保留无关题目。"""
    for bad, code in (({"chapter_id": chapters["D"]}, 404), ({"answer": []}, 422),
                      ({"figure_urls": [f"/api/homework/assets/{OTHER}/set_1/demo.png"]}, 422)):
        response = client.post(f"{BASE}/commit", json={
            "title": "整批失败", "questions": [{"stem": "可入库题"}, {"stem": "不可入库题", **bad}],
        })
        assert response.status_code == code
        assert _ok(client.get(f"{BASE}/sets")) == [] and _ok(client.get(QUIZ)) == []

    created = _ok(client.post(f"{BASE}/quick-capture", json={
        "stem": "面积板书", "answer": "24", "explanation": "学生需写过程", "chapter_id": chapters["A"],
    }), 201)
    question_id, set_id = created["id"], created["homework_set_id"]
    _ok(client.post(f"{QUIZ}/{question_id}/submit", json={"rating": 1}))
    assert client.get(f"{OTHER_BASE}/sets/{set_id}").status_code == 404
    assert client.delete(f"{OTHER_BASE}/sets/{set_id}").status_code == 404
    assert client.patch(f"{OTHER_BASE}/questions/{question_id}", json={"stem": "跨课修改"}).status_code == 404
    target = f"{BASE}/questions/{question_id}"
    assert client.patch(target, json={"chapter_id": chapters["D"]}).status_code == 404
    assert client.patch(target, json={"source_origin": "custom"}).status_code == 422
    edited = _ok(client.patch(target, json={"stem": "修订题干", "is_teacher_priority": False, "chapter_id": None}))
    assert (edited["stem"], edited["is_teacher_priority"], edited["chapter_id"]) == ("修订题干", False, None)
    assert edited["answer"] == "24" and edited["explanation"] == "学生需写过程" and edited["fsrs"]["in_wrongbook"]
    edited = _ok(client.patch(target, json={"answer": "18", "question_type": "calculation", "explanation": ""}))
    assert edited["answer"] == "18" and edited["question_type"] == "calculation" and edited["explanation"] == ""

    custom = _ok(client.post(QUIZ, json={"stem": "自定义题", "question_type": "short", "answer": "答案"}), 201)
    assert client.patch(f"{BASE}/questions/{custom['id']}", json={"stem": "不可改"}).status_code == 404
    summary, = _ok(client.get(f"{BASE}/sets"))
    assert summary["question_count"] == 1 and summary["teacher_priority_count"] == 0
    assert _ok(client.delete(f"{BASE}/sets/{set_id}")) == {"deleted": True}
    assert client.get(f"{BASE}/sets/{set_id}").status_code == 404
    assert _ok(client.get(QUIZ)) == [custom]
    for table in ("quiz_attempts", "fsrs_states"):
        assert conn.execute(f"SELECT 1 FROM {table} WHERE question_id=?", (question_id,)).fetchone() is None


def test_math_set_answers_and_combined_section_headers(conn, client, chapters):
    """集合坐标里的逗号与括号不得切碎参考答案，组合大题标题不得生成伪题目。"""
    raw = (
        "一、计算题与选择题（共 3 题）\n"
        "1. 设集合 A = {1, 2, 3}，关系 R = {(1,1), (1,2), (2,3)}，求 R 的自反、对称与传递闭包。\n"
        "2. 画出偏序集 <{2, 3, 6, 12, 24}, |> 的哈斯图并指出极小元与极大元。\n"
        "3. 下列哪项正确？\nA. 甲\nB. 乙\n\n"
        "参考答案：\n"
        "1. r(R)=R∪{(2,2),(3,3)}; s(R)=R∪{(2,1),(3,2)}; t(R)=R∪{(1,3)}\n"
        "2. 极小元：2, 3；极大元与最大元：24\n"
        "3. B\n"
    )
    preview = _ok(client.post(f"{BASE}/import/text-parse", json={"title": "离散数学作业", "raw_text": raw}))
    questions = preview["questions"]
    assert len(questions) == 3
    assert all("计算题与选择题" not in q["stem"] for q in questions)
    assert questions[0]["answer"] == "r(R)=R∪{(2,2),(3,3)}; s(R)=R∪{(2,1),(3,2)}; t(R)=R∪{(1,3)}"
    assert questions[1]["answer"] == "极小元：2, 3；极大元与最大元：24"
    assert questions[2]["answer"] == "B" and questions[2]["question_type"] == "single"

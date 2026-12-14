"""验证往年卷按题号检测与批量切图入库幂等性，以及手写草稿 OCR 估分（离线降级 / BYOM）与错题 FSRS 回流。"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

from backend.app import config
from backend.app.main import create_app
from backend.app.services import byom_client

SLUG = "prob-exam-lab"
EXAM_BASE = f"/api/courses/{SLUG}/past-exams"
QUIZ_BASE = f"/api/courses/{SLUG}/quiz"


def _ok(response, status: int = 200):
    """断言接口返回预期状态码并解析 JSON。"""
    assert response.status_code == status, response.text
    return response.json()


def _font(size: int):
    """查找本机可用于渲染中文合成试卷与草稿图的字体。"""
    for candidate in (
        "msyh.ttc",
        "simsun.ttc",
        "NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    pytest.fail("需要中文字体（微软雅黑 / 宋体 / Noto Sans CJK）以构造合成试卷与手写草稿图像")


def _png_bytes(image: Image.Image) -> bytes:
    """将 PIL 图像编码为无损 PNG 字节流。"""
    bgr = cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)
    ok, encoded = cv2.imencode(".png", bgr)
    assert ok
    return encoded.tobytes()


def _synthetic_native_pdf() -> bytes:
    """构造含两页原生英文/数字题面与卷尾答案区的合成 PDF（PyMuPDF 纯内存生成）。"""
    with pymupdf.open() as pdf:
        p1 = pdf.new_page(width=595, height=842)
        p1.insert_text((48, 80), "1. Compute Bayes posterior probability for event B.", fontsize=14)
        p1.insert_text((62, 110), "A. 0.40   B. 0.625   C. 0.05   D. 0.32", fontsize=13)
        p1.insert_text((48, 360), "2. Compute variance of uniform distribution on (0, 1).", fontsize=14)
        p1.insert_text((62, 392), "Show the density integration steps.", fontsize=13)

        p2 = pdf.new_page(width=595, height=842)
        p2.insert_text((48, 90), "3. State the normal confidence interval formula.", fontsize=14)
        p2.insert_text((48, 420), "参考答案：", fontsize=14, fontname="china-s")
        p2.insert_text((48, 455), "1. B", fontsize=13)
        p2.insert_text((48, 485), "2. 1/12", fontsize=13)
        return pdf.tobytes()


def _synthetic_scanned_exam_png() -> bytes:
    """构造带两道中文计算题和简单几何线图的扫描卷 PNG。"""
    canvas = Image.new("RGB", (920, 1160), "white")
    draw = ImageDraw.Draw(canvas)
    draw.text((64, 70), "一、计算题", font=_font(44), fill="black")
    draw.text((64, 175), "1. 已知贝叶斯全概率为 0.032，求后验概率。", font=_font(34), fill="black")
    draw.rectangle((120, 260, 420, 420), outline="black", width=5)
    draw.text((64, 580), "2. 求正态分布均值在方差未知时的置信区间。", font=_font(34), fill="black")
    draw.text((100, 645), "样本容量为 16，样本标准差为 4。", font=_font(32), fill="black")
    return _png_bytes(canvas)


def _synthetic_handwritten_draft_png() -> bytes:
    """构造包含关键解题步骤与计算结果的手写草稿模拟 PNG。"""
    canvas = Image.new("RGB", (900, 520), "white")
    draw = ImageDraw.Draw(canvas)
    draw.text((54, 64), "解：由全概率公式", font=_font(38), fill=(25, 35, 60))
    draw.text((54, 150), "P(A) = 0.6*0.02 + 0.4*0.05 = 0.032", font=_font(36), fill=(25, 35, 60))
    draw.text((54, 240), "再由贝叶斯公式得后验概率", font=_font(38), fill=(25, 35, 60))
    draw.text((54, 330), "P(B|A) = 0.020 / 0.032 = 0.625", font=_font(36), fill=(25, 35, 60))
    return _png_bytes(canvas)


@pytest.fixture
def client(conn):
    """在隔离临时库内创建带考纲章节与一道计算题的试验课程。"""
    with conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES(?, ?)", (SLUG, "概率论与数理统计"))
        ch1 = conn.execute(
            """INSERT INTO chapters(course_slug, chapter_code, title, key_points_json)
               VALUES(?, 'Ch1', '条件概率与贝叶斯', '["Bayes","贝叶斯","全概率"]')""",
            (SLUG,),
        ).lastrowid
        conn.execute(
            """INSERT INTO chapters(course_slug, chapter_code, title, key_points_json)
               VALUES(?, 'Ch7', '区间估计与置信区间', '["confidence interval","置信区间","方差未知"]')""",
            (SLUG,),
        )
        qid = conn.execute(
            """INSERT INTO quiz_questions(course_slug, chapter_id, question_type, stem, options_json, answer_json,
                                          explanation, source_origin, source_file)
               VALUES(?, ?, 'calculation', ?, '[]', ?, ?, 'custom', 'unit-test')""",
            (
                SLUG,
                ch1,
                "甲乙两条生产线分别供货 60% 和 40%，次品率分别为 2% 和 5%。抽到次品来自乙线的概率是多少？",
                json.dumps("0.625", ensure_ascii=False),
                "先用全概率公式求次品率 0.032；再由贝叶斯公式计算 0.020/0.032=0.625。",
            ),
        ).lastrowid
        conn.execute(
            "INSERT INTO fsrs_states(question_id, stability, difficulty, due_at, reps, lapses, in_wrongbook) "
            "VALUES(?, 1.0, 5.0, '2026-01-01T00:00:00+00:00', 0, 0, 0)",
            (qid,),
        )
    with TestClient(create_app()) as api_client:
        api_client.seed_question_id = qid  # type: ignore[attr-defined]
        yield api_client


def test_detect_and_split_native_pdf_idempotent_with_crops(client, conn):
    """原生 PDF 往年卷检测题号边界、微调勾选切图入库，并验证重复提交严格幂等不产生重复题。"""
    paper = _ok(
        client.post(
            f"{EXAM_BASE}/upload",
            files=[("files", ("prob_2025.pdf", _synthetic_native_pdf()))],
            data={"title": "2025 概率论期末卷", "exam_year": "2025", "auto_process": "false"},
        ),
        201,
    )
    pid = paper["id"]

    detected = _ok(client.post(f"{EXAM_BASE}/{pid}/detect-questions", json={"use_cleaned": True}))
    assert detected["paper_id"] == pid
    assert detected["page_count"] == 2
    assert len(detected["blocks"]) == 3
    assert [b["question_no"] for b in detected["blocks"]] == ["1", "2", "3"]
    assert all(b["already_in_quiz"] is False for b in detected["blocks"])
    assert detected["blocks"][0]["chapter_id"] is not None
    # 卷尾答案区已被过滤不形成题目，且自动回填给第 1、2 题。
    assert "B" in detected["blocks"][0]["answer_text"]

    # 勾选前 2 题并微调第 1 题题号与裁切框，取消第 3 题。
    payload_blocks = []
    for idx, block in enumerate(detected["blocks"]):
        item = {
            "page_num": block["page_num"],
            "question_no": "1A" if idx == 0 else block["question_no"],
            "section_title": block["section_title"],
            "question_type": block["question_type"],
            "bbox": [0.03, 0.04, 0.96, 0.34] if idx == 0 else block["bbox"],
            "stem": block["stem"],
            "options": block["options"],
            "answer_text": block["answer_text"],
            "analysis_text": block["analysis_text"],
            "chapter_id": block["chapter_id"],
            "selected": idx < 2,
        }
        payload_blocks.append(item)

    first_split = _ok(
        client.post(
            f"{EXAM_BASE}/{pid}/split-to-quiz",
            json={"blocks": payload_blocks, "to_wrongbook": False},
        )
    )
    assert first_split["added_count"] == 2
    assert first_split["skipped_count"] == 0
    assert first_split["total_selected"] == 2
    assert [it["status"] for it in first_split["items"]] == ["added", "added"]

    # 校验单题高清 PNG 已落盘至课程数据目录 splits 子目录，且可通过资产路由访问解码。
    splits_dir = config.get_data_dir() / "courses" / SLUG / "past_exams" / f"paper_{pid}" / "splits"
    assert len(list(splits_dir.glob("*.png"))) == 2
    for item in first_split["items"]:
        img_resp = client.get(item["crop_image_url"])
        assert img_resp.status_code == 200 and img_resp.headers["content-type"] == "image/png"
        decoded = cv2.imdecode(np.frombuffer(img_resp.content, np.uint8), cv2.IMREAD_COLOR)
        assert decoded is not None and decoded.shape[0] >= 16 and decoded.shape[1] >= 16

    # 校验 past_exam_questions、quiz_questions(source_origin='past_exam') 与 fsrs_states 同步写入。
    pq_count = conn.execute("SELECT COUNT(*) FROM past_exam_questions WHERE paper_id=?", (pid,)).fetchone()[0]
    quiz_past = _ok(client.get(f"{QUIZ_BASE}/questions", params={"source_origin": "past_exam"}))
    assert pq_count == 2
    assert len(quiz_past) == 2
    assert all(q["source_origin"] == "past_exam" and len(q["figure_urls"]) >= 1 for q in quiz_past)
    for q in quiz_past:
        fsrs = conn.execute("SELECT in_wrongbook, state FROM fsrs_states WHERE question_id=?", (q["id"],)).fetchone()
        assert fsrs is not None and fsrs["in_wrongbook"] == 0

    # 重复提交相同分块并勾选加入错题本：严格幂等不产生重复题，仅更新错题本标记。
    second_split = _ok(
        client.post(
            f"{EXAM_BASE}/{pid}/split-to-quiz",
            json={"blocks": payload_blocks, "to_wrongbook": True},
        )
    )
    assert second_split["added_count"] == 0
    assert second_split["skipped_count"] == 2
    assert [it["status"] for it in second_split["items"]] == ["skipped", "skipped"]
    assert conn.execute("SELECT COUNT(*) FROM past_exam_questions WHERE paper_id=?", (pid,)).fetchone()[0] == 2
    assert len(_ok(client.get(f"{QUIZ_BASE}/questions", params={"source_origin": "past_exam"}))) == 2
    for q in quiz_past:
        assert conn.execute("SELECT in_wrongbook FROM fsrs_states WHERE question_id=?", (q["id"],)).fetchone()[0] == 1

    # 再次检测应能识别第 2 题已入库。
    redetect = _ok(client.post(f"{EXAM_BASE}/{pid}/detect-questions", json={}))
    q2_block = next(b for b in redetect["blocks"] if b["question_no"] == "2")
    assert q2_block["already_in_quiz"] is True and q2_block["selected"] is False


def test_detect_and_split_scanned_image_with_real_rapidocr(client, conn):
    """扫描件实跑本机 RapidOCR 检测题号并一键默认整卷切图入库，二次调用幂等跳过。"""
    paper = _ok(
        client.post(
            f"{EXAM_BASE}/upload",
            files=[("files", ("scan_exam.png", _synthetic_scanned_exam_png()))],
            data={"title": "扫描期末卷", "exam_year": "2024", "auto_process": "true"},
        ),
        201,
    )
    pid = paper["id"]

    # 直接不传 blocks 调用 split-to-quiz，触发自动 RapidOCR 检题 + 全卷切图入库。
    first = _ok(client.post(f"{EXAM_BASE}/{pid}/split-to-quiz", json={}))
    assert first["added_count"] == 2
    assert first["skipped_count"] == 0
    assert len(first["items"]) == 2
    for item in first["items"]:
        img = cv2.imdecode(np.frombuffer(client.get(item["crop_image_url"]).content, np.uint8), cv2.IMREAD_GRAYSCALE)
        assert img is not None and np.count_nonzero(img < 140) > 200

    # 二次一键调用严格幂等。
    again = _ok(client.post(f"{EXAM_BASE}/{pid}/split-to-quiz", json={}))
    assert again["added_count"] == 0
    assert again["skipped_count"] == 2
    assert conn.execute("SELECT COUNT(*) FROM past_exam_questions WHERE paper_id=?", (pid,)).fetchone()[0] == 2


def test_split_respects_use_cleaned_false_original_image_basis(client):
    """取消使用清洗图（use_cleaned=False）时，检测与切图均以原图坐标系为基准，不发生透视裁剪错位。"""
    orig_w, orig_h = 600, 800
    canvas = Image.new("RGB", (orig_w, orig_h), "white")
    draw = ImageDraw.Draw(canvas)
    # 原图顶部留出独特蓝色标记带，随后清洗图将把四角内缩裁掉该区域以形成显著尺寸与内容差异。
    draw.rectangle((0, 0, orig_w - 1, 159), fill=(40, 120, 210))
    draw.text((180, 320), "1. 检验原图裁切坐标系一致性。", font=_font(28), fill="black")
    raw_png = _png_bytes(canvas)
    orig_bgr = cv2.imdecode(np.frombuffer(raw_png, np.uint8), cv2.IMREAD_COLOR)

    paper = _ok(
        client.post(
            f"{EXAM_BASE}/upload",
            files=[("files", ("basis_check.png", raw_png))],
            data={"title": "坐标系一致性测试卷", "auto_process": "true"},
        ),
        201,
    )
    pid = paper["id"]
    processed = _ok(
        client.patch(
            f"{EXAM_BASE}/{pid}/pages/1/process",
            json={
                "corners": [[0.25, 0.25], [0.95, 0.25], [0.95, 0.95], [0.25, 0.95]],
                "remove_red": True,
                "remove_blue": True,
                "bleach_strength": 0.85,
                "auto_deskew": False,
            },
        )
    )
    cleaned_img = cv2.imdecode(
        np.frombuffer(client.get(processed["cleaned_image_url"]).content, np.uint8),
        cv2.IMREAD_COLOR,
    )
    assert cleaned_img is not None
    assert cleaned_img.shape[:2] != (orig_h, orig_w)

    detected = _ok(client.post(f"{EXAM_BASE}/{pid}/detect-questions", json={"use_cleaned": False}))
    assert detected["pages"][0]["source_kind"] == "original"
    assert (detected["pages"][0]["width"], detected["pages"][0]["height"]) == (orig_w, orig_h)

    orig_split = _ok(
        client.post(
            f"{EXAM_BASE}/{pid}/split-to-quiz",
            json={
                "use_cleaned": False,
                "blocks": [{
                    "page_num": 1,
                    "question_no": "1",
                    "question_type": "calc",
                    "bbox": [0.0, 0.0, 0.5, 0.2],
                    "stem": "原图左上区域切图校验",
                    "selected": True,
                }],
            },
        )
    )
    assert orig_split["added_count"] == 1
    crop_orig = cv2.imdecode(
        np.frombuffer(client.get(orig_split["items"][0]["crop_image_url"]).content, np.uint8),
        cv2.IMREAD_COLOR,
    )
    assert crop_orig is not None
    assert crop_orig.shape[:2] == (160, 300)
    np.testing.assert_array_equal(crop_orig, orig_bgr[0:160, 0:300])

    cleaned_split = _ok(
        client.post(
            f"{EXAM_BASE}/{pid}/split-to-quiz",
            json={
                "use_cleaned": True,
                "blocks": [{
                    "page_num": 1,
                    "question_no": "2",
                    "question_type": "calc",
                    "bbox": [0.0, 0.0, 0.5, 0.2],
                    "stem": "清洗图同比例切图校验",
                    "selected": True,
                }],
            },
        )
    )
    assert cleaned_split["added_count"] == 1
    crop_cleaned = cv2.imdecode(
        np.frombuffer(client.get(cleaned_split["items"][0]["crop_image_url"]).content, np.uint8),
        cv2.IMREAD_COLOR,
    )
    assert crop_cleaned is not None
    expected_h = int(round(0.2 * cleaned_img.shape[0]))
    expected_w = int(round(0.5 * cleaned_img.shape[1]))
    assert crop_cleaned.shape[:2] == (expected_h, expected_w)
    assert crop_cleaned.shape[:2] != crop_orig.shape[:2]


def test_split_validation_and_asset_path_security(client):
    """拒绝空勾选、非法裁切框和 splits 目录路径穿越请求。"""
    paper = _ok(
        client.post(
            f"{EXAM_BASE}/upload",
            files=[("files", ("one.pdf", _synthetic_native_pdf()))],
            data={"title": "边界测试卷", "auto_process": "false"},
        ),
        201,
    )
    pid = paper["id"]
    assert client.post(f"{EXAM_BASE}/{pid}/split-to-quiz", json={"blocks": []}).status_code == 422
    bad_bbox = [{
        "page_num": 1, "question_no": "1", "bbox": [0.8, 0.2, 0.2, 0.6], "selected": True,
    }]
    assert client.post(f"{EXAM_BASE}/{pid}/split-to-quiz", json={"blocks": bad_bbox}).status_code == 422
    tiny_bbox = [{
        "page_num": 1, "question_no": "1", "bbox": [0.1, 0.1, 0.101, 0.101], "selected": True,
    }]
    assert client.post(f"{EXAM_BASE}/{pid}/split-to-quiz", json={"blocks": tiny_bbox}).status_code == 422
    assert client.get(f"/api/past-exams/assets/{SLUG}/{pid}/splits/..%2Fworkbench.db").status_code in (400, 403, 404, 422)
    assert client.get(f"/api/past-exams/assets/{SLUG}/{pid}/splits/CON.png").status_code in (400, 403, 404, 422)


def test_draft_grading_offline_fallback_ocr_and_wrongbook_fsrs(client, conn):
    """离线无 Key 时：草稿图隔离落盘 -> 本地 RapidOCR 提取 -> 关键词覆盖降级 + Prompt -> 人工自评与回流错题本。"""
    qid = client.seed_question_id
    draft_png = _synthetic_handwritten_draft_png()

    # 第一步：上传手写草稿图仅估分，不立即入库。
    graded = _ok(
        client.post(
            f"{QUIZ_BASE}/questions/{qid}/grade-draft",
            files={"file": ("..\\敏感名\\手写草稿.png", draft_png, "image/png")},
            data={"max_score": "10", "add_to_wrongbook": "false", "record_attempt": "false"},
        )
    )
    assert graded["question_id"] == qid
    assert graded["grading_mode"] == "offline_fallback"
    assert graded["used_llm"] is False
    assert graded["fallback_reason"]
    assert graded["draft_image_url"].startswith(f"/api/quiz/draft-assets/{SLUG}/{qid}/draft_")
    assert "敏感名" not in graded["draft_image_url"]
    assert "0.032" in graded["ocr_text"] or "0.625" in graded["ocr_text"]
    assert graded["keyword_coverage"] > 0.0
    assert len(graded["matched_keywords"]) >= 1
    assert len(graded["step_feedback"]) >= 1
    assert "0.625" in graded["offline_grading_prompt"]
    assert graded["attempt_recorded"] is False
    assert graded["added_to_wrongbook"] is False

    # 验证草稿图已落盘隔离目录并可经由受保护路由读取。
    saved_files = list((config.get_data_dir() / "courses" / SLUG / "quiz_drafts" / f"q_{qid}").glob("*.png"))
    assert len(saved_files) == 1
    assert client.get(graded["draft_image_url"]).status_code == 200
    assert conn.execute("SELECT COUNT(*) FROM quiz_attempts WHERE question_id=?", (qid,)).fetchone()[0] == 0

    # 第二步：用户查看离线核对结果后填写自评分数并勾选回流错题本。
    recorded = _ok(
        client.post(
            f"{QUIZ_BASE}/questions/{qid}/grade-draft",
            data={
                "existing_image_url": graded["draft_image_url"],
                "draft_text": graded["ocr_text"],
                "max_score": "10",
                "self_score": "5.5",
                "add_to_wrongbook": "true",
                "record_attempt": "true",
                "skip_llm": "true",
            },
        )
    )
    assert recorded["attempt_recorded"] is True
    assert recorded["added_to_wrongbook"] is True
    assert recorded["rating"] == 1
    assert recorded["self_score"] == pytest.approx(5.5)
    assert recorded["fsrs"]["in_wrongbook"] is True
    assert recorded["fsrs"]["lapses"] == 1
    assert recorded["fsrs"]["state"] == "relearning"

    attempt = conn.execute(
        "SELECT answer_json, is_correct, rating FROM quiz_attempts WHERE question_id=?",
        (qid,),
    ).fetchone()
    assert attempt is not None and attempt["is_correct"] == 0 and attempt["rating"] == 1
    attempt_data = json.loads(attempt["answer_json"])
    assert attempt_data["draft_image_url"] == graded["draft_image_url"]
    assert attempt_data["score"] == pytest.approx(5.5)

    wrongbook = _ok(client.get(f"{QUIZ_BASE}/questions", params={"mode": "wrongbook"}))
    assert [item["id"] for item in wrongbook] == [qid]
    summary = _ok(client.get(f"{QUIZ_BASE}/summary"))
    assert summary["wrongbook_count"] == 1 and summary["attempted_questions"] == 1


def test_draft_grading_byom_llm_and_security_guards(client, conn, monkeypatch):
    """已配置 BYOM 时采用模型分步点评并推进 FSRS 排期，同时阻断非法文件与越权草稿路径。"""
    qid = client.seed_question_id
    llm_payload = {
        "suggested_score": 8.5,
        "recommended_rating": 3,
        "step_feedback": ["步骤 1：正确写出全概率公式并求得 0.032（+5 分）", "步骤 2：贝叶斯后验结果 0.625 正确（+3.5 分）"],
        "summary_comment": "推导清晰，仅可补充事件符号定义。",
    }
    monkeypatch.setattr(
        byom_client,
        "call_optional_llm",
        lambda prompt, system_prompt="": {
            "ok": True,
            "used_llm": True,
            "content": "```json\n" + json.dumps(llm_payload, ensure_ascii=False) + "\n```",
        },
    )

    result = _ok(
        client.post(
            f"{QUIZ_BASE}/questions/{qid}/grade-draft",
            data={
                "draft_text": "全概率 0.032，贝叶斯 0.625",
                "max_score": "10",
                "record_attempt": "true",
                "self_rating": "3",
                "add_to_wrongbook": "false",
            },
        )
    )
    assert result["grading_mode"] == "byom_llm"
    assert result["used_llm"] is True
    assert result["suggested_score"] == pytest.approx(8.5)
    assert result["recommended_rating"] == 3
    assert len(result["step_feedback"]) == 2
    assert "推导清晰" in result["summary_comment"]
    assert result["attempt_recorded"] is True
    assert result["added_to_wrongbook"] is False
    assert result["fsrs"]["state"] == "review"
    assert result["fsrs"]["reps"] == 1

    # 安全边界：拒绝空提交、拒绝非图片上传、拒绝伪造跨题草稿 URL 与路径穿越。
    assert client.post(f"{QUIZ_BASE}/questions/{qid}/grade-draft", data={}).status_code == 422
    assert client.post(
        f"{QUIZ_BASE}/questions/{qid}/grade-draft",
        files={"file": ("evil.txt", b"not an image", "text/plain")},
    ).status_code == 422
    assert client.post(
        f"{QUIZ_BASE}/questions/{qid}/grade-draft",
        data={"existing_image_url": f"/api/quiz/draft-assets/{SLUG}/{qid + 99}/draft_1234.png"},
    ).status_code == 422
    assert client.get(f"/api/quiz/draft-assets/{SLUG}/{qid}/..%2Fworkbench.db").status_code in (400, 403, 404, 422)
    assert client.get(f"/api/quiz/draft-assets/{SLUG}/{qid}/CON.png").status_code in (400, 403, 404, 422)

    # 归档课程统一拦截新写入接口并返回 409。
    paper = _ok(
        client.post(
            f"{EXAM_BASE}/upload",
            files=[("files", ("arch.pdf", _synthetic_native_pdf()))],
            data={"title": "归档测试卷", "auto_process": "false"},
        ),
        201,
    )
    with conn:
        conn.execute("UPDATE courses SET is_archived=1 WHERE slug=?", (SLUG,))
    assert client.post(f"{EXAM_BASE}/{paper['id']}/detect-questions", json={}).status_code == 409
    assert client.post(f"{EXAM_BASE}/{paper['id']}/split-to-quiz", json={}).status_code == 409
    assert client.post(f"{QUIZ_BASE}/questions/{qid}/grade-draft", data={"draft_text": "test"}).status_code == 409

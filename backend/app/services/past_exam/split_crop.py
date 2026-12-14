"""往年卷按题号自动检测裁切框、切出单题高清图并幂等入库。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np

from ...models.schemas import (
    PastExamDetectedBlock, PastExamDetectPageInfo, PastExamDetectResponse,
    PastExamQuestionItem, PastExamSplitBlockInput, PastExamSplitQuestionResult,
    PastExamSplitToQuizResult, QuizOption,
)
from .. import quiz_service
from ..mirror import load_course_profile
from .extract import _ExamDraft, _KEY_ITEM, _KEY_TITLE, _SECTION, _match_chapter, _ocr_blocks, _question_fields
from .store import (
    _asset_url, _png_bytes, _publish_exam_files, _quiz_card, list_questions, paper_dir,
    relative_path, require_paper, safe_path, stored_path,
)

# 兼容数字点号、顿号、括号、「第 N 题」及「QN.」等常见试卷小题号。
_SPLIT_QNO = re.compile(
    r"^\s*(?:第\s*(\d{1,3})\s*题|[（(]\s*(\d{1,3})\s*[)）]|"
    r"[Qq]\s*(\d{1,3})\s*[.．、:：)）]?|(\d{1,3})\s*(?:[、)）]|[.．。](?!\d)))\s*"
)
_EN_KEY_TITLE = re.compile(r"^(?:reference\s+)?answers?(?:\s+key)?$", re.I)


@dataclass
class _LineBox:
    """单页内按纵坐标归并后的逻辑文本行及其像素外包框。"""

    x0: float; y0: float; x1: float; y1: float; text: str


@dataclass
class _RawBlock:
    """页面内初步划分出的单题区域与正文行。"""

    page_num: int; section_title: str; question_no: str; top_y: float; bottom_y: float
    left_x: float; right_x: float; lines: list[str]; img_w: int; img_h: int


def _decode_gray_and_bgr(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """读取页面彩图与灰度图，兼容含中文字符的本机路径。"""
    bgr = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    if bgr is None or min(bgr.shape[:2]) < 2:
        raise ValueError("无法读取试卷页面图像")
    return bgr, cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)


def _merge_blocks_to_lines(blocks: list[dict], native_text: str, width: int, height: int) -> list[_LineBox]:
    """将 OCR/原生文本框按基线高度合并为有序逻辑行；缺少框坐标时按原生文本均分行高。"""
    valid: list[tuple[float, float, float, float, str]] = []
    for block in blocks:
        text, box = str(block.get("text", "")).strip(), block.get("box")
        if text and isinstance(box, list) and len(box) >= 4:
            xs, ys = [float(p[0]) for p in box], [float(p[1]) for p in box]
            valid.append((min(xs), min(ys), max(xs), max(ys), text))
    if not valid and native_text.strip():
        lines = [line.strip() for line in native_text.splitlines() if line.strip()]
        step = max(18.0, height / max(len(lines) + 2, 1))
        return [
            _LineBox(width * 0.04, step * (i + 0.5), width * 0.96, min(height, step * (i + 1.4)), text)
            for i, text in enumerate(lines)
        ]

    valid.sort(key=lambda item: (item[1], item[0]))
    merged: list[_LineBox] = []
    for x0, y0, x1, y1, text in valid:
        line_h = max(10.0, y1 - y0)
        if merged and abs(y0 - merged[-1].y0) <= max(max(10.0, merged[-1].y1 - merged[-1].y0), line_h) * 0.52:
            prev = merged[-1]
            prev.x0, prev.y0 = min(prev.x0, x0), min(prev.y0, y0)
            prev.x1, prev.y1 = max(prev.x1, x1), max(prev.y1, y1)
            prev.text = f"{prev.text} {text}".strip()
        else:
            merged.append(_LineBox(x0, y0, x1, y1, text))
    return merged


def _match_question_no(line: _LineBox, img_w: int) -> tuple[str, str] | None:
    """识别逻辑行首的小题号，排除年份及行尾分值等噪声编号。"""
    if line.x0 > img_w * 0.55:
        return None
    match = _SPLIT_QNO.match(line.text)
    if not match:
        return None
    number = next((group for group in match.groups() if group), "")
    if not number or int(number) > 200:
        return None
    return number, line.text[match.end():].strip()


def _ink_bounds(gray: np.ndarray, y0: int, y1: int) -> tuple[int, int, int, int] | None:
    """扫描指定纵带内的非白墨迹包络，确保题干下方配图或表格完整落入裁切框。"""
    h = gray.shape[0]
    top = max(0, min(h - 1, y0))
    bottom = max(top + 1, min(h, y1))
    ys, xs = np.where(gray[top:bottom, :] < 215)
    if ys.size < 24:
        return None
    return int(xs.min()), top + int(ys.min()), int(xs.max()) + 1, top + int(ys.max()) + 1


def _normalize_qno_token(question_no: str) -> str:
    """将题号归一为安全的 ASCII 标识，用于稳定命名与幂等去重。"""
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", question_no.strip()).strip("_") or "item"


def _split_external_qid(paper_id: int, page_num: int, question_no: str, occurrence: int = 1) -> str:
    """生成单卷单页单题的稳定外部题号，确保重复点击切图入库严格幂等。"""
    base = f"past-exam-split-{paper_id}-p{page_num}-q{_normalize_qno_token(question_no)}"
    return base if occurrence <= 1 else f"{base}-{occurrence}"


def _run_ocr(holder: list, image_path: Path) -> list[dict]:
    """惰性实例化并复用 RapidOCR 引擎，支持测试注入自定义识别器。"""
    if holder[0] is None:
        from rapidocr_onnxruntime import RapidOCR
        holder[0] = RapidOCR()
    return _ocr_blocks(holder[0], image_path)


def _page_source(conn: sqlite3.Connection, slug: str, paper_id: int, page_row: sqlite3.Row,
                 use_cleaned: bool, holder: list) -> tuple[Path, str, np.ndarray, np.ndarray, list[dict]]:
    """选择页面裁切基准图并按需惰性补齐 RapidOCR 文本框缓存。"""
    from .imaging import process_page

    page_num, native = int(page_row["page_num"]), page_row["native_text"] or ""
    blocks = json.loads(page_row["ocr_blocks_json"] or "[]")
    if native.strip():
        image_path = stored_path(page_row["original_image_path"])
        return image_path, "original", *_decode_gray_and_bgr(image_path), blocks

    cleaned_rel = page_row["cleaned_image_path"] or ""
    if use_cleaned and not cleaned_rel:
        cleaned_rel = process_page(conn, slug, paper_id, page_num).cleaned_image_path

    if use_cleaned and cleaned_rel:
        image_path = stored_path(cleaned_rel)
        bgr, gray = _decode_gray_and_bgr(image_path)
        if not blocks:
            blocks = _run_ocr(holder, image_path)
            with conn:
                conn.execute(
                    "UPDATE past_exam_pages SET ocr_text=?, ocr_blocks_json=? WHERE id=?",
                    ("\n".join(b["text"] for b in blocks), json.dumps(blocks, ensure_ascii=False), page_row["id"]),
                )
        return image_path, "cleaned", bgr, gray, blocks

    image_path = stored_path(page_row["original_image_path"])
    bgr, gray = _decode_gray_and_bgr(image_path)
    if not blocks or cleaned_rel:
        blocks = _run_ocr(holder, image_path)
        if not cleaned_rel:
            with conn:
                conn.execute(
                    "UPDATE past_exam_pages SET ocr_text=?, ocr_blocks_json=? WHERE id=?",
                    ("\n".join(b["text"] for b in blocks), json.dumps(blocks, ensure_ascii=False), page_row["id"]),
                )
    return image_path, "original", bgr, gray, blocks


def _existing_quiz_lookup(conn: sqlite3.Connection, slug: str, paper_id: int) -> tuple[dict[tuple[int, str], int], dict[str, int]]:
    """查询本卷已经关联题库的题号与外部题号映射，供预览标重与入库幂等判断。"""
    by_page_no = {
        (int(r["source_page"]), str(r["question_no"] or "").strip()): int(r["sent_to_quiz_id"])
        for r in conn.execute(
            "SELECT source_page, question_no, sent_to_quiz_id FROM past_exam_questions "
            "WHERE course_slug=? AND paper_id=? AND sent_to_quiz_id IS NOT NULL",
            (slug, paper_id),
        )
    }
    by_ext_qid = {
        str(r["external_qid"]): int(r["id"])
        for r in conn.execute(
            "SELECT id, external_qid FROM quiz_questions "
            "WHERE course_slug=? AND source_origin='past_exam' AND external_qid LIKE ?",
            (slug, f"past-exam-split-{paper_id}-%"),
        )
    }
    return by_page_no, by_ext_qid


def _detect_page_blocks(page_num: int, lines: list[_LineBox], gray: np.ndarray, state: dict) -> list[_RawBlock]:
    """在单页逻辑行中识别小题边界、切分矩形与卷尾答案条目。"""
    img_h, img_w = gray.shape[:2]
    page_items, stop_boundaries, page_preamble = [], [], []
    for idx, line in enumerate(lines):
        text = line.text.strip()
        if not text:
            continue
        title_part = re.split(r"[:：]", text, maxsplit=1)[0].strip()
        if _KEY_TITLE.fullmatch(title_part) or _EN_KEY_TITLE.fullmatch(title_part):
            following = lines[idx + 1].text.strip() if idx + 1 < len(lines) else ""
            if _SECTION.match(following) or (idx + 1 < len(lines) and _match_question_no(lines[idx + 1], img_w)):
                state["answer_mode"] = True
                stop_boundaries.append(line.y0)
                continue
        heading = _SECTION.match(text)
        if heading:
            if state["answer_mode"]:
                state["key_section"] = heading[2]
            else:
                state["section"] = text
                stop_boundaries.append(line.y0)
            continue
        if state["answer_mode"]:
            markers = list(_KEY_ITEM.finditer(text))
            if markers:
                for m_idx, marker in enumerate(markers):
                    end = markers[m_idx + 1].start() if m_idx + 1 < len(markers) else len(text)
                    state["answers"].append((state["key_section"], marker[1] or marker[2], text[marker.end():end].strip()))
            elif state["answers"]:
                grp, qno, prev_ans = state["answers"][-1]
                state["answers"][-1] = (grp, qno, f"{prev_ans}\n{text}")
            continue
        q_match = _match_question_no(line, img_w)
        if q_match:
            qno, remainder = q_match
            page_items.append({"section": state["section"], "qno": qno, "start_y": line.y0,
                               "line_boxes": [line], "texts": [remainder] if remainder else []})
        elif page_items:
            page_items[-1]["line_boxes"].append(line)
            page_items[-1]["texts"].append(text)
        else:
            page_preamble.append(line)

    if not page_items and not state["answer_mode"] and page_preamble:
        page_items.append({
            "section": state["section"], "qno": str(state["fallback_no"]), "start_y": page_preamble[0].y0,
            "line_boxes": page_preamble, "texts": [item.text for item in page_preamble],
        })
        state["fallback_no"] += 1

    pad_y, pad_x = max(10.0, img_h * 0.012), max(14.0, img_w * 0.025)
    result: list[_RawBlock] = []
    for idx, item in enumerate(page_items):
        top_y = max(0.0, item["start_y"] - pad_y)
        next_ys = [float(img_h)]
        if idx + 1 < len(page_items):
            next_ys.append(max(top_y + 24.0, page_items[idx + 1]["start_y"] - pad_y * 0.6))
        next_ys.extend(max(top_y + 24.0, by - pad_y * 0.6) for by in stop_boundaries if by > item["start_y"] + 8.0)
        limit_y = min(next_ys)

        text_bottom = max(box.y1 for box in item["line_boxes"])
        text_left = min(box.x0 for box in item["line_boxes"])
        text_right = max(box.x1 for box in item["line_boxes"])
        ink = _ink_bounds(gray, int(top_y), int(limit_y))
        if ink is not None:
            ix0, iy0, ix1, iy1 = ink
            top_y = max(0.0, min(top_y, iy0 - pad_y * 0.5))
            bottom_y = min(limit_y, max(text_bottom + pad_y, iy1 + pad_y))
            left_x = max(0.0, min(text_left, ix0) - pad_x)
            right_x = min(float(img_w), max(text_right, ix1) + pad_x)
        else:
            bottom_y = min(limit_y, text_bottom + pad_y * 1.4)
            left_x, right_x = max(0.0, text_left - pad_x), min(float(img_w), text_right + pad_x)
        # 水平边界兜底覆盖主体版心，防止切掉右侧分值或靠边图形。
        left_x, right_x = min(left_x, img_w * 0.08), max(right_x, img_w * 0.92)
        if bottom_y - top_y < 24.0:
            bottom_y = min(float(img_h), top_y + max(40.0, img_h * 0.06))
        result.append(_RawBlock(page_num, item["section"], item["qno"], top_y, bottom_y,
                                left_x, right_x, item["texts"], img_w, img_h))
    return result


def detect_paper_question_blocks(conn: sqlite3.Connection, slug: str, paper_id: int, *,
                                 use_cleaned: bool = True, ocr_runner=None) -> PastExamDetectResponse:
    """按页检测往年卷题号边界与单题归一化裁切框，并匹配考纲与已入库去重状态。"""
    paper = require_paper(conn, slug, paper_id)
    page_rows = conn.execute("SELECT * FROM past_exam_pages WHERE paper_id=? ORDER BY page_num", (paper_id,)).fetchall()
    if not page_rows:
        raise ValueError("试卷没有可检测的页面")

    chapters = load_course_profile(conn, slug).chapters
    by_page_no, by_ext_qid = _existing_quiz_lookup(conn, slug, paper_id)
    holder, page_infos, raw_blocks = [ocr_runner], [], []
    state = {"section": "", "answer_mode": False, "key_section": "", "answers": [], "fallback_no": 1}

    for row in page_rows:
        page_num = int(row["page_num"])
        image_path, source_kind, _, gray, blocks = _page_source(conn, slug, paper_id, row, use_cleaned, holder)
        img_h, img_w = gray.shape[:2]
        asset_kind = "cleaned" if source_kind == "cleaned" else "raw"
        page_infos.append(PastExamDetectPageInfo(
            page_num=page_num, image_url=_asset_url(slug, paper_id, asset_kind, image_path.name),
            width=img_w, height=img_h, source_kind=source_kind,
        ))
        lines = _merge_blocks_to_lines(blocks, row["native_text"] or "", img_w, img_h)
        raw_blocks.extend(_detect_page_blocks(page_num, lines, gray, state))

    answer_by_qno: dict[tuple[str, str], str] = {}
    for grp, qno, ans in state["answers"]:
        answer_by_qno.setdefault((grp, qno), ans)
        answer_by_qno.setdefault(("", qno), ans)

    detected, seen_page_qno = [], {}
    for idx, block in enumerate(raw_blocks, start=1):
        occ_key = (block.page_num, block.question_no)
        occ = seen_page_qno[occ_key] = seen_page_qno.get(occ_key, 0) + 1
        matched_answer = next(
            (ans for (grp, qno), ans in answer_by_qno.items() if grp and qno == block.question_no and grp in block.section_title),
            answer_by_qno.get(("", block.question_no), ""),
        )
        draft = _ExamDraft(block.section_title, block.question_no, block.page_num, block.top_y, list(block.lines), answer_key=matched_answer)
        stem, qtype, options_raw, answer_text, analysis_text = _question_fields(draft)
        stem = stem.strip() or f"第 {block.question_no} 题（见原卷切图）"
        chapter_id, chapter_label = _match_chapter((stem, qtype, options_raw, answer_text, analysis_text), chapters)

        ext_qid = _split_external_qid(paper_id, block.page_num, block.question_no, occ)
        existing_qid = by_ext_qid.get(ext_qid) or (by_page_no.get(occ_key) if occ == 1 else None)
        bbox = [
            round(max(0.0, min(1.0, block.left_x / block.img_w)), 4),
            round(max(0.0, min(1.0, block.top_y / block.img_h)), 4),
            round(max(0.0, min(1.0, block.right_x / block.img_w)), 4),
            round(max(0.0, min(1.0, block.bottom_y / block.img_h)), 4),
        ]
        detected.append(PastExamDetectedBlock(
            block_id=f"p{block.page_num}-q{_normalize_qno_token(block.question_no)}-{idx}",
            page_num=block.page_num, section_title=block.section_title, question_no=block.question_no,
            question_type=qtype, bbox=bbox, stem=stem, options=[QuizOption(**opt) for opt in options_raw],
            answer_text=answer_text, analysis_text=analysis_text, chapter_id=chapter_id,
            chapter_label=chapter_label, selected=existing_qid is None,
            already_in_quiz=existing_qid is not None, existing_quiz_id=existing_qid,
        ))
    return PastExamDetectResponse(paper_id=paper_id, paper_title=paper["title"], page_count=len(page_infos),
                                  pages=page_infos, blocks=detected)


def _crop_block_png(image_bgr: np.ndarray, bbox: list[float]) -> bytes:
    """按归一化坐标裁出单题高清 PNG，校验最小有效像素区域。"""
    x0, y0, x1, y1 = [float(v) for v in bbox]
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        raise ValueError("裁切框坐标必须满足 0 <= x0 < x1 <= 1 且 0 <= y0 < y1 <= 1")
    h, w = image_bgr.shape[:2]
    px0, py0, px1, py1 = max(0, int(round(x0 * w))), max(0, int(round(y0 * h))), min(w, int(round(x1 * w))), min(h, int(round(y1 * h)))
    if px1 - px0 < 16 or py1 - py0 < 16:
        raise ValueError("单题裁切区域过小，宽和高须至少为 16 像素")
    return _png_bytes(image_bgr[py0:py1, px0:px1])


def _append_unique_json_list(raw_json: str, value: str) -> str:
    """向 JSON 字符串数组幂等追加单个元素。"""
    try:
        items = json.loads(raw_json or "[]")
    except (ValueError, TypeError):
        items = []
    if not isinstance(items, list):
        items = []
    if value not in items:
        items.append(value)
    return json.dumps(items, ensure_ascii=False)


def _attach_crop_to_existing(conn: sqlite3.Connection, pq_id: int, quiz_id: int, crop_rel: str, crop_url: str) -> None:
    """为既有题目幂等补挂单题高清切图，不改变题号与作答记录。"""
    if pq_id:
        row = conn.execute("SELECT figure_paths_json FROM past_exam_questions WHERE id=?", (pq_id,)).fetchone()
        if row is not None:
            conn.execute("UPDATE past_exam_questions SET figure_paths_json=? WHERE id=?",
                         (_append_unique_json_list(row["figure_paths_json"], crop_rel), pq_id))
    q_row = conn.execute("SELECT figure_urls_json FROM quiz_questions WHERE id=?", (quiz_id,)).fetchone()
    if q_row is not None:
        conn.execute("UPDATE quiz_questions SET figure_urls_json=? WHERE id=?",
                     (_append_unique_json_list(q_row["figure_urls_json"], crop_url), quiz_id))


def split_paper_questions_to_quiz(
    conn: sqlite3.Connection, slug: str, paper_id: int, *,
    blocks: list[PastExamSplitBlockInput] | None = None, to_wrongbook: bool = False,
    overwrite_crops: bool = False, use_cleaned: bool = True, ocr_runner=None,
) -> PastExamSplitToQuizResult:
    """将确认后的题块切出单题高清 PNG，并幂等写入往年卷题目、统一题库与 FSRS 状态。"""
    paper = require_paper(conn, slug, paper_id)
    if blocks is None:
        detected = detect_paper_question_blocks(conn, slug, paper_id, use_cleaned=use_cleaned, ocr_runner=ocr_runner)
        chosen = [PastExamSplitBlockInput(**b.model_dump(include={
            "page_num", "question_no", "section_title", "question_type", "bbox", "stem",
            "options", "answer_text", "analysis_text", "chapter_id",
        }), selected=True) for b in detected.blocks]
    else:
        chosen = [item for item in blocks if item.selected]
    if not chosen:
        raise ValueError("请至少勾选一道待切分题目")

    pages_by_num = {int(r["page_num"]): r for r in conn.execute("SELECT * FROM past_exam_pages WHERE paper_id=? ORDER BY page_num", (paper_id,))}
    chapter_titles = {int(r["id"]): r["title"] for r in conn.execute("SELECT id, title FROM chapters WHERE course_slug=?", (slug,))}
    chapters = load_course_profile(conn, slug).chapters

    decoded_pages, prepared, seen_occ = {}, [], {}
    splits_dir = safe_path(paper_dir(slug, paper_id) / "splits")
    for idx, block in enumerate(chosen, start=1):
        page_row = pages_by_num.get(block.page_num)
        if page_row is None:
            raise KeyError(f"试卷中不存在第 {block.page_num} 页")
        if block.chapter_id is not None and block.chapter_id not in chapter_titles:
            raise KeyError("本课程中没有该章节")
        if block.page_num not in decoded_pages:
            use_orig = (not use_cleaned) or bool((page_row["native_text"] or "").strip()) or not (page_row["cleaned_image_path"] or "")
            img_rel = page_row["original_image_path"] if use_orig else page_row["cleaned_image_path"]
            decoded_pages[block.page_num], _ = _decode_gray_and_bgr(stored_path(img_rel))

        qno = block.question_no.strip() or str(idx)
        occ_key = (block.page_num, qno)
        occ = seen_occ[occ_key] = seen_occ.get(occ_key, 0) + 1
        png_data = _crop_block_png(decoded_pages[block.page_num], block.bbox)
        ext_qid = _split_external_qid(paper_id, block.page_num, qno, occ)
        digest = hashlib.sha256(f"{ext_qid}:{use_cleaned}:{block.bbox}".encode("utf-8")).hexdigest()[:8]
        filename = f"split_p{block.page_num}_q{_normalize_qno_token(qno)}_{occ}_{digest}.png"
        crop_path = safe_path(splits_dir / filename)
        stem = block.stem.strip() or f"第 {qno} 题（见原卷切图）"
        options_dicts = [opt.model_dump() for opt in block.options]
        chapter_id = block.chapter_id
        chapter_label = chapter_titles.get(chapter_id, "") if chapter_id is not None else ""
        if chapter_id is None and chapters:
            chapter_id, chapter_label = _match_chapter((stem, block.question_type, options_dicts, block.answer_text, block.analysis_text), chapters)
        prepared.append({
            "block": block, "qno": qno, "occ": occ, "ext_qid": ext_qid, "crop_path": crop_path,
            "crop_rel": relative_path(crop_path), "crop_url": _asset_url(slug, paper_id, "splits", filename),
            "png_data": png_data, "stem": stem, "options": options_dicts,
            "chapter_id": chapter_id, "chapter_label": chapter_label,
        })

    staged, results, added, skipped = {}, [], 0, 0
    try:
        with ExitStack() as publication, conn:
            quiz_service._write_lock(conn)
            existing_pq = list_questions(conn, slug, paper_id)
            next_order = max((q.order_index for q in existing_pq), default=0)
            pq_by_page_no = {(q.source_page, q.question_no.strip()): q for q in existing_pq}
            quiz_by_ext = {
                str(r["external_qid"]): int(r["id"])
                for r in conn.execute("SELECT id, external_qid FROM quiz_questions WHERE course_slug=? AND source_origin='past_exam' AND external_qid<>''", (slug,))
            }
            files_to_write: dict[Path, bytes] = {}
            for item in prepared:
                block, qno, ext_qid = item["block"], item["qno"], item["ext_qid"]
                crop_path, crop_rel, crop_url = item["crop_path"], item["crop_rel"], item["crop_url"]
                matched_pq = pq_by_page_no.get((block.page_num, qno)) if item["occ"] == 1 else None
                existing_quiz_id = quiz_by_ext.get(ext_qid) or (matched_pq.sent_to_quiz_id if matched_pq else None)

                if existing_quiz_id is not None:
                    if to_wrongbook:
                        conn.execute("UPDATE fsrs_states SET in_wrongbook=1 WHERE question_id=?", (existing_quiz_id,))
                    pq_id = matched_pq.id if matched_pq is not None else 0
                    if not pq_id:
                        linked = conn.execute("SELECT id FROM past_exam_questions WHERE paper_id=? AND sent_to_quiz_id=?", (paper_id, existing_quiz_id)).fetchone()
                        pq_id = int(linked["id"]) if linked is not None else 0
                    q_row = conn.execute("SELECT figure_urls_json FROM quiz_questions WHERE id=?", (existing_quiz_id,)).fetchone()
                    saved_urls = json.loads(q_row["figure_urls_json"] or "[]") if q_row else []
                    active_url = saved_urls[0] if saved_urls and not overwrite_crops else crop_url
                    if overwrite_crops or not saved_urls:
                        files_to_write[crop_path] = item["png_data"]
                        _attach_crop_to_existing(conn, pq_id, existing_quiz_id, crop_rel, crop_url)
                    skipped += 1
                    results.append(PastExamSplitQuestionResult(
                        past_exam_question_id=pq_id, quiz_question_id=existing_quiz_id,
                        page_num=block.page_num, question_no=qno, crop_image_url=active_url, status="skipped",
                    ))
                    continue

                files_to_write[crop_path] = item["png_data"]
                if matched_pq is not None:
                    pq_id = matched_pq.id
                    existing_paths = [crop_rel] + [p for p in matched_pq.figure_paths if p != crop_rel]
                    conn.execute(
                        "UPDATE past_exam_questions SET section_title=?, question_type=?, stem=?, options_json=?, "
                        "answer_text=?, analysis_text=?, chapter_id=?, chapter_label=?, figure_paths_json=? WHERE id=?",
                        (block.section_title or matched_pq.section_title, block.question_type, item["stem"],
                         json.dumps(item["options"], ensure_ascii=False), block.answer_text, block.analysis_text,
                         item["chapter_id"], item["chapter_label"], json.dumps(existing_paths, ensure_ascii=False), pq_id),
                    )
                    figure_urls = [crop_url] + [u for u in matched_pq.figure_urls if u != crop_url]
                else:
                    next_order += 1
                    pq_id = conn.execute(
                        "INSERT INTO past_exam_questions(order_index, section_title, question_no, question_type, stem, "
                        "options_json, answer_text, analysis_text, chapter_id, chapter_label, figure_paths_json, "
                        "source_page, paper_id, course_slug) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (next_order, block.section_title, qno, block.question_type, item["stem"],
                         json.dumps(item["options"], ensure_ascii=False), block.answer_text, block.analysis_text,
                         item["chapter_id"], item["chapter_label"], json.dumps([crop_rel], ensure_ascii=False),
                         block.page_num, paper_id, slug),
                    ).lastrowid
                    figure_urls = [crop_url]

                pq_item = PastExamQuestionItem(
                    id=pq_id, paper_id=paper_id, course_slug=slug, order_index=next_order,
                    section_title=block.section_title, question_no=qno, question_type=block.question_type,
                    stem=item["stem"], options=block.options, answer_text=block.answer_text,
                    analysis_text=block.analysis_text, chapter_id=item["chapter_id"],
                    chapter_label=item["chapter_label"], figure_paths=[crop_rel], figure_urls=figure_urls,
                    source_page=block.page_num, sent_to_quiz_id=None,
                )
                quiz_id = quiz_service._insert_question(
                    conn, slug, _quiz_card(pq_item), origin="past_exam", source=paper["title"],
                    qid=ext_qid, figure_urls=figure_urls,
                )
                conn.execute("UPDATE past_exam_questions SET sent_to_quiz_id=? WHERE id=?", (quiz_id, pq_id))
                if to_wrongbook:
                    conn.execute("UPDATE fsrs_states SET in_wrongbook=1 WHERE question_id=?", (quiz_id,))
                quiz_by_ext[ext_qid] = quiz_id
                added += 1
                results.append(PastExamSplitQuestionResult(
                    past_exam_question_id=pq_id, quiz_question_id=quiz_id, page_num=block.page_num,
                    question_no=qno, crop_image_url=crop_url, status="added",
                ))

            types = [r[0] for r in conn.execute(
                "SELECT question_type FROM past_exam_questions WHERE paper_id=? GROUP BY question_type ORDER BY MIN(order_index)",
                (paper_id,),
            )]
            conn.execute(
                "UPDATE past_exam_papers SET question_types_json=?, status='extracted', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (json.dumps(types), paper_id),
            )
            for path, png_data in files_to_write.items():
                safe_path(path.parent).mkdir(parents=True, exist_ok=True)
                temporary = safe_path(path.with_name(f".{uuid4().hex}.tmp"))
                staged[path] = temporary
                temporary.write_bytes(png_data)
            if staged:
                publication.enter_context(_publish_exam_files(staged))
    finally:
        for path in staged.values():
            safe_path(path).unlink(missing_ok=True)

    return PastExamSplitToQuizResult(paper_id=paper_id, added_count=added, skipped_count=skipped,
                                     total_selected=len(chosen), items=results)

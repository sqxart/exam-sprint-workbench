"""原生文本与 OCR 对齐、切题和提取结果发布。"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from contextlib import ExitStack
from dataclasses import dataclass, field
from uuid import uuid4

import cv2
import numpy as np
from docx.oxml.ns import qn

from ...models.schemas import PastExamQuestionItem
from .. import quiz_service
from ..bili.matcher import match_part_to_chapters
from ..mirror import load_course_profile
from .store import (
    _KIND_LABEL, _multi_answer, _publish_exam_files, list_questions, paper_dir, relative_path,
    safe_path, stored_path,
)


_SECTION = re.compile(r"^([一二三四五六七八九十百]+)\s*[、.．，,。]\s*((?:单项|多项)?选择题|单选题|多选题|"
                      r"判断题|填空题|证明题|简答题|计算题|综合解答题|解答题|应用题)")
_PAPER_TITLE = re.compile(r"^(?=.{1,120}$)(?=.*(?:学年|学期|真题|期末|[（(]\s*Word\s*卷\s*[）)]))"
                          r"[^。！？?!；;=]+$", re.I)
_NUMBER = re.compile(r"^\s*(?:[（(]\s*(\d+)\s*[)）]|(\d+)\s*(?:[、)）]|[.．。](?!\d)))\s*")
_OPTION = re.compile(r"(?<![a-zA-Z])([A-H])[.．、:：)）]\s*")
_ANNOTATION = re.compile(r"(?:【\s*(参考答案|正确答案|答案|解析|分析|解答)\s*】\s*[:：]?|(参考答案|正确答案|答案|解析|分析)\s*[:：])")
_KEY_TITLE = re.compile(r"^(?:试[题卷]\s*)?(?:参考答案(?:与解析|及解析)?|答案与解析|答案[及和]解析|答案)\s*[:：]?$")
_KEY_ITEM = re.compile(r"(?:^|[\s;；，,])(?:[（(](\d+)[)）]|(\d+)\s*[、.．)）])\s*")


@dataclass
class _ExamDraft:
    """保存一道题的原文、起始位置和按页定位的插图。"""

    section: str
    number: str
    page: int
    y: float
    lines: list[str] = field(default_factory=list)
    figures: list[str] = field(default_factory=list)
    answer_key: str = ""


def _split_paper(lines):
    """逐行识别大题、小题和卷尾答案，续页沿用上一页的题目。"""
    drafts = []
    current = None
    section = ""
    preamble = []
    answer_mode = False
    key_entries = []
    key_section = ""
    key_start = None
    previous_page = None
    prefix = []

    def flush_prefix():
        """把页首真正的续文还给上一题，初始卷面则归入前言。"""
        if current is None:
            preamble.extend(prefix)
        else:
            current.lines.extend(line for _, _, line in prefix)
        prefix.clear()

    for line_index, (page, y, original) in enumerate(lines):
        text = original.strip()
        if not text:
            continue
        if page != previous_page:
            flush_prefix()
            previous_page = page
            before_number = True
        marker = _NUMBER.match(text)
        if (before_number and not marker and _PAPER_TITLE.fullmatch(text) and not
                (_SECTION.match(text) or _OPTION.match(text) or _ANNOTATION.match(text))):
            continue
        title, sep, tail = re.match(r"^(.*?)([:：])\s*(.*)$", text).groups() if re.search(r"[:：]", text) else (text, "", "")
        if _KEY_TITLE.fullmatch(title):
            following = tail or next((line[2].strip() for line in lines[line_index + 1:] if line[2].strip()), "")
            if _NUMBER.match(following) or _SECTION.match(following):
                flush_prefix()
                answer_mode = True
                key_start = key_start or (page, y)
                text = tail
                if not text:
                    continue
            elif not sep:
                text += "："
        heading = _SECTION.match(text)
        if heading:
            flush_prefix()
            if answer_mode:
                key_section = heading[2]
            else:
                section = text
                current = None
                preamble = []
            continue
        if answer_mode:
            markers = list(_KEY_ITEM.finditer(text))
            if markers:
                for i, marker in enumerate(markers):
                    end = markers[i + 1].start() if i + 1 < len(markers) else len(text)
                    key_entries.append([key_section, marker[1] or marker[2], text[marker.end():end].strip()])
            elif key_entries:
                key_entries[-1][2] += "\n" + text
            continue
        if marker:
            flush_prefix()
            before_number = False
            current = _ExamDraft(section, marker[1] or marker[2], page, y)
            drafts.append(current)
            text = text[marker.end():].strip()
        elif before_number:
            prefix.append((page, y, text))
            continue
        if current is not None:
            current.lines.append(text)
        else:
            preamble.append((page, y, text))
    flush_prefix()
    if not drafts and preamble:
        page, y, _ = preamble[0]
        drafts.append(_ExamDraft(section, "1", page, y, [line[2] for line in preamble]))
    for group, number, answer in key_entries:
        target = next((q for q in drafts if q.number == number and group in q.section and not q.answer_key), None)
        if target is not None:
            target.answer_key = answer
    return drafts, key_start


def _question_fields(draft):
    """拆出题干、选项和原卷给出的解答，保留公式符号和原有换行。"""
    source = "\n".join(draft.lines).strip()
    if draft.answer_key:
        source += "\n参考答案：" + draft.answer_key
    labels = list(_ANNOTATION.finditer(source))
    body = source[:labels[0].start()].strip() if labels else source
    answer, analysis = [], []
    for i, marker in enumerate(labels):
        end = labels[i + 1].start() if i + 1 < len(labels) else len(source)
        value = source[marker.end():end].strip()
        if value:
            (answer if "答案" in (marker[1] or marker[2]) else analysis).append(value)
    section = draft.section.split("（", 1)[0]
    kind = next((kind for kind, title in _KIND_LABEL.items() if title in section), "calc")
    if "多选题" in section:
        kind = "multi"
    elif "单选题" in section:
        kind = "single"
    choices = list(_OPTION.finditer(body))
    options = []
    if kind in ("single", "multi") or len({m[1] for m in choices}) >= 2:
        for i, marker in enumerate(choices):
            end = choices[i + 1].start() if i + 1 < len(choices) else len(body)
            value = body[marker.end():end].strip()
            if value:
                options.append({"key": marker[1], "text": value})
        if options:
            body = body[:choices[0].start()].strip()
            if kind != "multi":
                kind = "single"
    elif not section:
        if re.search(r"证明|求证", body):
            kind = "proof"
        elif re.search(r"判断.{0,6}(?:正误|对错|正确)|是否正确", body):
            kind = "judge"
        elif re.search(r"填空|_{3,}", body):
            kind = "fill"
        elif re.search(r"简答|简述|简要说明", body):
            kind = "short_answer"
    answer_text = "\n".join(answer)
    if (not section or kind == "single") and _multi_answer(answer_text):
        kind = "multi"
    return body, kind, options, answer_text, "\n".join(analysis)


def _ocr_blocks(runner, path):
    """将 RapidOCR 的四点框与文字按行排序，并转为可读 JSON 结构。"""
    output = runner(str(path))
    rows = output[0] if isinstance(output, tuple) else output
    blocks = []
    for box, value, score in rows or []:
        points = np.asarray(box, dtype=float).reshape(4, 2)
        if value.strip() and np.isfinite(points).all():
            blocks.append({"box": points.tolist(), "text": value.strip(), "score": float(score)})
    # 同一行不同选项的上沿会相差数像素，按框高归并，再从左往右读。
    blocks.sort(key=lambda b: min(p[1] for p in b["box"]))
    ordered, row = [], []
    top = tolerance = 0.0
    for block in blocks:
        ys = [p[1] for p in block["box"]]
        if row and min(ys) > top + tolerance:
            ordered.extend(sorted(row, key=lambda b: min(p[0] for p in b["box"])))
            row = []
        if not row:
            top, tolerance = min(ys), (max(ys) - min(ys)) * 0.45
        row.append(block)
    ordered.extend(sorted(row, key=lambda b: min(p[0] for p in b["box"])))
    return ordered


def _word_math(node):
    """将 Word 公式的分数、上下标及根式表达为可检索的线性文本。"""
    tag = node.tag.rsplit("}", 1)[-1]
    if tag == "t":
        return node.text or ""
    if tag.endswith("Pr"):
        return ""

    def part(name):
        """读取当前公式结构的具名参数。"""
        child = node.find(qn("m:" + name))
        return _word_math(child) if child is not None else ""

    if tag == "f":
        return f"({part('num')})/({part('den')})"
    if tag == "rad":
        degree = part("deg")
        return (f"root[{degree}]" if degree else "√") + f"({part('e')})"
    if tag in ("sSub", "sSup", "sSubSup", "nary"):
        sub, sup, body = part("sub"), part("sup"), part("e")
        scripts = (f"_({sub})" if sub else "") + (f"^({sup})" if sup else "")
        if tag == "nary":
            symbol = node.find(qn("m:naryPr") + "/" + qn("m:chr"))
            return (symbol.get(qn("m:val"), "∫") if symbol is not None else "∫") + scripts + body
        return body + scripts
    return "".join(_word_math(child) for child in node)



def _native_lines(text, blocks, height):
    """按原生文本取字，按对应的原始文本框定位每行纵坐标。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    index = 0
    for i, line in enumerate(lines):
        compact = "".join(line.split())
        match = next((j for j in range(index, len(blocks))
                      if "".join(blocks[j]["text"].split()) in compact and blocks[j]["text"].strip()), None)
        if match is None:
            yield height * i / max(1, len(lines)), line
        else:
            index = match + 1
            yield min(p[1] for p in blocks[match]["box"]), line


def _figure_crops(image_path, blocks):
    """从去除文字框后的墨迹中定位大块插图，再从完整页面裁出图形与图内标注。"""
    gray = cv2.imdecode(np.frombuffer(image_path.read_bytes(), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None:
        raise ValueError("无法读取试卷配图所在页面")
    height, width = gray.shape
    # 只在二值定位图上擦除 OCR 框，实际裁图保留原图的细线与灰度。
    ink = cv2.threshold(gray, 190, 255, cv2.THRESH_BINARY_INV)[1]
    for block in blocks:
        points = np.rint(block["box"]).astype(np.int32)
        cv2.fillConvexPoly(ink, points, 0)
    joined = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    contours, _ = cv2.findContours(joined, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    bounds = sorted((cv2.boundingRect(c) for c in contours), key=lambda b: (b[1], b[0]))
    for x, y, w, h in bounds:
        if w < 120 or h < 80 or w * h >= width * height * 0.8:
            continue
        density = cv2.countNonZero(ink[y:y+h, x:x+w]) / (w * h)
        if not 0.003 <= density <= 0.82:
            continue
        margin = max(8, min(w, h) // 14)
        crop = gray[max(0, y-margin):min(height, y+h+margin), max(0, x-margin):min(width, x+w+margin)]
        success, encoded = cv2.imencode(".png", crop)
        if not success:
            raise ValueError("题目配图编码失败")
        yield y + h / 2, encoded.tobytes()


def _match_chapter(fields, chapters):
    """优先按题干匹配考纲，信息不足时补充答案、解析及选项中的术语。"""
    stem, _, options, answer, analysis = fields
    result = match_part_to_chapters(stem, chapters, "deep")
    if result["chapter_id"] is None:
        correct = [o["text"] for o in options if o["key"] == answer.strip().upper()]
        detail = " ".join([answer, analysis, *(correct or [o["text"] for o in options])])
        result = match_part_to_chapters(detail, chapters, "deep")
    return result["chapter_id"], result["matched_chapter_title"]


def _reconciled_fields(fields, prior_fields, old, chapters):
    """和上一次识别值逐字段比较，保留校对过的题面、答案、题型与章节。"""
    stem, kind, options, answer, analysis = fields
    chapter_id, label = _match_chapter(fields, chapters)
    if old is not None:
        baseline = prior_fields or (None,) * 5
        if old.stem != baseline[0]:
            stem = old.stem
        if old.question_type != baseline[1]:
            kind = old.question_type
        if old.answer_text != baseline[3]:
            answer = old.answer_text
        if old.analysis_text != baseline[4]:
            analysis = old.analysis_text
        if not prior_fields or old.chapter_id != _match_chapter(prior_fields, chapters)[0]:
            chapter_id, label = old.chapter_id, old.chapter_label
    return stem, kind, options, answer, analysis, chapter_id, label


def _question_pairs(parsed, existing):
    """先按来源页和原题号匹配，再为仅题号被纠正的同页试题保留原有标识。"""
    remaining = list(existing)
    matched = [None] * len(parsed)
    for i, (draft, _) in enumerate(parsed):
        old = next((q for q in remaining if q.source_page == draft.page and q.question_no == draft.number), None)
        if old is not None:
            matched[i] = old
            remaining.remove(old)
    for page in {q.source_page for q in remaining}:
        prior = [q for q in remaining if q.source_page == page]
        indices = [i for i, (draft, _) in enumerate(parsed) if draft.page == page and matched[i] is None]
        if len(prior) == len(indices):
            for i, q in zip(indices, prior):
                matched[i] = q
                remaining.remove(q)
    return matched, remaining


def _save_extracted(conn, slug, paper_id, parsed, existing, prior_parsed):
    """在当前事务中更新识别值；保留匹配题的主键以及失去定位的已校订题。"""
    chapters = load_course_profile(conn, slug).chapters
    prior_pairs, _ = _question_pairs(prior_parsed, existing)
    baselines = {q.id: fields for (_, fields), q in zip(prior_parsed, prior_pairs) if q is not None}
    matched, unlocated = _question_pairs(parsed, existing)
    for index, ((draft, fields), old) in enumerate(zip(parsed, matched), start=1):
        prior_fields = baselines.get(old.id) if old else None
        stem, kind, options, answer, analysis, chapter_id, label = _reconciled_fields(fields, prior_fields, old, chapters)
        params = (index, draft.section, draft.number, kind, stem, json.dumps(options, ensure_ascii=False),
                  answer, analysis, chapter_id, label, json.dumps(draft.figures, ensure_ascii=False), draft.page)
        if old is not None:
            conn.execute("""UPDATE past_exam_questions SET order_index=?,section_title=?,question_no=?,question_type=?,
                stem=?,options_json=?,answer_text=?,analysis_text=?,chapter_id=?,chapter_label=?,figure_paths_json=?,
                source_page=? WHERE id=?""", (*params, old.id))
        else:
            conn.execute("""INSERT INTO past_exam_questions(order_index,section_title,question_no,question_type,stem,
                options_json,answer_text,analysis_text,chapter_id,chapter_label,figure_paths_json,source_page,paper_id,
                course_slug) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (*params, paper_id, slug))
    for index, old in enumerate(unlocated, start=len(parsed) + 1):
        prior = baselines.get(old.id)
        unchanged = prior and (old.stem, old.question_type, old.answer_text, old.analysis_text, old.chapter_id) == (
            prior[0], prior[1], prior[3], prior[4], _match_chapter(prior, chapters)[0])
        if old.sent_to_quiz_id or not unchanged:
            conn.execute("UPDATE past_exam_questions SET order_index=? WHERE id=?", (index, old.id))
        else:
            conn.execute("DELETE FROM past_exam_questions WHERE id=?", (old.id,))
    types = conn.execute("""SELECT question_type FROM past_exam_questions WHERE paper_id=?
                            GROUP BY question_type ORDER BY MIN(order_index)""", (paper_id,))
    conn.execute("""UPDATE past_exam_papers SET question_types_json=?,status='extracted',
        track2_clean_pdf_path='',track2_solution_pdf_path='',updated_at=CURRENT_TIMESTAMP WHERE id=?""",
        (json.dumps([r[0] for r in types]), paper_id))


def extract_and_segment_questions(conn, slug: str, paper_id: int, ocr_runner=None) -> list[PastExamQuestionItem]:
    """优先从原生文字拆题；校正页面后仅重新识别失效的扫描页。"""
    from .imaging import process_page

    existing = list_questions(conn, slug, paper_id)
    rows = conn.execute("SELECT * FROM past_exam_pages WHERE paper_id=? ORDER BY page_num", (paper_id,)).fetchall()
    stale = [r for r in rows if not r["native_text"].strip() and not json.loads(r["ocr_blocks_json"])]
    if existing and not stale:
        return existing
    lines, prior_lines, figures, ocr_updates = [], [], [], []
    versions = {}
    for page in rows:
        number = page["page_num"]
        native = page["native_text"]
        blocks = json.loads(page["ocr_blocks_json"])
        previous = native if native.strip() else page["ocr_text"]
        prior_lines.extend((number, i, text) for i, text in enumerate(previous.splitlines()))
        if native.strip():
            image_path = stored_path(page["original_image_path"])
            text_lines = _native_lines(native, blocks, page["height"])
        else:
            cleaned = page["cleaned_image_path"]
            if not cleaned:
                cleaned = process_page(conn, slug, paper_id, number).cleaned_image_path
            versions[page["id"]] = cleaned
            image_path = stored_path(cleaned)
            if not blocks:
                if ocr_runner is None:
                    from rapidocr_onnxruntime import RapidOCR
                    ocr_runner = RapidOCR()
                blocks = _ocr_blocks(ocr_runner, image_path)
                ocr_updates.append(("\n".join(b["text"] for b in blocks), json.dumps(blocks, ensure_ascii=False), page["id"]))
            text_lines = [(min(p[1] for p in b["box"]), b["text"]) for b in blocks]
        lines.extend((number, y, text) for y, text in text_lines)
        if blocks or not native.strip():
            for i, (center, png) in enumerate(_figure_crops(image_path, blocks), start=1):
                figures.append((number, center, f"p{number}_fig{i}.png", png))

    drafts, key_start = _split_paper(lines)
    parsed = [(draft, _question_fields(draft)) for draft in drafts]
    parsed = [(draft, fields) for draft, fields in parsed if fields[0]]
    if not parsed:
        raise ValueError("未识别到可切分的题面，请检查页面裁切和清晰度")
    prior_drafts, _ = _split_paper(prior_lines)
    prior_parsed = [(q, _question_fields(q)) for q in prior_drafts]
    anchors = [(draft.page, draft.y) for draft, _ in parsed]
    files = {}
    for page, y, filename, png in figures:
        if key_start is not None and (page, y) >= key_start:
            continue
        target = max(0, bisect_right(anchors, (page, y)) - 1)
        path = safe_path(paper_dir(slug, paper_id) / "figures" / filename)
        parsed[target][0].figures.append(relative_path(path))
        files[path] = png
    staged = {}
    try:
        with ExitStack() as publication, conn:
            quiz_service._write_lock(conn)
            current = list_questions(conn, slug, paper_id)
            if current and not existing:
                return current
            for row in conn.execute("SELECT id,cleaned_image_path FROM past_exam_pages WHERE paper_id=?", (paper_id,)):
                if row["id"] in versions and versions[row["id"]] != row["cleaned_image_path"]:
                    raise ValueError("识别期间页面已更新，请重新提取")
            _save_extracted(conn, slug, paper_id, parsed, current, prior_parsed)
            conn.executemany("UPDATE past_exam_pages SET ocr_text=?,ocr_blocks_json=? WHERE id=?", ocr_updates)
            for path, png in files.items():
                safe_path(path.parent).mkdir(parents=True, exist_ok=True)
                temporary = safe_path(path.with_name(f".{uuid4().hex}.tmp"))
                staged[path] = temporary
                temporary.write_bytes(png)
            publication.enter_context(_publish_exam_files(staged))
    finally:
        for path in staged.values():
            safe_path(path).unlink(missing_ok=True)
    return list_questions(conn, slug, paper_id)

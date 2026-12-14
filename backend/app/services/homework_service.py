"""解析、存储日常作业，向统一题库和章节热度提供数据。"""

from __future__ import annotations

import io
import json
import re
import sqlite3
import unicodedata
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import cv2
import pymupdf
from docx import Document
from docx.opc.exceptions import OpcError
from lxml.etree import XMLSyntaxError
from PIL import Image, ImageOps

from ..config import is_reserved_filename as isreserved

from .. import config
from ..models.schemas import (
    ChapterHomeworkWeight, CourseProfile, HomeworkCommitRequest, HomeworkDraftQuestion, HomeworkOcrImageResponse,
    HomeworkPreviewResponse, HomeworkQuestionUpdateRequest, HomeworkQuickCaptureRequest,
    HomeworkSetDetail, HomeworkSetSummary, HomeworkSourceMode, HomeworkTextParseRequest, QuizQuestionCreateRequest,
    QuizQuestionItem,
)
from . import past_exam_service as exams, quiz_service as quiz
from .bili_service import build_course_term_index, match_part_to_chapters
from .mirror import load_course_profile

MAX_UPLOAD_BYTES = exams.MAX_UPLOAD_BYTES
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_ASSET_PREFIX = "/api/homework/assets/"
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_BUCKET = re.compile(r"(?:set_[1-9]\d*|draft_[0-9a-f]{12}|clip_[0-9a-f]{12})")
_FILENAME = re.compile(r"[\w-]+\.(?:png|jpg|jpeg|webp)")
_MISSING_ANSWER = "待补充参考答案"
_IMAGE_STEM = "见题干截图（PPT/板书原题）"

_CHINESE_DIGITS = "零一二三四五六七八九"
_DIGITS = r"[0-9０-９]+"
_CHINESE_NUM = r"[一二三四五六七八九十百零〇两]+"
_NUMBER_TOKEN = rf"(?:{_DIGITS}|{_CHINESE_NUM})"
_NUMBER = (
    rf"(?:第\s*({_NUMBER_TOKEN})\s*题\s*[:：、.．]?|[【\[（(]\s*({_NUMBER_TOKEN})\s*[】\]）)]"
    rf"\s*[、:：]?|({_DIGITS})\s*(?:[、)）:：]|[.．。](?![0-9０-９]))|({_CHINESE_NUM})\s*[、.．])"
)
_QUESTION_NUMBER = re.compile(r"^\s*" + _NUMBER + r"\s*")
_ANSWER_NUMBER = re.compile(r"(?<![^\s;；])" + _NUMBER + r"\s*")
_ANSWER_LEAD = re.compile(r"^解\s*[:：]?\s*(?=" + _NUMBER + ")")
_SECTION_TYPES = {
    "单项选择": "single", "单选": "single", "多项选择": "multi", "不定项选择": "multi",
    "多选": "multi", "选择": "single", "判断": "judge", "填空": "blank", "计算": "calculation",
    "应用": "calculation", "简答": "short", "证明": "short", "综合解答": "short", "解答": "short",
}
_TYPE_WORD = "|".join(_SECTION_TYPES)
_SECTION_NAME = rf"({_TYPE_WORD})题?(?:\s*[与和及、/]\s*(?:{_TYPE_WORD})题?)*"
_SECTION_TEXT = _SECTION_NAME + r"\s*(?:[（(][^()（）\n]*[)）])?[\s:：，,。；;、.．]*"
_SECTION = re.compile(rf"^{_NUMBER_TOKEN}\s*[、.．]\s*{_SECTION_TEXT}$")
_BARE_SECTION = re.compile(_SECTION_TEXT)
_KEY_TITLE = re.compile(r"^(?:试[题卷]\s*)?(参考答案(?:与解析|及解析)?|(?:参考)?答案区|答案(?:与解析|及解析|和解析)?)"
                        r"(?:\s*[:：]\s*(.*))?$")
_ANNOTATION = re.compile(
    r"【\s*(参考答案|正确答案|答案|参考解答|解答|解析|分析|思路|解)\s*】\s*[:：]?"
    r"|(参考答案|正确答案|答案|参考解答|解答|解析|分析|思路|解)\s*[:：]"
)
_EXPLANATION_LABELS = ("解析", "分析", "思路")

_Line = tuple[int, float, str]
_Figure = tuple[int, float, str]
_Upload = tuple[str, bytes]


def asset_path(slug: str, bucket: str, filename: str) -> Path:
    """解析本课的图片路径，拒绝外部目录、链接别名和 Windows 保留文件名。"""
    if not _SLUG.fullmatch(slug) or not _BUCKET.fullmatch(bucket) or not _FILENAME.fullmatch(filename):
        raise ValueError("作业图片路径无效")
    if isreserved(filename):
        raise ValueError("作业图片文件名无效")
    path = config.get_data_dir() / "courses" / slug / "homework" / bucket / filename
    resolved = config.assert_safe_write_path(path)
    # 数据根已规范化，后续任一级目录或文件重定向都不能改变课程或桶的身份。
    if resolved != path:
        raise PermissionError("作业图片路径超出所属目录")
    return resolved


def _validate_figure_urls(slug: str, urls: list[str]) -> None:
    """只接受本课程生成的静态图片地址。"""
    prefix = f"{_ASSET_PREFIX}{slug}/"
    for url in urls:
        if not url.startswith(prefix) or len(parts := url[len(prefix):].split("/")) != 2:
            raise ValueError("配图必须使用本课程的作业图片地址")
        asset_path(slug, *parts)


@contextmanager
def _created_assets():
    """导入中途失败时回收本次已写入的图片。"""
    created = []
    try:
        yield created
    except Exception:
        for path in reversed(created):
            config.assert_safe_write_path(path).unlink(missing_ok=True)
        raise


def _save_png(slug: str, bucket: str, filename: str, data: bytes, created: list[Path]) -> tuple[Path, str]:
    """独占写入本次生成的 PNG，返回磁盘路径和浏览器地址。"""
    path = asset_path(slug, bucket, filename)
    config.assert_safe_write_path(path.parent).mkdir(parents=True, exist_ok=True)
    with path.open("xb") as output:
        created.append(path)
        output.write(data)
    return path, f"{_ASSET_PREFIX}{slug}/{bucket}/{filename}"


_SET_SUMMARIES = """SELECT h.*,COUNT(q.id) AS question_count,
    COUNT(CASE WHEN q.is_teacher_priority=1 THEN 1 END) AS teacher_priority_count
    FROM homework_sets h LEFT JOIN quiz_questions q ON q.homework_set_id=h.id AND q.course_slug=h.course_slug"""


def _require_set(conn: sqlite3.Connection, slug: str, set_id: int) -> sqlite3.Row:
    """读取本课作业批次及题数，同时拒绝跨课批次编号。"""
    row = conn.execute(_SET_SUMMARIES + " WHERE h.course_slug=? AND h.id=? GROUP BY h.id",
                       (slug, set_id)).fetchone()
    if row is None:
        raise KeyError("本课程中没有该作业批次")
    return row


def list_homework_sets(conn: sqlite3.Connection, slug: str) -> list[HomeworkSetSummary]:
    """列出本课程的作业批次，最近更新的批次在前。"""
    quiz._require_course(conn, slug)
    rows = conn.execute(_SET_SUMMARIES + " WHERE h.course_slug=? GROUP BY h.id ORDER BY h.updated_at DESC,h.id DESC",
                        (slug,))
    return [HomeworkSetSummary(**dict(row)) for row in rows]


def get_homework_set_detail(conn: sqlite3.Connection, slug: str, set_id: int) -> HomeworkSetDetail:
    """按入库顺序读取一批作业的完整题卡。"""
    summary = _require_set(conn, slug, set_id)
    rows = conn.execute(quiz._QUESTIONS + " WHERE q.course_slug=? AND q.homework_set_id=? ORDER BY q.id",
                        (slug, set_id))
    return HomeworkSetDetail(**dict(summary), questions=[quiz._item(row) for row in rows])


def _insert_set(conn: sqlite3.Connection, slug: str, title: str, mode: HomeworkSourceMode, source_label: str = "",
                assigned_date: str = "", notes: str = "") -> int:
    """在调用方的写事务里创建一个空作业批次。"""
    return conn.execute("""INSERT INTO homework_sets(course_slug,title,source_mode,source_label,assigned_date,notes)
                           VALUES(?,?,?,?,?,?)""", (slug, title, mode, source_label, assigned_date, notes)).lastrowid


def commit_homework_set(conn: sqlite3.Connection, slug: str, req: HomeworkCommitRequest) -> HomeworkSetDetail:
    """整批校验后一起写入批次、题卡及初始复习状态。"""
    with conn:
        quiz._write_lock(conn)
        quiz._require_course(conn, slug)
        for question in req.questions:
            quiz._require_chapter(conn, slug, question.chapter_id)
            _validate_figure_urls(slug, question.figure_urls)
        set_id = _insert_set(conn, slug, req.title, req.source_mode, req.source_label, req.assigned_date, req.notes)
        # 排序是稳定的，未提交顺序字段时沿用请求中的题目顺序。
        for question in sorted(req.questions, key=lambda question: question.order_index):
            card = QuizQuestionCreateRequest(**question.model_dump(), section_label=question.chapter_label)
            quiz._insert_question(conn, slug, card, origin="homework", source=req.source_label,
                                  qid=question.question_no, homework_set_id=set_id,
                                  is_teacher_priority=question.is_teacher_priority, figure_urls=question.figure_urls)
        return get_homework_set_detail(conn, slug, set_id)


def delete_homework_set(conn: sqlite3.Connection, slug: str, set_id: int) -> dict[str, bool]:
    """主动删除批次内题卡，由外键同步清理作答和 FSRS 记录。"""
    with conn:
        quiz._write_lock(conn)
        _require_set(conn, slug, set_id)
        conn.execute("DELETE FROM quiz_questions WHERE course_slug=? AND homework_set_id=?", (slug, set_id))
        conn.execute("DELETE FROM homework_sets WHERE course_slug=? AND id=?", (slug, set_id))
    return {"deleted": True}


def quick_capture_homework(conn: sqlite3.Connection, slug: str, req: HomeworkQuickCaptureRequest) -> QuizQuestionItem:
    """保存老师补充题，可通过一张截图建立无需手写题干的题卡。"""
    stem = req.stem.strip()
    if not stem and not req.figure_urls:
        raise ValueError("请填写题干或添加题干截图")
    card = QuizQuestionCreateRequest(stem=stem or _IMAGE_STEM, question_type=req.question_type,
                                     options=req.options, answer=req.answer, explanation=req.explanation,
                                     chapter_id=req.chapter_id)
    with conn:
        quiz._write_lock(conn)
        quiz._require_course(conn, slug)
        quiz._require_chapter(conn, slug, card.chapter_id)
        _validate_figure_urls(slug, req.figure_urls)
        set_id = req.homework_set_id
        if set_id is not None:
            _require_set(conn, slug, set_id)
        else:
            title = req.set_title.strip() or "老师自编题与板书例题"
            row = conn.execute("""SELECT id FROM homework_sets WHERE course_slug=? AND title=?
                                  AND source_mode='quick_capture' ORDER BY id LIMIT 1""", (slug, title)).fetchone()
            set_id = row["id"] if row else _insert_set(conn, slug, title, "quick_capture")
        question_id = quiz._insert_question(conn, slug, card, origin="homework", homework_set_id=set_id,
                                             is_teacher_priority=req.is_teacher_priority, figure_urls=req.figure_urls)
        conn.execute("UPDATE homework_sets SET updated_at=CURRENT_TIMESTAMP WHERE id=?", (set_id,))
        return quiz._item(conn.execute(quiz._QUESTIONS + " WHERE q.id=?", (question_id,)).fetchone())


def update_homework_question(conn: sqlite3.Connection, slug: str, question_id: int,
                             req: HomeworkQuestionUpdateRequest) -> QuizQuestionItem:
    """仅校订本课程的作业题，并保留未提供的字段及作答记录。"""
    selector = " WHERE q.course_slug=? AND q.id=? AND q.source_origin='homework'"
    identity = (slug, question_id)
    with conn:
        quiz._write_lock(conn)
        row = conn.execute(quiz._QUESTIONS + selector, identity).fetchone()
        if row is None:
            raise KeyError("本课程中没有该作业题")
        changes = req.model_dump(exclude_unset=True)
        if "chapter_id" in changes:
            quiz._require_chapter(conn, slug, changes["chapter_id"])
        if "answer" in changes:
            answer = changes.pop("answer")
            if answer == []:
                raise ValueError("题目缺少正确答案")
            changes["answer_json"] = json.dumps(answer, ensure_ascii=False)
        # 列名来自禁止额外字段的校订模型，值统一通过参数绑定。
        if changes:
            assignments = ", ".join(f"{field}=?" for field in changes)
            conn.execute("UPDATE quiz_questions AS q SET " + assignments + selector, (*changes.values(), *identity))
            conn.execute("UPDATE homework_sets SET updated_at=CURRENT_TIMESTAMP WHERE id=? AND course_slug=?",
                         (row["homework_set_id"], slug))
            row = conn.execute(quiz._QUESTIONS + selector, identity).fetchone()
        return quiz._item(row)


def compute_chapter_homework_weights(conn: sqlite3.Connection, slug: str) -> list[ChapterHomeworkWeight]:
    """汇总本课各章节的题量、老师重点和逐题考点命中，并归一化热度。"""
    profile = _require_profile(conn, slug)
    rows = conn.execute("""SELECT p.chapter_id,p.stem,'past_exam' AS origin,0 AS priority
        FROM past_exam_questions p WHERE p.course_slug=? AND p.chapter_id IS NOT NULL
        UNION ALL
        SELECT q.chapter_id,q.stem,q.source_origin,q.is_teacher_priority FROM quiz_questions q
        WHERE q.course_slug=? AND q.chapter_id IS NOT NULL AND (
            q.source_origin='homework' OR (q.source_origin='past_exam' AND q.id NOT IN (
                SELECT p.sent_to_quiz_id FROM past_exam_questions p
                WHERE p.course_slug=? AND p.sent_to_quiz_id IS NOT NULL
            ))
        )""", (slug, slug, slug))
    # 原卷已送入题库时只统计原卷记录，避免一题两次贡献权重。
    by_chapter = defaultdict(list)
    for chapter_id, stem, origin, priority in rows:
        by_chapter[chapter_id].append((quiz._normalized(stem), origin, priority))
    weights = []
    for chapter in profile.chapters:
        questions = by_chapter[chapter.id]
        homework = sum(origin == "homework" for _, origin, _ in questions)
        priority = sum(origin == "homework" and flag == 1 for _, origin, flag in questions)
        past = len(questions) - homework
        hits = {}
        for key in chapter.key_points:
            if term := quiz._normalized(key):
                hits[key] = sum(term in stem for stem, _, _ in questions)
        if priority:
            label = f"作业高频 · 老师重点 {priority} 题"
        elif homework and past:
            label = f"作业 {homework} 题 · 真题 {past} 题"
        elif homework:
            label = f"作业 {homework} 题"
        elif past:
            label = f"暂无作业题 · 真题 {past} 题"
        else:
            label = "暂无作业题"
        weights.append(ChapterHomeworkWeight(
            chapter_id=chapter.id, chapter_code=chapter.chapter_code, chapter_title=chapter.title,
            syllabus_status=chapter.syllabus_status, homework_count=homework, teacher_priority_count=priority,
            past_exam_count=past, weighted_score=homework + priority * 1.5 + past * 1.2,
            heat_label=label, subtopic_hits=hits,
        ))
    maximum = max((weight.weighted_score for weight in weights), default=0)
    if maximum:
        for weight in weights:
            weight.homework_heat = round(weight.weighted_score / maximum * 100, 2)
    return weights


def _require_profile(conn: sqlite3.Connection, slug: str) -> CourseProfile:
    """读取章节及考点，缺少课程时使用统一的记录不存在响应。"""
    profile = load_course_profile(conn, slug)
    if profile is None:
        raise KeyError("课程不存在")
    return profile


def _plain_line(text: str) -> str:
    """清掉标题、引用、列表和强调标记，保留公式及题干标点。"""
    text = re.sub(r"^\s*(?:>\s*)+", "", text)
    text = re.sub(r"^\s*(?:#{1,6}|[-*+])\s+", "", text)
    return re.sub(r"(?<!\*)(\*\*)(\S(?:.*?\S)?)\1|(?<!_)__(\w(?:.*?\w)?)__(?!_)",
                  lambda match: match[2] or match[3], text).strip()


def _number_value(marker: re.Match) -> str:
    """将全角数字和中文小题号统一为可与答案对齐的十进制编号。"""
    token = unicodedata.normalize("NFKC", next(group for group in marker.groups() if group))
    if token.isdecimal():
        return token.lstrip("0") or "0"
    token = token.replace("两", "二").replace("〇", "零")
    if "十" not in token and "百" not in token:
        return "".join(str(_CHINESE_DIGITS.index(char)) for char in token).lstrip("0") or "0"
    total = digit = 0
    for char in token:
        if char in "十百":
            total += (digit or 1) * (10 if char == "十" else 100)
            digit = 0
        else:
            digit = _CHINESE_DIGITS.index(char)
    return str(total + digit)


def _body_and_key(lines: list[_Line]) -> tuple[list[_Line], list[str], tuple[int, float] | None]:
    """找到独立答案区，保留题内的答案和解析标签。"""
    for index, (page, y, text) in enumerate(lines):
        title = _KEY_TITLE.fullmatch(text)
        if title is None:
            continue
        following = title[2] or next((line for _, _, line in lines[index + 1:] if line), "")
        if "区" in title[1] or _QUESTION_NUMBER.match(following) or _SECTION.match(following) or _ANSWER_LEAD.match(following):
            return lines[:index], [title[2] or "", *(line for _, _, line in lines[index + 1:])], (page, y)
    return lines, [], None


def _sections(lines: list[_Line]):
    """按中文题型大题头切分题面与答案，允许各大题重新编号；组合大题头交由各题自行判型。"""
    kind = ""
    group = []
    for line in lines:
        if heading := _SECTION.match(line[2]):
            yield kind, group
            matched_kinds = {_SECTION_TYPES[word] for word in re.findall(_TYPE_WORD, heading[0])}
            kind = next(iter(matched_kinds)) if len(matched_kinds) == 1 else ""
            group = []
        else:
            group.append(line)
    yield kind, group


def _section_drafts(lines: list[_Line]) -> list[exams._ExamDraft]:
    """将编号统一为往年卷格式，无题号时完整保留每段文字。"""
    normalized = []
    has_number = False
    for page, y, text in lines:
        if marker := _QUESTION_NUMBER.match(text):
            has_number = True
            text = f"{_number_value(marker)}、{text[marker.end():]}"
        normalized.append((page, y, text))
    if has_number:
        drafts, _ = exams._split_paper(normalized)
        return drafts

    drafts = []
    draft = None
    for page, y, text in normalized:
        if not text:
            draft = None
        else:
            if draft is None:
                draft = exams._ExamDraft("", str(len(drafts) + 1), page, y)
                drafts.append(draft)
            draft.lines.append(text)
    return drafts


def _find_answer_markers(text: str) -> list[re.Match[str]]:
    """按括号深度识别答案题号，保留嵌套集合和跨行公式中的数字。"""
    markers = []
    depth = 0
    pos = 0
    while pos < len(text):
        # 先识别完整题号，使行首的「（2）」仍可作为独立答案标记。
        if depth == 0 and (marker := _ANSWER_NUMBER.match(text, pos)):
            markers.append(marker)
            pos = marker.end()
            continue
        if text[pos] in "({[<（【［｛＜〈":
            depth += 1
        elif text[pos] in ")}]>）】］｝＞〉":
            depth = max(0, depth - 1)
        pos += 1
    return markers


def _key_entries(lines: list[str]) -> dict[tuple[str, str], list[str]]:
    """读取按题号排列的答案组，兼容同行答案与跨行解题过程。"""
    entries = defaultdict(list)
    cleaned = ((1, index, _plain_line(text)) for index, text in enumerate(lines))
    for kind, group in _sections(cleaned):
        answer_lines = []
        for _, _, text in group:
            if not text:
                continue
            if title := _KEY_TITLE.fullmatch(text):
                if not title[2]:
                    continue
                if _QUESTION_NUMBER.match(title[2]):
                    text = title[2]
            # 「解 1.」或「解：第 1 题」也可作为答案条目的起点。
            answer_lines.append(_ANSWER_LEAD.sub("", text))
        text = "\n".join(answer_lines)
        markers = _find_answer_markers(text)
        prefix = text[:markers[0].start()] if markers else text
        if prefix.strip():
            entries[kind, ""].append(prefix.strip())
        for index, marker in enumerate(markers):
            end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
            answer = text[marker.end():end].strip(" \t\n;；")
            if answer:
                entries[kind, _number_value(marker)].append(answer)
    return entries


def _answer_parts(text: str, *, bare_answer: bool = False) -> tuple[str, str, str]:
    """从文本中依次提取正文、答案与解析，参考答案区的裸文本视为答案。"""
    markers = list(_ANNOTATION.finditer(text))
    body = text[:markers[0].start()].strip() if markers else text.strip()
    answers, explanations = [body] if bare_answer and body else [], []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(text)
        label = marker[1] or marker[2]
        content = text[marker.end():end].strip()
        if content:
            (explanations if label in _EXPLANATION_LABELS else answers).append(content)
    return body, "\n".join(answers), "\n".join(explanations)


def _draft_question(draft: exams._ExamDraft, kind: str, inline_key: str, paired_key: str,
                    order_index: int) -> HomeworkDraftQuestion | None:
    """解析单题选项与答案，优先使用独立答案页并从题面推断题型。"""
    body, answer, explanation = _answer_parts("\n".join(draft.lines))
    for key in (inline_key, paired_key):
        _, supplied_answer, supplied_explanation = _answer_parts(key, bare_answer=True)
        answer, explanation = supplied_answer or answer, supplied_explanation or explanation
    # 小题可单独声明题型，优先于大题头；往年卷工具负责相同的选项切分。
    hint = re.match(r"^[【（(]\s*(" + "|".join(_SECTION_TYPES) + r")题?\s*[】）)]", body)
    if hint:
        kind = _SECTION_TYPES[hint[1]]
        body = body[hint.end():].strip()
    text = re.sub(r"[Ａ-Ｆ](?=[.．、:：)）])", lambda match: unicodedata.normalize("NFKC", match[0]), body)
    labels = {"single": "选择题", "multi": "多项选择题"}
    exam_draft = exams._ExamDraft(labels.get(kind, ""), draft.number, draft.page, draft.y, [text])
    stem, _, options, _, _ = exams._question_fields(exam_draft)
    if not stem:
        stem = _IMAGE_STEM if draft.figures else "\n".join(draft.lines).strip()
        if not stem:
            return None
    if not options and not draft.figures and _is_section_text(stem):
        return None

    # 只把完整的选项串归一化，老师附带的公式或自然语言答案原样保留。
    keys = re.sub(r"[\s,，、;；/]+", "", unicodedata.normalize("NFKC", answer).upper())
    if options or kind in ("single", "multi"):
        if re.fullmatch(r"[A-F]+[.。]?", keys):
            answer = keys.rstrip(".。")
            if len(set(answer)) > 1:
                kind = "multi"
        kind = kind or "single"
    if not kind:
        if re.search(r"判断|是否正确|[（(]\s*[√×]?\s*[)）]\s*$", stem) or answer in ("对", "错", "正确", "错误", "√", "×"):
            kind = "judge"
        elif re.search(r"填空|_{2,}|＿{2,}", stem):
            kind = "blank"
        elif re.search(r"计算|求(?:出|解|.{0,20}(?:值|概率|面积|长度|速度|电压|分布))", stem):
            kind = "calculation"
        else:
            kind = "short"
    if kind == "judge":
        answer = answer.rstrip("。. ")
    return HomeworkDraftQuestion(
        order_index=order_index, question_no=draft.number, question_type=kind, stem=stem,
        options=options, answer=answer or _MISSING_ANSWER, explanation=explanation, source_page=draft.page,
    )


def _split_positioned_homework(lines: Iterable[_Line], answer_lines: Iterable[str] = (),
                               figures: Iterable[_Figure] = ()) -> list[HomeworkDraftQuestion]:
    """统一切分不同来源，按位置关联图片并按题号合并答案区。"""
    body, inline_answers, answer_start = _body_and_key([(p, y, _plain_line(text)) for p, y, text in lines])
    inline_keys, paired_keys = _key_entries(inline_answers), _key_entries(list(answer_lines))
    drafts = [(kind, draft) for kind, group in _sections(body) for draft in _section_drafts(group)]
    figures = sorted(figure for figure in figures if answer_start is None or figure[:2] < answer_start)
    if not drafts and figures:
        # 截图或无文字扫描页仍能作为有图题面交给用户校订。
        for page in sorted({page for page, _, _ in figures}):
            drafts.append(("", exams._ExamDraft("", str(len(drafts) + 1), page, 0, [_IMAGE_STEM])))
    anchors = [(draft.page, draft.y) for _, draft in drafts]
    for page, y, url in figures:
        drafts[max(0, bisect_right(anchors, (page, y)) - 1)][1].figures.append(url)

    questions = []
    for kind, draft in drafts:
        keys = [(kind, draft.number), ("", draft.number)]
        if len(drafts) == 1:
            keys += [(kind, ""), ("", "")]
        inline = next((inline_keys[key].pop(0) for key in keys if inline_keys[key]), "")
        paired = next((paired_keys[key].pop(0) for key in keys if paired_keys[key]), "")
        question = _draft_question(draft, kind, inline, paired, len(questions) + 1)
        if question is not None:
            question.figure_urls = draft.figures
            questions.append(question)
    return questions


def _is_section_text(text: str) -> bool:
    """忽略外围标点与空白，辨认只有题型名称的文字。"""
    text = re.sub(r"\s+", "", text)
    return bool(_BARE_SECTION.fullmatch(text) or _BARE_SECTION.fullmatch(text.strip("【】()（）:：，,。；;、.．")))


def split_homework_text(raw_text: str, answer_text: str = "") -> list[HomeworkDraftQuestion]:
    """切分粘贴的作业文本，合并题内、文末及单独粘贴的参考答案。"""
    lines = ((1, index, text) for index, text in enumerate(raw_text.splitlines()))
    questions = _split_positioned_homework(lines, answer_text.splitlines())
    if not questions and raw_text.strip() and any(
        line and not _is_section_text(_QUESTION_NUMBER.sub("", line))
        for line in map(_plain_line, raw_text.splitlines())
    ):
        # 非题型标题的未识别内容仍可交给用户校订。
        questions.append(HomeworkDraftQuestion(stem=raw_text))
    return questions


def _assign_chapters(conn: sqlite3.Connection, profile: CourseProfile, questions: list[HomeworkDraftQuestion]) -> None:
    """用课程术语和考纲匹配题干，信息不足时用答案、解析及选项补充。"""
    terms = build_course_term_index(conn, profile) if profile.chapters else {}
    for question in questions:
        answer = question.answer if question.answer != _MISSING_ANSWER else ""
        answer = " ".join(answer) if isinstance(answer, list) else str(answer)
        fields = (question.stem, question.question_type, [option.model_dump() for option in question.options],
                  answer, question.explanation)
        match = match_part_to_chapters(question.stem, profile.chapters, "deep", terms)
        if match["chapter_id"] is None:
            question.chapter_id, question.chapter_label = exams._match_chapter(fields, profile.chapters)
        else:
            question.chapter_id = match["chapter_id"]
            question.chapter_label = match["matched_chapter_title"]


def parse_text_homework(conn: sqlite3.Connection, slug: str, req: HomeworkTextParseRequest) -> HomeworkPreviewResponse:
    """把粘贴的作业或群消息转成可编辑草稿，并用本课术语归章。"""
    profile = _require_profile(conn, slug)
    questions = split_homework_text(req.raw_text, req.answer_text)
    _assign_chapters(conn, profile, questions)
    for question in questions:
        question.is_teacher_priority = req.default_teacher_priority
    return HomeworkPreviewResponse(course_slug=slug, source_mode="text_paste",
                                   suggested_title=req.title.strip() or "粘贴作业", questions=questions)


def _ocr_reader(ocr_runner):
    """为一次导入延迟创建并复用本地 OCR 引擎。"""
    def read(path: Path):
        """读取页面文字框，支持测试提供相同契约的识别器。"""
        nonlocal ocr_runner
        if ocr_runner is None:
            from rapidocr_onnxruntime import RapidOCR

            ocr_runner = RapidOCR()
        return exams._ocr_blocks(ocr_runner, path)

    return read


def _ocr_lines(blocks: list[dict]) -> list[tuple[float, str]]:
    """将同一 OCR 文本行的题号、正文和选项框按顺序拼接。"""
    lines = []
    top = tolerance = 0
    for block in blocks:
        ys = [point[1] for point in block["box"]]
        y = min(ys)
        if lines and abs(y - top) <= tolerance:
            lines[-1] = (top, f"{lines[-1][1]}  {block['text']}")
        else:
            top, tolerance = y, (max(ys) - y) * 0.45
            lines.append((y, block["text"]))
    return lines


def _preview_page(page: int, text: str, image_url: str = "") -> dict:
    """提供有界的逐页文字和可选的清洗图预览。"""
    return {"page_num": page, "cleaned_image_url": image_url, "ocr_text_preview": text[:1000]}


def _finish_import(conn: sqlite3.Connection, profile: CourseProfile, mode: HomeworkSourceMode,
                   title: str, source_label: str, bucket: str, previews: list[dict], lines: list[_Line],
                   answer_lines: list[str], figures: list[_Figure], auto_commit: bool) -> HomeworkPreviewResponse:
    """完成草稿归章，有可用题目时按需在一个事务中确认入库。"""
    questions = _split_positioned_homework(lines, answer_lines, figures)
    _assign_chapters(conn, profile, questions)
    result = HomeworkPreviewResponse(course_slug=profile.slug, source_mode=mode, suggested_title=title,
                                     draft_bucket=bucket, page_previews=previews, questions=questions)
    if not questions:
        result.warnings.append("未识别到可入库的题目，请检查文档内容或图片清晰度")
        if auto_commit:
            raise ValueError(result.warnings[0])
    elif auto_commit:
        request = HomeworkCommitRequest(title=title, source_mode=mode, source_label=source_label, questions=questions)
        result.committed_set_id = commit_homework_set(conn, profile.slug, request).id
    return result


def _upload_title(title: str, filename: str, fallback: str) -> str:
    """优先使用用户指定标题，否则采用上传文件的名称。"""
    return title.strip() or Path(filename).stem.strip() or fallback


def import_photo_homework(conn: sqlite3.Connection, slug: str, files: Iterable[_Upload],
                          answer_files: Iterable[_Upload] | None = None, title: str = "", remove_red: bool = True,
                          remove_blue: bool = False, bleach_strength: float = 0.85, auto_commit: bool = False,
                          ocr_runner=None) -> HomeworkPreviewResponse:
    """透视校正并去除指定色笔迹，从清洗后的作业及可选答案页提取题目。"""
    profile = _require_profile(conn, slug)
    uploads = list(files)
    if not uploads:
        raise ValueError("请上传至少一份作业图片或扫描 PDF")
    answers = list(answer_files or ())
    for name, _ in exams._limited_uploads([*uploads, *answers]):
        if Path(name).suffix.lower() not in (*_IMAGE_TYPES, ".pdf"):
            raise ValueError("拍照作业支持 PNG、JPG、WebP 和扫描 PDF")

    bucket = "draft_" + uuid4().hex[:12]
    settings = {"remove_red": remove_red, "remove_blue": remove_blue, "bleach_strength": bleach_strength}
    read_ocr = _ocr_reader(ocr_runner)
    previews, lines, figures, answer_lines = [], [], [], []
    with _created_assets() as created:
        for is_answer, group in ((False, uploads), (True, answers)):
            page = 0
            for name, data in group:
                for image, native, native_blocks in exams._uploaded_pages(name, data):
                    page += 1
                    corners = exams.detect_document_corners(image)
                    cleaned = exams.clean_exam_page_image(image, corners, settings)
                    filename = f"{'answer' if is_answer else 'page'}_{page}.png"
                    path, url = _save_png(slug, bucket, filename, exams._png_bytes(cleaned), created)
                    try:
                        blocks = read_ocr(path)
                        text_lines = _ocr_lines(blocks)
                    finally:
                        if is_answer:
                            path.unlink()
                    if not text_lines and native.strip():
                        # 数字 PDF 的 OCR 为空时仍可交回其文字层供校订。
                        text_lines = list(exams._native_lines(native, native_blocks, image.shape[0]))
                    text = "\n".join(line for _, line in text_lines)
                    if is_answer:
                        answer_lines.extend(text.splitlines())
                        continue
                    previews.append(_preview_page(page, text, url))
                    lines.extend((page, y, line) for y, line in text_lines)
                    if text_lines:
                        for index, (y, png) in enumerate(exams._figure_crops(path, blocks), 1):
                            _, figure_url = _save_png(slug, bucket, f"p{page}_fig{index}.png", png, created)
                            figures.append((page, y, figure_url))
                    else:
                        figures.append((page, 0, url))
        label = Path(uploads[0][0]).name
        return _finish_import(conn, profile, "photo_scan", _upload_title(title, label, "拍照作业"), label,
                              bucket, previews, lines, answer_lines, figures, auto_commit)


@dataclass
class _DocumentPage:
    """保留文档页内的文字、插图位置与无文字页的栅格预览。"""

    lines: list[tuple[float, str]] = field(default_factory=list)
    images: list[tuple[float, bytes]] = field(default_factory=list)
    scan: bytes = b""


def _pdf_content(data: bytes, include_figures: bool) -> Iterable[_DocumentPage]:
    """提取 PDF 原生文本与嵌图，对无文字页提供可 OCR 的页图。"""
    with pymupdf.open(stream=data, filetype="pdf") as document:
        for page in document:
            parsed = _DocumentPage()
            # 文字和嵌图共用页面坐标系，配图可定位到同页的具体小题。
            flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
            if include_figures:
                flags |= pymupdf.TEXT_PRESERVE_IMAGES
            for block in page.get_text("dict", flags=flags, sort=True)["blocks"]:
                if block["type"] == 1:
                    parsed.images.append((block["bbox"][1], block["image"]))
                else:
                    parsed.lines.extend((line["bbox"][1], "".join(span["text"] for span in line["spans"]))
                                        for line in block.get("lines", []))
            parsed.lines.sort(key=lambda line: line[0])
            if not any(text.strip() for _, text in parsed.lines):
                parsed.scan = page.get_pixmap(dpi=220, alpha=False).tobytes("png")
                # 扫描整页通常也是一个 PDF 图像对象，由 OCR 后的裁图替代。
                parsed.images.clear()
            yield parsed


def _word_content(data: bytes, include_figures: bool) -> Iterable[_DocumentPage]:
    """复用 Word 段落、表格和公式提取，并按文档事件记录插图位置。"""
    page = _DocumentPage()
    position = 0
    for kind, content in exams._word_content(Document(io.BytesIO(data))):
        if kind == "break":
            yield page
            page, position = _DocumentPage(), 0
        elif kind == "text":
            for line in content.split("\n"):
                page.lines.append((position, line))
                position += 1
        elif include_figures:
            page.images.append((position, content))
            position += 1
    yield page


def _document_pages(upload: _Upload, include_figures: bool = True) -> Iterable[_DocumentPage]:
    """读取允许的电子文档类型，将损坏或加密文件转为可读校验错误。"""
    filename, data = upload
    suffix = Path(filename).suffix.lower()
    try:
        if suffix == ".pdf":
            yield from _pdf_content(data, include_figures)
        elif suffix == ".docx":
            yield from _word_content(data, include_figures)
        elif suffix in (".md", ".txt"):
            yield _DocumentPage(lines=list(enumerate(data.decode("utf-8-sig").splitlines())))
        else:
            raise ValueError("电子作业支持 PDF、DOCX、Markdown 和 UTF-8 文本")
    except (OSError, UnicodeError, RuntimeError, KeyError, OpcError, XMLSyntaxError) as exc:
        raise ValueError("无法读取作业文档，请检查格式、编码或加密设置") from exc


def _embedded_png(content: bytes) -> bytes:
    """将 Word 或 PDF 内嵌图统一编码成可直接查看的 PNG。"""
    output = io.BytesIO()
    try:
        with exams._word_image(content) as image:
            image.save(output, format="PNG")
    except (OSError, RuntimeError, Image.DecompressionBombError) as exc:
        raise ValueError("作业文档中的配图无法读取") from exc
    return output.getvalue()


def import_doc_homework(conn: sqlite3.Connection, slug: str, file: _Upload, answer_file: _Upload | None = None,
                        title: str = "", auto_commit: bool = False, ocr_runner=None) -> HomeworkPreviewResponse:
    """导入电子作业及可选答案文档，保留页码和题内配图。"""
    profile = _require_profile(conn, slug)
    list(exams._limited_uploads([file, answer_file] if answer_file is not None else [file]))
    bucket = "draft_" + uuid4().hex[:12]
    read_ocr = _ocr_reader(ocr_runner)
    previews, lines, figures, answer_lines = [], [], [], []
    with _created_assets() as created:
        for page, document_page in enumerate(_document_pages(file), 1):
            image_url = ""
            if document_page.scan:
                path, image_url = _save_png(slug, bucket, f"page_{page}.png", document_page.scan, created)
                blocks = read_ocr(path)
                document_page.lines = _ocr_lines(blocks)
                if document_page.lines:
                    document_page.images.extend(exams._figure_crops(path, blocks))
                else:
                    figures.append((page, 0, image_url))
            lines.extend((page, y, text) for y, text in document_page.lines)
            previews.append(_preview_page(page, "\n".join(text for _, text in document_page.lines), image_url))
            for index, (y, image) in enumerate(document_page.images, 1):
                _, url = _save_png(slug, bucket, f"p{page}_fig{index}.png", _embedded_png(image), created)
                figures.append((page, y, url))
        if answer_file is not None:
            for page, document_page in enumerate(_document_pages(answer_file, include_figures=False), 1):
                if document_page.scan:
                    path, _ = _save_png(slug, bucket, f"answer_{page}.png", document_page.scan, created)
                    try:
                        document_page.lines = _ocr_lines(read_ocr(path))
                    finally:
                        path.unlink()
                answer_lines.extend(text for _, text in document_page.lines)
        label = Path(file[0]).name
        return _finish_import(conn, profile, "doc_upload", _upload_title(title, label, "电子作业"), label,
                              bucket, previews, lines, answer_lines, figures, auto_commit)


def ocr_clipboard_image(slug: str, filename: str, data: bytes, ocr_runner=None) -> HomeworkOcrImageResponse:
    """验证截图内容，保存独立 PNG 版本并读取其中的可编辑文字。"""
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("作业截图超过上传大小上限")
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.format not in ("PNG", "JPEG", "WEBP"):
                raise ValueError("作业截图须为 PNG、JPEG 或 WebP 图片")
            source.verify()
        with Image.open(io.BytesIO(data)) as source:
            output = io.BytesIO()
            ImageOps.exif_transpose(source).convert("RGB").save(output, format="PNG")
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("无法读取作业截图") from exc
    bucket = "clip_" + uuid4().hex[:12]
    # 使用服务端生成的文件名，上传文件名不参与磁盘路径。
    target_name = uuid4().hex + ".png"
    with _created_assets() as created:
        path, url = _save_png(slug, bucket, target_name, output.getvalue(), created)
        lines = _ocr_lines(_ocr_reader(ocr_runner)(path))
        return HomeworkOcrImageResponse(image_url=url, ocr_text="\n".join(text for _, text in lines),
                                        bucket=bucket, filename=target_name)

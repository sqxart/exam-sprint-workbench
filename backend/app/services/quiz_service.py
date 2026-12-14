"""只读导入学习通题库，管理本课自测、错题复习和考前速记卡。"""

import base64
import hashlib
import json
import math
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path
from uuid import uuid4

from .. import config
from ..models.schemas import (
    ChaoxingBankInfo, CheatsheetExportResponse, CheatsheetFormat, CourseProfile, FsrsState,
    QuizAnswer, QuizMode, QuizOption, QuizQuestionCreateRequest, QuizQuestionItem, QuizSubmitRequest,
    QuizSubmitResult, QuizSummary, StudyMode,
)
from .context_pack import resolve_export_path
from .mirror import load_course_profile


def _require_course(conn: sqlite3.Connection, slug: str) -> None:
    """在读取题库或写入作答前确认课程存在。"""
    if not conn.execute("SELECT 1 FROM courses WHERE slug=?", (slug,)).fetchone():
        raise KeyError("课程不存在")


def _require_chapter(conn: sqlite3.Connection, slug: str, chapter_id: int | None) -> None:
    """仅接受当前课程的章节编号。"""
    if chapter_id is not None and not conn.execute(
        "SELECT 1 FROM chapters WHERE course_slug=? AND id=?", (slug, chapter_id),
    ).fetchone():
        raise KeyError("本课程中没有该章节")


def _write_lock(conn: sqlite3.Connection) -> None:
    """在读改写序列开始前取得写锁，复用调用方已有事务。"""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def _bank_file(bank_key: str, quiz_root: Path | None) -> Path:
    """按只读题库目录键定位文件，同时验证目录链接的实际指向。"""
    if not re.fullmatch(r"[a-z0-9_-]+", bank_key):
        raise ValueError("题库目录键只接受小写字母、数字、下划线和连字符")
    root = (quiz_root or config.READONLY_QUIZ_ROOT).resolve()
    data = root / "data"
    path = (data / bank_key / "bank.json").resolve()
    if not path.is_relative_to(data):
        raise PermissionError("题库文件超出资料目录")
    return path


def _read_bank(path: Path) -> dict:
    """只读解析 UTF-8 题库，拒绝非对象形式的题库文件。"""
    bank = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(bank, dict) or not isinstance(bank.get("chapters", []), list):
        raise ValueError("题库结构无效")
    return bank


def list_chaoxing_banks(quiz_root: Path | None = None) -> list[ChaoxingBankInfo]:
    """从各 bank.json 的统计字段读取清单，损坏或离线的来源不影响其他题库。"""
    root = quiz_root or config.READONLY_QUIZ_ROOT
    banks = []
    for entry in sorted((root / "data").glob("*/bank.json")):
        key = entry.parent.name
        try:
            bank = _read_bank(_bank_file(key, root))
            stats = bank.get("stats") or {}
            if not isinstance(stats, dict):
                continue
            banks.append(ChaoxingBankInfo(
                bank_key=key, course=bank.get("course") or key, course_title=bank.get("course_title") or key,
                question_count=stats.get("questions", 0), section_count=stats.get("sections", 0),
            ))
        except (ValueError, OSError):
            continue
    return banks


def _options(values: list) -> list[QuizOption]:
    """保留键值选项，并将简写文本和带 A. 前缀的旧选项转换为相同结构。"""
    result = []
    for index, value in enumerate(values):
        if isinstance(value, str):
            labeled = re.fullmatch(r"\s*([A-Za-z])[.．、:：)）]\s*(.+)", value, re.S)
            key = chr(65 + index) if index < 26 else str(index + 1)
            option = QuizOption(key=labeled[1].upper() if labeled else key, text=labeled[2] if labeled else value)
        else:
            option = QuizOption.model_validate(value)
        result.append(option)
    return result


def _insert_question(conn, slug, question, *, origin, source="", qid="", homework_set_id: int | None = None,
                     is_teacher_priority: bool = False, figure_urls: list[str] | None = None) -> int:
    """在同一事务中保存题目及初始排期，返回可立即作答的题号。"""
    if question.answer == []:
        raise ValueError("题目缺少正确答案")
    options = [item.model_dump() for item in _options(question.options)]
    question_id = conn.execute("""INSERT INTO quiz_questions(
        course_slug,chapter_id,question_type,stem,options_json,answer_json,explanation,source_file,
        source_origin,external_qid,section_label,homework_set_id,is_teacher_priority,figure_urls_json)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
        slug, question.chapter_id, question.question_type, question.stem, json.dumps(options, ensure_ascii=False),
        json.dumps(question.answer, ensure_ascii=False), question.explanation, source, origin, qid,
        question.section_label, homework_set_id, is_teacher_priority, json.dumps(figure_urls or [], ensure_ascii=False),
    )).lastrowid
    conn.execute("""INSERT INTO fsrs_states(question_id,stability,difficulty,due_at,reps,lapses,in_wrongbook)
                    VALUES(?,1.0,5.0,?,0,0,0)""", (question_id, datetime.now(UTC).isoformat()))
    return question_id


def _question_rows(bank: dict):
    """依照原始章、节、题顺序保留小节编号与名称，用于来源定位。"""
    for chapter in bank.get("chapters", []):
        for section in chapter.get("sections", []):
            code = section.get("section") or section.get("code") or ""
            title = section.get("section_title") or section.get("title") or ""
            label = " ".join(str(part) for part in (code, title) if part) or str(chapter.get("title", ""))
            for raw in section.get("questions", []):
                yield label, raw


def _bank_identity(qid, kind, stem, options, answer):
    """优先采用外部题号，无题号时按完整题面、选项和正确答案判重。"""
    if qid:
        return ("qid", qid)
    return (kind, stem, tuple((o.key, o.text) for o in _options(options)), json.dumps(answer, ensure_ascii=False))


def import_chaoxing_bank(conn: sqlite3.Connection, slug: str, bank_key: str, limit: int | None = None,
                         quiz_root: Path | None = None) -> dict:
    """只读导入指定题库。上限作用于原始顺序中的有效不同题目，重试相同请求不会翻页。"""
    if limit is not None and limit < 1:
        raise ValueError("导入上限须为正整数")
    path = _bank_file(bank_key, quiz_root)
    _require_course(conn, slug)
    bank = _read_bank(path)
    imported = skipped = considered = 0
    with conn:
        _write_lock(conn)
        existing = conn.execute("""SELECT external_qid,question_type,stem,options_json,answer_json FROM quiz_questions
            WHERE course_slug=? AND source_file=?""", (slug, str(path)))
        saved = {_bank_identity(qid, kind, stem, json.loads(opts), json.loads(ans))
                 for qid, kind, stem, opts, ans in existing}
        seen = set()
        for label, raw in _question_rows(bank):
            if not isinstance(raw, dict) or raw.get("type") not in ("single", "multi", "judge", "blank"):
                skipped += 1
                continue
            # 原库的 my_answer 可能是错答，缺少正确答案时跳过，保留原件供人工核对。
            answer = raw.get("correct", raw.get("correct_answer", raw.get("answer")))
            try:
                question = QuizQuestionCreateRequest(
                    question_type=raw["type"], stem=raw.get("stem"), options=raw.get("options") or [],
                    answer=answer, explanation=raw.get("explanation") or raw.get("analysis") or "",
                    section_label=label,
                )
            except ValueError:
                skipped += 1
                continue
            qid = str(raw["qid"]).strip() if raw.get("qid") is not None else ""
            identity = _bank_identity(qid, question.question_type, question.stem, question.options, question.answer)
            if question.answer == [] or identity in seen:
                skipped += 1
                continue
            seen.add(identity)
            considered += 1
            if identity in saved:
                skipped += 1
            else:
                _insert_question(conn, slug, question, origin="chaoxing", source=str(path), qid=qid)
                imported += 1
            if considered == limit:
                break
    return {"course_slug": slug, "bank_key": bank_key, "imported": imported, "skipped": skipped}


_QUESTIONS = """SELECT q.*,s.stability,s.difficulty,s.due_at,s.reps,s.lapses,s.in_wrongbook,s.state,
                       s.last_reviewed_at,COALESCE(h.title,'') AS homework_set_title
                FROM quiz_questions q JOIN fsrs_states s ON s.question_id=q.id
                LEFT JOIN homework_sets h ON h.id=q.homework_set_id"""

_MAX_INTERVAL_DAYS = 3650.0


def _bounded_parameter(value, default, minimum, maximum) -> float:
    """修复旧排期中不可计算的浮点值，将有效值收束到支持范围。"""
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return default
    if not math.isfinite(number) or number <= 0:
        return default
    return min(maximum, max(minimum, number))


def _item(row: sqlite3.Row) -> QuizQuestionItem:
    """将题卡 JSON 与排期记录还原为对外契约。"""
    values = dict(row)
    values["stability"] = _bounded_parameter(values["stability"], 1.0, 0.5, _MAX_INTERVAL_DAYS)
    values["difficulty"] = _bounded_parameter(values["difficulty"], 5.0, 1.0, 10.0)
    values["is_teacher_priority"] = bool(values.get("is_teacher_priority", 0))
    # 兼容旧题卡以及损坏或类型不符的配图记录。
    try:
        figures = json.loads(values.get("figure_urls_json") or "[]")
    except (ValueError, TypeError):
        figures = []
    if isinstance(figures, list) and all(isinstance(url, str) for url in figures):
        values["figure_urls"] = figures
    return QuizQuestionItem(**values, options=_options(json.loads(row["options_json"])),
                            answer=json.loads(row["answer_json"]), fsrs=FsrsState(**values))


def list_questions(conn: sqlite3.Connection, slug: str, mode: QuizMode = "all", chapter_id: int | None = None,
                   limit: int = 50, source_origin: str | None = None) -> list[QuizQuestionItem]:
    """按课程、章节、来源和练习范围列题，到期题按复习时间排序。"""
    _require_course(conn, slug)
    _require_chapter(conn, slug, chapter_id)
    if mode not in ("all", "due", "wrongbook") or limit < 1:
        raise ValueError("练习范围或题数无效")
    clauses = ["q.course_slug=?"]
    params = [slug]
    if source_origin == "custom":
        # 内置题卡与手动建题共用自定义来源筛选。
        clauses.append("q.source_origin IN ('custom','seed')")
    elif source_origin in ("homework", "past_exam", "chaoxing"):
        clauses.append("q.source_origin=?")
        params.append(source_origin)
    elif source_origin not in (None, "", "all"):
        raise ValueError("题目来源筛选值无效")
    if chapter_id is not None:
        clauses.append("q.chapter_id=?")
        params.append(chapter_id)
    if mode == "wrongbook":
        clauses.append("s.in_wrongbook=1")
    if mode == "due":
        clauses.append("julianday(s.due_at)<=julianday('now')")
    order = "julianday(s.due_at),q.id" if mode == "due" else "q.id"
    sql = _QUESTIONS + " WHERE " + " AND ".join(clauses) + f" ORDER BY {order} LIMIT ?"
    return [_item(row) for row in conn.execute(sql, (*params, limit))]


def create_custom_question(conn: sqlite3.Connection, slug: str, req: QuizQuestionCreateRequest) -> QuizQuestionItem:
    """校验章节归属后创建本课自定义题卡（支持标记老师重点或 PPT 例题）。"""
    with conn:
        _write_lock(conn)
        _require_course(conn, slug)
        _require_chapter(conn, slug, req.chapter_id)
        origin = req.source_origin if req.source_origin in ("custom", "ppt_example") else "custom"
        question_id = _insert_question(
            conn,
            slug,
            req,
            origin=origin,
            is_teacher_priority=bool(req.is_teacher_priority),
        )
        return _item(conn.execute(_QUESTIONS + " WHERE q.id=?", (question_id,)).fetchone())


def list_starred_ids(conn: sqlite3.Connection) -> list[int]:
    """列出工作台所有已收藏题号。"""
    return [row["id"] for row in conn.execute("SELECT id FROM quiz_questions WHERE is_starred=1 ORDER BY id")]


def set_question_star(conn: sqlite3.Connection, question_id: int, starred: bool) -> bool:
    """按明确的目标状态更新收藏，题号不存在时由 API 返回 404。"""
    with conn:
        cursor = conn.execute("UPDATE quiz_questions SET is_starred=? WHERE id=?", (starred, question_id))
        if not cursor.rowcount:
            raise KeyError("题目不存在")
    return starred


def sync_question_stars(conn: sqlite3.Connection, question_ids: list[int]) -> list[int]:
    """把现存的旧收藏合并入数据库，并忽略过期或超出 SQLite 范围的题号。"""
    with conn:
        conn.executemany("UPDATE quiz_questions SET is_starred=1 WHERE id=? AND is_starred=0",
                         ((qid,) for qid in dict.fromkeys(question_ids) if 0 < qid < 2**63))
        return list_starred_ids(conn)


def _normalized(value: str) -> str:
    """统一全半角、大小写与空白，保留填空和计算答案中的数学符号。"""
    return "".join(unicodedata.normalize("NFKC", value).casefold().split())


_METHOD_SPLIT = re.compile(r"[；;、,，\n]+")
_UNKNOWN_METHOD = "未标注方法"
METHOD_SOURCE_BADGES = {
    "homework": "作业题", "past_exam": "历年真题", "chaoxing": "学习通",
    "ppt_example": "课件例题", "custom": "自建题", "seed": "内置题",
}
_ELIGIBLE_METHOD_QUESTIONS = "q.course_slug=? AND (c.id IS NULL OR c.syllabus_status!='excluded')"
_QUESTION_CHAPTER_JOIN = " LEFT JOIN chapters c ON c.id=q.chapter_id AND c.course_slug=q.course_slug"


def _method_catalog(conn: sqlite3.Connection, slug: str, questions: list[sqlite3.Row]) -> tuple[dict, dict]:
    """汇总本课去重方法和每章的首个核心标签，考点不足三项时补入题库分节标签。"""
    tags = {}
    chapter_primary = {}
    for chapter in conn.execute(
        """SELECT id, title, key_points_json, question_patterns_json FROM chapters
           WHERE course_slug=? AND syllabus_status!='excluded' ORDER BY sort_order, id""",
        (slug,),
    ):
        for column in ("key_points_json", "question_patterns_json"):
            for text in json.loads(chapter[column]):
                for part in _METHOD_SPLIT.split(text):
                    tag = part.strip()
                    if key := _normalized(tag):
                        tags.setdefault(key, {"tag": tag, "chapter_id": chapter["id"], "chapter_title": chapter["title"]})
                        chapter_primary.setdefault(chapter["id"], key)
    if len(tags) < 3:
        for question in questions:
            for part in _METHOD_SPLIT.split(question["section_label"]):
                tag = part.strip()
                if key := _normalized(tag):
                    tags.setdefault(key, {
                        "tag": tag, "chapter_id": question["chapter_id"], "chapter_title": question["chapter_title"] or "",
                    })
    return tags, chapter_primary


def _method_questions(conn: sqlite3.Connection, slug: str) -> list[sqlite3.Row]:
    """读取考纲内题目的方法识别字段，包含尚无复习排期的旧题。"""
    return conn.execute(
        "SELECT q.chapter_id, q.stem, q.explanation, q.section_label, q.source_origin, c.title AS chapter_title"
        " FROM quiz_questions q" + _QUESTION_CHAPTER_JOIN + " WHERE " + _ELIGIBLE_METHOD_QUESTIONS + " ORDER BY q.id",
        (slug,),
    ).fetchall()


def _method_hits(question: sqlite3.Row, tags: dict) -> list[str]:
    """逐字段匹配本课方法，保留跨章节题目中出现的所有独立命中。"""
    texts = [_normalized(question[field]) for field in ("stem", "explanation", "section_label")]
    return [key for key in tags if any(key in text for text in texts)]


def list_method_tags(conn: sqlite3.Connection, slug: str) -> dict:
    """列出考纲内的方法及其在真实题库中的命中题数和来源。"""
    _require_course(conn, slug)
    questions = _method_questions(conn, slug)
    tags, _ = _method_catalog(conn, slug, questions)
    counts = dict.fromkeys(tags, 0)
    origins = {key: set() for key in tags}
    for question in questions:
        for key in _method_hits(question, tags):
            counts[key] += 1
            origins[key].add(question["source_origin"])
    return {"course_slug": slug, "tags": [
        {**tag, "question_count": counts[key], "source_kinds": sorted(origins[key])}
        for key, tag in tags.items()
    ]}


def reverse_filter_by_methods(
    conn: sqlite3.Connection, slug: str, mastered_tags: list[str], remaining_minutes: int | None = None,
    source_origins: list[str] | None = None, limit: int = 30,
) -> dict:
    """仅放行所需方法全部已学的原题，并从命中题生成考前口令。"""
    _require_course(conn, slug)
    mastered = {key for tag in mastered_tags if (key := _normalized(tag))}
    origins = list(METHOD_SOURCE_BADGES) if source_origins is None else source_origins
    tags, chapter_primary = _method_catalog(conn, slug, _method_questions(conn, slug)) if origins else ({}, {})
    rows = ()
    if origins:
        placeholders = ",".join("?" for _ in origins)
        rows = conn.execute(
            _QUESTIONS + _QUESTION_CHAPTER_JOIN + " WHERE " + _ELIGIBLE_METHOD_QUESTIONS
            + f" AND q.source_origin IN ({placeholders}) ORDER BY q.id",
            (slug, *origins),
        )

    matched = []
    matched_count = excluded_count = 0
    reasons: dict[str, None] = {}
    cues: dict[str, dict] = {}
    rush_mode = remaining_minutes is not None and remaining_minutes < 30
    for row in rows:
        required = _method_hits(row, tags)
        if not required and row["chapter_id"] in chapter_primary:
            required = [chapter_primary[row["chapter_id"]]]
        # 没有可核对的方法时，按未标注排除。
        missing = next((tags[key]["tag"] for key in required if not any(
            key in learned or learned in key for learned in mastered
        )), None) if required else _UNKNOWN_METHOD
        if missing is not None:
            excluded_count += 1
            if len(reasons) < 12:
                reasons.setdefault(missing, None)
            continue
        matched_count += 1
        if len(matched) >= limit:
            continue
        methods = [tags[key]["tag"] for key in required]
        explanation = re.split(r"(?<=[。！？!?])|[\r\n]+", row["explanation"].strip(), maxsplit=1)[0]
        cue_text = f"先用{'，再用'.join(methods)}。{explanation or '做完核对原题答案。'}"
        matched.append({
            "question": _item(row), "matched_methods": methods,
            "source_badge": METHOD_SOURCE_BADGES.get(row["source_origin"], row["source_origin"]),
            "one_liner_cue": cue_text,
        })
        if rush_mode:
            for tag in methods:
                cue = cues.setdefault(tag, {
                    "tag": tag, "cue": cue_text,
                    "question_ids": [], "sample_stem": row["stem"],
                })
                cue["question_ids"].append(row["id"])
    return {
        "course_slug": slug, "mastered_tags": mastered_tags, "remaining_minutes": remaining_minutes,
        "rush_mode": rush_mode, "matched_count": matched_count, "matched_questions": matched,
        "excluded_count": excluded_count, "excluded_reasons": list(reasons),
        "quick_drill_card": {
            "skip_video_notice": "考前剩余不足 30 分钟：跳过看视频，直出纯拿分做题口令卡",
            "hide_videos": True, "cues": list(cues.values()),
        } if rush_mode else None,
    }


def _answer_key(kind: str, answer: QuizAnswer):
    """判断题归一为布尔值，多选比较无序选项，填空保留各空顺序。"""
    parts = answer if isinstance(answer, list) else [str(answer)]
    values = tuple(_normalized(part) for part in parts)
    if kind == "blank":
        return values
    choices = re.sub(r"[,，、;；/|.。:：()（）\[\]]", "", "".join(values))
    if kind == "judge":
        if choices in ("对", "正确", "t", "true", "是", "1", "√", "✓", "✔"):
            return True
        if choices in ("错", "错误", "f", "false", "否", "0", "×", "✗", "✘"):
            return False
        return None
    return frozenset(choices) if kind == "multi" else choices


def _schedule(state: FsrsState, rating: int, previous_correct: bool, now: datetime) -> tuple[FsrsState, float]:
    """由本次评级调整稳定性与难度，连续两次答对后可在 Good 时移出错题本。"""
    stability, difficulty = state.stability, state.difficulty
    reps, lapses, wrong = state.reps, state.lapses, state.in_wrongbook
    if rating == 1:
        lapses += 1
        wrong = True
        difficulty = min(10.0, difficulty + 0.8)
        stability = max(0.5, stability * 0.45)
        interval = 0.25
    else:
        reps += 1
        if rating == 2:
            difficulty = min(10.0, difficulty + 0.2)
            stability = max(1.0, stability * 1.25)
            interval = max(1.0, stability * 0.8)
        elif rating == 3:
            difficulty = max(1.0, difficulty - 0.1)
            stability = max(1.5, stability * (1.8 if reps > 1 else 1.5))
            interval = max(1.0, stability)
            if previous_correct:
                wrong = False
        else:
            difficulty = max(1.0, difficulty - 0.35)
            stability = max(2.5, stability * 2.4)
            interval = max(2.0, stability * 1.3)
            wrong = False
    stability = _bounded_parameter(stability, 1.0, 0.5, _MAX_INTERVAL_DAYS)
    interval = _bounded_parameter(interval, 1.0, 0.25, _MAX_INTERVAL_DAYS)
    return FsrsState(stability=stability, difficulty=difficulty, reps=reps, lapses=lapses,
                     state="relearning" if rating == 1 else "review", in_wrongbook=wrong,
                     last_reviewed_at=now.isoformat(), due_at=(now + timedelta(days=interval)).isoformat()), interval


def submit_answer(conn: sqlite3.Connection, slug: str, question_id: int, req: QuizSubmitRequest) -> QuizSubmitResult:
    """在同一写事务内判分、记录作答并推进排期，防止并发复习丢失计数。"""
    with conn:
        _write_lock(conn)
        row = conn.execute(_QUESTIONS + " WHERE q.course_slug=? AND q.id=?", (slug, question_id)).fetchone()
        if row is None:
            raise KeyError("本课程中没有该题")
        question = _item(row)
        if question.question_type in ("short", "calc", "calculation") or (
            question.question_type == "blank" and req.rating is not None
        ):
            if req.rating is None:
                raise ValueError("请对照解析给出一至四级自评")
            correct = req.rating > 1
        else:
            if req.answer is None or req.answer == [] or isinstance(req.answer, str) and not req.answer.strip():
                raise ValueError("请先填写作答")
            given = _answer_key(question.question_type, req.answer)
            correct = given is not None and given == _answer_key(question.question_type, question.answer)
        rating = (req.rating or 3) if correct else 1
        previous = conn.execute("""SELECT is_correct, rating FROM quiz_attempts
                                   WHERE question_id=? ORDER BY id DESC LIMIT 1""", (question_id,)).fetchone()
        previous_correct = bool(previous and previous["is_correct"] and previous["rating"] != 1)
        state, interval = _schedule(question.fsrs, rating, previous_correct, datetime.now(UTC))
        conn.execute("""INSERT INTO quiz_attempts(question_id,answer_json,is_correct,rating,attempted_at)
                        VALUES(?,?,?,?,?)""", (question_id, json.dumps(req.answer, ensure_ascii=False),
                                               correct, rating, state.last_reviewed_at))
        conn.execute("""UPDATE fsrs_states SET stability=:stability,difficulty=:difficulty,reps=:reps,
            lapses=:lapses,due_at=:due_at,in_wrongbook=:in_wrongbook,state=:state,last_reviewed_at=:last_reviewed_at
            WHERE question_id=:question_id""", {**state.model_dump(), "question_id": question_id})
        return QuizSubmitResult(question_id=question_id, is_correct=correct, correct_answer=question.answer,
                                explanation=question.explanation, rating=rating, next_interval_days=interval, fsrs=state)


def get_quiz_summary(conn: sqlite3.Connection, slug: str) -> QuizSummary:
    """分别对题卡与作答聚合，重复练习只影响正确率，不重复计算已练题数。"""
    _require_course(conn, slug)
    row = conn.execute("""SELECT * FROM (
        SELECT COUNT(*) AS total_questions, COALESCE(SUM(s.in_wrongbook),0) AS wrongbook_count,
               COUNT(CASE WHEN julianday(s.due_at)<=julianday('now') THEN 1 END) AS due_count
        FROM quiz_questions q JOIN fsrs_states s ON s.question_id=q.id WHERE q.course_slug=?
    ) CROSS JOIN (
        SELECT COUNT(DISTINCT a.question_id) AS attempted_questions,
               COALESCE(ROUND(100.0*AVG(a.is_correct),2),0) AS accuracy_rate
        FROM quiz_attempts a JOIN quiz_questions q ON q.id=a.question_id WHERE q.course_slug=?
    )""", (slug, slug)).fetchone()
    return QuizSummary(course_slug=slug, **dict(row))


# 每项依次记录档案章节编号、题型、题干、选项、参考答案与评分依据。
_DEFAULT_CARDS = {
    "probability-a": [
        ("Ch1", "single", "甲、乙两条生产线分别供货 60% 和 40%，次品率分别为 2% 和 5%。抽到一件次品，它来自乙线的概率是多少？",
         ["40%", "62.5%", "5%", "3.2%"], "B",
         "先用全概率公式求次品率 0.6×0.02＋0.4×0.05＝0.032。乙线且为次品的概率为 0.020，贝叶斯公式给出 0.020/0.032＝0.625。"),
        ("Ch3", "judge", "设 (X,Y) 服从二维正态分布，两个边缘方差均为正。若相关系数为 0，则 X 与 Y 独立。", [], "对",
         "相关系数为零时，二维正态密度分解为两个边缘密度的乘积。只知道两个边缘各自正态，还不足以使用这个结论。"),
        ("Ch3", "calculation", "X、Y 独立且均匀分布于 (0,1)。求 S＝X＋Y 的密度，以及 0<u<1 时最大值 M 和最小值 m 的分布函数。",
         [], "fS(s)＝s（0<s≤1），2−s（1<s<2），其余为 0。FM(u)＝u²，Fm(u)＝1−(1−u)²。",
         "卷积积分区间是 (0,1) 与 (s−1,s) 的交集，密度等于交集长度。最大值不超过 u 要求两个变量均不超过 u，最小值大于 u 要求两个变量均大于 u。"),
        ("Ch6", "multi", "设 Z、U、V 相互独立，Z～N(0,1)，U～χ²(4)，V～χ²(9)。下列分布判断哪些成立？",
         ["Z²～χ²(1)", "Z/√(V/9)～t(9)", "(U/4)/(V/9)～F(4,9)", "U/V～F(4,9)"], ["A", "B", "C"],
         "标准正态的平方服从一自由度卡方分布。构造 t 时分母要开平方，构造 F 时分子、分母的卡方变量要各除以自己的自由度。"),
        ("Ch7-7.3-7.4", "calculation", "正态总体方差未知。样本量为 16，均值为 20，样本标准差为 4。已知 t₀.₉₇₅(15)＝2.131，给出均值的 95% 双侧置信区间。",
         [], "[17.869, 22.131]。",
         "枢轴量 (X̄−μ)/(S/√n) 服从 t(15)。标准误为 4/√16＝1，把样本均值向两侧各扩 2.131 即得区间。"),
        ("Ch8", "calculation", "正态总体方差未知。检验 H₀：μ＝50，H₁：μ≠50。n＝25，样本均值 52.2，样本标准差 5。显著性水平 0.05，双侧临界值为 2.064。作出判断。",
         [], "t＝2.2，自由度 24，在 0.05 水平拒绝 H₀。",
         "原假设下用单样本 t 统计量，标准误为 5/√25＝1。|2.2| 超过 2.064，样本在给定显著性水平下支持总体均值与 50 有差异。"),
    ],
    "physics-a2": [
        ("E1", "single", "半径 R 的实心绝缘球均匀带正电 Q，处于真空中。距球心 R/2 处电场强度的大小为多少？",
         ["0", "Q/(8πε₀R²)", "Q/(4πε₀R²)", "Q/(πε₀R²)"], "B",
         "高斯球内的电荷随体积变化，r＝R/2 时只包围 Q/8。由 E·4πr²＝Q内/ε₀ 得 E＝Q/(8πε₀R²)，方向沿径向向外。"),
        ("E2", "short", "一维静电势 φ(x)＝30−4x（伏，x 以米计）。求电场的大小和方向，并解释负梯度中的负号。",
         [], "场强为 4 V/m，沿 x 正向，指向电势降低的方向。",
         "代入 Eₓ＝−dφ/dx 得 +4 V/m。正检验电荷顺电场移动时，电场力做正功，电势能降低。"),
        ("E3", "judge", "一块连通导体处于静电平衡，其导体材料内部场强为零，整个导体为等势体。", [], "对",
         "内部若有场，自由电荷还会定向移动。平衡时沿导体内部任意路径的电场线积分为零，任意两点电势相同。"),
        ("E3", "calculation", "平行板电容器充电后断开电源。板间完全填入相对介电常数为 3 的均匀介质，忽略边缘效应。求新电容、电压和场强与原值之比。",
         [], "C′/C＝3，U′/U＝1/3，E′/E＝1/3。",
         "极板间距和面积固定，C＝εA/d 随介电常数变为三倍。断电后自由电荷量不变，由 U＝Q/C 及 E＝U/d 得其余两项。"),
        ("M1", "calculation", "两根相距 2a 的无限长平行直导线垂直纸面，左线电流 I 向外，右线电流 I 向内。求中点的合磁感应强度。",
         [], "大小 μ₀I/(πa)，在纸面内向上。",
         "对每根线单独用安培环路定理 B·2πa＝μ₀I。右手定则给出中点处两个磁场都向上，因此大小相加。"),
        ("M4", "calculation", "50 匝线圈的每匝磁通量在 0.10 s 内均匀地从 0.002 Wb 增至 0.012 Wb。原磁场垂直纸面向外，从纸面正面看，感应电动势大小及闭合线圈的电流方向是什么？",
         [], "5 V，顺时针。",
         "法拉第定律给出 |ε|＝N|ΔΦ|/Δt＝5 V。向外磁通量增大，感应电流产生向里的磁场，由楞次定律和右手定则得顺时针。"),
    ],
    "marxism-basic": [
        ("Intro", "single", "评估旧城区改造方案时，哪一做法最直接体现马克思主义的基本立场？",
         ["只按土地交易价格排序", "从人民群众的根本利益出发，调查居民住房需要", "只采纳工程方意见", "仅用建筑高度衡量成效"], "B",
         "人民立场是马克思主义的根本立场。在这个案例中，先了解居民的生活条件和需要，才能判断改造为谁服务。"),
        ("P1", "judge", "客观实在性是物质的唯一特性。有了正确意识，无须实践也能把设计图直接变成产品。", [], "错",
         "前一句成立。意识能够预见结果、指导行动，设计图要变为产品，还须借助材料、工具和人的实践活动。"),
        ("P2", "single", "分析同一过程中的矛盾双方如何相互依存并推动变化，直接运用了唯物辩证法的哪一条核心规律？",
         ["质量互变规律", "否定之否定规律", "对立统一规律", "价值规律"], "C",
         "对立统一规律揭示事物联系的根本内容和发展的内在动力，是唯物辩证法的实质和核心。"),
        ("P3", "short", "一项工程理论经多次试验得到验证，扩大工况后又须修正。结合此例说明实践为何具有客观实在性，以及真理的绝对性与相对性。",
         [], "试验的主体、对象、手段和结果具有客观实在性。已验证的客观内容体现绝对性，适用条件和认识深度的限制体现相对性。",
         "答题时指出试验实际改变了对象并产生可检验的结果。新工况要求深化认识，原理论在已验证条件内包含的客观内容仍有根据。"),
        ("H1", "multi", "以下哪些属于贯穿人类社会发展过程的社会基本矛盾？",
         ["生产力与生产关系", "生产与消费", "经济基础与上层建筑", "供给与需求"], ["A", "C"],
         "生产关系必须适合生产力状况，上层建筑必须适合经济基础状况。生产、消费或供求之间的矛盾只涉及具体经济环节。"),
        ("E2", "short", "工人在一个工作日内用 4 小时再生产劳动力价值，随后再劳动 4 小时。指出商品二因素、剩余价值的来源，并计算剩余价值率。",
         [], "商品有使用价值和价值。剩余价值来自雇佣工人的剩余劳动，剩余价值率为 4/4＝100%。",
         "劳动力的使用价值在于它能创造新价值。资本家按劳动力价值支付工资，仍能占有超过劳动力价值的部分。计算时用剩余劳动时间除以必要劳动时间。"),
    ],
    "discrete-math": [
        ("Ch1-3", "single", "按变元顺序 p、q，公式 p→q 的主析取范式是哪一个？",
         ["(¬p∧¬q)∨(¬p∧q)∨(p∧q)", "(¬p∧q)∨(p∧¬q)", "(p∧¬q)", "¬p∨q"], "A",
         "真值表中 00、01、11 行为真，每一行写一个含全部变元的极小项。¬p∨q 虽等值，却不是主析取范式。由德摩根律可用 {¬,∧} 表示析取，这是一组完备联结词。"),
        ("Ch4-5", "judge", "在非空论域中，由 ∀x∃y R(x,y) 可以推出 ∃y∀x R(x,y)。", [], "错",
         "前式允许 y 随 x 而变。在论域 {1,2} 令 R(x,y) 表示 x＝y，前式真，后式假。交换量词改变了存在量词的辖域及见证的依赖关系。"),
        ("Ch7", "short", "在 {1,2,3} 上取关系 R＝{(1,1),(2,2),(3,3),(1,2),(2,3)}。判断自反性、对称性和传递性，并求传递闭包。",
         [], "自反，非对称（不满足对称性），不传递。传递闭包为 R∪{(1,3)}。",
         "所有对角偶都在 R 中。(1,2) 的逆偶缺失，故不满足对称性。路径 1→2→3 缺少直达边；增添 (1,3) 后所有可达点对均已包含。"),
        ("Ch7", "short", "集合 {2,3,6,12} 以整除为偏序。写出哈斯图的覆盖边，并区分极小元、最小元与最大元。",
         [], "覆盖边从下向上为 2→6、3→6、6→12。极小元为 2、3，无最小元，最大元为 12。",
         "画哈斯图时略去自环和由传递性得到的边。2 与 3 不可比，二者下面均没有更小元素，12 则在所有元素之上。"),
        ("Ch14-17", "judge", "一个连通无向图有且仅有两个奇度顶点，则存在使用每条边恰好一次的欧拉通路，但不存在欧拉回路。", [], "对",
         "欧拉通路的两个端点各有一次未配对的进出边。存在欧拉回路要求所有非孤立顶点连通且度数全为偶数。"),
        ("Ch14-17", "calculation", "一个连通平面图有 8 个顶点和 12 条边。按给定平面嵌入，它有多少个面？其中有几个有界面？",
         [], "共 6 个面，其中 5 个有界面。",
         "由欧拉公式 n−m＋r＝2 得 r＝2−8＋12＝6。公式计入一个无界外部面，因此有界面数再减一。"),
    ],
    "numerical-methods": [
        ("Ch1", "single", "近似数 0.03140 由真值四舍五入得到，末尾的 0 表示保留的数位。有效数字位数和舍入绝对误差限各是多少？",
         ["3 位，0.00005", "4 位，0.000005", "4 位，0.00005", "5 位，0.000001"], "B",
         "从第一个非零数字 3 数到最后的 0 共四位。末位单位是 10⁻⁵，按四舍五入取半个末位单位作为误差限。"),
        ("Ch2", "calculation", "在 [1,2] 上二分求根，把初始区间中点记为第 1 次近似。要求绝对误差有保证地不超过 10⁻³，至少取第几个中点？",
         [], "第 10 个中点。",
         "第 k 个中点的误差不超过 (2−1)/2ᵏ。2⁹＝512、2¹⁰＝1024，因此 k 至少为 10。区分区间长度与中点的误差界。"),
        ("Ch3", "calculation", "对 A＝[[4,1],[2,3]] 作单位下三角 LU 分解，求 l₂₁ 和 u₂₂。再判断解 Ax＝b 的雅可比迭代是否对任意初值收敛。",
         [], "l₂₁＝1/2，u₂₂＝5/2。雅可比迭代收敛。",
         "按十字相乘关系得 l₂₁＝2/4，u₂₂＝3−(1/2)×1。A 按行严格对角占优，迭代矩阵的两个非零非对角元为 −1/4、−2/3，谱半径 √(1/6)<1。"),
        ("Ch4-5", "short", "先用拉格朗日插值求过 (0,1)、(2,5) 的一次多项式。再用全部三点 (0,1)、(1,2)、(2,5) 拟合直线 a＋bx，写出最小二乘正规方程。",
         [], "插值式为 1＋2x。正规方程为 3a＋3b＝8 和 3a＋5b＝12。",
         "两点基函数分别为 (2−x)/2 和 x/2。拟合时让残差分别与 1 和 x 正交，使用 Σx＝3、Σx²＝5、Σy＝8 和 Σxy＝12。"),
        ("Ch6", "judge", "用步长 h 和 h/2 的复化梯形值 T(h)、T(h/2) 构造 [4T(h/2)−T(h)]/3，得到龙贝格表第一列外推值，对应三次代数精度的复化辛普森公式。",
         [], "对", "梯形误差的首项与 h² 成正比，步长减半后该项缩小至四分之一。按 4∶−1 加权消去首项，所得公式对不超过三次的多项式精确。"),
        ("Ch7", "calculation", "初值问题 y′＝x＋y，y(0)＝1，取 h＝0.1。用改进欧拉法作一步预测和一次校正，求 y(0.1) 的近似值。",
         [], "预测值为 1.1，校正值为 1.11。",
         "初始斜率为 1，欧拉预测得 1＋0.1×1＝1.1。预测点斜率为 0.1＋1.1＝1.2，两端斜率平均后更新为 1＋0.1×(1＋1.2)/2＝1.11。"),
    ],
}


def seed_default_quiz_cards(conn: sqlite3.Connection) -> dict:
    """按稳定题号向已建档的五门课程补题，沿用已有作答、排期及章节归属。"""
    counts = {}
    with conn:
        _write_lock(conn)
        for slug, cards in _DEFAULT_CARDS.items():
            chapters = {r["chapter_code"]: r["id"] for r in conn.execute(
                "SELECT chapter_code,id FROM chapters WHERE course_slug=?", (slug,))}
            existing = {r[0] for r in conn.execute("""SELECT external_qid FROM quiz_questions
                WHERE course_slug=? AND source_origin='seed'""", (slug,))}
            counts[slug] = 0
            for number, (code, kind, stem, options, answer, explanation) in enumerate(cards, 1):
                qid = f"{slug}-{number}"
                if code not in chapters or qid in existing:
                    continue
                question = QuizQuestionCreateRequest(chapter_id=chapters[code], question_type=kind, stem=stem,
                                                     options=options, answer=answer, explanation=explanation)
                _insert_question(conn, slug, question, origin="seed", qid=qid)
                counts[slug] += 1
    return {"imported": sum(counts.values()), "courses": counts}


@dataclass
class _SheetCard:
    """两种导出格式共用的标题、正文段落与可选视频链接。"""

    title: str
    lines: list[str]
    url: str = ""


@dataclass
class _SheetSection:
    """同一复习主题的卡片与无记录时的提示。"""

    title: str
    cards: list[_SheetCard]
    empty: str = ""
    style: str = ""


def _citation(item) -> str:
    """让原文及其文件、页码或时间戳在打印后仍能对应。"""
    return f"「{item.quote}」　{item.source_file}（{item.locator}）"


def _quiz_card(question: QuizQuestionItem, chapter: str) -> _SheetCard:
    """把一道题排成可遮住答案练习、也可直接核对解析的纸面卡片。"""
    answer = question.answer
    if isinstance(answer, list):
        answer = "、".join(answer)
    elif isinstance(answer, bool):
        answer = "对" if answer else "错"
    lines = [chapter] if chapter else []
    if question.options:
        lines.append("　".join(f"{o.key}. {o.text}" for o in question.options))
    lines.append(f"参考答案　{answer}")
    if question.explanation:
        lines.append(f"解析　{question.explanation}")
    return _SheetCard(question.stem, lines)


def _sheet_sections(
    conn,
    profile: CourseProfile,
    mode: StudyMode,
    include_wrongbook: bool,
    *,
    include_triple_hit: bool = True,
    include_formulas: bool = True,
) -> list[_SheetSection]:
    """从课程快照选取考试约束、原话、题型、三源命中与公式术语，冲刺模式只在红线区列出排除项。"""
    metadata = [f"{label}　{value or '待确认'}" for label, value in (
        ("考期", profile.exam_date), ("考试形式", profile.exam_format), ("计算器", profile.calculator_policy),
        ("评分构成", profile.grading), ("教材", profile.textbook), ("教师", profile.teacher))]
    overview = [_SheetCard("考试安排", metadata)]
    if profile.evidence_items:
        overview.append(_SheetCard("全课资料摘录", [_citation(e) for e in profile.evidence_items[:3]]))
    boundaries, chapters, formula_cards = [], [], []
    visible = {}
    for chapter in profile.chapters:
        if chapter.syllabus_status == "excluded":
            boundaries.append(_SheetCard(chapter.title, [chapter.exclusion_reason or "课程档案标记为不考。",
                                                          *(_citation(e) for e in chapter.evidence_items)]))
            if mode == "sprint":
                continue
        visible[chapter.id] = chapter
        status = {"core": "必考核心", "low_freq": "选考低频", "excluded": "本校不考·体系拓展"}[chapter.syllabus_status]
        lines = [f"考点　{point}" for point in chapter.key_points]
        lines.extend(f"题型　{pattern}" for pattern in chapter.question_patterns)
        if mode == "deep":
            for label, topics in (("先修", chapter.deep_prerequisites), ("推导", chapter.deep_derivations),
                                  ("拓展", chapter.deep_extensions)):
                lines.extend(f"{label}　{topic}" for topic in topics)
        if chapter.notes:
            lines.append(f"笔记　{chapter.notes}")
        lines.extend(_citation(e) for e in chapter.evidence_items)
        chapters.append(_SheetCard(f"{chapter.chapter_code} {chapter.title} · {status}", lines))
        if include_formulas:
            terms = [t for t in (*chapter.key_points, *chapter.deep_derivations) if t]
            if terms:
                formula_cards.append(_SheetCard(f"{chapter.chapter_code} {chapter.title}", terms[:8]))
    videos = [
        _SheetCard(f"{v.title} · P{p.page} {p.title}",
                   [f"{visible[p.chapter_id].title} · {p.duration} 秒", p.reason], p.jump_url)
        for v in profile.bili_videos for p in v.parts
        if p.part_verdict == "must_watch" and p.chapter_id in visible
        and visible[p.chapter_id].syllabus_status != "excluded"
    ]
    sections = [
        _SheetSection("课程档案", overview),
        _SheetSection("明确不考红线禁区", boundaries, "课程档案尚未标注排除项。", "boundary"),
    ]
    if include_triple_hit:
        from .triple_hit_service import list_triple_hit_clusters

        clusters = list_triple_hit_clusters(conn, profile.slug)
        triple_cards = []
        for cluster in clusters[:12]:
            lines = [f"命中来源（{cluster['source_count']} 类）：{' + '.join(cluster['source_labels'])}"]
            for m in cluster["members"][:4]:
                lines.append(f"- [{m['source_label']}] 相似度 {m['similarity_score']:.0f}% · {m['stem'][:100]}")
            triple_cards.append(_SheetCard(f"[{cluster['tier']}级三源命中] {cluster['canonical_stem'][:80]}", lines))
        sections.append(_SheetSection("三源命中高频必练", triple_cards, "尚未检出跨越 >= 2 类真实题源的重合题。"))
    if include_formulas:
        sections.append(_SheetSection("核心公式与术语速览", formula_cards, "暂无可提炼的核心公式或术语。"))
    sections.extend([
        _SheetSection("章节考点、核心题型与课堂溯源", chapters, "尚未建档章节。"),
        _SheetSection("B 站必看分 P", videos, "当前考纲内尚无已匹配的必看分集。"),
    ])
    if include_wrongbook:
        wrong, selected = [], []
        rows = conn.execute(_QUESTIONS + """ WHERE q.course_slug=? AND (s.in_wrongbook=1 OR q.source_origin='seed')
                                          ORDER BY q.id""", (profile.slug,))
        for row in rows:
            question = _item(row)
            chapter = visible.get(question.chapter_id)
            if question.chapter_id is not None and chapter is None:
                continue
            card = _quiz_card(question, chapter.title if chapter else question.section_label)
            if question.fsrs.in_wrongbook:
                wrong.append(card)
            elif question.source_origin == "seed" and chapter and chapter.syllabus_status == "core":
                selected.append(card)
        sections.extend([_SheetSection("错题本", wrong, "当前范围内没有待复习的错题。"),
                         _SheetSection("精选高频题速记卡", selected, "当前范围内暂无其他精选题卡。")])
    return sections


def _markdown(title: str, sections: list[_SheetSection]) -> str:
    """生成支持直接阅读、打印或交给外部工具的 Markdown 合订版。"""
    lines = [f"# {escape(title, quote=False)}", ""]
    for section in sections:
        lines.extend([f"## {section.title}", ""])
        if not section.cards:
            lines.extend([section.empty, ""])
        for card in section.cards:
            lines.extend([f"### {escape(card.title, quote=False)}", ""])
            lines.extend("- " + escape(line, quote=False) for line in card.lines if line)
            if card.url:
                lines.append(f"- [打开本分集]({card.url})")
            lines.append("")
    return "\n".join(lines)


_SHEET_CSS = """
:root { color-scheme: light; color: #202b37; background: #eeefeb;
        font: 16px/1.65 "Source Sans 3","Microsoft YaHei",sans-serif; }
* { box-sizing: border-box; } body { margin: 0; }
main { max-width: 210mm; margin: 2rem auto; padding: 14mm; background: #fffefa;
       box-shadow: 0 5px 28px #152e3a17; overflow-wrap: anywhere; }
header { border-bottom: 3px solid #24635e; padding-bottom: 1rem; }
header p { color: #356862; font-weight: 700; margin: 0; }
h1,h2 { font-family: "STIX Two Text","Songti SC",SimSun,serif; }
h1 { font-size: 2.35rem; line-height: 1.25; margin: .35rem 0; }
h2 { font-size: 1.4rem; margin: 1.8rem 0 .7rem; color: #164c48; }
h3 { font-size: 1.02rem; line-height: 1.5; margin: 0 0 .4rem; }
article { border-top: 1px solid #cbd4cf; padding: .8rem 0; }
article p { margin: .18rem 0; white-space: pre-wrap; }
.boundary { border-left: 4px solid #a75134; padding-left: 1rem; }
.boundary h2 { color: #843f29; } a { color: #145f70; }
.print-action { float: right; border-radius: .3rem; padding: .6rem 1rem; text-decoration: none;
                font: inherit; color: white; background: #19534e; cursor: pointer; }
.print-action:focus-visible { outline: 3px solid #b56528; outline-offset: 3px; }
.sheet-columns-2 { column-count: 2; column-gap: 8mm; }
.sheet-columns-2 > section { break-inside: avoid-column; margin-bottom: 1rem; }
@media (max-width: 650px) { main { padding: 5vw; margin: 0; } h1 { font-size: 1.8rem; } .sheet-columns-2 { column-count: 1; } }
@page { size: A4; margin: 12mm 14mm; }
@media print {
  :root,main { background: white; } body { font-size: 9.5pt; line-height: 1.42; }
  main { margin: 0; padding: 0; max-width: none; box-shadow: none; }
  .print-action { display: none; } h1 { font-size: 20pt; } h2 { font-size: 13pt; }
  h3 { font-size: 10.2pt; } h1,h2,h3 { break-after: avoid-page; }
  article { break-inside: avoid-page; } p { orphans: 2; widows: 2; }
  a { color: inherit; } article a::after { content: " (" attr(href) ")"; font-size: 8pt; }
}
"""


_PRINT_SCRIPT = """document.querySelector('.print-action').addEventListener('click', event => {
  event.preventDefault();
  window.print();
});
if (location.hash === '#print') {
  window.addEventListener('load', () => window.print(), {once: true});
}"""


def _print_html(name: str, edition: str, sections: list[_SheetSection], print_url: str, *, columns: int = 1) -> str:
    """生成独立 A4 打印页（支持单栏/双栏紧凑排版），所有外部资料的文本均在写入 HTML 前转义。"""
    script_hash = base64.b64encode(hashlib.sha256(_PRINT_SCRIPT.encode()).digest()).decode("ascii")
    policy = f"default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{script_hash}'; base-uri 'none'"
    col_class = "sheet-columns-2" if columns == 2 else "sheet-columns-1"
    out = ['<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">',
           f'<meta http-equiv="Content-Security-Policy" content="{policy}">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">',
           f"<title>{escape(name)} · {edition}</title><style>{_SHEET_CSS}</style></head><body><main>",
           # 禁用脚本的 Blob 预览也能通过普通链接打开同一份导出，加载后直接打印。
           f'<header><a class="print-action" role="button" href="{escape(print_url)}#print">打印 / 保存 PDF</a>',
           f'<p>{edition} · {"紧凑双栏 A4" if columns == 2 else "单栏 A4"}</p><h1>{escape(name)}</h1></header>',
           f'<div class="{col_class}">']
    for section in sections:
        out.append(f'<section class="{section.style}"><h2>{escape(section.title)}</h2>')
        if not section.cards:
            out.append(f"<p>{escape(section.empty)}</p>")
        for card in section.cards:
            out.append(f"<article><h3>{escape(card.title)}</h3>")
            out.extend(f"<p>{escape(line)}</p>" for line in card.lines if line)
            if card.url:
                out.append(f'<a href="{escape(card.url)}">打开本分集</a>')
            out.append("</article>")
        out.append("</section>")
    return "\n".join([*out, f"</div></main><script>{_PRINT_SCRIPT}</script></body></html>", ""])


def export_cheatsheet(conn: sqlite3.Connection, slug: str, mode: StudyMode = "sprint",
                      fmt: CheatsheetFormat = "markdown", include_wrongbook: bool = True, *,
                      base_url: str = "", columns: int = 1, include_triple_hit: bool = True,
                      include_formulas: bool = True) -> CheatsheetExportResponse:
    """从一致的课程、分集、三源命中与错题快照生成 A4 浓缩速记卡，再向导出目录原子发布。"""
    if mode not in ("sprint", "deep") or fmt not in ("markdown", "html"):
        raise ValueError("速记卡模式或格式无效")
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        profile = load_course_profile(conn, slug)
        if profile is None:
            raise KeyError("课程不存在")
        sections = _sheet_sections(
            conn,
            profile,
            mode,
            include_wrongbook,
            include_triple_hit=include_triple_hit,
            include_formulas=include_formulas,
        )
    edition = ("期末速通" if mode == "sprint" else "深入伴学") + " · A4 考前浓缩纸"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f") + "_" + uuid4().hex[:8]
    filename = f"cheatsheet_{profile.slug}_{mode}_{stamp}.{'md' if fmt == 'markdown' else 'html'}"
    download_url = f"/api/exports/{filename}"
    content = _markdown(f"{profile.name} · {edition}", sections) if fmt == "markdown" else (
        _print_html(profile.name, edition, sections, base_url.rstrip("/") + download_url, columns=columns))
    path = config.atomic_write_text(resolve_export_path(filename), content)
    return CheatsheetExportResponse(course_slug=slug, mode=mode, format=fmt, content=content,
                                    file_path=str(path), download_url=download_url)

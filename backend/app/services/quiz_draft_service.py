"""手写草稿拍照/粘贴 OCR 识别、BYOM/离线降级分步估分与错题本 FSRS 回流服务。"""

from __future__ import annotations

import io
import json
import re
import sqlite3
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageOps

from .. import config
from ..config import is_reserved_filename as isreserved
from ..models.schemas import QuizAnswer, QuizDraftGradeResult, QuizQuestionItem
from . import byom_client, quiz_service
from .past_exam.extract import _ocr_blocks

MAX_DRAFT_UPLOAD_BYTES = 20 * 1024**2

# 过滤中文通用虚词与连接词，保留学科核心概念与计算结果关键词。
_STOPWORDS = frozenset({
    "因此", "所以", "因为", "根据", "利用", "可知", "可得", "我们", "可以", "题目", "答案",
    "解析", "参考", "解答", "需要", "然后", "其中", "如果", "那么", "或者", "以及", "一个",
    "这个", "那个", "由于", "从而", "得到", "计算", "求出", "求解", "说明", "证明", "判断",
    "本题", "结果", "步骤", "公式", "条件", "如下", "所示", "注意", "进行", "对应", "分别",
})

_MATH_TOKEN = re.compile(r"[a-zA-Z][a-zA-Z0-9_′'()\[\]^*/+-]{1,18}|-?\d+(?:\.\d+)?%?(?:/\d+(?:\.\d+)?)?")
_ZH_TOKEN = re.compile(r"[\u4e00-\u9fff]{2,8}")
_POINT_SPLIT = re.compile(r"[\r\n。；;！？!?]+")


def draft_dir(slug: str, question_id: int) -> Path:
    """构造单课单题手写草稿图的隔离落盘目录并校验写边界。"""
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) or question_id < 1:
        raise ValueError("课程标识或题号无效")
    return config.assert_safe_write_path(
        config.get_data_dir() / "courses" / slug / "quiz_drafts" / f"q_{question_id}"
    )


def draft_asset_url(slug: str, question_id: int, filename: str) -> str:
    """生成同源受保护的草稿图片访问路径。"""
    return f"/api/quiz/draft-assets/{slug}/{question_id}/{filename}"


def resolve_draft_asset_path(conn: sqlite3.Connection, slug: str, question_id: int, filename: str) -> Path:
    """校验题号归属与文件名白名单，安全定位已落盘的手写草稿 PNG。"""
    if not re.fullmatch(r"[\w-]+\.png", filename) or isreserved(filename):
        raise ValueError("草稿图片文件名无效")
    row = conn.execute(
        "SELECT 1 FROM quiz_questions WHERE course_slug=? AND id=?",
        (slug, question_id),
    ).fetchone()
    if row is None:
        raise KeyError("本课程中没有该题")
    path = config.assert_safe_write_path(draft_dir(slug, question_id) / filename)
    if not path.is_file():
        raise FileNotFoundError("草稿图片不存在")
    return path


def _validate_existing_draft_url(slug: str, question_id: int, url: str) -> str:
    """仅接受归属当前课程与当前题号的站内草稿地址，防止外部或越权路径注入。"""
    cleaned = url.strip()
    if not cleaned:
        return ""
    prefix = f"/api/quiz/draft-assets/{slug}/{question_id}/"
    if not cleaned.startswith(prefix):
        raise ValueError("草稿图片地址不属于当前题目")
    filename = cleaned[len(prefix):]
    if not re.fullmatch(r"[\w-]+\.png", filename) or isreserved(filename):
        raise ValueError("草稿图片地址格式无效")
    return cleaned


def _save_draft_image(slug: str, question_id: int, data: bytes) -> tuple[Path, str]:
    """校验手写草稿图像格式、按 EXIF 校正方向并无损落盘至隔离目录。"""
    if not data:
        raise ValueError("草稿图片内容为空")
    if len(data) > MAX_DRAFT_UPLOAD_BYTES:
        raise ValueError("手写草稿图片超过大小上限（最大 20 MB）")
    try:
        with Image.open(io.BytesIO(data)) as source:
            if source.format not in ("PNG", "JPEG", "WEBP"):
                raise ValueError("手写草稿仅支持 PNG、JPEG 或 WebP 图片")
            source.verify()
        with Image.open(io.BytesIO(data)) as source:
            buffer = io.BytesIO()
            ImageOps.exif_transpose(source).convert("RGB").save(buffer, format="PNG")
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("无法解析上传的手写草稿图片") from exc

    directory = draft_dir(slug, question_id)
    directory.mkdir(parents=True, exist_ok=True)
    # 服务端随机生成 PNG 文件名，原始文件名绝不参与磁盘路径。
    filename = f"draft_{uuid4().hex[:16]}.png"
    target = config.assert_safe_write_path(directory / filename)
    target.write_bytes(buffer.getvalue())
    return target, draft_asset_url(slug, question_id, filename)


def _ocr_draft_text(image_path: Path, ocr_runner=None) -> str:
    """使用本地 RapidOCR 将手写草稿图转为按行有序的文本步骤。"""
    if ocr_runner is None:
        from rapidocr_onnxruntime import RapidOCR
        ocr_runner = RapidOCR()
    blocks = _ocr_blocks(ocr_runner, image_path)
    lines: list[tuple[float, str]] = []
    top = tolerance = 0.0
    for block in blocks:
        ys = [float(point[1]) for point in block["box"]]
        y0 = min(ys)
        text = str(block["text"]).strip()
        if not text:
            continue
        if lines and abs(y0 - top) <= tolerance:
            lines[-1] = (top, f"{lines[-1][1]} {text}")
        else:
            top, tolerance = y0, max(10.0, (max(ys) - y0) * 0.48)
            lines.append((y0, text))
    return "\n".join(text for _, text in lines).strip()


def _format_answer_text(answer: QuizAnswer) -> str:
    """将题卡参考答案规范化为可读文本。"""
    if isinstance(answer, list):
        return "、".join(str(item) for item in answer)
    if isinstance(answer, bool):
        return "正确" if answer else "错误"
    return str(answer).strip()


def _norm_math(text: str) -> str:
    """归一化全半角、数学运算符与大小写，方便容错匹配草稿关键词。"""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    for src, dst in (("−", "-"), ("–", "-"), ("—", "-"), ("×", "*"), ("·", "*"), ("÷", "/"), ("＝", "=")):
        normalized = normalized.replace(src, dst)
    return re.sub(r"\s+", "", normalized)


def _extract_points(reference_answer: str, explanation: str) -> list[str]:
    """把参考答案与解析拆分为有序得分要点列表。"""
    points: list[str] = []
    seen: set[str] = set()
    for raw in (reference_answer, explanation):
        for piece in _POINT_SPLIT.split(raw or ""):
            item = piece.strip(" ：:、，,")
            if len(item) >= 2:
                key = _norm_math(item)
                if key and key not in seen:
                    seen.add(key)
                    points.append(item)
            if len(points) >= 8:
                return points
    if not points and reference_answer.strip():
        points.append(reference_answer.strip())
    return points


def _extract_keywords(reference_answer: str, explanation: str, question_type: str) -> list[str]:
    """从参考答案与解析中抽取关键数值、公式片段与学科术语。"""
    keywords: list[str] = []
    seen: set[str] = set()

    def push(token: str) -> None:
        cleaned = token.strip(" ,，.。;；:：()（）[]【】")
        if not cleaned or cleaned in _STOPWORDS:
            return
        norm = _norm_math(cleaned)
        if not norm or norm in seen:
            return
        seen.add(norm)
        keywords.append(cleaned)

    # 客观题优先保留参考选项字母或判断结论。
    if question_type in ("single", "multi", "judge") and reference_answer.strip():
        for part in re.split(r"[\s,，、;；]+", reference_answer.strip()):
            if part:
                push(part)

    source = f"{reference_answer}\n{explanation}"
    for token in _MATH_TOKEN.findall(source):
        if len(token) >= 2 or token.isdigit():
            push(token)
        if len(keywords) >= 16:
            return keywords

    for phrase in _ZH_TOKEN.findall(source):
        # 将过长中文短语适当切分，避免整句作为不可命中的单关键词。
        if len(phrase) <= 5:
            push(phrase)
        else:
            for size in (4, 3, 2):
                for idx in range(0, len(phrase) - size + 1, size):
                    sub = phrase[idx:idx + size]
                    if sub not in _STOPWORDS:
                        push(sub)
                    if len(keywords) >= 16:
                        return keywords
        if len(keywords) >= 16:
            return keywords
    return keywords[:16]


def _score_to_rating(ratio: float) -> int:
    """将得分率映射为 1~4 级 FSRS 掌握度建议。"""
    if ratio >= 0.85:
        return 4
    if ratio >= 0.65:
        return 3
    if ratio >= 0.35:
        return 2
    return 1


def _offline_evaluate(
    question: QuizQuestionItem,
    draft_text: str,
    max_score: float,
) -> tuple[str, list[str], list[str], list[str], float, float, int, list[str], str]:
    """纯本地离线关键词覆盖分析与分步核对提示，零 API Key 稳定可用。"""
    reference_answer = _format_answer_text(question.answer)
    points = _extract_points(reference_answer, question.explanation)
    keywords = _extract_keywords(reference_answer, question.explanation, question.question_type)
    norm_draft = _norm_math(draft_text)

    matched = [kw for kw in keywords if _norm_math(kw) in norm_draft] if norm_draft else []
    missing = [kw for kw in keywords if kw not in matched]
    coverage = round(len(matched) / len(keywords), 4) if keywords else (1.0 if norm_draft else 0.0)

    step_feedback: list[str] = []
    if not norm_draft:
        step_feedback.append("未检测到有效手写草稿文字：可补充关键步骤后重试，或直接对照参考答案人工自评。")
    else:
        for idx, point in enumerate(points, start=1):
            point_kws = _extract_keywords(point, "", question.question_type)
            if not point_kws:
                hit = _norm_math(point)[:6] in norm_draft
                step_feedback.append(f"步骤 {idx}｜{'已覆盖' if hit else '待核对'}：{point}")
                continue
            hit_kws = [kw for kw in point_kws if _norm_math(kw) in norm_draft]
            miss_kws = [kw for kw in point_kws if kw not in hit_kws]
            if len(hit_kws) == len(point_kws):
                step_feedback.append(f"步骤 {idx}｜已覆盖：{point}")
            elif hit_kws:
                step_feedback.append(
                    f"步骤 {idx}｜部分覆盖（命中 {'、'.join(hit_kws[:3])}，待核对 {'、'.join(miss_kws[:3])}）：{point}"
                )
            else:
                step_feedback.append(f"步骤 {idx}｜未检出关键项（建议核对是否漏步）：{point}")

    suggested_score = round(max_score * coverage, 1) if norm_draft else 0.0
    recommended_rating = _score_to_rating(coverage if norm_draft else 0.0)
    if not norm_draft:
        summary = "离线草稿未识别到可读步骤，建议手动补充 OCR 文本或复制离线批改 Prompt 交外部 AI 核对，并直接自评打分。"
    elif coverage >= 0.75:
        summary = f"离线核对：草稿覆盖 {round(coverage * 100)}% 参考要点关键词，主要结论较完整，建议对照推导细节复核后打分。"
    elif coverage >= 0.35:
        summary = f"离线核对：草稿覆盖 {round(coverage * 100)}% 参考要点关键词，存在待核对/可能漏步环节，建议对照缺失要点补齐并按需回流错题本。"
    else:
        summary = f"离线核对：草稿仅命中 {round(coverage * 100)}% 参考关键词（手写公式识别可能存在误差），建议逐项核对标准答案并回流错题本。"
    return (
        reference_answer,
        points,
        matched,
        missing[:12],
        coverage,
        suggested_score,
        recommended_rating,
        step_feedback,
        summary,
    )


def _build_offline_prompt(
    course_name: str,
    question: QuizQuestionItem,
    reference_answer: str,
    draft_text: str,
    max_score: float,
) -> str:
    """构造可一键复制给任意外部 AI 的结构化手写草稿批改 Prompt。"""
    options_block = ""
    if question.options:
        options_block = "\n选项：\n" + "\n".join(f"- {opt.key}. {opt.text}" for opt in question.options)
    return (
        f"你是一名严谨的大学课程助教，请为《{course_name}》的一道题按步骤批改学生的手写草稿并给出建议得分（满分 {max_score:g} 分）。\n\n"
        f"【题目类型】{question.question_type}\n"
        f"【题干】\n{question.stem}{options_block}\n\n"
        f"【参考答案】\n{reference_answer}\n\n"
        f"【标准解析】\n{question.explanation or '（无额外解析，请按标准参考答案拆解得分点）'}\n\n"
        f"【学生手写草稿 OCR 识别文本】\n{draft_text or '（OCR 未提取到文字，请结合学生补充步骤核对）'}\n\n"
        "【批改要求】\n"
        "1. 注意 OCR 识别手写公式可能出现个别符号偏差，请优先依据解题思路与核心推导步骤给分；\n"
        "2. 逐条列出得分点命中情况、明确指出错因或漏步；\n"
        f"3. 给出最终建议得分（0 ~ {max_score:g}）以及复习掌握度建议（1=重来 Again / 2=困难 Hard / 3=良好 Good / 4=简单 Easy）。"
    )


def _parse_byom_response(raw_content: str, max_score: float) -> dict | None:
    """容错解析 BYOM 模型返回的 JSON 或纯文本分步点评。"""
    text = raw_content.strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S | re.I)
    candidate = fenced.group(1) if fenced else text
    if not candidate.startswith("{"):
        brace = re.search(r"\{.*\}", candidate, re.S)
        if brace:
            candidate = brace.group(0)
    try:
        parsed = json.loads(candidate)
    except ValueError:
        parsed = None

    if isinstance(parsed, dict):
        raw_score = parsed.get("suggested_score", parsed.get("score"))
        try:
            score = round(max(0.0, min(max_score, float(raw_score))), 1)
        except (TypeError, ValueError):
            score = None
        raw_rating = parsed.get("recommended_rating", parsed.get("rating"))
        try:
            rating = int(raw_rating)
            if rating not in (1, 2, 3, 4):
                rating = None
        except (TypeError, ValueError):
            rating = None
        steps_raw = parsed.get("step_feedback", parsed.get("steps", []))
        steps = [str(item).strip() for item in steps_raw if str(item).strip()] if isinstance(steps_raw, list) else []
        summary = str(parsed.get("summary_comment", parsed.get("summary", ""))).strip()
        return {"score": score, "rating": rating, "steps": steps, "summary": summary}

    # 非 JSON 响应也保留模型原文分步点评，避免无谓退回离线。
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return {"score": None, "rating": None, "steps": lines[:8], "summary": lines[0] if lines else ""}


def _try_byom_grade(
    course_name: str,
    question: QuizQuestionItem,
    reference_answer: str,
    draft_text: str,
    max_score: float,
) -> tuple[bool, dict | None, str]:
    """若已配置 BYOM 则请求模型给出分步点评，否则返回离线降级原因。"""
    system_prompt = (
        "你是严谨的大学课程助教。请严格输出一个 JSON 对象，不要包含额外解释，"
        "字段为：suggested_score (数字)、recommended_rating (1到4整数)、"
        "step_feedback (字符串数组，每条为一步具体点评)、summary_comment (一句话总评)。"
    )
    user_prompt = _build_offline_prompt(course_name, question, reference_answer, draft_text, max_score)
    response = byom_client.call_optional_llm(user_prompt, system_prompt)
    if not response.get("ok") or not response.get("used_llm"):
        return False, None, str(response.get("message") or "当前处于离线模式，已切换为本地 OCR 与要点核对。")
    parsed = _parse_byom_response(str(response.get("content", "")), max_score)
    if not parsed:
        return False, None, "模型返回内容无法解析，已自动降级为本地 OCR 要点核对。"
    return True, parsed, ""


def grade_handwritten_draft(
    conn: sqlite3.Connection,
    slug: str,
    question_id: int,
    *,
    image_data: bytes | None = None,
    draft_text: str = "",
    existing_image_url: str = "",
    max_score: float = 10.0,
    self_score: float | None = None,
    self_rating: int | None = None,
    add_to_wrongbook: bool = False,
    record_attempt: bool = False,
    skip_llm: bool = False,
    ocr_runner=None,
) -> QuizDraftGradeResult:
    """执行手写草稿落盘、本地 RapidOCR、BYOM/离线估分及可选的错题本 FSRS 回流。"""
    if not 1.0 <= max_score <= 100.0:
        raise ValueError("满分分值须介于 1 与 100 之间")
    if self_score is not None and not (0.0 <= self_score <= max_score):
        raise ValueError(f"人工自评分数须介于 0 与 {max_score:g} 之间")
    if self_rating is not None and self_rating not in (1, 2, 3, 4):
        raise ValueError("掌握度自评评级须为 1 至 4 的整数")

    course_row = conn.execute("SELECT name FROM courses WHERE slug=?", (slug,)).fetchone()
    if course_row is None:
        raise KeyError("课程不存在")
    course_name = str(course_row["name"])

    row = conn.execute(quiz_service._QUESTIONS + " WHERE q.course_slug=? AND q.id=?", (slug, question_id)).fetchone()
    if row is None:
        raise KeyError("本课程中没有该题")
    question = quiz_service._item(row)

    validated_existing_url = _validate_existing_draft_url(slug, question_id, existing_image_url)
    manual_text = draft_text.strip()
    if image_data is None and not manual_text and not validated_existing_url:
        raise ValueError("请上传或粘贴手写草稿图片，或填写作答步骤文本")

    saved_path: Path | None = None
    image_url = validated_existing_url
    ocr_text = manual_text
    if image_data is not None:
        saved_path, image_url = _save_draft_image(slug, question_id, image_data)
        try:
            extracted = _ocr_draft_text(saved_path, ocr_runner=ocr_runner)
        except Exception:
            saved_path.unlink(missing_ok=True)
            raise
        if extracted and manual_text and manual_text != extracted:
            ocr_text = f"{extracted}\n{manual_text}"
        else:
            ocr_text = extracted or manual_text

    (
        reference_answer,
        reference_points,
        matched_keywords,
        missing_keywords,
        keyword_coverage,
        suggested_score,
        recommended_rating,
        step_feedback,
        summary_comment,
    ) = _offline_evaluate(question, ocr_text, max_score)

    offline_prompt = _build_offline_prompt(course_name, question, reference_answer, ocr_text, max_score)
    grading_mode = "offline_fallback"
    used_llm = False
    fallback_reason = ""

    if skip_llm:
        fallback_reason = "已按人工自评提交作答记录。"
    elif ocr_text.strip():
        ok, parsed, reason = _try_byom_grade(course_name, question, reference_answer, ocr_text, max_score)
        if ok and parsed is not None:
            grading_mode = "byom_llm"
            used_llm = True
            if parsed["score"] is not None:
                suggested_score = parsed["score"]
            if parsed["rating"] is not None:
                recommended_rating = parsed["rating"]
            elif parsed["score"] is not None:
                recommended_rating = _score_to_rating(parsed["score"] / max_score)
            if parsed["steps"]:
                step_feedback = parsed["steps"]
            if parsed["summary"]:
                summary_comment = parsed["summary"]
        else:
            fallback_reason = reason
    else:
        fallback_reason = "未从草稿中识别到文本，已跳过远程模型调用，可补充文字或直接自评。"

    should_record = bool(add_to_wrongbook or record_attempt or self_rating is not None or self_score is not None)
    attempt_recorded = False
    added_to_wrongbook = False
    applied_rating: int | None = None
    next_interval_days: float | None = None
    updated_fsrs = None

    if should_record:
        effective_score = self_score if self_score is not None else suggested_score
        if self_rating is not None:
            applied_rating = self_rating
        elif add_to_wrongbook:
            applied_rating = 1
        else:
            applied_rating = _score_to_rating(effective_score / max_score)

        is_correct = False if (add_to_wrongbook and self_rating is None) else (applied_rating > 1)
        now = datetime.now(UTC)

        with conn:
            quiz_service._write_lock(conn)
            fresh_row = conn.execute(
                quiz_service._QUESTIONS + " WHERE q.course_slug=? AND q.id=?",
                (slug, question_id),
            ).fetchone()
            if fresh_row is None:
                raise KeyError("本课程中没有该题")
            fresh_question = quiz_service._item(fresh_row)
            previous = conn.execute(
                "SELECT is_correct, rating FROM quiz_attempts WHERE question_id=? ORDER BY id DESC LIMIT 1",
                (question_id,),
            ).fetchone()
            previous_correct = bool(previous and previous["is_correct"] and previous["rating"] != 1)
            state, interval = quiz_service._schedule(fresh_question.fsrs, applied_rating, previous_correct, now)
            if add_to_wrongbook:
                state = state.model_copy(update={
                    "in_wrongbook": True,
                    "state": "relearning" if applied_rating == 1 else state.state,
                })
            attempt_payload = {
                "draft_text": ocr_text,
                "draft_image_url": image_url,
                "grading_mode": grading_mode,
                "score": effective_score,
                "max_score": max_score,
            }
            conn.execute(
                """INSERT INTO quiz_attempts(question_id, answer_json, is_correct, rating, attempted_at)
                   VALUES(?,?,?,?,?)""",
                (question_id, json.dumps(attempt_payload, ensure_ascii=False), is_correct, applied_rating, state.last_reviewed_at),
            )
            conn.execute(
                """UPDATE fsrs_states
                   SET stability=:stability, difficulty=:difficulty, reps=:reps, lapses=:lapses,
                       due_at=:due_at, in_wrongbook=:in_wrongbook, state=:state, last_reviewed_at=:last_reviewed_at
                   WHERE question_id=:question_id""",
                {**state.model_dump(), "question_id": question_id},
            )
            attempt_recorded = True
            added_to_wrongbook = bool(state.in_wrongbook)
            next_interval_days = interval
            updated_fsrs = state

    return QuizDraftGradeResult(
        question_id=question_id,
        grading_mode=grading_mode,
        used_llm=used_llm,
        fallback_reason=fallback_reason,
        draft_image_url=image_url,
        ocr_text=ocr_text,
        reference_answer=reference_answer,
        reference_points=reference_points,
        matched_keywords=matched_keywords,
        missing_keywords=missing_keywords,
        keyword_coverage=keyword_coverage,
        suggested_score=suggested_score,
        max_score=max_score,
        self_score=self_score,
        recommended_rating=recommended_rating,
        step_feedback=step_feedback,
        summary_comment=summary_comment,
        offline_grading_prompt=offline_prompt,
        attempt_recorded=attempt_recorded,
        added_to_wrongbook=added_to_wrongbook,
        rating=applied_rating,
        next_interval_days=next_interval_days,
        fsrs=updated_fsrs,
    )

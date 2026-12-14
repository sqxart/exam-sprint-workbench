"""试卷路径、文件存储、基础查询及题库关联。"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import zipfile
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from uuid import uuid4

import cv2

from ... import config
from ...models.schemas import (
    PastExamPageItem, PastExamPaperDetail, PastExamPaperSummary, PastExamQuestionItem,
    PastExamQuestionUpdate, QuizQuestionCreateRequest,
)
from .. import quiz_service


MAX_UPLOAD_BYTES = 120 * 1024**2
MAX_UNPACKED_BYTES = 120 * 1024**2


def safe_path(path: Path) -> Path:
    """检查数据根和只读源边界，防止目录链接将资产写到另一份试卷。"""
    absolute = Path(path).absolute()
    resolved = config.assert_safe_write_path(absolute)
    if resolved != absolute:
        raise PermissionError("试卷路径含有重定向或父目录")
    return resolved


def relative_path(path: Path) -> str:
    """将本机资产位置转换为数据目录内可迁移的相对路径。"""
    return safe_path(path).relative_to(config.get_data_dir()).as_posix()


def stored_path(value: str) -> Path:
    """将数据库记录的相对位置解析为经过边界检查的本机路径。"""
    name = PureWindowsPath(value)
    if not value or name.anchor or ".." in name.parts:
        raise PermissionError("试卷资产路径无效")
    return safe_path(config.get_data_dir() / value)


def paper_dir(slug: str, paper_id: int) -> Path:
    """由课程标识与正整数卷号构造独立的试卷目录。"""
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug) or paper_id < 1:
        raise ValueError("课程或试卷编号无效")
    return safe_path(config.get_data_dir() / "courses" / slug / "past_exams" / f"paper_{paper_id}")


def export_url(path: str | Path) -> str:
    """生成往年卷 PDF 的下载地址，尚未导出的轨道返回空串。"""
    return f"/api/past-exams/exports/{Path(path).name}" if path else ""


def _asset_url(slug: str, paper_id: int, kind: str, path: str) -> str:
    """将页图或配图映射到所属试卷的图片接口。"""
    return f"/api/past-exams/assets/{slug}/{paper_id}/{kind}/{Path(path).name}" if path else ""


def require_course(conn: sqlite3.Connection, slug: str) -> sqlite3.Row:
    """查询课程记录，未建档的课程统一由 API 返回缺失错误。"""
    row = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if row is None:
        raise KeyError("课程不存在")
    return row


_PAPERS = """SELECT p.*, (SELECT COUNT(*) FROM past_exam_questions q WHERE q.paper_id=p.id) AS question_count
             FROM past_exam_papers p WHERE p.course_slug=?"""


def require_paper(conn: sqlite3.Connection, slug: str, paper_id: int) -> sqlite3.Row:
    """同时验证卷号与课程归属，避免跨课读取或改动。"""
    row = conn.execute(_PAPERS + " AND p.id=?", (slug, paper_id)).fetchone()
    if row is None:
        raise KeyError("课程内没有该试卷")
    return row


def _paper_summary(row: sqlite3.Row) -> PastExamPaperSummary:
    """整理试卷元数据，并为已生成的 PDF 填入下载入口。"""
    values = dict(row)
    for track in ("track1", "track2_clean", "track2_solution"):
        key = f"{track}_pdf_path"
        stored = row[key]
        values[key] = str(stored_path(stored)) if stored else ""
        values[f"{track}_pdf_url"] = export_url(stored)
    return PastExamPaperSummary(**values, question_types=json.loads(row["question_types_json"]))


def list_papers(conn: sqlite3.Connection, slug: str) -> list[PastExamPaperSummary]:
    """列出本课全部试卷，最近建档的试卷排在前面。"""
    require_course(conn, slug)
    return [_paper_summary(row) for row in conn.execute(_PAPERS + " ORDER BY p.id DESC", (slug,))]


def _page_item(slug: str, row: sqlite3.Row) -> PastExamPageItem:
    """从一条页面记录恢复坐标、处理选项、文本块与预览地址。"""
    values = dict(row)
    blocks = json.loads(row["ocr_blocks_json"])
    if not row["native_text"].strip() and not blocks:
        # 重算扫描图后旧文字仅用于下次切题时识别人工校订。
        values["ocr_text"] = ""
    return PastExamPageItem(
        **values, corners=json.loads(row["corners_json"]), options=json.loads(row["options_json"]),
        ocr_blocks=blocks,
        original_image_url=_asset_url(slug, row["paper_id"], "raw", row["original_image_path"]),
        cleaned_image_url=_asset_url(slug, row["paper_id"], "cleaned", row["cleaned_image_path"]),
    )


def get_page(conn: sqlite3.Connection, slug: str, paper_id: int, page_num: int) -> PastExamPageItem:
    """读取指定课程、卷号及页码的图文记录。"""
    require_paper(conn, slug, paper_id)
    row = conn.execute("SELECT * FROM past_exam_pages WHERE paper_id=? AND page_num=?",
                       (paper_id, page_num)).fetchone()
    if row is None:
        raise KeyError("页码不存在")
    return _page_item(slug, row)


def _question_item(row: sqlite3.Row) -> PastExamQuestionItem:
    """恢复选项和配图，并提供前端可直接展示的图片地址。"""
    paths = json.loads(row["figure_paths_json"])
    return PastExamQuestionItem(
        **row, options=json.loads(row["options_json"]), figure_paths=paths,
        figure_urls=[
            _asset_url(
                row["course_slug"], row["paper_id"],
                "splits" if Path(path).parent.name == "splits" else "figures", path,
            )
            for path in paths
        ],
    )


def list_questions(conn: sqlite3.Connection, slug: str, paper_id: int) -> list[PastExamQuestionItem]:
    """按原卷题序返回题面、章节和已关联的题卡。"""
    require_paper(conn, slug, paper_id)
    rows = conn.execute("""SELECT * FROM past_exam_questions WHERE course_slug=? AND paper_id=?
                           ORDER BY order_index, id""", (slug, paper_id))
    return [_question_item(row) for row in rows]


def get_paper_detail(conn: sqlite3.Connection, slug: str, paper_id: int) -> PastExamPaperDetail:
    """汇总一份试卷的页图、元数据和题目，供客户端恢复工作。"""
    if not conn.in_transaction:
        with conn:
            conn.execute("BEGIN")
            return get_paper_detail(conn, slug, paper_id)
    summary = _paper_summary(require_paper(conn, slug, paper_id))
    rows = conn.execute("SELECT * FROM past_exam_pages WHERE paper_id=? ORDER BY page_num", (paper_id,))
    return PastExamPaperDetail(**summary.model_dump(), pages=[_page_item(slug, row) for row in rows],
                               questions=list_questions(conn, slug, paper_id))


def update_question(conn: sqlite3.Connection, slug: str, paper_id: int, question_id: int,
                    request: PastExamQuestionUpdate) -> PastExamQuestionItem:
    """校订原卷试题，校验章节归属并标记双卷需要重新排印。"""
    changes = request.model_dump(exclude_unset=True)
    selector = " WHERE id=? AND course_slug=? AND paper_id=?"
    identity = (question_id, slug, paper_id)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM past_exam_questions" + selector, identity).fetchone()
        if row is None:
            raise KeyError("试卷中没有该题")
        if ("question_type" not in changes and row["question_type"] == "single"
                and _multi_answer(changes.get("answer_text", ""))):
            changes["question_type"] = "multi"
        if "chapter_id" in changes:
            label = ""
            if changes["chapter_id"] is not None:
                chapter = conn.execute("SELECT title FROM chapters WHERE course_slug=? AND id=?",
                                       (slug, changes["chapter_id"])).fetchone()
                if chapter is None:
                    raise KeyError("课程中没有该章节")
                label = chapter["title"]
            changes["chapter_label"] = label
        changes = {field: value for field, value in changes.items() if row[field] != value}
        if changes:
            assignments = ", ".join(f"{field}=?" for field in changes)
            conn.execute("UPDATE past_exam_questions SET " + assignments + selector, (*changes.values(), *identity))
            types = conn.execute("""SELECT question_type FROM past_exam_questions WHERE paper_id=?
                                    GROUP BY question_type ORDER BY MIN(order_index)""", (paper_id,))
            conn.execute("""UPDATE past_exam_papers SET question_types_json=?, track2_clean_pdf_path='',
                         track2_solution_pdf_path='', updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                         (json.dumps([r[0] for r in types]), paper_id))
            row = conn.execute("SELECT * FROM past_exam_questions" + selector, identity).fetchone()
            if row["sent_to_quiz_id"] is not None:
                card = _quiz_card(_question_item(row))
                conn.execute("""UPDATE quiz_questions SET stem=?,answer_json=?,explanation=?,question_type=?,chapter_id=?
                                WHERE id=? AND course_slug=?""",
                             (card.stem, json.dumps(card.answer, ensure_ascii=False), card.explanation,
                              card.question_type, card.chapter_id, row["sent_to_quiz_id"], slug))
        return _question_item(row)


_KIND_LABEL = {"multi": "多项选择题", "single": "选择题", "judge": "判断题", "fill": "填空题",
               "calc": "计算题", "proof": "证明题", "short_answer": "简答题"}


def _multi_answer(answer: str) -> bool:
    """只接受由多个不同选项字母构成的标准答案。"""
    keys = re.sub(r"[\s,，、;；]+", "", answer).upper()
    return bool(re.fullmatch("[A-H]{2,8}", keys)) and len(set(keys)) > 1


@contextmanager
def _publish_exam_files(staged):
    """替换已完成的文件；业务事务失败时恢复原版本，读者始终读取完整文件。"""
    backups, installed = {}, []
    try:
        for final, temporary in staged.items():
            if final.exists():
                backup = safe_path(final.parent / f".{uuid4().hex}.bak")
                backups[final] = backup
                shutil.copyfile(final, backup)
            os.replace(temporary, safe_path(final))
            installed.append(final)
        yield
    except Exception:
        for final in reversed(installed):
            if final in backups:
                os.replace(backups[final], safe_path(final))
            else:
                safe_path(final).unlink(missing_ok=True)
        raise
    finally:
        for path in backups.values():
            safe_path(path).unlink(missing_ok=True)


def _quiz_card(q: PastExamQuestionItem) -> QuizQuestionCreateRequest:
    """送题和原位校订采用相同的题型、答案与考点映射。"""
    kind = {"fill": "blank", "short_answer": "short", "proof": "short"}.get(q.question_type, q.question_type)
    if not q.answer_text and kind in ("single", "multi", "judge", "blank"):
        kind = "short"
    return QuizQuestionCreateRequest(question_type=kind, stem=q.stem, options=q.options,
        answer=q.answer_text or "原卷未附参考答案", explanation=q.analysis_text, chapter_id=q.chapter_id,
        section_label=q.section_title or _KIND_LABEL[q.question_type])


def send_questions_to_quiz(conn, slug: str, paper_id: int, question_ids: list[int] | None = None,
                           to_wrongbook: bool = False) -> dict:
    """将所选题面及对应排期一起保存，重复送入时也可把旧题加入错题本。"""
    with conn:
        quiz_service._write_lock(conn)
        paper = require_paper(conn, slug, paper_id)
        questions = list_questions(conn, slug, paper_id)
        if question_ids is not None:
            wanted = set(question_ids)
            questions = [q for q in questions if q.id in wanted]
            if len(questions) != len(wanted):
                raise KeyError("所选试题不属于本卷")
        added = skipped = 0
        for q in questions:
            quiz_id = q.sent_to_quiz_id
            if quiz_id is None:
                request = _quiz_card(q)
                quiz_id = quiz_service._insert_question(
                    conn, slug, request, origin="past_exam", source=paper["title"],
                    qid=f"past-exam-{paper_id}-{q.id}", figure_urls=q.figure_urls,
                )
                conn.execute("UPDATE past_exam_questions SET sent_to_quiz_id=? WHERE id=?", (quiz_id, q.id))
                added += 1
            else:
                skipped += 1
            if to_wrongbook:
                conn.execute("UPDATE fsrs_states SET in_wrongbook=1 WHERE question_id=?", (quiz_id,))
    return {"added_count": added, "skipped_count": skipped}


def _limited_uploads(files):
    """在打开图片或 Word 正文前，核算本次上传和所有归档成员的展开总量。"""
    received = unpacked = 0
    for name, data in files:
        received += len(data)
        if received > MAX_UPLOAD_BYTES:
            raise ValueError("试卷上传总量超过上限")
        if Path(name).suffix.lower() in (".zip", ".docx"):
            try:
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    unpacked += sum(item.file_size for item in archive.infolist())
            except zipfile.BadZipFile as exc:
                raise ValueError("试卷压缩文件损坏") from exc
            if unpacked > MAX_UNPACKED_BYTES:
                raise ValueError("试卷解压总量超过上限")
        yield name, data


def _png_bytes(image):
    """内存编码无损 PNG，避免 OpenCV 对本地路径编码的依赖。"""
    ok, encoded = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 3])
    if not ok:
        raise RuntimeError("试卷图像编码失败")
    return encoded.tobytes()


def _write_page_image(directory, page_num, image, created):
    """保存独立的页图版本，登记本次事务创建的文件以支持失败清理。"""
    directory = safe_path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = safe_path(directory / f"p{page_num}_{uuid4().hex}.png")
    data = _png_bytes(image)
    with path.open("xb") as output:
        created.append(path)
        output.write(data)
    return relative_path(path)


def _remove_created(files):
    """清理未提交的本次产物，逐个检查路径写入边界。"""
    for path in files:
        safe_path(path).unlink(missing_ok=True)

"""水课隐性考核红线与 DDL 雷达、多课全局时间轴及 RFC 5545 (.ics) 导出服务。"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path, PureWindowsPath
from typing import Any
from uuid import uuid4

from .. import config
from ..database import ensure_course_mutable
from .ingestion import extract_text_from_file, redact_credentials

_CST = timezone(timedelta(hours=8))

_REDLINE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("attendance", re.compile(r"点名|考勤|签到|出勤|迟到|旷课|缺勤")),
    ("format_limit", re.compile(r"字数|不少于|不超过|页数|模板|格式|排版|查重|重复率|AIGC|知网|维普|PaperPass|封面")),
    ("deadline_rule", re.compile(r"截止|逾期|补交|迟交|扣分|扣减")),
    ("assessment", re.compile(r"平时成绩|平时分|期末比例|占比|权重|考核|开卷|闭卷|课程论文|大作业|小论文|读书报告|汇报|答辩|实验报告|小组")),
)
_SENTENCE_SPLIT = re.compile(r"[\r\n]+|(?<=[。！？；;!?])\s*")
_DIRECTIVE_RULES = (
    ("plagiarism_rule", "查重要求", re.compile(r"查重|重复率|知网|维普|万方|PaperPass|AIGC|AI率|降重|引用率", re.I)),
    ("two_step_submit", "提交规程", re.compile(r"两步|先提交|再上传|互评|既要.*又要|纸质.*电子|手写.*拍照|命名格式|压缩包")),
    ("exam_shift", "考试调整", re.compile(r"不考|改考|今年.*变化|题型.*(?:变|改|调整)|取消.*题|新增.*题|分值.*调整|往年.*不同")),
    ("next_class_check", "下次课检查", re.compile(r"下节课|下周.*(?:抽查|提问|检查|默写|上台|展示)|随机点名|随堂.*(?:测验|小测)")),
)
_DIRECTIVE_TIMESTAMP = re.compile(
    r"==\s*\[\d+\]\s*(?:起点\s*)?(\d{1,2}:\d{2}(?::\d{2})?)\s*==|\[(\d{1,2}:\d{2}(?::\d{2})?)\]"
)
_DIRECTIVE_SENTENCE = re.compile(r"(?<=[。！？!?])(?=[^。！？!?])\s*|(?<=\.)\s+")

_EXPLICIT_YMD_KW = re.compile(
    r"(?:结束时间|截止时间|截止日期|提交时间|考试时间|答辩时间|deadline|due)\s*[:：]?\s*"
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?",
    re.I,
)
_EXPLICIT_YMD_ANY = re.compile(
    r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})日?(?:[T\s]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?"
)
_RELATIVE_APPROX = re.compile(
    r"(还有\s*\d+\s*(?:个?小时|天|分钟).*?(?:结束|截止)|下周[一二三四五六日天](?:\s*\d{1,2}[:：]\d{2})?)"
)
_MONTH_DAY_ZH = re.compile(
    r"(?<!\d)(\d{1,2})月(\d{1,2})日?(?:\s*(\d{1,2}:\d{2}))?(?:\s*(?:前|截止|交|提交|汇报|答辩))?"
)
_MONTH_DAY_SEP = re.compile(
    r"(?<!\d)(\d{1,2})[/-](\d{1,2})(?:\s*(\d{1,2}:\d{2}))?\s*(?:前|截止|交|提交|汇报|答辩)"
)
_DDL_NOTICE_HINT = re.compile(r"作业|报告|论文|实验|汇报|截止|结束时间|提交|答辩|考试|测验")


def _require_course(conn: sqlite3.Connection, slug: str) -> sqlite3.Row:
    """确认课程存在并返回行记录。"""
    row = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if row is None:
        raise KeyError("课程不存在")
    return row


def _normalize_iso_datetime(
    year: int, month: int, day: int, hour: str | None, minute: str | None, second: str | None,
) -> str:
    """校验并格式化含明确年份的日期或日期时间为 ISO-8601 字符串。"""
    try:
        if hour is not None and minute is not None:
            dt = datetime(year, month, day, int(hour), int(minute), int(second or 0), tzinfo=_CST)
            return dt.isoformat()
        dt = datetime(year, month, day)
        return dt.strftime("%Y-%m-%d")
    except ValueError:
        return ""


def extract_deadline_info(text: str) -> tuple[str, str, bool]:
    """从文本抽取截止时间；仅接受显式 4 位年份，无年份或相对时间只留 approx_label。"""
    if not text or not text.strip():
        return "", "", False

    for pattern in (_EXPLICIT_YMD_KW, _EXPLICIT_YMD_ANY):
        match = pattern.search(text)
        if match:
            year, month, day = int(match[1]), int(match[2]), int(match[3])
            iso = _normalize_iso_datetime(year, month, day, match[4], match[5], match[6])
            if iso:
                return iso, "", False

    rel = _RELATIVE_APPROX.search(text)
    if rel:
        return "", rel.group(1).strip(), False

    # 无年份月日（如 12月20日前、12/20 截止）严禁猜测年份，仅保留近似标签。
    for pattern in (_MONTH_DAY_ZH, _MONTH_DAY_SEP):
        md = pattern.search(text)
        if md:
            month, day = int(md[1]), int(md[2])
            if 1 <= month <= 12 and 1 <= day <= 31:
                return "", md.group(0).strip(), False

    return "", "", False


def _extract_redlines_from_text(text: str, source_kind: str, source_ref: str) -> list[dict[str, str]]:
    """按考核/格式/考勤/截止规则从文本拆句提取红线条目。"""
    results: list[dict[str, str]] = []
    if not text or not text.strip():
        return results
    for raw_sentence in _SENTENCE_SPLIT.split(text):
        sentence = raw_sentence.strip(" \t\r\n-•*")
        if len(sentence) < 4:
            continue
        for category, pattern in _REDLINE_RULES:
            if pattern.search(sentence):
                title = sentence[:80] + ("…" if len(sentence) > 80 else "")
                results.append(
                    {
                        "category": category,
                        "title": title,
                        "detail": sentence[:300],
                        "source_kind": source_kind,
                        "source_ref": source_ref,
                    }
                )
                break
    return results


def _normalize_work_title(raw: str) -> str:
    """剥离通知前后缀以便将作业提醒与作业条目对齐去重。"""
    text = re.sub(r"^作业\s*[:：]\s*(?:《[^》]+》)?", "", raw).strip()
    return re.sub(r"\s+", "", text).lower()


def _infer_notice_kind(text: str) -> str:
    """根据通知主题判定 DDL 类别。"""
    if any(k in text for k in ("报告", "论文", "汇报", "答辩")):
        return "report"
    if any(k in text for k in ("考试", "测验")):
        return "exam"
    if "作业" in text:
        return "assignment"
    return "notice"


def _row_to_redline(row: sqlite3.Row) -> dict[str, Any]:
    """将数据库红线行转换为接口字典。"""
    data = dict(row)
    data["is_manual"] = bool(data["is_manual"])
    data["is_resolved"] = bool(data["is_resolved"])
    return data


def _row_to_deadline(row: sqlite3.Row) -> dict[str, Any]:
    """将数据库 DDL 行转换为接口字典，附带 approx 布尔标记。"""
    data = dict(row)
    data["year_inferred"] = bool(data["year_inferred"])
    data["is_manual"] = bool(data["is_manual"])
    data["is_completed"] = bool(data["is_completed"])
    data["approx"] = bool(data["approx_label"] or data["year_inferred"] or not data["deadline_at"])
    return data


def refresh_course_radar(conn: sqlite3.Connection, slug: str) -> dict[str, Any]:
    """从课程档案与收件箱资料幂等抽取红线与 DDL，保留手工项和已处理状态。"""
    course = ensure_course_mutable(conn, slug)
    redline_candidates: list[dict[str, str]] = []
    for field_name in ("grading", "exam_format", "calculator_policy"):
        val = (course[field_name] or "").strip()
        if val:
            redline_candidates.extend(_extract_redlines_from_text(val, "course_meta", field_name))

    inbox_rows = conn.execute(
        """SELECT i.item_id, i.kind, i.title, i.body_markdown, i.assignment_json, i.published_at,
                  COALESCE(k.content_text, '') AS kb_text
           FROM inbox_items i
           LEFT JOIN kb_documents k
             ON k.course_slug = i.course_slug
            AND k.ref_id = i.item_id
            AND k.is_deleted = 0
           WHERE i.course_slug = ? AND i.is_tombstoned = 0
           ORDER BY i.id""",
        (slug,),
    ).fetchall()

    for row in inbox_rows:
        if row["kind"] == "assignment":
            continue
        if row["kind"] == "material" and not re.search(
            r"大纲|考核|说明|要求|须知|规则|指南|评分|教学进度",
            row["title"] or "",
        ):
            continue
        combined = "\n".join(p for p in (row["title"], row["body_markdown"], (row["kb_text"] or "")[:4000]) if p)
        redline_candidates.extend(_extract_redlines_from_text(combined, f"inbox_{row['kind']}", row["item_id"]))

    # 按 (category, title) 去重红线并幂等刷新非手工条目。
    dedup_redlines: dict[tuple[str, str], dict[str, str]] = {}
    for item in redline_candidates:
        dedup_redlines.setdefault((item["category"], item["title"]), item)

    existing_auto_redlines = conn.execute(
        "SELECT id, category, title, is_resolved FROM course_redlines WHERE course_slug=? AND is_manual=0",
        (slug,),
    ).fetchall()
    existing_map = {(r["category"], r["title"]): r for r in existing_auto_redlines}
    for key, row in existing_map.items():
        if key not in dedup_redlines and not row["is_resolved"]:
            conn.execute("DELETE FROM course_redlines WHERE id=?", (row["id"],))
    for key, item in dedup_redlines.items():
        if key in existing_map:
            conn.execute(
                """UPDATE course_redlines
                   SET detail=?, source_kind=?, source_ref=?, updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (item["detail"], item["source_kind"], item["source_ref"], existing_map[key]["id"]),
            )
        else:
            conn.execute(
                """INSERT INTO course_redlines(
                       course_slug, category, title, detail, source_kind, source_ref, is_manual, is_resolved
                   ) VALUES (?,?,?,?,?,?,0,0)""",
                (slug, item["category"], item["title"], item["detail"], item["source_kind"], item["source_ref"]),
            )

    # 抽取 DDL：先收作业、再对齐通知里的精确截止时间，最后补齐考试与独立通知 DDL。
    deadline_candidates: dict[str, dict[str, Any]] = {}
    exam_date = (course["exam_date"] or "").strip()
    if re.fullmatch(r"20\d{2}-\d{2}-\d{2}(?:[T\s].*)?", exam_date):
        exam_id = f"exam:{slug}"
        deadline_candidates[exam_id] = {
            "item_id": exam_id,
            "kind": "exam",
            "title": f"{course['name']} 期末考试",
            "deadline_at": exam_date,
            "approx_label": "",
            "year_inferred": 0,
            "source_kind": "course_meta",
            "source_ref": "exam_date",
            "notes": course["exam_format"] or "",
            "default_completed": 0,
        }

    assignment_by_norm: dict[str, str] = {}
    for row in inbox_rows:
        if row["kind"] != "assignment":
            continue
        try:
            assign = json.loads(row["assignment_json"] or "{}")
        except json.JSONDecodeError:
            assign = {}
        dl_at = (assign.get("deadline_at") or "").strip()
        approx = (assign.get("deadline_countdown_raw") or "").strip()
        year_inferred = 1 if assign.get("deadline_precision") == "year_inferred" else 0
        if not dl_at:
            extracted_at, extracted_approx, extracted_inferred = extract_deadline_info(
                f"{row['title']}\n{row['body_markdown']}"
            )
            dl_at = extracted_at
            if not approx:
                approx = extracted_approx
            year_inferred = 1 if extracted_inferred else year_inferred
        item_id = row["item_id"]
        assignment_by_norm[_normalize_work_title(row["title"])] = item_id
        status = (assign.get("status") or "").lower()
        deadline_candidates[item_id] = {
            "item_id": item_id,
            "kind": "assignment",
            "title": row["title"],
            "deadline_at": dl_at,
            "approx_label": approx,
            "year_inferred": year_inferred,
            "source_kind": "inbox_assignment",
            "source_ref": item_id,
            "notes": f"状态：{status}" if status else "",
            "default_completed": 1 if status in ("graded", "submitted") else 0,
        }

    for row in inbox_rows:
        if row["kind"] != "notice":
            continue
        title = row["title"] or ""
        body = row["body_markdown"] or ""
        combined = f"{title}\n{body}"
        if not _DDL_NOTICE_HINT.search(combined):
            continue
        dl_at, approx, year_inferred = extract_deadline_info(combined)
        if not dl_at and not approx:
            continue

        # 若通知明确对应已有作业，优先把通知中的精确截止时间合并到作业记录上。
        matched_assignment_id = None
        norm_notice_title = _normalize_work_title(title)
        if norm_notice_title in assignment_by_norm:
            matched_assignment_id = assignment_by_norm[norm_notice_title]
        else:
            work_match = re.search(r"作业名称\s*[:：]\s*([^\r\n]+)", body)
            if work_match:
                norm_work = _normalize_work_title(work_match.group(1))
                matched_assignment_id = assignment_by_norm.get(norm_work)

        if matched_assignment_id and matched_assignment_id in deadline_candidates:
            target = deadline_candidates[matched_assignment_id]
            if dl_at and not target["deadline_at"]:
                target["deadline_at"] = dl_at
                target["approx_label"] = ""
                target["year_inferred"] = 0
            elif approx and not target["deadline_at"] and not target["approx_label"]:
                target["approx_label"] = approx
            continue

        notice_id = f"notice:{row['item_id']}"
        deadline_candidates[notice_id] = {
            "item_id": notice_id,
            "kind": _infer_notice_kind(combined),
            "title": title,
            "deadline_at": dl_at,
            "approx_label": approx,
            "year_inferred": 1 if year_inferred else 0,
            "source_kind": "inbox_notice",
            "source_ref": row["item_id"],
            "notes": body.strip()[:200],
            "default_completed": 0,
        }

    existing_auto_dl = conn.execute(
        "SELECT id, item_id, is_completed, notes FROM course_deadlines WHERE course_slug=? AND is_manual=0",
        (slug,),
    ).fetchall()
    existing_dl_map = {r["item_id"]: r for r in existing_auto_dl}
    for item_id, row in existing_dl_map.items():
        if item_id not in deadline_candidates and not row["is_completed"]:
            conn.execute("DELETE FROM course_deadlines WHERE id=?", (row["id"],))
    for item_id, item in deadline_candidates.items():
        if item_id in existing_dl_map:
            prev = existing_dl_map[item_id]
            keep_completed = int(prev["is_completed"] or item["default_completed"])
            conn.execute(
                """UPDATE course_deadlines
                   SET kind=?, title=?, deadline_at=?, approx_label=?, year_inferred=?,
                       source_kind=?, source_ref=?,
                       notes=CASE WHEN notes='' THEN ? ELSE notes END,
                       is_completed=?,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (
                    item["kind"],
                    item["title"],
                    item["deadline_at"],
                    item["approx_label"],
                    item["year_inferred"],
                    item["source_kind"],
                    item["source_ref"],
                    item["notes"],
                    keep_completed,
                    prev["id"],
                ),
            )
        else:
            completed_at = datetime.now(UTC).isoformat() if item["default_completed"] else ""
            conn.execute(
                """INSERT INTO course_deadlines(
                       course_slug, item_id, kind, title, deadline_at, approx_label, year_inferred,
                       source_kind, source_ref, notes, is_manual, is_completed, completed_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?)""",
                (
                    slug,
                    item_id,
                    item["kind"],
                    item["title"],
                    item["deadline_at"],
                    item["approx_label"],
                    item["year_inferred"],
                    item["source_kind"],
                    item["source_ref"],
                    item["notes"],
                    item["default_completed"],
                    completed_at,
                ),
            )

    return get_course_radar(conn, slug)


def get_course_radar(conn: sqlite3.Connection, slug: str) -> dict[str, Any]:
    """读取课程的考核红线清单与 DDL 雷达条目。"""
    course = _require_course(conn, slug)
    redlines = conn.execute(
        "SELECT * FROM course_redlines WHERE course_slug=? ORDER BY is_resolved ASC, is_manual DESC, id ASC",
        (slug,),
    ).fetchall()
    deadlines = conn.execute(
        """SELECT * FROM course_deadlines
           WHERE course_slug=?
           ORDER BY is_completed ASC,
                    CASE WHEN deadline_at='' THEN 1 ELSE 0 END ASC,
                    deadline_at ASC,
                    id ASC""",
        (slug,),
    ).fetchall()
    redline_items = [_row_to_redline(r) for r in redlines]
    deadline_items = [_row_to_deadline(r) for r in deadlines]
    return {
        "course_slug": slug,
        "course_name": course["name"],
        "course_type": course["course_type"],
        "is_archived": bool(course["is_archived"]),
        "redlines": redline_items,
        "deadlines": deadline_items,
        "pending_deadlines": sum(1 for d in deadline_items if not d["is_completed"]),
        "unresolved_redlines": sum(1 for r in redline_items if not r["is_resolved"]),
    }


def _directive_source_file(value: str) -> str:
    """保留可定位的文件短名，兼容记录中的 Windows 路径。"""
    return redact_credentials(PureWindowsPath(value).name)


def _directive_sources(conn: sqlite3.Connection, slug: str):
    """读取课程收件箱、知识库、已登记文本和证据摘录。"""
    for row in conn.execute(
        """SELECT * FROM inbox_items WHERE course_slug=? AND is_tombstoned=0
           AND kind IN ('notice','material') ORDER BY id""", (slug,),
    ):
        source_file = row["original_name"] or row["rel_path"] or row["title"] or row["item_id"]
        yield f"inbox_{row['kind']}", source_file, "", row["body_markdown"]

    for row in conn.execute(
        """SELECT k.*, i.original_name, i.rel_path AS inbox_path
           FROM kb_documents k LEFT JOIN inbox_items i
             ON i.course_slug=k.course_slug
            AND (i.item_id=k.ref_id OR (k.kind='inbox_extracted' AND k.ref_id=i.course_slug || ':' || i.item_id))
           WHERE k.course_slug=? AND k.is_deleted=0 AND COALESCE(i.is_tombstoned,0)=0
             AND (k.kind IN ('transcript','asr','inbox_notice','inbox_material','note')
                  OR i.kind IN ('notice','material')) ORDER BY k.doc_id""", (slug,),
    ):
        source_file = row["rel_path"] or row["original_name"] or row["inbox_path"] or row["title"] or row["doc_id"]
        yield row["kind"], source_file, row["anchor"], row["content_text"]

    for row in conn.execute(
        "SELECT source_file, source_type FROM course_sources WHERE course_slug=? ORDER BY id", (slug,),
    ):
        path = Path(row["source_file"])
        if path.suffix.lower() not in (".txt", ".md"):
            continue
        paths = (path,) if path.is_absolute() else (path, *(root / path for root in config.READONLY_ROOTS))
        for candidate in paths:
            try:
                if not candidate.is_file():
                    continue
                text, _ = extract_text_from_file(candidate)
            except (OSError, UnicodeError):
                continue
            yield row["source_type"], path.name, "", text
            break

    for row in conn.execute(
        "SELECT source_type, source_file, locator, quote FROM evidence_items WHERE course_slug=? ORDER BY id", (slug,),
    ):
        yield tuple(row)


def _directive_candidates(conn: sqlite3.Connection, slug: str) -> dict:
    """按完整原句和位置提取规程，同一时间块内后续行沿用该时间戳。"""
    candidates = {}
    for kind, source_file, anchor, text in _directive_sources(conn, slug):
        short_name = _directive_source_file(source_file)
        location = redact_credentials(anchor) if anchor != "/" else ""
        if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", location):
            location = f"[{location}]"
        for number, line in enumerate(text.splitlines(), 1):
            offset = 0
            # 行内出现多个转写标记时，分别保留每段原句的锚点。
            parts = []
            for marker in _DIRECTIVE_TIMESTAMP.finditer(line):
                parts.append((location, line[offset:marker.start()]))
                location = f"[{marker[1] or marker[2]}]"
                offset = marker.end()
            parts.append((location, line[offset:]))
            for locator, part in parts:
                for sentence in _DIRECTIVE_SENTENCE.split(part):
                    quote = redact_credentials(sentence.strip())
                    for category, title, pattern in _DIRECTIVE_RULES:
                        if pattern.search(quote):
                            identity = category, short_name, locator or f"L{number}", quote
                            candidates.setdefault(identity, (title, kind))
    return candidates


def _row_to_directive(row: sqlite3.Row) -> dict[str, Any]:
    """还原课程规程卡片的布尔状态。"""
    return {**dict(row), "is_manual": bool(row["is_manual"]), "is_acknowledged": bool(row["is_acknowledged"])}


def list_course_directives(conn: sqlite3.Connection, slug: str) -> dict[str, Any]:
    """列出课程规程，未确认项优先。"""
    _require_course(conn, slug)
    rows = conn.execute(
        "SELECT * FROM course_directives WHERE course_slug=? ORDER BY is_acknowledged, is_manual DESC, id",
        (slug,),
    )
    return {"course_slug": slug, "directives": [_row_to_directive(row) for row in rows]}


def refresh_course_directives(conn: sqlite3.Connection, slug: str) -> dict[str, Any]:
    """刷新自动规程，保留手工卡和已确认的自动卡。"""
    ensure_course_mutable(conn, slug)
    candidates = _directive_candidates(conn, slug)
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    ensure_course_mutable(conn, slug)
    existing = conn.execute(
        "SELECT * FROM course_directives WHERE course_slug=? AND is_manual=0 ORDER BY id", (slug,),
    ).fetchall()
    for row in existing:
        identity = row["category"], row["source_file"], row["anchor"], row["quote"]
        candidate = candidates.pop(identity, None)
        if row["is_acknowledged"]:
            continue
        if candidate is None:
            conn.execute("DELETE FROM course_directives WHERE id=?", (row["id"],))
        elif (row["title"], row["detail"], row["source_kind"]) != (candidate[0], row["quote"], candidate[1]):
            conn.execute(
                "UPDATE course_directives SET title=?, detail=quote, source_kind=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (*candidate, row["id"]),
            )
    conn.executemany(
        """INSERT INTO course_directives(course_slug, category, title, detail, source_kind, source_file, anchor, quote)
           VALUES (?,?,?,?,?,?,?,?)""",
        ((slug, category, title, quote, kind, source, anchor, quote)
         for (category, source, anchor, quote), (title, kind) in candidates.items()),
    )
    return list_course_directives(conn, slug)


def create_manual_directive(
    conn: sqlite3.Connection, slug: str, *, category: str, title: str, detail: str = "",
    source_file: str = "", anchor: str = "", quote: str = "", is_acknowledged: bool = False,
) -> dict[str, Any]:
    """手工补录带可选引文和定位的课程规程。"""
    ensure_course_mutable(conn, slug)
    row = conn.execute(
        """INSERT INTO course_directives(
               course_slug, category, title, detail, source_file, anchor, quote, is_manual, is_acknowledged
           ) VALUES (?,?,?,?,?,?,?,1,?) RETURNING *""",
        (slug, category, redact_credentials(title.strip()), redact_credentials(detail.strip()),
         _directive_source_file(source_file.strip()), redact_credentials(anchor.strip()),
         redact_credentials(quote.strip()), is_acknowledged),
    ).fetchone()
    return _row_to_directive(row)


def update_directive(conn: sqlite3.Connection, slug: str, directive_id: int, updates: dict[str, Any]) -> dict[str, Any]:
    """更新课程规程的内容、原文定位或确认状态。"""
    ensure_course_mutable(conn, slug)
    fields = {}
    for field in ("category", "title", "detail", "source_file", "anchor", "quote", "is_acknowledged"):
        value = updates.get(field)
        if value is not None:
            if isinstance(value, str):
                value = _directive_source_file(value.strip()) if field == "source_file" else redact_credentials(value.strip())
            fields[field] = value
    if fields:
        assignments = ", ".join(f"{field}=?" for field in fields)
        row = conn.execute(
            f"UPDATE course_directives SET {assignments}, updated_at=CURRENT_TIMESTAMP WHERE course_slug=? AND id=? RETURNING *",
            (*fields.values(), slug, directive_id),
        ).fetchone()
    else:
        row = conn.execute("SELECT * FROM course_directives WHERE course_slug=? AND id=?", (slug, directive_id)).fetchone()
    if row is None:
        raise KeyError("课程规程不存在")
    return _row_to_directive(row)


def delete_directive(conn: sqlite3.Connection, slug: str, directive_id: int) -> None:
    """删除指定课程的规程。"""
    ensure_course_mutable(conn, slug)
    result = conn.execute("DELETE FROM course_directives WHERE course_slug=? AND id=?", (slug, directive_id))
    if result.rowcount == 0:
        raise KeyError("课程规程不存在")


def create_manual_redline(
    conn: sqlite3.Connection, slug: str, *, category: str, title: str, detail: str = "",
) -> dict[str, Any]:
    """手工补充一条课程考核红线。"""
    ensure_course_mutable(conn, slug)
    row = conn.execute(
        """INSERT INTO course_redlines(
               course_slug, category, title, detail, source_kind, source_ref, is_manual, is_resolved
           ) VALUES (?,?,?,?, 'manual', '', 1, 0) RETURNING *""",
        (slug, category, title.strip(), detail.strip()),
    ).fetchone()
    return _row_to_redline(row)


def update_redline(
    conn: sqlite3.Connection, slug: str, redline_id: int, updates: dict[str, Any],
) -> dict[str, Any]:
    """更新红线内容或已确认状态。"""
    ensure_course_mutable(conn, slug)
    current = conn.execute(
        "SELECT * FROM course_redlines WHERE course_slug=? AND id=?", (slug, redline_id),
    ).fetchone()
    if current is None:
        raise KeyError("红线记录不存在")
    fields: dict[str, Any] = {}
    for key in ("category", "title", "detail"):
        if key in updates and updates[key] is not None:
            fields[key] = str(updates[key]).strip()
    if "is_resolved" in updates and updates["is_resolved"] is not None:
        fields["is_resolved"] = 1 if updates["is_resolved"] else 0
    if fields:
        assignments = ", ".join(f"{k}=?" for k in fields) + ", updated_at=CURRENT_TIMESTAMP"
        conn.execute(
            f"UPDATE course_redlines SET {assignments} WHERE id=?",
            (*fields.values(), redline_id),
        )
    row = conn.execute("SELECT * FROM course_redlines WHERE id=?", (redline_id,)).fetchone()
    return _row_to_redline(row)


def delete_redline(conn: sqlite3.Connection, slug: str, redline_id: int) -> None:
    """删除一条课程红线记录。"""
    ensure_course_mutable(conn, slug)
    cur = conn.execute("DELETE FROM course_redlines WHERE course_slug=? AND id=?", (slug, redline_id))
    if cur.rowcount == 0:
        raise KeyError("红线记录不存在")


def create_manual_deadline(
    conn: sqlite3.Connection,
    slug: str,
    *,
    kind: str,
    title: str,
    deadline_at: str = "",
    approx_label: str = "",
    year_inferred: bool = False,
    notes: str = "",
) -> dict[str, Any]:
    """手工创建一条课程 DDL 记录。"""
    ensure_course_mutable(conn, slug)
    item_id = f"manual:{slug}:{uuid4().hex[:12]}"
    row = conn.execute(
        """INSERT INTO course_deadlines(
               course_slug, item_id, kind, title, deadline_at, approx_label, year_inferred,
               source_kind, source_ref, notes, is_manual, is_completed, completed_at
           ) VALUES (?,?,?,?,?,?,?,'manual','',?,1,0,'') RETURNING *""",
        (
            slug,
            item_id,
            kind,
            title.strip(),
            deadline_at.strip(),
            approx_label.strip(),
            1 if year_inferred else 0,
            notes.strip(),
        ),
    ).fetchone()
    return _row_to_deadline(row)


def update_deadline(
    conn: sqlite3.Connection, slug: str, deadline_id: int, updates: dict[str, Any],
) -> dict[str, Any]:
    """更新 DDL 的时间、备注或完成状态。"""
    ensure_course_mutable(conn, slug)
    current = conn.execute(
        "SELECT * FROM course_deadlines WHERE course_slug=? AND id=?", (slug, deadline_id),
    ).fetchone()
    if current is None:
        raise KeyError("DDL 记录不存在")
    fields: dict[str, Any] = {}
    for key in ("kind", "title", "deadline_at", "approx_label", "notes"):
        if key in updates and updates[key] is not None:
            fields[key] = str(updates[key]).strip()
    if "year_inferred" in updates and updates["year_inferred"] is not None:
        fields["year_inferred"] = 1 if updates["year_inferred"] else 0
    if "is_completed" in updates and updates["is_completed"] is not None:
        done = bool(updates["is_completed"])
        fields["is_completed"] = 1 if done else 0
        fields["completed_at"] = datetime.now(UTC).isoformat() if done else ""
    if fields:
        assignments = ", ".join(f"{k}=?" for k in fields) + ", updated_at=CURRENT_TIMESTAMP"
        conn.execute(
            f"UPDATE course_deadlines SET {assignments} WHERE id=?",
            (*fields.values(), deadline_id),
        )
    row = conn.execute("SELECT * FROM course_deadlines WHERE id=?", (deadline_id,)).fetchone()
    return _row_to_deadline(row)


def delete_deadline(conn: sqlite3.Connection, slug: str, deadline_id: int) -> None:
    """删除一条课程 DDL 记录。"""
    ensure_course_mutable(conn, slug)
    cur = conn.execute("DELETE FROM course_deadlines WHERE course_slug=? AND id=?", (slug, deadline_id))
    if cur.rowcount == 0:
        raise KeyError("DDL 记录不存在")


def list_global_timeline(
    conn: sqlite3.Connection,
    *,
    include_completed: bool = False,
    course_slug: str | None = None,
) -> list[dict[str, Any]]:
    """聚合全部未归档课程的考试、作业与报告 DDL。"""
    clauses = ["c.is_archived = 0"]
    params: list[Any] = []
    if not include_completed:
        clauses.append("d.is_completed = 0")
    if course_slug and course_slug.strip():
        clauses.append("d.course_slug = ?")
        params.append(course_slug.strip())
    rows = conn.execute(
        f"""SELECT d.*, c.name AS course_name, c.course_type, c.semester
            FROM course_deadlines d
            JOIN courses c ON c.slug = d.course_slug
            WHERE {' AND '.join(clauses)}
            ORDER BY d.is_completed ASC,
                     CASE WHEN d.deadline_at='' THEN 1 ELSE 0 END ASC,
                     d.deadline_at ASC,
                     d.id ASC""",
        params,
    ).fetchall()
    items = []
    for row in rows:
        entry = _row_to_deadline(row)
        entry["course_name"] = row["course_name"]
        entry["course_type"] = row["course_type"]
        entry["semester"] = row["semester"]
        items.append(entry)
    return items


def _escape_ics_text(value: str) -> str:
    """按 RFC 5545 规则转义文本中的反斜杠、分号、逗号和换行符。"""
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _fold_ics_line(line: str) -> str:
    """按 RFC 5545 将超过 75 UTF-8 字节的属性行安全折叠。"""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    chunks: list[str] = []
    current = bytearray()
    limit = 75
    for ch in line:
        ch_bytes = ch.encode("utf-8")
        if len(current) + len(ch_bytes) > limit:
            chunks.append(current.decode("utf-8"))
            current = bytearray(b" ")
            limit = 74
        current.extend(ch_bytes)
    if current:
        chunks.append(current.decode("utf-8"))
    return "\r\n".join(chunks)


def _parse_ics_times(deadline_at: str) -> tuple[str, str, bool] | None:
    """解析 DDL 日期或时间为 RFC 5545 的 (dtstart_prop, dtend_prop, is_date)。"""
    raw = (deadline_at or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            start_dt = datetime.strptime(raw, "%Y-%m-%d")
        except ValueError:
            return None
        end_dt = start_dt + timedelta(days=1)
        return (
            f"DTSTART;VALUE=DATE:{start_dt.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{end_dt.strftime('%Y%m%d')}",
            True,
        )
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_CST)
    utc_start = dt.astimezone(UTC)
    utc_end = utc_start + timedelta(hours=1)
    return (
        f"DTSTART:{utc_start.strftime('%Y%m%dT%H%M%SZ')}",
        f"DTEND:{utc_end.strftime('%Y%m%dT%H%M%SZ')}",
        False,
    )


def export_timeline_ics(
    conn: sqlite3.Connection,
    *,
    include_completed: bool = False,
    course_slug: str | None = None,
) -> str:
    """生成符合 RFC 5545 UTF-8 的日历文件，UID 固定为 <item_id>@coursekit。"""
    items = list_global_timeline(conn, include_completed=include_completed, course_slug=course_slug)
    dtstamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//CourseHub//Exam Sprint Workbench//ZH",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:CourseHub 课程时间轴",
    ]
    for item in items:
        parsed = _parse_ics_times(item["deadline_at"])
        if parsed is None:
            continue
        dtstart, dtend, _ = parsed
        uid = f"{item['item_id']}@coursekit"
        summary = _escape_ics_text(f"[{item['course_name']}] {item['title']}")
        desc_parts = [f"课程：{item['course_name']} ({item['course_slug']})", f"类型：{item['kind']}"]
        if item["notes"]:
            desc_parts.append(item["notes"])
        if item["year_inferred"]:
            desc_parts.append("注：年份由上下文推断")
        description = _escape_ics_text("\n".join(desc_parts))
        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{dtstamp}",
                dtstart,
                dtend,
                f"SUMMARY:{summary}",
                f"DESCRIPTION:{description}",
                f"CATEGORIES:{_escape_ics_text(item['kind'])}",
                "END:VEVENT",
            ]
        )
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_ics_line(line) for line in lines) + "\r\n"

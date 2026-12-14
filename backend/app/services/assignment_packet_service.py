"""AssignmentPacket v1.0 导出闭环服务（对接 InkDraft 手写交付）。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from ntpath import isreserved
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import jsonschema
from jsonschema import Draft202012Validator, FormatChecker

from .. import config
from .context_pack import resolve_export_path
from .ingestion import redact_credentials

_CST = timezone(timedelta(hours=8))
_PLACEHOLDER_ANSWERS = {"", "待补充参考答案", "原卷未附答案", "暂无", "无", "未附答案", "none", "null"}
_LEGACY_HEADING = re.compile(r"(?m)^##[ \t]+([^\s.、:：]+)[.、:：]?[ \t]*$")
_STEM_ASSET = re.compile(r'!\[[^\]]*\]\(\s*<?([^\s)>]+)>?|<img\b[^>]*\bsrc=["\']([^"\']+)["\']', re.I)

_QUESTION_TYPE_MAP = {
    "single": "choice",
    "multi": "choice",
    "judge": "choice",
    "choice": "choice",
    "blank": "short_answer",
    "short": "short_answer",
    "short_answer": "short_answer",
    "calculation": "calc",
    "calc": "calc",
    "proof": "proof",
}


class PacketNotReadyError(ValueError):
    """缺少已确认解答内容时拒绝标为 solved / human_confirmed，映射 CLI 退码 7。"""


class PacketContractError(ValueError):
    """导出的 AssignmentPacket 未通过 JSON Schema 校验。"""


def _packet_schema_path() -> Path:
    """定位随包分发的作业题包 Schema。"""
    return config.resolve_resource_path("contracts", "schemas", "assignment-packet.schema.json")


def validate_assignment_packet(packet: dict[str, Any]) -> None:
    """严格依据 assignment-packet.schema.json 校验作业包结构。"""
    schema = json.loads(_packet_schema_path().read_text(encoding="utf-8"))
    checker = FormatChecker()
    if "date-time" not in checker.checkers:
        @checker.checks("date-time")
        def _check_datetime(val: object) -> bool:
            if not isinstance(val, str):
                return True
            try:
                datetime.fromisoformat(val.replace("Z", "+00:00"))
                return True
            except ValueError:
                return False

    validator = Draft202012Validator(schema, format_checker=checker)
    try:
        validator.validate(packet)
    except jsonschema.ValidationError as exc:
        raise PacketContractError(f"AssignmentPacket 契约校验失败：{exc.json_path} ({exc.validator})") from exc


def read_assignment_packet(directory: Path) -> dict[str, Any]:
    """从目录包读取并校验题包，拒绝重定向到包外的清单。"""
    root = directory.resolve()
    path = root / "packet.json"
    if path.resolve() != path:
        raise ValueError("packet.json 指向包外文件")
    packet = json.loads(path.read_text(encoding="utf-8-sig"))
    validate_assignment_packet(packet)
    return packet


def packet_asset_path(directory: Path, relative: str) -> Path:
    """解析 assets 下的可移植相对路径，拒绝设备名、目录链接和缺件。"""
    parts = relative.split("/")
    if len(parts) < 2 or parts[0] != "assets" or any(
        p in ("", ".", "..") or isreserved(p) or "\\" in p or ":" in p for p in parts
    ):
        raise ValueError("素材必须使用 assets/ 下的安全相对路径")
    target = directory.resolve().joinpath(*parts)
    if target.resolve() != target or not target.is_file():
        raise ValueError(f"素材不存在或指向其他目录：{relative}")
    return target


_SOLUTION_FIELDS = {"standard_solution", "detailed_explanation", "final_answer", "chapter", "figures"}
_LABELS = {"规范作答": "standard_solution", "详解": "detailed_explanation", "最终答案": "final_answer"}


def parse_structured_solutions(payload: dict | str | None) -> dict[str, dict]:
    """按题号解析 JSON 或带中文分区标题的 Markdown，字符串始终作为内容。"""
    if payload is None:
        return {}
    if isinstance(payload, str):
        text = payload.strip()
        if text.startswith("{"):
            payload = json.loads(text)
        else:
            blocks = re.split(r"(?m)^##[ \t]+([^\r\n]+?)\s*$", text)
            if len(blocks) == 1 or blocks[0].strip():
                raise ValueError("解答 Markdown 需要以 ## 题号 开头")
            answers = {}
            for raw_qid, body in zip(blocks[1::2], blocks[2::2]):
                qid = raw_qid.strip()
                sections = re.split(r"(?m)^[ \t]*【(规范作答|详解|最终答案)】[ \t]*", body)
                if qid in answers or len(sections) == 1 or sections[0].strip():
                    raise ValueError(f"题号 {qid} 重复或缺少解答区块")
                fields = answers[qid] = {}
                for label, value in zip(sections[1::2], sections[2::2]):
                    if _LABELS[label] in fields:
                        raise ValueError(f"题号 {qid} 的{label}区块重复")
                    fields[_LABELS[label]] = value.strip()
            payload = {"answers": answers}
    if not isinstance(payload, dict):
        raise ValueError("解答需要包含 questions 或 answers 的 JSON 对象")
    raw = payload.get("questions", payload.get("answers"))
    if isinstance(raw, list):
        if not all(isinstance(q, dict) and isinstance(q.get("qid"), str) for q in raw):
            raise ValueError("questions 列表中的每题必须包含 qid")
        entries = [(q["qid"], {k: v for k, v in q.items() if k in _SOLUTION_FIELDS}) for q in raw]
    elif isinstance(raw, dict):
        entries = raw.items()
    else:
        raise ValueError("解答需要 questions 或 answers 题号映射")
    result = {}
    for qid, fields in entries:
        if qid in result or not isinstance(fields, dict) or fields.keys() - _SOLUTION_FIELDS:
            raise ValueError(f"题号 {qid} 重复或解答字段无效")
        result[qid] = {k: redact_credentials(v.strip()) if isinstance(v, str) else v for k, v in fields.items()}
    return result


def _resolve_homework_asset(url: str) -> Path | None:
    """将 /api/homework/assets/<slug>/<bucket>/<filename> 安全解析为本地文件。"""
    prefix = "/api/homework/assets/"
    if not url.startswith(prefix):
        return None
    parts = url[len(prefix):].split("/")
    if len(parts) != 3:
        return None
    slug, bucket, filename = parts
    if any(not p or ".." in p or "/" in p or "\\" in p for p in (slug, bucket, filename)):
        return None
    candidate = config.get_data_dir() / "courses" / slug / "homework" / bucket / filename
    try:
        resolved = config.assert_safe_write_path(candidate)
    except PermissionError:
        return None
    return resolved if resolved.is_file() else None


def _resolve_workspace_blob(rel_path: str) -> Path | None:
    """将相对 workspace_data 的路径解析为存在的文件。"""
    if not rel_path or "\\" in rel_path or rel_path.startswith("/") or ":" in rel_path:
        return None
    posix = PurePosixPath(rel_path)
    if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
        return None
    data_dir = config.get_data_dir().resolve()
    candidate = (data_dir / Path(*posix.parts)).resolve()
    if not candidate.is_relative_to(data_dir):
        return None
    return candidate if candidate.is_file() else None


def _parse_solved_payload(solved_from: str | Path | None) -> tuple[str, dict[str, str]]:
    """解析可选的已解答文件或纯文本（仅 Path 参数允许读取磁盘文件，杜绝 HTTP 字符串 LFI）。"""
    if solved_from is None:
        return "", {}
    if isinstance(solved_from, Path):
        if not solved_from.is_file():
            raise FileNotFoundError(f"已解答文件不存在：{solved_from}")
        raw_text = solved_from.read_text(encoding="utf-8")
    else:
        raw_text = str(solved_from)

    cleaned = redact_credentials(raw_text.strip())
    if not cleaned:
        return "", {}
    if cleaned.startswith("{"):
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                sol_md = redact_credentials(str(obj.get("solution_markdown") or "").strip())
                raw_answers = obj.get("answers") or {}
                per_q = {
                    str(k): redact_credentials(v.strip())
                    for k, v in raw_answers.items()
                    if isinstance(v, str) and v.strip()
                } if isinstance(raw_answers, dict) else {}
                return sol_md, per_q
        except json.JSONDecodeError:
            pass
    blocks = _LEGACY_HEADING.split(cleaned)
    return cleaned, dict(zip(blocks[1::2], blocks[2::2]))


def confirmed_answer(value: str | None) -> str:
    """过滤空答案、占位文本与旧格式中仅包含解析的内容。"""
    text = (value or "").strip()
    text = re.split(r"(?m)^\s*(?:【详解】|(?:解析|详解)[：:])", text, maxsplit=1)[0].strip()
    text = re.sub(r"^(?:答案[：:]|【规范作答】)\s*", "", text).strip()
    return "" if text.casefold() in _PLACEHOLDER_ANSWERS else text


def stem_asset_refs(stem: str):
    """找出题干中内联声明的图片或 assets 下的下载链接。"""
    for match in _STEM_ASSET.finditer(stem):
        yield next(part for part in match.groups() if part)
    yield from re.findall(r"(?<!!)\[[^\]]*\]\(<?(assets/[^\s)>]+)>?", stem)


def missing_asset(qid: str, name: str) -> PacketNotReadyError:
    """标记缺件题号及文件名，便于补齐素材后重试。"""
    filename = PurePosixPath(name.replace("\\", "/")).name or "未命名附件"
    return PacketNotReadyError(f"题号 {qid} 的素材不可读取：{redact_credentials(filename)}")


def _format_answer_text(raw_answer_json: str) -> str:
    """将数据库存储的 answer_json 还原为易读文本，过滤 null 与占位提示。"""
    raw = (raw_answer_json or "").strip()
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = raw

    if parsed is None:
        return ""
    if isinstance(parsed, list):
        valid_parts = []
        for item in parsed:
            if item is None:
                continue
            s = str(item).strip()
            if s.casefold() not in _PLACEHOLDER_ANSWERS:
                valid_parts.append(s)
        text = "、".join(valid_parts)
    elif isinstance(parsed, bool):
        text = "正确" if parsed else "错误"
    else:
        text = str(parsed).strip()

    if text.casefold() in _PLACEHOLDER_ANSWERS:
        return ""
    return redact_credentials(text)


def _normalize_deadline(value: str | None) -> str | None:
    """将课程或作业日期规范为 ISO-8601 date-time 或 None（满足 schema format）。"""
    raw = (value or "").strip()
    if not raw:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return f"{raw}T23:59:00+08:00"
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_CST)
        return dt.isoformat()
    except ValueError:
        return None


def _copy_asset(src: Path, assets_dir: Path, preferred_name: str) -> str:
    """将引用素材安全复制到 packet/assets/ 下并返回契约合法的相对路径。"""
    assets_dir.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^0-9A-Za-z._-]+", "_", preferred_name).strip("_.")
    if not safe_name or isreserved(safe_name):
        safe_name = f"asset_{uuid4().hex[:6]}{src.suffix.lower()}"
    dest = assets_dir / safe_name
    counter = 1
    while dest.exists():
        stem = Path(safe_name).stem
        suffix = Path(safe_name).suffix
        dest = assets_dir / f"{stem}_{counter}{suffix}"
        counter += 1
    shutil.copyfile(src, dest)
    return f"assets/{dest.name}"


def _publish_packet(stage: Path, target: Path) -> None:
    """串行发布同一目标的清单和素材，替换旧素材并保留目录内其他文件。"""
    lock_dir = config.assert_safe_write_path(config.get_data_dir() / ".locks")
    lock_dir.mkdir(exist_ok=True)
    key = hashlib.sha256(os.path.normcase(str(target)).encode()).hexdigest()
    with closing(sqlite3.connect(lock_dir / f"packet-{key}.lock", timeout=30)) as lock:
        lock.execute("BEGIN EXCLUSIVE")
        if not target.exists():
            stage.replace(target)
            return
        assets, manifest = target / "assets", target / "packet.json"
        if any(path.is_symlink() or path.resolve() != path for path in (assets, manifest)):
            raise PermissionError("作业包产物指向其他位置")
        old_assets = stage.parent / f".old-{uuid4().hex}"
        if assets.exists():
            assets.replace(old_assets)
        try:
            (stage / "assets").replace(assets)
            (stage / "packet.json").replace(manifest)
        except BaseException:
            if assets.exists():
                assets.replace(stage / "assets")
            if old_assets.exists():
                old_assets.replace(assets)
            raise
        if old_assets.is_dir():
            shutil.rmtree(old_assets)
        else:
            old_assets.unlink(missing_ok=True)


def export_assignment_packet(
    conn: sqlite3.Connection,
    slug: str,
    *,
    source: str,
    item_id: str | int,
    out_dir: Path,
    solved_from: str | Path | None = None,
    human_confirmed: bool = False,
    include_existing_answers: bool = False,
    structured_answers: bool = False,
    paper: str = "A4",
    create_zip: bool = False,
) -> dict[str, Any]:
    """从 homework_set 或 inbox_item 导出严格符合 AssignmentPacket v1.0 的目录包。"""
    course = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if course is None:
        raise KeyError("课程不存在")

    sol_md_override, per_q_answers = _parse_solved_payload(solved_from)
    questions: list[dict[str, Any]] = []
    pending_asset_copies: list[tuple[int, Path, str, tuple[str, ...]]] = []
    confirmed_qids: set[str] = set()

    def queue_asset(index: int, src: Path | None, name: str, references: tuple[str, ...] = ()) -> None:
        """提前拒绝空缺的附件，记录本次导出需要复制的来源。"""
        if src is None:
            raise missing_asset(str(index + 1), name)
        pending_asset_copies.append((index, src, name, references))
    source_item_ids: list[str] = []
    assignment_id = ""
    title = ""
    deadline_at: str | None = None

    if source == "homework_set":
        set_id = int(item_id)
        hset = conn.execute(
            "SELECT * FROM homework_sets WHERE course_slug=? AND id=?",
            (slug, set_id),
        ).fetchone()
        if hset is None:
            raise KeyError("本课程中没有该作业批次")
        qrows = conn.execute(
            """SELECT q.*, c.title AS chapter_title, c.chapter_code FROM quiz_questions q
               LEFT JOIN chapters c ON c.id=q.chapter_id AND c.course_slug=q.course_slug
               WHERE q.course_slug=? AND q.homework_set_id=? ORDER BY q.id""",
            (slug, set_id),
        ).fetchall()
        if not qrows:
            raise ValueError("该作业批次下暂无可导出的题目")

        assignment_id = f"coursehub:homework_set:{set_id}"
        title = hset["title"]
        source_item_ids.append(assignment_id)

        for idx, qrow in enumerate(qrows, 1):
            qid = str(idx)
            qtype = _QUESTION_TYPE_MAP.get(str(qrow["question_type"]).lower(), "other")
            stem_parts = [redact_credentials(qrow["stem"].strip())]
            options = json.loads(qrow["options_json"] or "[]")
            if options:
                stem_parts.append("")
                for opt in options:
                    if isinstance(opt, dict):
                        stem_parts.append(f"- {opt.get('key', '')}. {opt.get('text', '')}")
                    else:
                        stem_parts.append(f"- {opt}")

            stem_refs = set(stem_asset_refs("\n".join(stem_parts)))
            figure_urls = dict.fromkeys([*json.loads(qrow["figure_urls_json"] or "[]"), *sorted(stem_refs)])
            for url in figure_urls:
                path = unquote(urlsplit(url).path)
                src = _resolve_homework_asset(path) if path.startswith(f"/api/homework/assets/{slug}/") else None
                queue_asset(idx - 1, src, Path(path).name or url, (url,) if url in stem_refs else ())

            answer_md: str | None = None
            if qid in per_q_answers:
                answer_md = per_q_answers[qid]
            elif str(qrow["id"]) in per_q_answers:
                answer_md = per_q_answers[str(qrow["id"])]
            elif len(qrows) == 1 and not per_q_answers and sol_md_override:
                answer_md = sol_md_override
            elif include_existing_answers:
                ans = _format_answer_text(qrow["answer_json"])
                expl = redact_credentials((qrow["explanation"] or "").strip())
                if ans or expl:
                    pieces = []
                    if ans:
                        pieces.append(f"答案：{ans}")
                    if expl:
                        pieces.append(f"解析：{expl}")
                    answer_md = "\n\n".join(pieces)
            if confirmed_answer(answer_md):
                confirmed_qids.add(qid)

            chapter_name = " ".join(filter(None, [qrow["chapter_code"], qrow["chapter_title"]])) or qrow["section_label"]
            questions.append(
                {
                    "qid": qid,
                    "type": qtype,
                    "stem_markdown": "\n".join(stem_parts).strip() or "见附件题干",
                    "assets": [],
                    "answer_markdown": answer_md,
                    "chapter": redact_credentials(chapter_name or "") or None,
                }
            )
            if structured_answers:
                answer = _format_answer_text(qrow["answer_json"])
                questions[-1].update(final_answer=answer or None, standard_solution=answer or None,
                                     detailed_explanation=redact_credentials(qrow["explanation"] or "") or None,
                                     answer_markdown=answer or None)

    elif source == "inbox_item":
        raw_id = str(item_id).strip()
        row = conn.execute(
            "SELECT * FROM inbox_items WHERE course_slug=? AND item_id=? AND is_tombstoned=0",
            (slug, raw_id),
        ).fetchone()
        if row is None and raw_id.isdigit():
            row = conn.execute(
                "SELECT * FROM inbox_items WHERE course_slug=? AND id=? AND is_tombstoned=0",
                (slug, int(raw_id)),
            ).fetchone()
        if row is None:
            raise KeyError("收件箱中不存在该作业/资料条目")

        assignment_meta = json.loads(row["assignment_json"] or "{}")
        assignment_id = row["item_id"]
        title = row["display_alias"] or row["title"]
        deadline_at = _normalize_deadline(assignment_meta.get("deadline_at", assignment_meta.get("due_at")))
        source_item_ids.append(row["item_id"])

        planned_names: list[str] = []
        stem_md = redact_credentials((row["body_markdown"] or "").strip())
        stem_refs = list(dict.fromkeys(stem_asset_refs(stem_md)))
        copied_refs = set()

        def queue_inbox_asset(rel: str, name: str) -> None:
            """关联收件箱附件和题干中引用该附件的相对路径。"""
            matches = tuple(ref for ref in stem_refs if ref not in copied_refs and unquote(ref) in (rel, name, f"assets/{name}"))
            queue_asset(0, _resolve_workspace_blob(rel), name, matches)
            copied_refs.update(matches)
            planned_names.append(name)

        if row["rel_path"]:
            queue_inbox_asset(row["rel_path"], row["original_name"] or Path(row["rel_path"]).name)
        for aidx, att in enumerate(json.loads(row["attachments_json"] or "[]"), 1):
            rel = str(att.get("rel_path") or "")
            queue_inbox_asset(rel, att.get("original_name") or Path(rel).name or f"附件 {aidx}")
        for ref in stem_refs:
            if ref not in copied_refs:
                raise missing_asset("1", ref)
        if not stem_md:
            stem_md = f"请完成作业《{title}》" + (f"（附件见 {planned_names[0]}）" if planned_names else "")

        answer_md = per_q_answers.get("1") or (sol_md_override if not per_q_answers else None)
        if confirmed_answer(answer_md):
            confirmed_qids.add("1")
        questions.append(
            {
                "qid": "1",
                "type": "short_answer",
                "stem_markdown": stem_md,
                "assets": [],
                "answer_markdown": answer_md,
            }
        )
    else:
        raise ValueError(f"不支持的作业来源类型：{source}")

    # 汇总全局 solution_markdown（若有每题答案或外部解答文本）
    solution_markdown: str | None = sol_md_override or None
    if solution_markdown is None:
        answered_blocks = [
            f"## {q['qid']}.\n{q['answer_markdown']}"
            for q in questions
            if q["answer_markdown"] and str(q["answer_markdown"]).strip()
        ]
        if answered_blocks:
            solution_markdown = "\n\n".join(answered_blocks)

    has_any_solution = bool(
        (solution_markdown and solution_markdown.strip())
        or any(q["answer_markdown"] and str(q["answer_markdown"]).strip() for q in questions)
    )

    if human_confirmed:
        missing = [q["qid"] for q in questions if not (
            confirmed_answer(q.get("standard_solution")) if structured_answers else q["qid"] in confirmed_qids
        )]
        if missing:
            raise PacketNotReadyError(f"题号 {', '.join(missing)} 缺少可用的规范作答")

    if (human_confirmed or structured_answers) and has_any_solution:
        stage = "solved"
        review = {
            "human_confirmed": human_confirmed,
            "confirmed_at": datetime.now(_CST).isoformat() if human_confirmed else None,
        }
    else:
        stage = "questions_only"
        review = {
            "human_confirmed": False,
            "confirmed_at": None,
        }
        # 未人工核对出稿前，强制剥离解答字段防止误导出未核对答案。
        solution_markdown = None
        for q in questions:
            q["answer_markdown"] = None

    # 前置校验全部通过后才创建目录与复制附件，杜绝失败时残留空目录。
    packet_root = config._resolve_normalized(out_dir)
    if any(packet_root.is_relative_to(root.resolve()) for root in config.READONLY_ROOTS
           if config.is_readonly_configured(root)):
        raise PermissionError("禁止向只读资料源写入")

    packet: dict[str, Any] = {
        "schema": "coursekit/assignment-packet",
        "schema_version": "1.0",
        "packet_id": f"pkt-{uuid4()}",
        "stage": stage,
        "course_name": course["name"],
        "course_slug": slug,
        "assignment_id": assignment_id,
        "title": title,
        "deadline_at": deadline_at,
        "questions": questions,
        "solution_markdown": solution_markdown,
        "render_hint": {
            "mode": "freeform",
            "template_asset": None,
            "paper": paper if paper in ("A4", "B5", "Letter") else "A4",
        },
        "review": review,
        "provenance": {
            "producer": "coursehub",
            "source_item_ids": source_item_ids,
        },
    }

    packet_file = packet_root / "packet.json"
    zip_path: Path | None = None
    zip_url = ""
    tmp_zip = None
    work_dir = packet_root.parent / f".packet-{uuid4().hex}"
    assets_dir = work_dir / "assets"
    assets_dir.mkdir(parents=True)
    try:
        for q_idx, src, preferred_name, references in pending_asset_copies:
            question = questions[q_idx]
            try:
                asset = _copy_asset(src, assets_dir, preferred_name)
            except OSError as exc:
                raise missing_asset(question["qid"], preferred_name) from exc
            question["assets"].append(asset)
            for reference in references:
                question["stem_markdown"] = question["stem_markdown"].replace(reference, asset)
        validate_assignment_packet(packet)
        manifest = work_dir / f".packet-{uuid4().hex}.tmp.json"
        manifest.write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        manifest = manifest.replace(work_dir / "packet.json")
        if create_zip:
            safe_item_id = re.sub(r"[^0-9A-Za-z._-]+", "_", str(item_id)).strip("_") or "item"
            zip_path = resolve_export_path(f"packet_{slug}_{source}_{safe_item_id}_{uuid4().hex}.zip")
            tmp_zip = zip_path.with_name(f".packet-{uuid4().hex}.tmp.zip")
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(manifest, arcname="packet.json")
                for asset in sorted({rel for q in questions for rel in q["assets"]}):
                    zf.write(work_dir / asset, arcname=asset)
        _publish_packet(work_dir, packet_root)
        if zip_path is not None:
            os.replace(tmp_zip, zip_path)
            zip_url = f"/api/courses/{slug}/assignments/packets/{zip_path.name}"
    finally:
        if tmp_zip is not None:
            tmp_zip.unlink(missing_ok=True)
        if work_dir.exists():
            shutil.rmtree(work_dir)

    return {
        "course_slug": slug,
        "packet_dir": str(packet_root),
        "packet_json_path": str(packet_file),
        "stage": stage,
        "human_confirmed": review["human_confirmed"],
        "question_count": len(questions),
        "asset_count": sum(len(q["assets"]) for q in questions),
        "zip_path": str(zip_path) if zip_path else "",
        "zip_filename": zip_path.name if zip_path else "",
        "download_url": zip_url,
        "packet": packet,
    }

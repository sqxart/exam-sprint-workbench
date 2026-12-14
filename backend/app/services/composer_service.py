"""CourseHub 双轨文档汇编服务：将课程文档、章节笔记与题目桥接至 doc_composer。"""

from __future__ import annotations

import json
import os
import hashlib
import shutil
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import pymupdf

from doc_composer import ComposeItem, ComposeOptions, PresetName, compose_bundle, render_solve_sheet, select_packet_questions
from doc_composer.models import OutputFormat, resolve_output_format
from doc_composer.solve_sheet import submission_text

from .. import config
from . import assignment_packet_service as packets, kb_reader_service
from .context_pack import resolve_export_path
from .ingestion import redact_credentials
from .soffice_preview import convert_office_to_pdf_or_fallback


def _require_course(conn: sqlite3.Connection, slug: str) -> sqlite3.Row:
    """确认课程存在并返回行记录。"""
    row = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if row is None:
        raise KeyError("课程不存在")
    return row


def _office_to_pdf_bridge(src_path: Path) -> Path | None:
    """复用 soffice_preview 跨进程文件锁与缓存将 Office 原件转为 PDF。"""
    res = convert_office_to_pdf_or_fallback(src_path)
    if res.get("mode") == "pdf" and res.get("pdf_path"):
        candidate = Path(str(res["pdf_path"]))
        if candidate.is_file():
            return candidate
    return None


def _chapter_label(conn: sqlite3.Connection, slug: str, chapter_id: int | None) -> str:
    """从题目或知识库文档的章节外键读取可读章名。"""
    if chapter_id is None:
        return ""
    row = conn.execute("SELECT chapter_code, title FROM chapters WHERE course_slug=? AND id=?", (slug, chapter_id)).fetchone()
    return redact_credentials(f"{row['chapter_code']} {row['title']}".strip()) if row else ""


def _redact_structured(value: Any) -> Any:
    """保留答项结构，对将直接用于排版的文本应用同一脱敏规则。"""
    if isinstance(value, dict):
        return {key: _redact_structured(part) for key, part in value.items()}
    if isinstance(value, list):
        return [_redact_structured(part) for part in value]
    return redact_credentials(value) if isinstance(value, str) else value


def _item_from_spec(conn: sqlite3.Connection, slug: str, spec: dict[str, Any], index: int) -> ComposeItem:
    """将请求项或计划条目解析为标准化 ComposeItem。"""
    item_type = str(spec.get("type") or "kb_doc").strip().lower()
    page_ranges = str(spec.get("page_ranges") or "").strip()
    custom_title = str(spec.get("title") or "").strip()
    chapter = redact_credentials(str(spec.get("chapter_label") or spec.get("chapter") or "").strip())
    anchor = redact_credentials(str(spec.get("anchor") or "").strip())
    structured = _redact_structured(spec.get("structured") or {})
    if not isinstance(structured, dict):
        raise ValueError(f"第 {index} 项的 structured 须为对象")

    if item_type == "kb_doc" or spec.get("doc_id"):
        doc_id = str(spec.get("doc_id") or spec.get("id") or "").strip()
        if not doc_id:
            raise ValueError(f"第 {index} 项缺少 doc_id")
        record, file_path = kb_reader_service._resolve_doc_record(conn, slug, doc_id)
        preview_kind, _ = kb_reader_service.infer_preview_kind(
            record["rel_path"],
            record["media_type"],
            title=record["title"],
            anchor=record["anchor"],
            metadata=record["metadata"],
        )
        text = record["content_text"] or ""
        if not text and file_path is not None and preview_kind in ("markdown_text", "code_notebook"):
            text = kb_reader_service._read_text_safe(file_path)
        if not text and preview_kind == "office" and file_path is not None:
            res = convert_office_to_pdf_or_fallback(file_path)
            if res.get("markdown"):
                text = str(res["markdown"])
        return ComposeItem(
            item_id=doc_id,
            title=custom_title or record["title"] or doc_id,
            kind=preview_kind if preview_kind in ("pdf", "office") else "kb_doc",
            content_markdown=redact_credentials(text),
            source_path=file_path,
            page_ranges=page_ranges,
            anchor=record["anchor"] or record["rel_path"],
            source_label=record["trust_level"],
            chapter_label=chapter or _chapter_label(conn, slug, record["chapter_id"]) or redact_credentials(
                str(record["metadata"].get("chapter_label") or record["metadata"].get("chapter") or "")
            ),
            structured=structured,
        )

    if item_type == "chapter" or (spec.get("chapter_id") is not None and item_type != "question" and spec.get("question_id") is None):
        raw_cid = spec.get("chapter_id") if spec.get("chapter_id") is not None else spec.get("id")
        if raw_cid is None or str(raw_cid).strip() == "":
            raise ValueError(f"第 {index} 项 chapter 缺少 chapter_id")
        chapter_id = int(raw_cid)
        crow = conn.execute(
            "SELECT * FROM chapters WHERE course_slug=? AND id=?",
            (slug, chapter_id),
        ).fetchone()
        if crow is None:
            raise KeyError(f"章节不存在：{chapter_id}")
        key_points = json.loads(crow["key_points_json"] or "[]")
        patterns = json.loads(crow["question_patterns_json"] or "[]")
        lines = [f"- 考纲状态：{crow['syllabus_status']}（重要度 {crow['importance']}/5）"]
        if key_points:
            lines.append("\n### 核心考点\n" + "\n".join(f"- {kp}" for kp in key_points))
        if patterns:
            lines.append("\n### 常见题型\n" + "\n".join(f"- {pt}" for pt in patterns))
        if crow["notes"]:
            lines.append("\n### 课堂笔记\n" + crow["notes"])
        return ComposeItem(
            item_id=f"chapter:{chapter_id}",
            title=custom_title or f"{crow['chapter_code']} {crow['title']}".strip(),
            kind="markdown",
            content_markdown=redact_credentials("\n".join(lines)),
            anchor=crow["chapter_code"],
            source_label="考纲章节",
            chapter_label=chapter or redact_credentials(f"{crow['chapter_code']} {crow['title']}".strip()),
        )

    if item_type == "question" or spec.get("question_id") is not None:
        raw_qid = spec.get("question_id") if spec.get("question_id") is not None else spec.get("id")
        if raw_qid is None or str(raw_qid).strip() == "":
            raise ValueError(f"第 {index} 项 question 缺少 question_id")
        qid = int(raw_qid)
        qrow = conn.execute(
            "SELECT * FROM quiz_questions WHERE course_slug=? AND id=?",
            (slug, qid),
        ).fetchone()
        if qrow is None:
            raise KeyError(f"题目不存在：{qid}")
        options = json.loads(qrow["options_json"] or "[]")
        lines = [f"**题型**：{qrow['question_type']}", "", qrow["stem"]]
        if options:
            lines.append("")
            for opt in options:
                if isinstance(opt, dict):
                    lines.append(f"- {opt.get('key', '')}. {opt.get('text', '')}")
                else:
                    lines.append(f"- {opt}")
        lines.extend(["", f"**参考答案**：{qrow['answer_json']}"])
        if qrow["explanation"]:
            lines.extend(["", f"**解析**：{qrow['explanation']}"])
        return ComposeItem(
            item_id=f"question:{qid}",
            title=custom_title or f"真题/练习 #{qid}",
            kind="question",
            content_markdown=redact_credentials("\n".join(lines)),
            anchor=qrow["section_label"] or qrow["source_origin"],
            source_label=qrow["source_origin"],
            chapter_label=chapter or _chapter_label(conn, slug, qrow["chapter_id"]),
            structured=_redact_structured({
                "question_type": qrow["question_type"],
                "stem": qrow["stem"],
                "options": options,
                # 历史题库同时存在JSON标量、数组及原始文本答案，渲染时统一解析。
                "answer": qrow["answer_json"],
            }),
        )

    if item_type in ("note", "markdown", "text"):
        body = redact_credentials(str(spec.get("content_markdown") or "").strip())
        if not body:
            raise ValueError(f"第 {index} 项自由文本内容为空")
        return ComposeItem(
            item_id=str(spec.get("item_id") or f"note:{index}"),
            title=custom_title or f"自定义片段 {index}",
            kind="markdown",
            content_markdown=body,
            anchor=anchor,
            source_label="笔记片段",
            chapter_label=chapter,
            structured=structured,
        )

    raise ValueError(f"不支持的汇编条目类型：{item_type}")


def compose_course_materials(
    conn: sqlite3.Connection,
    slug: str,
    *,
    items_spec: list[dict[str, Any]],
    output_format: OutputFormat | None = None,
    title: str = "",
    subtitle: str = "",
    strict: bool = False,
    include_toc: bool = True,
    include_page_numbers: bool = True,
    paper: str = "A4",
    out_path: Path | None = None,
    preset: PresetName = None,
) -> dict[str, Any]:
    """根据前端或 CLI 传入的条目列表执行双轨汇编，返回文件地址与元数据。"""
    course = _require_course(conn, slug)
    if not items_spec:
        raise ValueError("请至少选择 1 份资料参与汇编导出")

    compose_items = [_item_from_spec(conn, slug, spec, idx) for idx, spec in enumerate(items_spec, 1)]

    output_format = resolve_output_format(output_format, preset)
    ext_map = {"md": "md", "html": "html", "docx": "docx", "pdf": "pdf", "merge_pdf": "pdf"}
    if output_format not in ext_map:
        raise ValueError(f"不支持的导出格式：{output_format}")

    if out_path is None:
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        filename = f"compose_{slug}_{stamp}_{uuid4().hex[:6]}.{ext_map[output_format]}"
        target = resolve_export_path(filename)
    else:
        target = solve_output_path(out_path) if preset else Path(out_path)

    options = ComposeOptions(
        title=title.strip() or f"{course['name']} · 资料汇编",
        subtitle=subtitle.strip(),
        output_format=output_format,
        strict=strict,
        include_toc=include_toc,
        include_page_numbers=include_page_numbers,
        paper=paper if paper in ("A4", "B5", "Letter") else "A4",  # type: ignore[arg-type]
        office_converter=_office_to_pdf_bridge,
        preset=preset,
    )
    exports = (config.get_data_dir() / "exports").resolve()

    def download_url(path: Path) -> str:
        """仅为下载端点可接受的单层课程产物生成链接。"""
        if path.resolve().parent == exports and path.name.startswith(f"compose_{slug}_"):
            return f"/api/courses/{slug}/compose/download/{quote(path.name)}"
        return ""

    result = compose_bundle(compose_items, options, target, artifact_download_url=download_url)

    return {
        "course_slug": slug,
        "output_path": str(result.output_path),
        "metadata_path": str(result.metadata_path),
        "filename": result.output_path.name,
        "download_url": download_url(result.output_path),
        "requested_format": result.requested_format,
        "actual_format": result.actual_format,
        "degraded": result.degraded,
        "warnings": result.warnings,
        "metadata": result.metadata,
        "extra_artifacts": result.extra_artifacts,
    }


def solve_output_path(path: Path) -> Path:
    """拦截配置的只读资料源，包括目录链接解析后的路径。"""
    target = config._resolve_normalized(path)
    roots = (root for root in config.READONLY_ROOTS if config.is_readonly_configured(root))
    if any(target.is_relative_to(config._resolve_normalized(root)) for root in roots):
        raise PermissionError("禁止向只读资料源写入")
    return target


@contextmanager
def _sheet_workspace(destination: Path):
    """在目标文件系统暂存本次出稿，确保渲染失败不会覆盖已有题包。"""
    root = solve_output_path(destination)
    root.mkdir(parents=True, exist_ok=True)
    temporary = root / (".solve-" + uuid4().hex)
    temporary.mkdir()
    try:
        yield temporary
    finally:
        shutil.rmtree(temporary)


def _prepare_packet(packet, mode, items, chapter, solutions, human_confirmed, paper):
    """应用选择与解答，只在显式确认后写入时间，保留原题包的非选中作答。"""
    if mode not in {"solve-sheet", "extract-only"}:
        raise ValueError("未知出稿模式")
    if mode == "extract-only" and human_confirmed:
        raise packets.PacketNotReadyError("仅取题时无法确认解答")
    if mode == "extract-only" and solutions is not None:
        raise ValueError("请在 solve-sheet 模式导入解答")
    answers = packets.parse_structured_solutions(solutions)
    if answers.keys() - {q["qid"] for q in packet["questions"]}:
        raise ValueError("解答中包含题包以外的题号")
    selected, scope = select_packet_questions(packet, items_spec=items, chapter=chapter)
    packet.update(range_filter=scope, solution_markdown=None,
                  review={"human_confirmed": human_confirmed,
                          "confirmed_at": datetime.now(UTC).isoformat() if human_confirmed else None})
    if paper:
        packet["render_hint"]["paper"] = paper
    if mode == "extract-only":
        packet.update(stage="questions_only", questions=selected)
        for q in selected:
            q.update(answer_markdown=None, final_answer=None, standard_solution=None, detailed_explanation=None)
            hidden = {f["path"] for f in q.get("figures", []) if f.get("placement") in ("solution", "explanation")}
            q["figures"] = [f for f in q.get("figures", []) if f.get("placement") not in ("solution", "explanation")]
            hidden.difference_update(f["path"] for f in q["figures"])
            q["assets"] = [rel for rel in q["assets"] if rel not in hidden]
    else:
        blocks = []
        for q in selected:
            changes = answers.get(q["qid"], {})
            q.update(changes)
            # 先验证用户字段类型，再对旧版 answer_markdown 执行兼容转换。
            if any(q.get(k) is not None and not isinstance(q[k], str)
                   for k in ("standard_solution", "final_answer", "detailed_explanation")):
                raise packets.PacketContractError("逐题解答字段须为文本")
            standard = packets.confirmed_answer(q.get("standard_solution"))
            if not standard and not {"standard_solution", "detailed_explanation", "final_answer"}.intersection(q):
                standard = packets.confirmed_answer(q.get("answer_markdown"))
            if not standard:
                raise packets.PacketNotReadyError(f'题号 {q["qid"]} 缺少可用的规范作答')
            final = (q.get("final_answer") or "").strip()
            if not final or ("standard_solution" in changes and "final_answer" not in changes):
                last = standard.splitlines()[-1].strip()
                final = last if len(last) <= 140 else last[:139] + "…"
            q.update(standard_solution=standard, answer_markdown=standard, final_answer=final)
            blocks.append(f'## {q["qid"]}\n【规范作答】\n{standard}\n\n【详解】\n{q.get("detailed_explanation") or ""}'
                          f'\n\n【最终答案】\n{final}')
        packet.update(stage="solved", solution_markdown="\n\n".join(blocks))
    packets.validate_assignment_packet(packet)
    return selected


def _packet_assets(packet: dict, source: Path) -> dict[str, Path]:
    """收集题包实际引用的文件，包括手写底版；按路径去重并校验来源。"""
    assets = {}
    for q in packet["questions"]:
        refs = {*q["assets"], *(f["path"] for f in q.get("figures", [])),
                *packets.stem_asset_refs(q["stem_markdown"])}
        for rel in sorted(refs - assets.keys()):
            try:
                path = packets.packet_asset_path(source, rel)
                with path.open("rb") as stream:
                    stream.read(1)
            except (ValueError, OSError) as exc:
                raise packets.missing_asset(q["qid"], rel) from exc
            assets[rel] = path
    if template := packet["render_hint"]["template_asset"]:
        assets[template] = packets.packet_asset_path(source, template)
    return assets


def _submit_pack(files, selected, stage: Path, out: Path, packet_out: Path):
    """按印刷页顺序生成 PNG，并为本次实际产物写出可执行的交付清单。"""
    artifacts = [{"path": files["docx"].name, "min_bytes": 1024},
                 {"path": os.path.relpath(packet_out / "packet.json", out) if packet_out.drive == out.drive
                  else str(packet_out / "packet.json"), "role": "source"}]
    if "pdf" in files:
        artifacts.append({"path": files["pdf"].name, "pages_min": 1, "contains": ["规范作答"]})
        images = stage / "提交图片包"
        images.mkdir()
        with pymupdf.open(files["pdf"]) as document:
            digits = max(2, len(str(len(document))))
            for index, page in enumerate(document, 1):
                path = images / f"{index:0{digits}d}.png"
                page.get_pixmap(dpi=150, alpha=False).save(path)
                artifacts.append({"path": path.relative_to(stage).as_posix()})
        files["images"] = images
        instructions = "需要逐页提交时，按文件名顺序选择提交图片包中的 PNG。"
    else:
        artifacts.append({"path": files["html"].name, "contains": ["规范作答"]})
        instructions = "需要 PDF 时，在浏览器中打开参考解答 HTML，选择打印并保存为 PDF。"
    files["text"] = stage / "可选-粘贴用文本.txt"
    files["text"].write_text(submission_text(selected), encoding="utf-8")
    files["instructions"] = stage / "提交步骤.txt"
    files["instructions"].write_text(f"1. 核对题号、作答和最终答案。\n2. {instructions}\n"
                                     "3. 仅需文字时，复制粘贴用文本中相应题目。预览后自行提交。\n", encoding="utf-8")
    artifacts.extend({"path": files[key].name} for key in ("text", "instructions"))
    files["manifest"] = stage / "delivery-manifest.json"
    files["manifest"].write_text(json.dumps({"claims": ["交付选中题目的参考解答"], "artifacts": artifacts},
                                            ensure_ascii=False, indent=2), encoding="utf-8")


def _publish_sheet(moves, obsolete, backup: Path):
    """整批替换受管产物，遇到占用或权限错误时恢复已替换内容。"""
    saved, published = [], []
    try:
        for target in [*obsolete, *(dest for _, dest in moves)]:
            if solve_output_path(target) != target:
                raise PermissionError("目标文件或其父目录指向其他位置")
            if target.exists():
                # 在目标卷备份，以支持 out-dir 与 packet-out 分居不同磁盘。
                old = target.with_name(f".{backup.name}-{uuid4().hex}.bak")
                target.replace(old)
                saved.append((old, target))
        for src, dest in moves:
            dest.parent.mkdir(parents=True, exist_ok=True)
            src.replace(dest)
            published.append(dest)
    except BaseException:
        for dest in reversed(published):
            if dest.is_dir():
                shutil.rmtree(dest)
            else:
                dest.unlink()
        for old, dest in reversed(saved):
            old.replace(dest)
        raise
    for old, _ in saved:
        if old.is_dir():
            shutil.rmtree(old)
        else:
            old.unlink()


def solve_sheet(*, out_dir: Path, packet_dir: Path | None = None, packet_out: Path | None = None,
                conn=None, slug=None, source=None, item_id=None, mode="solve-sheet", items_spec=None,
                chapter=None, solutions_payload=None, human_confirmed=False, paper=None,
                strict=False, with_submit_pack=False) -> dict[str, Any]:
    """从库或已有包独立取题、补解和出稿，在成品就绪后发布并写回契约。"""
    out = solve_output_path(out_dir)
    target = solve_output_path(packet_out or packet_dir or out / "packet")
    if with_submit_pack and mode == "extract-only":
        raise ValueError("提交图片包需要 solve-sheet 模式")
    with ExitStack() as stack:
        # 由 SQLite 持有系统文件锁，进程退出会自动释放，便于失败后重跑。
        lock_dir = config.assert_safe_write_path(config.get_data_dir() / ".locks")
        lock_dir.mkdir(exist_ok=True)
        for parent in sorted({out, target}):
            key = hashlib.sha256(os.path.normcase(str(parent)).encode()).hexdigest()
            lock = stack.enter_context(closing(sqlite3.connect(config.assert_safe_write_path(lock_dir / f"sheet-{key}.lock"))))
            lock.execute("BEGIN EXCLUSIVE")
        stage = stack.enter_context(_sheet_workspace(out))
        packet_stage = stack.enter_context(_sheet_workspace(target))
        if packet_dir is None:
            packet_dir = stage / "source"
            packets.export_assignment_packet(conn, slug, source=source, item_id=item_id, out_dir=packet_dir,
                                             structured_answers=mode == "solve-sheet", paper=paper or "A4")
        packet = packets.read_assignment_packet(packet_dir)
        selected = _prepare_packet(packet, mode, items_spec, chapter, solutions_payload, human_confirmed, paper)
        assets = _packet_assets(packet, packet_dir)
        files = {}
        if mode == "extract-only":
            files["preview"] = stage / "题单.md"
            preview = "\n\n".join(f'## {q["qid"]}\n{q["stem_markdown"]}' for q in selected)
            files["preview"].write_text(f'# {packet["title"]}\n\n{preview}\n', encoding="utf-8")
        else:
            work = stage / "typeset"
            work.mkdir()
            files = render_solve_sheet(packet, selected, assets, work=work, out_dir=stage, strict=strict)
            if with_submit_pack:
                _submit_pack(files, selected, stage, out, target)
        manifest = packet_stage / "packet.json"
        manifest.write_text(json.dumps(packet, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        moves = []
        assets_dir = target / "assets"
        if solve_output_path(assets_dir) != assets_dir:
            raise PermissionError("素材目录指向其他位置")
        assets_dir.mkdir(exist_ok=True)
        if packet_dir.resolve() != target:
            for rel, src in assets.items():
                copy = packet_stage / rel
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, copy)
                moves.append((copy, target / rel))
        paths = {key: str(out / path.name) for key, path in files.items()}
        moves.extend((src, out / src.name) for src in files.values())
        moves.append((manifest, target / "packet.json"))
        # 重跑时移除此前生成的互斥格式及多余页图，其他用户文件保留。
        previous = {"参考解答.pdf", "参考解答.html", "参考解答.docx", "题单.md", "提交图片包",
                    "可选-粘贴用文本.txt", "提交步骤.txt", "delivery-manifest.json"}
        obsolete = [out / name for name in previous - {p.name for p in files.values()}]
        _publish_sheet(moves, obsolete, stage)
    return {"course_slug": packet["course_slug"], "packet_dir": str(target), "packet_json_path": str(target / "packet.json"),
            "stage": packet["stage"], "human_confirmed": human_confirmed, "range_filter": packet["range_filter"],
            "question_count": len(selected), "artifacts": paths, "degraded": "html" in files,
            "warnings": ["缺少 Typst，已导出离线 HTML。"] if "html" in files else []}

"""Typst 刷题卷与考点解析卷的排版及编译。"""

from __future__ import annotations

import json
import re
import subprocess
from contextlib import ExitStack
from uuid import uuid4

from PIL import Image

from ... import config
from .. import quiz_service
from .store import (
    _KIND_LABEL, _publish_exam_files, export_url, list_questions, paper_dir, relative_path,
    require_course, require_paper, safe_path, stored_path,
)


def _typ_string(value: str) -> str:
    """编码为 Typst 字符串字面量，所有题目内容都只作为字符串显示。"""
    # 保留引号、反斜线和换行的转义形式；控制字符不能出现在 Typst 源码中。
    printable = "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in value)
    return json.dumps(printable, ensure_ascii=False)


def _typ_text(value: str) -> str:
    """将文本中的换行转换为真实排版换行，数学及标记字符一律按原文显示。"""
    return "#linebreak()".join(f"#text({_typ_string(line)})" for line in value.splitlines() or [""])


def _typ_source(paper, course, questions, solution):
    """排印可搜索的中文试卷，答案卷在相同题面下附章节、答案及解析。"""
    version = "考点与解析对照卷" if solution else "纯净印刷刷题卷"
    title = _typ_text(paper["title"])
    header = _typ_text(course["name"])
    school = re.search(r"[\u4e00-\u9fff]{2,12}(?:大学|学院)", paper["title"])
    institution = school[0] if school else "学校：________________"
    meta = "    ".join(filter(None, [institution, course["name"], paper["exam_year"], paper["semester"]]))
    parts = [
        '#set text(font: ("Noto Sans CJK SC", "Microsoft YaHei"), lang: "zh", size: 10.5pt)',
        '#set par(justify: false, leading: 0.62em)',
        '#set page(paper: "a4", margin: (x: 20mm, top: 22mm, bottom: 20mm),',
        f'  header: [#set text(size: 8.5pt, fill: luma(85))\n{header} #h(1fr) {version} #line(length: 100%, stroke: 0.45pt)],',
        '  footer: context align(center)[#text(size: 9pt, fill: luma(80))[第 #counter(page).display() 页]])',
        f'#align(center)[#text(size: 16pt, weight: "bold")[{title}]\n#linebreak() #text(size: 12pt)[{version}]]',
        '#v(2mm)', _typ_text(meta),
        '#linebreak() 姓名：#box(width: 34mm, stroke: (bottom: 0.55pt))[]'
        '　 学号：#box(width: 46mm, stroke: (bottom: 0.55pt))[]',
    ]
    grouped = {}
    for q in questions:
        grouped.setdefault(q.question_type, []).append(q)
    for idx, (kind, group) in enumerate(grouped.items()):
        label = "一二三四五六"[idx] + "、" + _KIND_LABEL[kind]
        parts.append(f'#block(sticky: true, above: 5mm, below: 2mm)[#text(size: 12pt, weight: "bold")[{label}]]')
        for q in group:
            number = q.question_no or str(q.order_index)
            parts.append(f'#block(above: 2.5mm)[#text(weight: "bold")[{_typ_text(number)}.]　{_typ_text(q.stem)}]')
            for option in q.options:
                parts.append(f'#pad(left: 5mm)[#grid(columns: (7mm, 1fr), [{_typ_text(option.key)}.], [{_typ_text(option.text)}])]')
            for stored in q.figure_paths:
                path = stored_path(stored)
                if path.parent != paper_dir(q.course_slug, q.paper_id) / "figures" or path.suffix.lower() != ".png":
                    raise PermissionError("配图必须位于本卷的配图目录")
                with Image.open(path) as figure:
                    width = min(120, 62 * figure.width / figure.height, figure.width * 25.4 / 150)
                parts.append(f'#align(center)[#image({_typ_string("/" + relative_path(path))}, width: {width:.2f}mm)]')
            if solution:
                card = [
                    _typ_text("考点　" + (q.chapter_label or "待标注")),
                    _typ_text("参考答案　" + (q.answer_text or "原卷未附答案")),
                    _typ_text("解析　" + (q.analysis_text or "原卷未附解析")),
                ]
                parts.append('#block(width: 100%, inset: 3mm, stroke: (left: 1.3pt + luma(95)), fill: luma(247))['
                             + '#linebreak()'.join(card) + ']')
            elif kind in ("calc", "proof", "short_answer"):
                parts.append('#v(4.8cm)')
    return "\n\n".join(parts) + "\n"


def build_track2_typst_pdfs(conn, slug: str, paper_id: int) -> dict:
    """编译并验证两种 A4 试卷；两份文件均生成后发布对应数据库路径。"""
    paper = require_paper(conn, slug, paper_id)
    questions = list_questions(conn, slug, paper_id)
    if not questions:
        raise ValueError("请先提取题目再生成重排试卷")
    course = require_course(conn, slug)
    directory = paper_dir(slug, paper_id)
    root = config.get_data_dir()
    staged = {}
    published = {}
    try:
        for label in ("clean", "solution"):
            src = safe_path(directory / f"track2_{label}.typ")
            pdf = safe_path(root / "exports" / f"past_exam_{slug}_{paper_id}_track2_{label}.pdf")
            token = uuid4().hex
            tmp_src = safe_path(directory / f".{token}.typ")
            tmp_pdf = safe_path(pdf.parent / f".{token}.pdf")
            staged[src], staged[pdf] = tmp_src, tmp_pdf
            tmp_src.write_text(_typ_source(paper, course, questions, label == "solution"), encoding="utf-8")
            try:
                result = subprocess.run(["typst", "compile", "--root", str(root), str(tmp_src), str(tmp_pdf)],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=120, check=False,
                                        **config.subprocess_window_kwargs())
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                raise ValueError("Typst 编译器不可用或编译超时") from exc
            if result.returncode != 0 or not tmp_pdf.is_file() or not tmp_pdf.stat().st_size:
                raise ValueError("Typst 未能生成有效的试卷 PDF")
            published[label] = relative_path(pdf)
        with ExitStack() as publication, conn:
            quiz_service._write_lock(conn)
            if questions != list_questions(conn, slug, paper_id):
                raise ValueError("编译期间题目已更新，请重新生成双卷")
            publication.enter_context(_publish_exam_files(staged))
            conn.execute("""UPDATE past_exam_papers SET track2_clean_pdf_path=?,track2_solution_pdf_path=?,
                             updated_at=CURRENT_TIMESTAMP WHERE id=?""", (published["clean"], published["solution"], paper_id))
    finally:
        for path in staged.values():
            safe_path(path).unlink(missing_ok=True)
    return {"paper_id": paper_id, "question_count": len(questions),
            "clean_pdf_path": str(stored_path(published["clean"])), "clean_pdf_url": export_url(published["clean"]),
            "solution_pdf_path": str(stored_path(published["solution"])), "solution_pdf_url": export_url(published["solution"])}

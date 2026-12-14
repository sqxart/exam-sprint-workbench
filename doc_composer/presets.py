"""题库、手机通读与分章批注的专用排版。"""

from __future__ import annotations

import html
import json
import re
import unicodedata
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

import pymupdf

from .composer import (
    _PAGE_DIMENSIONS_PT,
    DependencyMissingError,
    _compile_typst,
    _compose_workspace,
    _extract_item_text,
    _typ_str,
    _typ_text,
    parse_page_ranges,
)
from .fonts import FontSpec
from .models import ComposeItem, ComposeOptions

_TYPES = {
    "单选": ("single", "single_choice", "单选题", "选择题"),
    "多选": ("multi", "multiple", "multiple_choice", "多选题"),
    "判断": ("judge", "boolean", "true_false", "判断题", "是非题"),
    "填空": ("blank", "fill_blank", "填空题"),
    "计算": ("calc", "calculation", "计算题"),
    "简答": ("short", "short_answer", "简答题"),
    "主观": ("subjective", "主观题", "问答题", "论述题", "解答题"),
    "证明": ("proof", "证明题"),
}
_TYPE_NAMES = {alias: label for label, aliases in _TYPES.items() for alias in (label, *aliases)}
_TYPE_PREFIX = re.compile(r"^[【\[(（]([^】\])）]+)[】\])）]\s*")
_QUESTION_NO = re.compile(r"^(?:\d+[.．、)）]\s*|第\s*\d+\s*题\s*[:：.、]?\s*)(?=\S)")
_OPTION = re.compile(r"^(?:(\[[✓√xX ]\]|[☑☐])\s*)?([A-Za-zＡ-Ｚａ-ｚ])[.．、:：)）]\s*(.+)")
_KEY_SEPARATOR = re.compile(r"[\s,、;/|()\[\]【】.。]+")
_FIELD = re.compile(r"^(?:【(题型|(?:正确|参考|标准)?答案|解析|详解|解答)】\s*[:：]?|(题型|(?:正确|参考|标准)?答案|解析|详解|解答)\s*[:：])\s*(.*)$")
_PREFACE = re.compile(r"^(?:目录|目\s+录|前言|序言|导言|导读|使用说明|导出说明)(?:\s*[:：].*)?$")
_SOURCE = re.compile(r"^(?:生成时间|生成于|收录条目|类型|来源(?:/定位)?|资料来源|出处|定位|页码)\s*[:：]")
_CHAPTER = re.compile(r"^(?:第\s*([零〇一二两三四五六七八九十百\d]+)\s*章|ch(?:apter)?\s*0*(\d+))(?!\d)", re.I)
_CHINESE_DIGITS = dict(zip("零一二三四五六七八九", range(10), strict=True)) | {"〇": 0, "两": 2}
_MOBILE_HIGHLIGHT = re.compile(r"^(?:核心口令|(?:核心)?考点|逐段译文|精炼笔记)(?:\s*[:：]|$)")


@dataclass(slots=True)
class _Question:
    """单道题的题面、选项和可用答复。"""

    kind: str = ""
    stem: list[str] = field(default_factory=list)
    options: list[tuple[str, str]] = field(default_factory=list)
    answer: Any = None
    marked: set[str] = field(default_factory=set)


@dataclass(slots=True)
class _Block:
    """各渲染器共享的段落及排版角色。"""

    text: str
    style: str = "text"


def _plain(text: str) -> str:
    """清理常见 Markdown 行内标记并保留链接文字及公式。"""
    text = re.sub(r"!?\[([^\]]+)]\([^)]+\)", r"\1", text)
    return re.sub(r"\*\*([^*]+)\*\*|__([^_]+)__|`([^`]+)`", lambda m: next(g for g in m.groups() if g is not None), text)


def _line(raw: str) -> tuple[str, bool]:
    """去掉标题、引用或无序列表外壳，返回正文和标题标记。"""
    line = re.sub(r"^(?:>\s*)+", "", raw.strip())
    heading = re.match(r"^#{1,6}\s+", line)
    if heading:
        line = line[heading.end():].strip()
    return _plain(re.sub(r"^[-*•]\s+", "", line)), bool(heading)


def _typed_stem(line: str) -> tuple[str, str]:
    """识别简写、全称和带括号的题型前缀。"""
    label = _TYPE_NAMES.get(line)
    if label:
        return label, ""
    match = _TYPE_PREFIX.match(line) or re.match(r"^([^：:]+)\s*[:：]\s*", line)
    if match and (label := _TYPE_NAMES.get(match[1].strip().lower())):
        return label, line[match.end():]
    return "", line


def _question_start(line: str) -> tuple[bool, str, str]:
    """统一识别题号在题型前后的两种题头。"""
    number = _QUESTION_NO.match(line)
    kind, stem = _typed_stem(line[number.end():] if number else line)
    if kind and not number:
        number = _QUESTION_NO.match(stem)
        if number:
            stem = stem[number.end():]
    return bool(number), kind, stem


def _parse_questions(body: str, *, split_questions: bool = True, default_kind: str = "") -> list[_Question]:
    """按题号、选项与答案标记解析题库文本，过滤目录及来源、解析块。"""
    questions = []
    current = _Question()
    section_kind = default_kind
    skipping_section = False
    skipping_detail = False

    def finish() -> None:
        if current.stem:
            questions.append(current)

    for raw in body.splitlines():
        line, heading = _line(raw)
        if not line or re.fullmatch(r"[-*_]{3,}|<a\b[^>]*></a>", line):
            continue
        if _PREFACE.fullmatch(line):
            finish()
            current = _Question()
            skipping_section = True
            continue
        numbered, kind, stem = _question_start(line)
        if skipping_section:
            if not (heading or kind or (numbered and not re.search(r"\]\(#|\.{3,}\s*\d+$", raw))):
                continue
            skipping_section = False
            skipping_detail = False
        if _SOURCE.match(line):
            # 只跳过引用块后续行，紧随其后的选项仍属于题目。
            skipping_detail = raw.lstrip().startswith(">")
            continue
        if match := _FIELD.match(line):
            label, value = match[1] or match[2], match[3]
            skipping_detail = label != "题型"
            if label == "题型":
                if current.stem:
                    finish()
                    current = _Question()
                current.kind = _TYPE_NAMES.get(value.lower(), value)
            elif label.endswith("答案") and value and current.answer is None:
                current.answer = value
            continue
        if (numbered or kind) and (split_questions or not current.stem):
            if numbered or stem:
                finish()
                current = _Question(kind=kind or section_kind or (current.kind if not current.stem else ""))
            else:
                finish()
                section_kind = kind
                current = _Question(kind=kind)
            skipping_detail = False
            if stem:
                current.stem.append(stem)
            continue
        if match := _OPTION.match(line):
            mark, key, text = match.groups()
            key = unicodedata.normalize("NFKC", key).upper()
            current.options.append((key, text))
            if mark not in (None, "[ ]", "☐"):
                current.marked.add(key)
            skipping_detail = False
        elif skipping_detail and not heading:
            continue
        elif heading and not current.stem:
            skipping_detail = False
        else:
            current.stem.append(line)
    finish()
    return questions


def _structured_question(data: dict[str, Any], body: str) -> _Question:
    """优先取结构化字段，并兼容文本或旧版简写选项。"""
    stem = str(data.get("stem") or body)
    parsed = _parse_questions(stem, split_questions=False)
    question = parsed[0] if parsed else _Question()
    raw_kind = str(data.get("question_type") or data.get("type") or "").strip().lower()
    question.kind = _TYPE_NAMES.get(raw_kind, raw_kind) or question.kind
    for key in ("answer", "is_correct", "selected_answer", "user_answer"):
        value = data.get(key)
        if value is not None and value != "" and value != []:
            question.answer = value
            break
    if data.get("options"):
        question.options = []
        options = data["options"]
        if isinstance(options, dict):
            question.options = [(str(key).upper(), _plain(str(text))) for key, text in options.items()]
        else:
            for index, option in enumerate(options):
                if isinstance(option, dict):
                    key, text = option.get("key"), option.get("text", "")
                else:
                    match = _OPTION.match(str(option))
                    key, text = (match[2], match[3]) if match else (None, option)
                default_key = chr(65 + index) if index < 26 else str(index + 1)
                question.options.append((unicodedata.normalize("NFKC", str(key or default_key)).upper(), _plain(str(text))))
    return question


def _answer_parts(answer: Any) -> list[str]:
    """还原 JSON 答案并按原顺序返回各答项。"""
    if isinstance(answer, str):
        try:
            decoded = json.loads(answer)
        except json.JSONDecodeError:
            decoded = answer
        # 原始文本可能是带前导零或精度的数值，保留其写法。
        if decoded is None or isinstance(decoded, (str, list, bool)):
            answer = decoded
    if answer is None:
        return []
    parts = answer if isinstance(answer, list) else [answer]
    return [str(part).strip() for part in parts if part is not None and str(part).strip()]


def _verdict(parts: list[str]) -> str:
    """把常见判断答案归一为题干末尾的对错标记。"""
    if not parts:
        return ""
    value = parts[0].strip("【】()（）[]。 ").casefold()
    if value in ("对", "正确", "t", "true", "是", "1", "√", "✓", "✔"):
        return "【对】"
    if value in ("错", "错误", "f", "false", "否", "0", "×", "✗", "✘"):
        return "【错】"
    return ""


def _selected_keys(parts: list[str], options: list[tuple[str, str]]) -> set[str]:
    """匹配答案键、连写多选键或与选项一致的答案文本。"""
    keys = {key for key, _ in options}
    selected = set()
    for part in parts:
        normalized = unicodedata.normalize("NFKC", part).upper()
        matched = {key for key, text in options if text == part}
        tokens = [token for token in _KEY_SEPARATOR.split(normalized) if token]
        if not matched and tokens and all(token in keys or all(char in keys for char in token) for token in tokens):
            for token in tokens:
                matched.update([token] if token in keys else token)
        if not matched and (option := _OPTION.match(normalized)):
            matched.add(option[2])
        selected.update(matched & keys)
    return selected


def _quiz_blocks(items: list[ComposeItem]) -> list[_Block]:
    """用相同的题序与勾选结果生成 Word、PDF 和降级 HTML。"""
    blocks: list[_Block] = []
    number = 0
    for item in items:
        body = _extract_item_text(item)
        _, title_kind, _ = _question_start(item.title)
        questions = ([_structured_question(item.structured, body)] if item.structured
                     else _parse_questions(body, default_kind=title_kind))
        for question in questions:
            if not question.stem:
                continue
            number += 1
            parts = _answer_parts(question.answer)
            keyed = _selected_keys(parts, question.options)
            stem = "\n".join(question.stem)
            kind = question.kind
            if not kind and (stem.endswith(("【对】", "【错】")) or (not question.options and _verdict(parts) and parts[0] not in ("0", "1"))):
                kind = "判断"
            if not kind and question.options:
                kind = "多选" if len(keyed) > 1 else "单选"
            if kind == "判断":
                suffix = re.search(r"【[对错]】$", stem)
                verdict = _verdict(parts) or (suffix[0] if suffix else "")
                stem = re.sub(r"\s*【[对错]】$", "", stem) + verdict
            label = f"[{kind}] " if kind else ""
            blocks.append(_Block(f"{number}. {label}{stem}", "question"))
            if question.options and kind != "判断":
                selected = keyed or question.marked
                for key, text in question.options:
                    mark = "[✓]" if key in selected else "[ ]"
                    blocks.append(_Block(f"{mark} {key}. {text}", "option"))
            elif parts and kind != "判断":
                answer = re.sub(r"^(?:参考|正确|标准)?答案\s*[:：]\s*", "", "；".join(parts))
                blocks.append(_Block(f"答案：{' '.join(answer.splitlines())}", "answer"))
    return blocks


def _mobile_blocks(items: list[ComposeItem], title: str) -> list[_Block]:
    """提取移动端正文，并标记口令、考点、译文和笔记段落。"""
    blocks = [_Block(title, "title")]
    for item in items:
        if item.title != title:
            blocks.append(_Block(item.title, "heading"))
        for raw in _extract_item_text(item).splitlines():
            text, heading = _line(raw)
            if not text or _PREFACE.fullmatch(text) or _SOURCE.match(text) or text == item.title:
                continue
            if _MOBILE_HIGHLIGHT.match(text):
                blocks.append(_Block(text, "highlight"))
            elif not re.fullmatch(r"[-*_`]{3,}", text):
                blocks.append(_Block(text, "section" if heading else "text"))
    return blocks


def _typst_source(blocks: list[_Block], font: FontSpec, *, mobile: bool = False) -> str:
    """为三种预设共享安全文本节点，按版式配置纸张、字号与标题。"""
    fonts = (font.family, "Microsoft YaHei", "SimSun", "Noto Sans CJK SC", "Segoe UI Symbol", "DejaVu Sans")
    font_list = ", ".join(_typ_str(family) for family in dict.fromkeys(fonts))
    layout = 'width: 105mm, height: 186mm, margin: (x: 8mm, top: 10mm, bottom: 10mm)' if mobile else (
        'paper: "a4", margin: (x: 16mm, top: 14mm, bottom: 16mm)'
    )
    parts = [
        f"#set page({layout})",
        f'#set text(font: ({font_list}), lang: "zh", size: {"13.5pt" if mobile else "10.5pt"}, fill: rgb("#141414"))',
        f'#set par(leading: {"0.78em" if mobile else "0.62em"}, spacing: {"0.60em" if mobile else "0.35em"})',
    ]
    for block in blocks:
        text = _typ_text(block.text)
        if block.style == "heading" and not mobile:
            parts.append(f"= {text}")
        elif block.style == "title":
            parts.append(f'#block(width: 100%, inset: 3mm, fill: rgb("#14343c"))[#text(size: 17pt, fill: white, weight: "bold")[{text}]]')
        elif block.style == "highlight":
            parts.append(f'#block(width: 100%, breakable: true, inset: 2mm, fill: rgb("#e8f3f1"), stroke: (left: 2pt + rgb("#16554e")))[#strong[{text}]]')
        elif block.style in ("heading", "section"):
            parts.append(f'#block(sticky: true)[#text(fill: rgb("#16554e"), weight: "bold")[{text}]]')
        elif block.style == "question":
            parts.append(f'#block(sticky: true, above: 0.68em)[#strong[{text}]]')
        elif block.style in ("option", "answer"):
            parts.append(f"#pad(left: 3mm)[{text}]")
        else:
            parts.append(f"#par[{text}]")
    return "\n\n".join(parts) + "\n"


def _html_body(blocks: list[_Block]) -> str:
    """为离线浏览与 PyMuPDF 排印生成安全的纯文本节点。"""
    tags = {"title": "h1", "heading": "h2", "section": "h3"}
    return "\n".join(
        f'<{tag} class="{block.style}">{html.escape(block.text).replace(chr(10), "<br>")}</{tag}>'
        for block in blocks
        for tag in [tags.get(block.style, "p")]
    )


def _offline_html(blocks: list[_Block], title: str, *, mobile: bool = False) -> str:
    """输出无网络资源的紧凑题库或窄幅高对比 HTML。"""
    width, size = ("420px", "13.5pt") if mobile else ("820px", "10.5pt")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title><style>
body {{ margin: 0; color: #141414; background: white; font: {size}/1.5 "Microsoft YaHei", "SimSun", sans-serif; }}
main {{ box-sizing: border-box; max-width: {width}; margin: auto; padding: 14px 16px; overflow-wrap: anywhere; }}
h1, h2, h3 {{ margin: 0.8em 0 0.35em; font-size: 1.12em; color: #16554e; }}
h1 {{ margin-top: 0; color: white; background: #14343c; padding: 0.45em 0.6em; }}
p {{ margin: 0.35em 0; }}
.highlight {{ background: #e8f3f1; border-left: 3px solid #16554e; padding: 0.3em 0.55em; font-weight: bold; }}
.question {{ margin-top: 0.65em; font-weight: bold; break-after: avoid; }}
.option, .answer {{ margin: 0.18em 0 0.18em 1em; }}
</style></head><body><main>
{_html_body(blocks)}
</main></body></html>
"""


def _quiz_docx(blocks: list[_Block], options: ComposeOptions, target: Path) -> None:
    """直接写出紧凑的 Word 题库，显式声明东亚字体与勾选符号字体。"""
    from docx import Document
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt

    document = Document()
    document.core_properties.title = options.title
    section = document.sections[0]
    width, height = _PAGE_DIMENSIONS_PT.get(options.paper, _PAGE_DIMENSIONS_PT["A4"])
    section.page_width, section.page_height = Pt(width), Pt(height)
    section.top_margin = section.bottom_margin = Mm(14)
    section.left_margin = section.right_margin = Mm(16)
    normal = document.styles["Normal"]
    normal.font.name = "Microsoft YaHei"
    normal.font.size = Pt(10.5)
    normal.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    normal.paragraph_format.space_after = Pt(2)
    normal.paragraph_format.line_spacing = 1.18
    for block in blocks:
        paragraph = document.add_paragraph()
        if block.style == "question":
            paragraph.paragraph_format.space_before = Pt(6)
            paragraph.paragraph_format.keep_with_next = True
            paragraph.add_run(block.text).bold = True
        else:
            paragraph.paragraph_format.left_indent = Mm(3)
            if block.style == "option":
                paragraph.add_run(block.text[:3]).font.name = "Segoe UI Symbol"
                paragraph.add_run(block.text[3:])
            else:
                paragraph.add_run(block.text)
    document.save(target)


def _chapter(item: ComposeItem) -> tuple[str, str]:
    """从明确章名、锚点或标题归章，统一中英文数字章节键。"""
    explicit = (item.chapter_label or str(item.structured.get("chapter") or "")).strip()
    for candidate in ([explicit] if explicit else [item.anchor, item.title]):
        match = _CHAPTER.match(unicodedata.normalize("NFKC", candidate.strip()))
        if not match:
            continue
        chinese, digits = match.groups()
        if digits or chinese.isdecimal():
            number = int(digits or chinese)
        else:
            number = pending = 0
            for char in chinese:
                if char in "十百":
                    number += (pending or 1) * (10 if char == "十" else 100)
                    pending = 0
                else:
                    pending = pending * 10 + _CHINESE_DIGITS.get(char, 0)
            number += pending
        return f"chapter:{number}", explicit or f"第{number}章"
    return explicit or "未分章资料", explicit or "未分章资料"


def _chapter_blocks(items: list[ComposeItem]) -> list[_Block]:
    """标记章内条目和题头，使合订本能定位至对应页。"""
    blocks: list[_Block] = []
    for item in items:
        stem = str(item.structured.get("stem") or "").strip().splitlines()
        title = item.title if not stem or not item.title.startswith("真题/练习 #") else f"{item.title} · {_plain(stem[0])[:64]}"
        blocks.append(_Block(title, "heading"))
        for raw in _extract_item_text(item).splitlines():
            text, heading = _line(raw)
            numbered, kind, stem_text = _question_start(text)
            if text:
                question_heading = item.kind != "question" and (numbered or bool(kind and stem_text))
                blocks.append(_Block(text, "heading" if question_heading else "section" if heading else "text"))
    return blocks


def _fallback_chapter_pdf(blocks: list[_Block], target: Path) -> list[list[Any]]:
    """用 PyMuPDF 分页渲染 A4 文本并记录各标题实际所在页。"""
    paper = pymupdf.paper_rect("a4")
    text_rect = paper + (45, 40, -45, -45)
    story = pymupdf.Story(
        html='<html lang="zh-CN"><body>' + _html_body(blocks) + "</body></html>",
        user_css="body { font-size: 10.5pt; } h2 { font-size: 13pt; break-after: avoid; } p { margin: 0.25em 0; }",
    )
    toc: list[list[Any]] = []

    def position(element: Any) -> None:
        if element.heading == 2 and element.open_close & 1:
            toc.append([1, element.text, element.page_num])

    writer = pymupdf.DocumentWriter(str(target))
    try:
        story.write(writer, lambda *_: (paper, text_rect, None), positionfn=position)
    finally:
        writer.close()
    return toc


def _insert_original(document: pymupdf.Document, item: ComposeItem) -> None:
    """按指定顺序提取原件，非 A4 页等比排入 A4。"""
    width, height = _PAGE_DIMENSIONS_PT["A4"]
    with pymupdf.open(item.source_path) as source:
        pages = parse_page_ranges(item.page_ranges, source.page_count)
        for index in pages:
            original = source[index]
            if original.rotation == 0 and abs(original.rect.width - width) < 1 and abs(original.rect.height - height) < 1:
                document.insert_pdf(source, from_page=index, to_page=index)
            else:
                page = document.new_page(width=width, height=height)
                if original.get_contents():
                    page.show_pdf_page(page.rect + (8, 8, -8, -24), source, index, rotate=-original.rotation)


def _render_chapter(items: list[ComposeItem], target: Path, font: FontSpec, typst: str | None) -> None:
    """交错拼装原件与文本，保存章内准确的条目书签。"""
    def is_original(item: ComposeItem) -> bool:
        return bool(item.source_path and item.source_path.suffix.lower() == ".pdf" and item.source_path.is_file())

    toc = []
    with pymupdf.open() as chapter:
        for original, group in groupby(items, key=is_original):
            if original:
                for item in group:
                    toc.append([1, item.title, chapter.page_count + 1])
                    _insert_original(chapter, item)
                continue
            blocks = _chapter_blocks(list(group))
            text_pdf = target.with_name("chapter-text.pdf")
            if typst:
                _compile_typst(_typst_source(blocks, font), typst, font, text_pdf)
            else:
                text_toc = _fallback_chapter_pdf(blocks, text_pdf)
            with pymupdf.open(text_pdf) as text_doc:
                if typst:
                    text_toc = text_doc.get_toc()
                toc.extend([1, title, chapter.page_count + page] for _, title, page in text_toc)
                chapter.insert_pdf(text_doc)
            text_pdf.unlink()
        chapter.set_toc(toc)
        chapter.save(target, garbage=3, deflate=True)


def _chapter_bundle(items: list[ComposeItem], main: Path, font: FontSpec, typst: str | None) -> list[Path]:
    """依出现顺序输出分章 PDF、带统一页码的合订本与 ZIP。"""
    groups: dict[str, tuple[str, list[ComposeItem]]] = {}
    for item in items:
        key, label = _chapter(item)
        groups.setdefault(key, (label, []))[1].append(item)

    chapters = []
    toc = []
    with pymupdf.open() as book:
        for index, (label, members) in enumerate(groups.values(), 1):
            safe = re.sub(r"[^\w-]+", "_", label).strip("_")[:40] or "chapter"
            chapter = main.with_name(f"{main.stem}_ch{index:02d}_{safe}.pdf")
            _render_chapter(members, chapter, font, typst)
            chapters.append(chapter)
            with pymupdf.open(chapter) as source:
                start = book.page_count
                toc.append([1, label, start + 1])
                toc.extend([2, title, start + page] for _, title, page in source.get_toc())
                book.insert_pdf(source)
        book.set_toc(toc)
        for index, page in enumerate(book, 1):
            footer = pymupdf.Rect(0, page.rect.height - 23, page.rect.width, page.rect.height - 5)
            page.insert_textbox(footer, f"第 {index} 页 / 共 {book.page_count} 页", fontname="china-s",
                                fontsize=8.5, color=(0.35, 0.35, 0.35), align=pymupdf.TEXT_ALIGN_CENTER)
        book.save(main, garbage=3, deflate=True)
    archive = main.with_name(f"{main.stem}_bundle.zip")
    with ZipFile(archive, "w", compression=ZIP_DEFLATED) as zipped:
        for path in [*chapters, main]:
            zipped.write(path, path.name)
    return [*chapters, archive]


def render_preset(
    items: list[ComposeItem], options: ComposeOptions, requested: str, target: Path, font: FontSpec, typst: str | None,
) -> tuple[Path, str, list[str], list[dict[str, str]]]:
    """先完成整套预设的渲染，再发布主文件与配套文件。"""
    needs_typst = options.preset != "mobile-commute" or requested != "html"
    if needs_typst and not typst and options.strict:
        raise DependencyMissingError("缺少 Typst，无法在严格模式下导出预设 PDF")

    warnings = []
    extras = []
    actual = requested
    if needs_typst and not typst:
        if options.preset == "chapter-split-bundle":
            warnings.append("未检测到 Typst，文字资料已使用 PyMuPDF 排版为 A4 PDF")
        else:
            warnings.append("未检测到 Typst，PDF 已降级为离线 HTML")
            if requested == "pdf":
                actual = "html"

    with _compose_workspace(target.parent) as work:
        main = work / target.with_suffix(".pdf" if actual == "merge_pdf" else f".{actual}").name
        if options.preset == "chapter-split-bundle":
            extras = _chapter_bundle(items, main, font, typst)
        elif options.preset == "concise-quiz":
            blocks = _quiz_blocks(items)
            if not blocks:
                raise ValueError("所选资料中没有可排版的题目内容")
            docx = main.with_suffix(".docx")
            companion = main.with_suffix(".pdf" if typst else ".html")
            _quiz_docx(blocks, options, docx)
            if typst:
                _compile_typst(_typst_source(blocks, font), typst, font, companion)
            else:
                companion.write_text(_offline_html(blocks, options.title), encoding="utf-8")
            extras = [companion if main == docx else docx]
        else:
            blocks = _mobile_blocks(items, options.title)
            if actual == "pdf" and typst:
                _compile_typst(_typst_source(blocks, font, mobile=True), typst, font, main)
            else:
                main.write_text(_offline_html(blocks, options.title, mobile=True), encoding="utf-8")

        # 逐一原子替换已完成的文件，主文件最后发布。
        for path in [*extras, main]:
            path.replace(target.parent / path.name)
    return target.parent / main.name, actual, warnings, [
        {"kind": path.suffix[1:], "filename": path.name, "path": str(target.parent / path.name), "download_url": ""}
        for path in extras
    ]

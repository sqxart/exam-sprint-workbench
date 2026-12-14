"""按题号选择和排印结构化解答。所有格式共享题序、答案速查和配图位置。"""

from __future__ import annotations

import base64
import html
import re
import subprocess
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Mm, Pt, RGBColor
from PIL import Image

from backend.app import config

from .composer import DependencyMissingError, _resolve_tool, _typ_str, _typ_text
from .fonts import detect_cjk_font


def select_packet_questions(packet: dict, *, items_spec: str | None = None, chapter: str | None = None) -> tuple[list, dict]:
    """返回原包顺序的题目及选择记录。单个标记优先精确题号，数字区间使用原始序号。"""
    items, chapter = (items_spec or "").strip(), (chapter or "").strip()
    if items and chapter:
        raise ValueError("题号范围与整章筛选不能同时使用")
    questions = packet["questions"]
    qids = [q["qid"] for q in questions]
    known = set(qids)
    if len(known) != len(qids):
        raise ValueError("题包中存在重复 qid")
    if items:
        wanted = set()
        for token in map(str.strip, items.split(",")):
            if token in known:
                wanted.add(token)
                continue
            match = re.fullmatch(r"(\d+)(?:\s*-\s*(\d+))?", token)
            if not match:
                raise ValueError(f"题号未命中或范围无效：{token!r}")
            first, last = int(match[1]), int(match[2] or match[1])
            if not 1 <= first <= last <= len(qids):
                raise ValueError(f"题号范围越界：{token}（共 {len(qids)} 题）")
            wanted.update(qids[first - 1:last])
        selected = [q for q in questions if q["qid"] in wanted]
        mode = "single" if len(selected) == 1 else "items"
    elif chapter:
        selected = []
        for q in questions:
            stem = q["stem_markdown"].lstrip(" #【[（(")
            prefix = re.split(r"[\n】\]）):：|｜]", stem, maxsplit=1)[0]
            if (chapter.casefold() in (q.get("chapter") or "").casefold()
                    or stem.casefold().startswith(chapter.casefold())
                    or (prefix != stem and chapter.casefold() in prefix.casefold())):
                selected.append(q)
        mode = "chapter"
    else:
        selected, mode = list(questions), "all"
    if not selected:
        raise ValueError(f"此范围没有匹配题目：{items or chapter or '全部'}")
    return selected, {"mode": mode, "spec": items or chapter or None, "selected_qids": [q["qid"] for q in selected]}


_MATH = re.compile(r"(?<!\\)(\$\$)(.+?)\1|(?<![\\$])(\$)([^$\n]+?)\3", re.S)
_SYMBOLS = {
    "lambda": "λ", "approx": "≈", "sum": "∑", "to": "→", "rightarrow": "→", "leftarrow": "←",
    "Rightarrow": "⇒", "Leftrightarrow": "⇔", "infty": "∞", "pi": "π", "alpha": "α", "beta": "β",
    "gamma": "γ", "delta": "δ", "epsilon": "ε", "varepsilon": "ϵ", "zeta": "ζ", "eta": "η",
    "theta": "θ", "iota": "ι", "kappa": "κ", "mu": "μ", "nu": "ν", "xi": "ξ", "rho": "ρ",
    "sigma": "σ", "tau": "τ", "phi": "φ", "varphi": "ϕ", "chi": "χ", "psi": "ψ", "omega": "ω",
    "Delta": "Δ", "Sigma": "Σ", "Omega": "Ω", "Phi": "Φ", "Psi": "Ψ", "Gamma": "Γ",
    "le": "≤", "leq": "≤", "ge": "≥", "geq": "≥", "neq": "≠", "ne": "≠", "pm": "±", "mp": "∓",
    "times": "×", "div": "÷", "cdot": "⋅", "int": "∫", "sim": "∼", "equiv": "≡", "propto": "∝",
    "in": "∈", "notin": "∉", "subset": "⊂", "subseteq": "⊆", "cup": "∪", "cap": "∩",
    "forall": "∀", "exists": "∃", "partial": "∂", "nabla": "∇", "%": "%", "quad": " ", "qquad": "  ",
}


def _formula(source: str, typst: bool) -> str:
    """只从已识别的标记生成公式。未知命令、缺括号等局部保留原式文本。"""
    tokens = deque(re.findall(r"\\[A-Za-z]+|\\.|[0-9]+(?:\.[0-9]+)?|[A-Za-z]+|\s+|.", source, re.S))

    def group(nested=False):
        """递归转换一组公式标记，同时保留未分组脚本的边界。"""
        pieces = []
        previous = ""
        while tokens:
            token = tokens.popleft()
            if typst and previous in ("_", "^"):
                atom = _SYMBOLS.get(token[1:], "") if token.startswith("\\") else token
                if len(atom) == 1 and (atom.isalnum() or token.startswith("\\") and not atom.isspace()):
                    # 将后面的括号留在脚本外，避免 Typst 把它当作脚本原子的函数参数。
                    if tokens and tokens[0] == "(":
                        tokens.appendleft(" ")
                    elif len(tokens) > 1 and tokens[0].isspace() and tokens[1] == "(":
                        tokens[0] = " "
            previous = token
            if token == "}":
                if nested:
                    return "".join(pieces)
                raise ValueError
            if token == "{":
                pieces.append("(" + group(True) + ")")
            elif token in (r"\frac", r"\dfrac", r"\tfrac", r"\sqrt", r"\text", r"\mathrm", r"\bar", r"\overline", r"\hat", r"\widehat"):
                if not tokens or tokens.popleft() != "{":
                    raise ValueError
                if token in (r"\text", r"\mathrm"):
                    literal = []
                    while tokens:
                        part = tokens.popleft()
                        if part == "}":
                            break
                        literal.append(part)
                    else:
                        raise ValueError
                    text = "".join(literal)
                    pieces.append(_typ_str(text) if typst else text)
                elif token == r"\sqrt":
                    pieces.append(("sqrt(" if typst else "√(") + group(True) + ")")
                elif token in (r"\bar", r"\overline"):
                    inner = group(True)
                    pieces.append(f"overline({inner})" if typst else f"{inner}̄")
                elif token in (r"\hat", r"\widehat"):
                    inner = group(True)
                    pieces.append(f"hat({inner})" if typst else f"{inner}̂")
                else:
                    top = group(True)
                    if not tokens or tokens.popleft() != "{":
                        raise ValueError
                    bottom = group(True)
                    pieces.append(f"frac({top},{bottom})" if typst else f"({top})/({bottom})")
            elif token.startswith("\\"):
                name = token[1:]
                if name in _SYMBOLS:
                    pieces.append(_SYMBOLS[name])
                elif name in ("lim", "sin", "cos", "tan", "log", "ln", "exp", "max", "min", "Pr", "Var", "Cov"):
                    pieces.append(name + " ")
                elif name in (",", ";", "!", " ", "left", "right", "Big", "big", "bigg", "Bigg", "displaystyle"):
                    pieces.append(" ")
                else:
                    raise ValueError
            elif typst and token.isascii() and token.isalpha() and len(token) > 1:
                pieces.append(" ".join(token))
            elif token.isspace() or token.isalnum() or re.fullmatch(r"\d+\.\d+", token) or token in "()[]_^+-=*/.,<>|":
                pieces.append(token)
            elif typst and not token.isascii():
                pieces.append(_typ_str(token))
            elif not typst:
                pieces.append(token)
            else:
                raise ValueError
        if nested:
            raise ValueError
        return "".join(pieces)

    return group().strip()


def _math_text(text: str, *, typst=False, literal=False) -> str:
    """切分普通正文、行内公式和独立公式，用户文本不作为 Typst 程序执行。"""
    quote = _typ_text if typst else str
    result, start = [], 0
    for m in _MATH.finditer(text):
        result.append(quote(text[start:m.start()]))
        source = (m[2] or m[4]).strip()
        try:
            value = _formula(source, typst and not literal)
            if typst and not literal:
                value = f"$ {value} $" if m[1] else f"${value}$"
            else:
                value = quote(value)
        except (ValueError, RecursionError):
            value = quote(source)
        result.append(value)
        start = m.end()
    result.append(quote(text[start:]))
    return "".join(result)


def submission_text(questions: list) -> str:
    """提取粘贴用规范作答与结论，省略题干、配图和教学详解。"""
    return "\n\n".join(f'{q["qid"]}\n【规范作答】\n{_math_text(q["standard_solution"])}\n'
                       f'【最终答案】{_math_text(q["final_answer"])}' for q in questions) + "\n"


@dataclass
class _Figure:
    """供三种排版器共享的规范化位图。"""

    png: Path
    caption: str
    placement: str
    width_inches: float


def _figures(question: dict, assets: dict[str, Path], work: Path, index: int) -> list[_Figure]:
    """取指定分区配图及旧题包的题干图片，转换为各格式都能内嵌的 PNG。"""
    figures = list(question.get("figures", []))
    explicit = {f["path"] for f in figures}
    for rel in question["assets"]:
        if rel not in explicit and Path(rel).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"}:
            figures.append({"path": rel})
    output = []
    for pos, figure in enumerate(figures):
        image_path = work / f"figure-{index}-{pos}.png"
        with Image.open(assets[figure["path"]]) as image:
            image.convert("RGBA").save(image_path)
            width = min(5.2, image.width / 96, 5.0 * image.width / image.height)
        output.append(_Figure(image_path, figure.get("caption") or "", figure.get("placement") or "stem", width))
    return output


def _sections(question: dict):
    """统一三种版面的正文顺序，允许留空未提供的详解。"""
    yield "stem", "", question["stem_markdown"]
    yield "solution", "【规范作答】", question["standard_solution"]
    yield "explanation", "【详解】", question.get("detailed_explanation") or ""


def _pdf(title, subtitle, rows, paper, work, output, binary):
    """使用原生数学、可跨页蓝框和题号书签排印；无法编译的数学语法回退为可读文本。"""
    font = detect_cjk_font(typst_bin=binary)
    cmd = [binary, "compile", "--root", str(work)]
    if font.font_dir:
        cmd.extend(["--font-path", str(font.font_dir)])
    source = work / "sheet.typ"
    for literal in (False, True):
        def text(value):
            return _math_text(value, typst=True, literal=literal)

        paper_name = {"A4": "a4", "B5": "iso-b5", "Letter": "us-letter"}[paper]
        parts = [f'#set page(paper: "{paper_name}", margin: 18mm, numbering: "1")',
                 f'#set text(font: {_typ_str(font.family)}, lang: "zh", size: 10.5pt)',
                 '#set par(leading: 0.68em)',
                 f'#align(center)[#text(size: 19pt, weight: "bold")[{_typ_text(title)}]]',
                 f'#align(center)[#text(size: 10pt, fill: luma(85))[{_typ_text(subtitle)}]]',
                 '= 答案速查表']
        cells = ",\n".join(f'[{_typ_text(q["qid"])}], [{text(q["final_answer"])}]' for q, _ in rows)
        parts.append('#table(columns: (auto, 1fr), inset: 6pt, stroke: 0.5pt + luma(195), '
                     'fill: (x,y) => if y == 0 {rgb("#e1ebf5")}, table.header([*题号*], [*最终答案*]),' + cells + ')')
        for q, figures in rows:
            parts.append('== ' + _typ_text(q["qid"]))
            for placement, label, body in _sections(q):
                content = text(body)
                if label:
                    content = (f'#block(sticky: true, below: 4pt)[#text(weight: "bold", '
                               f'fill: rgb("#{"2b6cb0" if placement == "solution" else "292e34"}"))[{label}]]\n' + content)
                for f in figures:
                    if f.placement == placement:
                        content += f'\n#align(center)[#image("{f.png.name}", width: {f.width_inches:.3f}in)]'
                        if f.caption:
                            content += f'\n#align(center)[#text(size: 9pt)[{_typ_text(f.caption)}]]'
                style = {"stem": ', inset: 8pt, fill: luma(246)', "explanation": '',
                         "solution": ', inset: 9pt, fill: rgb("#eef4fb"), stroke: (left: 2.5pt + rgb("#2b6cb0"))'}[placement]
                parts.append(f'#block(width: 100%, breakable: true{style})[{content}]')
        source.write_text("\n\n".join(parts), encoding="utf-8")
        proc = subprocess.run([*cmd, str(source), str(output)], capture_output=True, timeout=120,
                              **config.subprocess_window_kwargs())
        if proc.returncode == 0:
            return
    raise ValueError("Typst 无法编译参考解答：" + proc.stderr.decode("utf-8", "replace").splitlines()[0])


def _xml(parent, tag, **attrs):
    """构造 Word 的表格、底纹与边框属性。"""
    node = OxmlElement("w:" + tag)
    for key, value in attrs.items():
        node.set(qn("w:" + key), value)
    parent.append(node)
    return node


def _word(title, subtitle, rows, paper, path):
    """用可编辑的标题、速查表和带底纹段落直接生成 Word。"""
    doc = Document()
    section = doc.sections[0]
    width, height = {"A4": (210, 297), "B5": (176, 250), "Letter": (215.9, 279.4)}[paper]
    section.page_width, section.page_height = Mm(width), Mm(height)
    section.left_margin = section.right_margin = section.top_margin = section.bottom_margin = Mm(18)
    for name in ("Normal", "Title", "Heading 1", "Heading 2", "Caption"):
        style = doc.styles[name]
        style.font.name = "Microsoft YaHei"
        fonts = style.element.get_or_add_rPr().rFonts
        for attr in list(fonts.attrib):
            if attr.lower().endswith("theme"):
                del fonts.attrib[attr]
        fonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    doc.styles["Normal"].font.size = Pt(10.5)
    doc.styles["Title"].font.size = Pt(20)
    doc.add_paragraph(title, "Title").alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_paragraph(subtitle).alignment = WD_ALIGN_PARAGRAPH.CENTER
    doc.add_heading("答案速查表", 1)
    table = doc.add_table(rows=0, cols=2)
    table.style = "Table Grid"
    table.autofit = False
    table.columns[0].width, table.columns[1].width = Mm(30), Mm(width - 66)
    for idx, (qid, answer) in enumerate([("题号", "最终答案"), *((q["qid"], _math_text(q["final_answer"])) for q, _ in rows)]):
        row = table.add_row()
        for cell, value in zip(row.cells, (qid, answer)):
            cell.paragraphs[0].add_run(value).bold = idx == 0
            if idx == 0:
                _xml(cell._tc.get_or_add_tcPr(), "shd", fill="E1EBF5")
        if idx == 0:
            _xml(row._tr.get_or_add_trPr(), "tblHeader", val="true")
    for q, figures in rows:
        doc.add_heading(q["qid"], 2)
        for placement, label, body in _sections(q):
            p = doc.add_paragraph()
            if placement != "explanation":
                props = p._p.get_or_add_pPr()
                if placement == "solution":
                    _xml(_xml(props, "pBdr"), "left", val="single", sz="20", space="6", color="2B6CB0")
                _xml(props, "shd", fill="EEF4FB" if placement == "solution" else "F5F5F5")
                p.paragraph_format.left_indent = Mm(3)
            if label:
                run = p.add_run(label)
                run.bold = True
                if placement == "solution":
                    run.font.color.rgb = RGBColor.from_string("2B6CB0")
                run.add_break()
            p.add_run(_math_text(body))
            for f in figures:
                if f.placement == placement:
                    p.add_run().add_break()
                    p.add_run().add_picture(str(f.png), width=Inches(f.width_inches))
                    if f.caption:
                        p.add_run("\n" + f.caption).italic = True
    doc.save(path)


def _html(title, subtitle, rows, paper, output):
    """生成可离线打印的单文件 HTML，所有图片均嵌入 data URI。"""
    esc = html.escape
    parts = ['<!doctype html><html lang="zh-CN"><meta charset="utf-8">', f'<title>{esc(title)}</title>',
             f'<style>@page{{size:{paper};margin:18mm}}',
             'body{font:11pt/1.6 "Microsoft YaHei",sans-serif;color:#202933;max-width:174mm;margin:auto}'
             'h1,header p,figure{text-align:center}h2,h3{break-after:avoid}table{border-collapse:collapse;width:100%}'
             'td,th{border:1px solid #bdcbd9;padding:5px;text-align:left}th{background:#e1ebf5}'
             '.stem,.solution{padding:9pt}.stem{background:#f5f5f5}.solution{background:#eef4fb;border-left:2.5pt solid #2b6cb0}'
             '.solution strong{color:#2b6cb0}section p,td{white-space:pre-wrap}img{max-width:100%}</style>',
             f'<header><h1>{esc(title)}</h1><p>{esc(subtitle)}</p></header><h2>答案速查表</h2>',
             '<table><thead><tr><th>题号</th><th>最终答案</th></tr></thead><tbody>']
    parts.extend(f'<tr><td>{esc(q["qid"])}</td><td>{esc(_math_text(q["final_answer"]))}</td></tr>' for q, _ in rows)
    parts.append('</tbody></table>')
    for q, figures in rows:
        parts.append(f'<h2>{esc(q["qid"])}</h2>')
        for placement, label, body in _sections(q):
            parts.append(f'<section class="{placement}"><strong>{label}</strong><p>{esc(_math_text(body))}</p>')
            for f in figures:
                if placement == f.placement:
                    encoded = base64.b64encode(f.png.read_bytes()).decode("ascii")
                    parts.append(f'<figure><img style="width:{f.width_inches:.3f}in" src="data:image/png;base64,{encoded}" '
                                 f'alt="{esc(f.caption)}"><figcaption>{esc(f.caption)}</figcaption></figure>')
            parts.append('</section>')
    output.write_text("\n".join(parts) + '</html>', encoding="utf-8")


def render_solve_sheet(packet: dict, questions: list, assets: dict[str, Path], *, work: Path, out_dir: Path,
                       strict: bool = False) -> dict[str, Path]:
    """在空白工作目录排版已校验的选中题目，返回真实生成的格式与路径。"""
    binary = _resolve_tool("COURSEHUB_TYPST_BIN", "typst")
    if strict and not binary:
        raise DependencyMissingError("印刷 PDF 需要 Typst")
    rows = [(q, _figures(q, assets, work, idx)) for idx, q in enumerate(questions)]
    title = packet["title"]
    scope = packet["range_filter"]["spec"] or "全部题目"
    subtitle = f'{packet["course_name"]}　{scope}（{len(rows)} 题）'
    paper = packet["render_hint"]["paper"]
    docx = out_dir / "参考解答.docx"
    _word(title, subtitle, rows, paper, docx)
    if binary:
        pdf = docx.with_suffix(".pdf")
        _pdf(title, subtitle, rows, paper, work, pdf, binary)
        return {"docx": docx, "pdf": pdf}
    page = docx.with_suffix(".html")
    _html(title, subtitle, rows, paper, page)
    return {"docx": docx, "html": page}

"""doc_composer 核心汇编引擎：轨道 1 内容重排（MD/HTML/Docx/Typst PDF）与轨道 2 原件拼装（merge_pdf）。"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

import pymupdf

from backend.app import config

from .fonts import FontSpec, detect_cjk_font
from .models import ComposeItem, ComposeOptions, ComposeResult, resolve_output_format

_OFFICE_SUFFIXES = {".docx", ".pptx", ".xlsx", ".doc", ".ppt", ".xls"}
_PAGE_DIMENSIONS_PT: dict[str, tuple[float, float]] = {
    "A4": (595.28, 841.89),
    "B5": (498.90, 708.66),
    "Letter": (612.0, 792.0),
}


class DependencyMissingError(RuntimeError):
    """严格模式下缺少所需外部工具（pandoc / typst / soffice）时抛出。"""


def _resolve_tool(env_name: str, default_name: str) -> str | None:
    """解析外部可执行文件路径；当环境变量显式设为空串时视为未安装（便于测试降级）。"""
    override = os.environ.get(env_name)
    if override is not None:
        cleaned = override.strip()
        if not cleaned:
            return None
        if Path(cleaned).is_file():
            return cleaned
        return shutil.which(cleaned)
    return shutil.which(default_name)


def _read_tool_version(bin_path: str | None, args: list[str]) -> str:
    """非交互查询外部 CLI 工具版本号第一行，失败时返回空串。"""
    if not bin_path:
        return ""
    try:
        proc = subprocess.run(
            [bin_path, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
            **config.subprocess_window_kwargs(),
        )
        if proc.returncode != 0:
            return ""
        first_line = (proc.stdout or proc.stderr or "").strip().splitlines()
        return first_line[0].strip() if first_line else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def probe_composer_tools() -> dict[str, Any]:
    """探测 doc_composer 依赖的 Pandoc、Typst 与 PyMuPDF 可用性与版本。"""
    pandoc_bin = _resolve_tool("COURSEHUB_PANDOC_BIN", "pandoc")
    typst_bin = _resolve_tool("COURSEHUB_TYPST_BIN", "typst")
    pandoc_ver = _read_tool_version(pandoc_bin, ["--version"])
    typst_ver = _read_tool_version(typst_bin, ["--version"])
    return {
        "pandoc_available": bool(pandoc_bin and pandoc_ver),
        "pandoc_bin": pandoc_bin or "",
        "pandoc_version": pandoc_ver,
        "typst_available": bool(typst_bin and typst_ver),
        "typst_bin": typst_bin or "",
        "typst_version": typst_ver,
        "pymupdf_version": getattr(pymupdf, "__version__", ""),
    }


def parse_page_ranges(spec: str, total_pages: int) -> list[int]:
    """解析 1-based 页码范围表达式（如 '1-3,5,8-10'），返回 0-based 页码索引列表。"""
    if total_pages < 1:
        return []
    cleaned = (spec or "").strip()
    if not cleaned:
        return list(range(total_pages))

    indices: list[int] = []
    seen: set[int] = set()
    for part in cleaned.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            left_s, _, right_s = token.partition("-")
            if not left_s.strip().isdigit() or not right_s.strip().isdigit():
                raise ValueError(f"页码范围格式无效：{token}")
            start, end = int(left_s.strip()), int(right_s.strip())
            if start < 1 or end < start or end > total_pages:
                raise ValueError(f"页码范围越界（总页数 {total_pages}）：{token}")
            for p in range(start - 1, end):
                if p not in seen:
                    seen.add(p)
                    indices.append(p)
        else:
            if not token.isdigit():
                raise ValueError(f"页码格式无效：{token}")
            p = int(token)
            if p < 1 or p > total_pages:
                raise ValueError(f"页码越界（总页数 {total_pages}）：{token}")
            if (p - 1) not in seen:
                seen.add(p - 1)
                indices.append(p - 1)
    if not indices:
        raise ValueError("页码范围未选中任何页面")
    return indices


def _extract_item_text(item: ComposeItem) -> str:
    """获取条目的文本内容，必要时从 PDF/文本原件提取兜底文本。"""
    if item.content_markdown and item.content_markdown.strip():
        return item.content_markdown.strip()
    if item.source_path and item.source_path.is_file():
        suffix = item.source_path.suffix.lower()
        if suffix == ".pdf":
            with pymupdf.open(item.source_path) as doc:
                indices = parse_page_ranges(item.page_ranges, doc.page_count)
                chunks = []
                for idx in indices:
                    page_txt = (doc[idx].get_text("text") or "").strip()
                    if page_txt:
                        chunks.append(f"#### 第 {idx + 1} 页\n\n{page_txt}")
                return "\n\n".join(chunks) or f"（PDF 原件 `{item.source_path.name}` 共 {doc.page_count} 页，无嵌入式可提取文本）"
        if suffix in {".md", ".markdown", ".txt", ".csv", ".json", ".rst", ".py", ".ts"}:
            raw = item.source_path.read_bytes()
            for enc in ("utf-8-sig", "utf-8", "gb18030"):
                try:
                    return raw.decode(enc).strip()
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", errors="replace").strip()
    return f"（暂无正文内容，条目：{item.title}）"


def _build_markdown(items: list[ComposeItem], options: ComposeOptions) -> str:
    """将多条素材按序重排为结构化 Markdown 文档。"""
    lines: list[str] = [f"# {options.title}"]
    if options.subtitle.strip():
        lines.extend(["", f"> {options.subtitle.strip()}"])
    lines.extend(["", f"- 生成时间：{datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}", f"- 收录条目：{len(items)} 项"])

    if options.include_toc and items:
        lines.extend(["", "## 目录"])
        for idx, item in enumerate(items, 1):
            anchor = f"section-{idx}"
            lines.append(f"{idx}. [{item.title}](#{anchor})")

    for idx, item in enumerate(items, 1):
        lines.extend(["", "---", "", f'<a id="section-{idx}"></a>', f"## {idx}. {item.title}"])
        meta_bits = [f"类型：{item.kind}"]
        if item.source_label:
            meta_bits.append(f"来源：{item.source_label}")
        if item.anchor:
            meta_bits.append(f"定位：{item.anchor}")
        if item.page_ranges:
            meta_bits.append(f"页码：{item.page_ranges}")
        lines.append(f"> {' ｜ '.join(meta_bits)}")
        lines.extend(["", _extract_item_text(item)])

    return "\n".join(lines).rstrip() + "\n"


def _inline_md_to_html(text: str) -> str:
    """安全转换单行 Markdown 行内语法（代码、加粗、斜体、链接），转义原始 HTML。"""
    escaped = html.escape(text, quote=False)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
    return escaped


def _markdown_to_html_body(md_text: str) -> str:
    """轻量纯 Python Markdown 转离线安全 HTML 片段（不依赖外部库或 CDN）。"""
    out: list[str] = []
    in_code = False
    code_lang = ""
    code_lines: list[str] = []
    list_tag: str | None = None

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    for raw_line in md_text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            close_list()
            if not in_code:
                in_code = True
                code_lang = html.escape(stripped[3:].strip())
                code_lines = []
            else:
                lang_attr = f' class="language-{code_lang}"' if code_lang else ""
                out.append(f"<pre><code{lang_attr}>" + html.escape("\n".join(code_lines)) + "</code></pre>")
                in_code = False
                code_lang = ""
                code_lines = []
            continue

        if in_code:
            code_lines.append(raw_line)
            continue

        if not stripped:
            close_list()
            continue

        anchor_match = re.fullmatch(r'<a id="([^"]+)"></a>', stripped)
        if anchor_match:
            close_list()
            out.append(f'<div id="{html.escape(anchor_match.group(1))}"></div>')
            continue

        if stripped in ("---", "***", "___"):
            close_list()
            out.append("<hr />")
            continue

        heading_match = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if heading_match:
            close_list()
            lvl = len(heading_match.group(1))
            out.append(f"<h{lvl}>{_inline_md_to_html(heading_match.group(2))}</h{lvl}>")
            continue

        if stripped.startswith(">"):
            close_list()
            out.append(f"<blockquote>{_inline_md_to_html(stripped[1:].strip())}</blockquote>")
            continue

        ol_match = re.match(r"^\d+[.)]\s+(.+)$", stripped)
        if ol_match:
            if list_tag != "ol":
                close_list()
                list_tag = "ol"
                out.append("<ol>")
            content = ol_match.group(1)
            link_m = re.fullmatch(r"\[([^\]]+)\]\(#([^)]+)\)", content)
            if link_m:
                out.append(f'<li><a href="#{html.escape(link_m.group(2))}">{html.escape(link_m.group(1))}</a></li>')
            else:
                out.append(f"<li>{_inline_md_to_html(content)}</li>")
            continue

        ul_match = re.match(r"^[-*•]\s+(.+)$", stripped)
        if ul_match:
            if list_tag != "ul":
                close_list()
                list_tag = "ul"
                out.append("<ul>")
            out.append(f"<li>{_inline_md_to_html(ul_match.group(1))}</li>")
            continue

        close_list()
        out.append(f"<p>{_inline_md_to_html(stripped)}</p>")

    if in_code:
        out.append("<pre><code>" + html.escape("\n".join(code_lines)) + "</code></pre>")
    close_list()
    return "\n".join(out)


def _build_offline_html(items: list[ComposeItem], options: ComposeOptions) -> str:
    """生成零外链、离线自包含的可打印 HTML 文档。"""
    md_text = _build_markdown(items, options)
    body_html = _markdown_to_html_body(md_text)
    paper_css = options.paper if options.paper in _PAGE_DIMENSIONS_PT else "A4"
    escaped_title = html.escape(options.title)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{escaped_title}</title>
  <style>
    @page {{ size: {paper_css}; margin: 18mm 16mm; }}
    :root {{ color-scheme: light; }}
    body {{
      font-family: "Noto Sans SC", "Microsoft YaHei", "PingFang SC", sans-serif;
      color: #1c1917;
      background: #fafaf9;
      line-height: 1.72;
      margin: 0;
      padding: 28px 18px;
    }}
    main {{
      max-width: 840px;
      margin: 0 auto;
      background: #ffffff;
      border: 1px solid #e7e5e4;
      border-radius: 10px;
      padding: 36px 42px;
      box-shadow: 0 2px 12px rgba(28, 25, 23, 0.05);
    }}
    h1 {{ font-size: 1.75rem; margin: 0 0 0.75rem; border-bottom: 2px solid #0f766e; padding-bottom: 0.45rem; }}
    h2 {{ font-size: 1.3rem; margin: 1.6rem 0 0.6rem; color: #0f766e; }}
    h3, h4 {{ margin: 1.15rem 0 0.4rem; color: #292524; }}
    blockquote {{
      margin: 0.8rem 0;
      padding: 0.55rem 0.9rem;
      background: #f5f5f4;
      border-left: 3px solid #0f766e;
      color: #44403c;
      font-size: 0.94rem;
    }}
    pre {{
      background: #1c1917;
      color: #f5f5f4;
      padding: 12px 14px;
      border-radius: 6px;
      overflow-x: auto;
      font-size: 0.88rem;
      line-height: 1.5;
    }}
    code {{ font-family: ui-monospace, Consolas, monospace; font-size: 0.9em; }}
    p code, li code {{ background: #f5f5f4; padding: 1px 5px; border-radius: 4px; }}
    hr {{ border: 0; border-top: 1px dashed #d6d3d1; margin: 1.4rem 0; }}
    a {{ color: #0f766e; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    @media print {{
      body {{ background: #ffffff; padding: 0; }}
      main {{ border: 0; box-shadow: none; padding: 0; max-width: none; }}
    }}
  </style>
</head>
<body>
  <main>
    {body_html}
  </main>
</body>
</html>
"""


def _typ_str(text: str) -> str:
    """转义为 Typst 字符串字面量，过滤非打印控制字符保证编译零报错。"""
    cleaned = "".join(ch if ch.isprintable() or ch in "\n\t" else " " for ch in text)
    return json.dumps(cleaned, ensure_ascii=False)


def _typ_text(text: str) -> str:
    """将普通多行文本安全包装为 Typst #text(...) 节点。"""
    return "#linebreak()".join(f"#text({_typ_str(line)})" for line in (text.splitlines() or [""]))


def _build_typst_source(items: list[ComposeItem], options: ComposeOptions, font: FontSpec) -> str:
    """生成带显式字体声明与目录页码的 Typst 学术排版源码。"""
    fallback_fonts = [
        font.family,
        "Noto Sans SC",
        "Noto Sans CJK SC",
        "Source Han Sans CN",
        "Microsoft YaHei",
        "PingFang SC",
        "SimHei",
        "SimSun",
        "DengXian",
        "WenQuanYi Zen Hei",
    ]
    font_list = ", ".join(json.dumps(name, ensure_ascii=False) for name in dict.fromkeys(fallback_fonts))
    paper_name = (options.paper if options.paper in _PAGE_DIMENSIONS_PT else "A4").lower()
    footer_expr = (
        'context align(center)[#text(size: 8.5pt, fill: luma(100))[第 #counter(page).display() 页 / 共 #counter(page).final().first() 页]]'
        if options.include_page_numbers
        else "none"
    )
    parts: list[str] = [
        f'#set text(font: ({font_list}), lang: "zh", size: 10.5pt)',
        "#set par(justify: false, leading: 0.68em)",
        f'#set page(paper: "{paper_name}", margin: (x: 19mm, top: 20mm, bottom: 19mm),',
        f'  header: context align(right)[#text(size: 8.5pt, fill: luma(110))[{_typ_text(options.title)}]],',
        f"  footer: {footer_expr})",
        f'#align(center)[#text(size: 18pt, weight: "bold")[{_typ_text(options.title)}]]',
    ]
    if options.subtitle.strip():
        parts.append(f'#align(center)[#text(size: 10.5pt, fill: luma(90))[{_typ_text(options.subtitle.strip())}]]')
    parts.append('#line(length: 100%, stroke: 0.6pt + rgb("#0f766e"))')

    if options.include_toc and items:
        parts.append('#outline(title: "目录", indent: auto)')
        parts.append("#pagebreak(weak: true)")

    for idx, item in enumerate(items, 1):
        parts.append(f'= {_typ_text(f"{idx}. {item.title}")}')
        meta_bits = [f"类型：{item.kind}"]
        if item.source_label:
            meta_bits.append(f"来源：{item.source_label}")
        if item.anchor:
            meta_bits.append(f"定位：{item.anchor}")
        if item.page_ranges:
            meta_bits.append(f"页码：{item.page_ranges}")
        parts.append(
            f'#block(width: 100%, inset: 3mm, fill: luma(246), stroke: (left: 1.6pt + rgb("#0f766e")))['
            f'#text(size: 9pt, fill: luma(80))[{_typ_text(" ｜ ".join(meta_bits))}]]'
        )
        body = _extract_item_text(item)
        in_code = False
        code_lang = ""
        code_buf: list[str] = []
        for raw_line in body.splitlines():
            stripped = raw_line.strip()
            if stripped.startswith("```"):
                if not in_code:
                    in_code = True
                    code_lang = stripped[3:].strip()
                    code_buf = []
                else:
                    parts.append(
                        f'#block(width: 100%, inset: 3mm, fill: luma(244), radius: 2pt)['
                        f'#raw({_typ_str(chr(10).join(code_buf))}, lang: {_typ_str(code_lang or "text")}, block: true)]'
                    )
                    in_code = False
                    code_lang = ""
                    code_buf = []
                continue
            if in_code:
                code_buf.append(raw_line)
                continue
            if not stripped:
                continue
            h_match = re.match(r"^(#{1,4})\s+(.+)$", stripped)
            if h_match:
                lvl = min(4, len(h_match.group(1)) + 1)
                parts.append(f'{"=" * lvl} {_typ_text(h_match.group(2))}')
                continue
            if stripped.startswith(">"):
                parts.append(
                    f'#block(inset: (left: 3mm, y: 1.5mm), stroke: (left: 1.2pt + luma(160)))[{_typ_text(stripped[1:].strip())}]'
                )
                continue
            parts.append(f"#par[{_typ_text(stripped)}]")
        if in_code and code_buf:
            parts.append(f'#raw({_typ_str(chr(10).join(code_buf))}, block: true)')
        parts.append("#v(3mm)")

    return "\n\n".join(parts) + "\n"


def _merge_pdfs(items: list[ComposeItem], options: ComposeOptions, out_path: Path) -> list[str]:
    """轨道 2：使用 PyMuPDF 按页码范围拼装原件 PDF，生成树形书签 TOC 与统一页脚页码。"""
    warnings: list[str] = []
    merged = pymupdf.open()
    toc_entries: list[list[Any]] = []

    try:
        for idx, item in enumerate(items, 1):
            src = item.source_path
            doc_to_merge: pymupdf.Document | None = None
            close_doc = False

            if src is not None and src.is_file():
                suffix = src.suffix.lower()
                if suffix == ".pdf":
                    doc_to_merge = pymupdf.open(src)
                    close_doc = True
                elif suffix in _OFFICE_SUFFIXES:
                    if options.office_converter is None:
                        raise DependencyMissingError(f"拼装 Office 原件 {src.name} 需要 LibreOffice 转换通道")
                    converted_pdf = options.office_converter(src)
                    if converted_pdf and converted_pdf.is_file():
                        doc_to_merge = pymupdf.open(converted_pdf)
                        close_doc = True
                    else:
                        msg = f"Office 原件《{item.title}》未能转为 PDF，已跳过原件页并改为文本摘要页"
                        if options.strict:
                            raise DependencyMissingError(msg)
                        warnings.append(msg)

            if doc_to_merge is None:
                # 若条目为纯文本或 Office 转换降级，生成 1 页规范 A4 文本摘要页以保持连续页码与书签
                page_w, page_h = _PAGE_DIMENSIONS_PT.get(options.paper, _PAGE_DIMENSIONS_PT["A4"])
                doc_to_merge = pymupdf.open()
                close_doc = True
                page = doc_to_merge.new_page(width=page_w, height=page_h)
                summary_text = f"{idx}. {item.title}\n\n{_extract_item_text(item)[:1800]}"
                page.insert_textbox(
                    pymupdf.Rect(48, 56, page_w - 48, page_h - 60),
                    summary_text,
                    fontsize=10.5,
                    fontname="china-s",
                )

            try:
                selected = parse_page_ranges(item.page_ranges, doc_to_merge.page_count)
                start_page_1based = merged.page_count + 1
                src_to_dest_1based: dict[int, int] = {}
                for offset, src_idx in enumerate(selected):
                    merged.insert_pdf(doc_to_merge, from_page=src_idx, to_page=src_idx)
                    src_to_dest_1based[src_idx + 1] = start_page_1based + offset

                toc_entries.append([1, f"{idx}. {item.title}", start_page_1based])
                for lvl, title, page_num in doc_to_merge.get_toc(simple=True):
                    if page_num in src_to_dest_1based:
                        toc_entries.append([min(4, max(2, int(lvl) + 1)), title, src_to_dest_1based[page_num]])
            finally:
                if close_doc:
                    doc_to_merge.close()

        if merged.page_count == 0:
            raise ValueError("未拼装出任何有效 PDF 页面")

        if options.include_toc and toc_entries:
            merged.set_toc(toc_entries)

        if options.include_page_numbers:
            total = merged.page_count
            for p_idx in range(total):
                page = merged[p_idx]
                rect = page.rect
                footer_rect = pymupdf.Rect(rect.x0, rect.y1 - 28, rect.x1, rect.y1 - 8)
                page.insert_textbox(
                    footer_rect,
                    f"第 {p_idx + 1} 页 / 共 {total} 页",
                    fontsize=9,
                    fontname="china-s",
                    color=(0.35, 0.35, 0.35),
                    align=pymupdf.TEXT_ALIGN_CENTER,
                )

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_pdf = out_path.with_name(f".{out_path.stem}.{os.getpid()}.tmp.pdf")
        try:
            merged.save(tmp_pdf, garbage=3, deflate=True)
            os.replace(tmp_pdf, out_path)
        finally:
            tmp_pdf.unlink(missing_ok=True)
    finally:
        merged.close()

    return warnings


def _atomic_write_text(path: Path, text: str) -> None:
    """使用同目录临时文件原子写入 UTF-8 文本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.stem}.{uuid4().hex}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8", newline="\n")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def _compose_workspace(parent: Path) -> Iterator[Path]:
    """在输出卷暂存文件，目录继承 Windows 父目录的访问权限。"""
    work = parent / f".compose-{uuid4().hex}"
    work.mkdir()
    try:
        yield work
    finally:
        for path in work.iterdir():
            path.unlink()
        work.rmdir()


def _compile_typst(source: str, typst_bin: str, font: FontSpec, out_path: Path) -> None:
    """在临时目录编译 Typst，成功后将 PDF 原子替换到目标路径。"""
    with _compose_workspace(out_path.parent) as work:
        tmp_typ = work / "compose.typ"
        tmp_pdf = work / "compose.pdf"
        tmp_typ.write_text(source, encoding="utf-8")
        cmd = [typst_bin, "compile"]
        if font.font_dir is not None:
            cmd.extend(["--font-path", str(font.font_dir)])
        cmd.extend([str(tmp_typ), str(tmp_pdf)])
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
            **config.subprocess_window_kwargs(),
        )
        if proc.returncode != 0 or not tmp_pdf.is_file() or tmp_pdf.stat().st_size == 0:
            raise RuntimeError(f"Typst 编译 PDF 失败：{proc.stderr.strip()[:300]}")
        tmp_pdf.replace(out_path)


def compose_bundle(
    items: list[ComposeItem], options: ComposeOptions, out_path: Path,
    *, artifact_download_url: Callable[[Path], str] | None = None,
) -> ComposeResult:
    """执行双轨汇编导出并写入可复现元数据 JSON。"""
    if not items:
        raise ValueError("至少需要选择 1 份资料参与汇编导出")

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tools = probe_composer_tools()
    typst_bin = tools["typst_bin"] or None
    font = detect_cjk_font(options.font_family, typst_bin=typst_bin)

    requested = resolve_output_format(
        None if options.preset and options.output_format == "md" else options.output_format,
        options.preset,
    )
    actual = requested
    degraded = False
    warnings: list[str] = []
    final_path = target
    extra_artifacts: list[dict[str, str]] = []

    if options.preset is not None:
        from .presets import render_preset

        final_path, actual, warnings, extra_artifacts = render_preset(
            items, options, requested, target, font, typst_bin if tools["typst_available"] else None,
        )
        if artifact_download_url:
            for artifact in extra_artifacts:
                artifact["download_url"] = artifact_download_url(Path(artifact["path"]))
        degraded = bool(warnings)

    elif requested == "md":
        _atomic_write_text(final_path, _build_markdown(items, options))

    elif requested == "html":
        _atomic_write_text(final_path, _build_offline_html(items, options))

    elif requested == "docx":
        if not tools["pandoc_available"]:
            msg = "未检测到 Pandoc，已自动降级导出为 Markdown（.md）"
            if options.strict:
                raise DependencyMissingError("缺少 pandoc，无法在严格模式下导出 Word (.docx)")
            degraded = True
            actual = "md"
            warnings.append(msg)
            final_path = target.with_suffix(".md")
            _atomic_write_text(final_path, _build_markdown(items, options))
        else:
            md_text = _build_markdown(items, options)
            with _compose_workspace(final_path.parent) as work:
                tmp_md = work / "input.md"
                tmp_docx = work / "output.docx"
                tmp_md.write_text(md_text, encoding="utf-8")
                cmd = [tools["pandoc_bin"], str(tmp_md), "-f", "markdown", "-t", "docx", "-o", str(tmp_docx)]
                if options.include_toc:
                    cmd.append("--toc")
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                    check=False,
                    **config.subprocess_window_kwargs(),
                )
                if proc.returncode != 0 or not tmp_docx.is_file() or tmp_docx.stat().st_size == 0:
                    raise RuntimeError(f"Pandoc 导出 docx 失败：{proc.stderr.strip()[:240]}")
                tmp_docx.replace(final_path)

    elif requested == "pdf":
        if not tools["typst_available"]:
            msg = "未检测到 Typst，已自动降级导出为离线可打印 HTML（.html）"
            if options.strict:
                raise DependencyMissingError("缺少 typst，无法在严格模式下导出排版 PDF (.pdf)")
            degraded = True
            actual = "html"
            warnings.append(msg)
            final_path = target.with_suffix(".html")
            _atomic_write_text(final_path, _build_offline_html(items, options))
        else:
            _compile_typst(_build_typst_source(items, options, font), tools["typst_bin"], font, final_path)

    elif requested == "merge_pdf":
        warnings.extend(_merge_pdfs(items, options, final_path))

    else:
        raise ValueError(f"不支持的导出格式：{requested}")

    metadata: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "title": options.title,
        "requested_format": requested,
        "actual_format": actual,
        "degraded": degraded,
        "warnings": warnings,
        "output_filename": final_path.name,
        "tools": {
            "pandoc_version": tools["pandoc_version"],
            "typst_version": tools["typst_version"],
            "pymupdf_version": tools["pymupdf_version"],
        },
        "font": {
            "family": font.family,
            "font_file": font.font_path.name if font.font_path else "",
            "source": font.source,
        },
        "inputs": [
            {
                "item_id": item.item_id,
                "title": item.title,
                "kind": item.kind,
                "page_ranges": item.page_ranges,
                "anchor": item.anchor,
                "source_label": item.source_label,
            }
            for item in items
        ],
    }
    if options.preset is not None:
        metadata.update(preset=options.preset, extra_artifacts=extra_artifacts)
        for entry, item in zip(metadata["inputs"], items, strict=True):
            if item.chapter_label:
                entry["chapter_label"] = item.chapter_label

    metadata_path = final_path.with_name(f"{final_path.name}.meta.json")
    _atomic_write_text(metadata_path, json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")

    return ComposeResult(
        output_path=final_path,
        metadata_path=metadata_path,
        requested_format=requested,
        actual_format=actual,
        degraded=degraded,
        warnings=warnings,
        metadata=metadata,
        extra_artifacts=extra_artifacts,
    )

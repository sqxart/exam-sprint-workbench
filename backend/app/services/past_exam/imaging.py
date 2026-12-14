"""上传试卷拆页、图像纠偏与扫描版 PDF 导出。"""

from __future__ import annotations

import io
import json
import re
import zipfile
from contextlib import ExitStack
from pathlib import Path, PureWindowsPath
from uuid import uuid4

import cv2
import img2pdf
import numpy as np
import pymupdf
from docx import Document
from docx.oxml.ns import qn
from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError

from ... import config
from .extract import _word_math
from .store import (
    _limited_uploads, _page_item, _png_bytes, _publish_exam_files, _remove_created, _write_page_image,
    export_url, get_page, get_paper_detail, paper_dir, relative_path, require_course,
    require_paper, safe_path, stored_path,
)


_FULL_FRAME = [[0.01, 0.01], [0.99, 0.01], [0.99, 0.99], [0.01, 0.99]]
_IMAGE_SUFFIXES = {".png", ".jpeg", ".jpg", ".webp"}
_DEFAULT_CLEAN = {"remove_red": True, "remove_blue": False, "bleach_strength": 0.85, "auto_deskew": True}


def _ordered_quad(points):
    """从左上角起沿顺时针排列凸四边形，并保持浮点精度。"""
    points = np.asarray(points, dtype=np.float32).reshape(4, 2)
    delta = points - points.mean(axis=0)
    points = points[np.argsort(np.arctan2(delta[:, 1], delta[:, 0]))]
    return np.roll(points, -int(np.argmin(points.sum(axis=1))), axis=0)


def _has_paper_edge(gray, candidate):
    """比较四边内外的纸色，排除白纸上电路图或表格形成的矩形印刷边框。"""
    h, w = gray.shape
    points = candidate.reshape(4, 2)
    center = points.mean(axis=0)
    differences = []
    for a, b in zip(points, np.roll(points, -1, axis=0)):
        samples = a + (b - a) * np.linspace(0.13, 0.87, 9)[:, None]
        inward = center - samples
        offsets = inward / np.linalg.norm(inward, axis=1)[:, None] * max(4, min(h, w) * 0.018)
        inside, outside = np.rint(samples + offsets).astype(int), np.rint(samples - offsets).astype(int)
        for (ix, iy), (ox, oy) in zip(inside, outside):
            if 0 <= ix < w and 0 <= ox < w and 0 <= iy < h and 0 <= oy < h:
                differences.append(abs(int(gray[iy, ix]) - int(gray[oy, ox])))
    return bool(differences) and np.median(differences) >= 8


def detect_document_corners(image_bgr) -> list[list[float]]:
    """在缩小的灰度图上寻找最大的纸张四边形，返回归一化角点。"""
    height, width = image_bgr.shape[:2]
    ratio = min(1.0, 1200 / max(height, width))
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    if ratio < 1:
        gray = cv2.resize(gray, None, fx=ratio, fy=ratio, interpolation=cv2.INTER_AREA)
    h, w = gray.shape
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    middle = float(np.median(blurred))
    edges = cv2.Canny(blurred, min(65, middle * 0.4), min(160, max(45, middle * 0.95)))
    edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    _, white = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    best, best_area = None, h * w * 0.20
    for mask in (edges, white):
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            if cv2.contourArea(contour) < best_area:
                continue
            candidate = cv2.approxPolyDP(contour, 0.022 * cv2.arcLength(contour, True), True)
            if len(candidate) != 4 or not cv2.isContourConvex(candidate):
                continue
            area = cv2.contourArea(candidate)
            # 全白页面的阈值轮廓沿图像边界闭合，并非可见的纸张外框。
            if area > (h - 1) * (w - 1) * 0.993 or area < best_area or not _has_paper_edge(blurred, candidate):
                continue
            best, best_area = candidate, area
    if best is None:
        return [p.copy() for p in _FULL_FRAME]
    return (_ordered_quad(best) / np.maximum([w - 1, h - 1], 1)).clip(0, 1).tolist()


def _canonical_corners(corners, image):
    """检验前端角点的范围、凸性和有效面积，统一角点顺序。"""
    if corners is None:
        corners = detect_document_corners(image)
    points = np.asarray(corners, dtype=np.float32)
    if (points.shape != (4, 2) or not np.isfinite(points).all() or points.min() < 0
            or points.max() > 1 or not cv2.isContourConvex(points) or cv2.contourArea(points) <= 0):
        raise ValueError("四角必须按纸边顺序组成有效的归一化凸四边形")
    height, width = image.shape[:2]
    pixels = points * np.float32([width - 1, height - 1])
    lengths = np.linalg.norm(np.roll(pixels, -1, axis=0) - pixels, axis=1)
    if lengths.min() < 40 or cv2.contourArea(pixels) < 40**2:
        raise ValueError("四角在原图上的每条边至少为 40 像素，面积至少为 1600 平方像素")
    return _ordered_quad(points).tolist()


def _deskew_scan(image):
    """以多个近水平墨迹行的一致倾角微调页面，旋转处补白。"""
    h, w = image.shape[:2]
    scale = min(1.0, 1400 / max(h, w))
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if scale < 1:
        gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ink = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                cv2.THRESH_BINARY_INV, 31, 15)
    # 横向连接文字后用单行的最小矩形估计方向，忽略孤立图形。
    line_width = max(9, gray.shape[1] // 60)
    rows = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, np.ones((1, line_width), np.uint8))
    contours, _ = cv2.findContours(rows, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    angles = []
    for contour in contours:
        (_, _), (a, b), angle = cv2.minAreaRect(contour)
        if max(a, b) < max(42, gray.shape[1] * 0.11) or max(a, b) < 4 * min(a, b):
            continue
        angle = ((angle + (90 if b > a else 0) + 90) % 180) - 90
        if abs(angle) <= 10:
            angles.append(angle)
    if len(angles) < 2:
        return image
    angle = float(np.median(angles))
    if not 0.3 <= abs(angle) <= 7 or np.median(np.abs(np.asarray(angles) - angle)) > 1:
        return image
    matrix = cv2.getRotationMatrix2D(((w - 1) / 2, (h - 1) / 2), angle, 1)
    # 放宽画布，避免纠偏时切掉靠近原页边缘的题号、公式和引线。
    cos, sin = np.abs(matrix[0, :2])
    new_w, new_h = int(np.ceil(w * cos + h * sin)), int(np.ceil(h * cos + w * sin))
    matrix[:, 2] += [(new_w - w) / 2, (new_h - h) / 2]
    return cv2.warpAffine(image, matrix, (new_w, new_h), borderValue=(255, 255, 255))


def clean_exam_page_image(image_bgr, corners=None, options=None) -> np.ndarray:
    """拉直页面、去除指定颜色笔迹并校正光照，保留印刷细线与未选颜色。"""
    settings = _DEFAULT_CLEAN | (options or {})
    strength = float(settings["bleach_strength"])
    if not 0 <= strength <= 1:
        raise ValueError("漂白强度必须介于 0 与 1 之间")
    height, width = image_bgr.shape[:2]
    quad = np.asarray(_canonical_corners(corners, image_bgr), np.float32)
    quad *= [width - 1, height - 1]
    tl, tr, br, bl = quad
    w = max(2, round(max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl))) + 1)
    h = max(2, round(max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr))) + 1)
    target = np.float32([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]])
    image = cv2.warpPerspective(image_bgr, cv2.getPerspectiveTransform(quad, target),
                                (w, h), borderValue=(255, 255, 255))
    if settings["auto_deskew"]:
        image = _deskew_scan(image)
        h, w = image.shape[:2]
    hue, sat, value = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2HSV))
    if settings["remove_red"] or settings["remove_blue"]:
        lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)
        selected = np.zeros((h, w), bool)
        if settings["remove_red"]:
            selected |= ((hue <= 12) | (hue >= 166)) & (lab[:, :, 1] >= 142)
        if settings["remove_blue"]:
            selected |= (hue >= 94) & (hue <= 136) & (lab[:, :, 2] <= 112)
        mask = (selected & (sat >= 50) & (value >= 45)).astype(np.uint8)
        if mask.any():
            mask = cv2.dilate(mask, np.ones((3, 3), np.uint8))
            mask[(sat < 32) & (value < 180)] = 0
            image = cv2.inpaint(image, mask, 3, cv2.INPAINT_TELEA)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    size = min(61, max(31, round(min(h, w) * 0.04) | 1))
    bg = cv2.morphologyEx(gray, cv2.MORPH_CLOSE,
                          cv2.getStructuringElement(cv2.MORPH_RECT, (size, size)))
    background = np.maximum(bg.astype(np.float32), 1.0)
    normalized = np.clip(gray.astype(np.float32) / background * 255, 0, 255)
    # 连续拉伸黑白场，避免二值化切断细线与字体边缘。
    contrast = 1 + 0.12 * strength
    corrected = np.clip((normalized - 127.5) * contrast + 127.5, 0, 255)
    neutral = corrected.round().astype(np.uint8)
    if not np.any(sat >= 25):
        return cv2.cvtColor(neutral, cv2.COLOR_GRAY2BGR)
    color = image.astype(np.float32)
    corrected_color = np.clip((color / background[:, :, None] * 255 - 127.5) * contrast + 127.5, 0, 255)
    result = corrected_color.round().astype(np.uint8)
    result[sat < 25] = neutral[sat < 25, None]
    return result


def _decode_upload_image(data):
    """从内存解码图像，支持中文文件名并验证有效页面尺寸。"""
    if not data:
        raise ValueError("图片文件为空")
    image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if image is None or min(image.shape[:2]) < 2:
        raise ValueError("无法解码上传的试卷图片")
    return image


def _text_box(text, x0, y0, x1, y1):
    """记录原始页像素系中的文本行边界，供原生文档裁图使用。"""
    return {"text": text, "box": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}


def _pdf_pages(data):
    """以固定 220 DPI 渲染 PDF，同时读取数字文本及旋转后的行框。"""
    with pymupdf.open(stream=data, filetype="pdf") as pdf:
        for page in pdf:
            pix = page.get_pixmap(dpi=220, colorspace=pymupdf.csRGB, alpha=False)
            rgb = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
            sx, sy = pix.width / page.rect.width, pix.height / page.rect.height
            blocks = []
            layout = page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
            for block in layout["blocks"]:
                for line in block.get("lines", []):
                    text = "".join(span["text"] for span in line["spans"])
                    box = pymupdf.Rect(line["bbox"]) * page.rotation_matrix
                    blocks.append(_text_box(text, box.x0 * sx, box.y0 * sy, box.x1 * sx, box.y1 * sy))
            yield cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), page.get_text(sort=True), blocks


def _preview_font():
    """查找支持中文的字体，为 Word 题面绘制高分辨率预览。"""
    for name in ("msyh.ttc", "simsun.ttc", "NotoSansCJK-Regular.ttc", "Deng.ttf",
                 "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"):
        try:
            return ImageFont.truetype(name, 37)
        except OSError:
            continue
    raise ValueError("Word 预览需要中文字体，请安装微软雅黑或 Noto Sans CJK")


def _word_content(doc):
    """按正文 XML 顺序读取段落、嵌套表格单元格文本和内嵌图像。"""
    for paragraph in doc.element.body.iter(qn("w:p")):
        contents = []
        for node in paragraph.iter():
            if node.tag == qn("m:oMath"):
                contents.append(_word_math(node))
            elif node.tag == qn("w:t") and not any(
                    parent.tag == qn("m:oMath") for parent in node.iterancestors()):
                contents.append(node.text or "")
            elif node.tag == qn("w:tab"):
                contents.append("    ")
            elif node.tag in (qn("w:br"), qn("w:cr")):
                if node.get(qn("w:type")) == "page":
                    if contents:
                        yield "text", "".join(contents)
                    contents = []
                    yield "break", None
                else:
                    contents.append("\n")
            elif node.tag in (qn("a:blip"), "{urn:schemas-microsoft-com:vml}imagedata"):
                key = node.get(qn("r:embed")) or node.get(qn("r:id"))
                if key:
                    if contents:
                        yield "text", "".join(contents)
                        contents = []
                    yield "image", doc.part.related_parts[key].blob
        if contents:
            yield "text", "".join(contents)


def _wrap_word_line(line, font, max_width):
    """保留原文字符与空格，在可打印宽度内折行。"""
    if not line:
        yield ""
    while line:
        if font.getlength(line) <= max_width:
            yield line
            return
        left, right = 1, len(line)
        while left + 1 < right:
            middle = (left + right) // 2
            if font.getlength(line[:middle]) > max_width:
                right = middle
            else:
                left = middle
        yield line[:left]
        line = line[left:]


def _word_image(data):
    """读取 Word 内嵌位图或矢量 SVG，保留透明背景。"""
    try:
        with Image.open(io.BytesIO(data)) as source:
            return source.convert("RGBA")
    except UnidentifiedImageError:
        if b"<svg" not in data[:4096].lower():
            raise
    with pymupdf.open(stream=data, filetype="svg") as vector:
        page = vector[0]
        # SVG 保留矢量清晰度，同时控制在预览页的可打印尺寸内。
        scale = min(2, 1444 / max(1, page.rect.width), 2129 / max(1, page.rect.height))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=True)
        return Image.frombytes("RGBa", (pix.width, pix.height), pix.samples).convert("RGBA")


def _word_pages(data):
    """将 Word 正文及随文配图分页绘制，连续软换行保留同一段原生文本。"""
    width, height, margin, line_height = 1654, 2339, 105, 58
    font = _preview_font()
    doc = Document(io.BytesIO(data))
    canvas = Image.new("RGB", (width, height), "white")
    text_parts, blocks, y = [], [], margin

    def finish_page():
        """打包当前页并初始化下一张空白画布。"""
        nonlocal canvas, text_parts, blocks, y
        image = cv2.cvtColor(np.asarray(canvas), cv2.COLOR_RGB2BGR)
        result = image, "\n".join(text_parts), blocks
        canvas = Image.new("RGB", (width, height), "white")
        text_parts, blocks, y = [], [], margin
        return result

    for kind, content in _word_content(doc):
        if kind == "break":
            yield finish_page()
        elif kind == "image":
            image = _word_image(content)
            image.thumbnail((width - margin * 2, height - margin * 2), Image.Resampling.LANCZOS)
            if y + image.height > height - margin and y > margin:
                yield finish_page()
            canvas.paste(image, ((width - image.width) // 2, y), image)
            y += image.height + 18
        else:
            for paragraph in content.split("\n"):
                portion = []
                for line in _wrap_word_line(paragraph, font, width - 2 * margin):
                    if y + line_height > height - margin:
                        if portion:
                            text_parts.append("".join(portion))
                            portion = []
                        yield finish_page()
                    portion.append(line)
                    if line:
                        draw = ImageDraw.Draw(canvas)
                        draw.text((margin, y), line, font=font, fill="black", anchor="lt")
                        box = draw.textbbox((margin, y), line, font=font, anchor="lt")
                        blocks.append(_text_box(line, *box))
                    y += line_height
                text_parts.append("".join(portion))
            y += 8
    if y > margin:
        yield finish_page()


def _zip_image_pages(data):
    """逐项校验 ZIP 成员路径，按自然页码顺序在内存解码图片。"""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        images = []
        for item in archive.infolist():
            path = PureWindowsPath(item.filename)
            if path.anchor or ".." in path.parts:
                raise ValueError("压缩包中含越界路径")
            if not item.is_dir() and path.suffix.lower() in _IMAGE_SUFFIXES:
                if "__MACOSX" not in path.parts and not path.name.startswith("._"):
                    images.append(item)
        images.sort(key=lambda item: [int(p) if p.isdigit() else p.casefold()
                                     for p in re.split(r"(\d+)", item.filename)])
        if not images:
            raise ValueError("压缩包中没有支持的试卷图片")
        for item in images:
            yield _decode_upload_image(archive.read(item)), "", []



def _uploaded_pages(filename, data):
    """将单个上传文件转为顺序页面，向调用方报告可识别的输入错误。"""
    suffix = Path(filename).suffix.lower()
    try:
        if suffix in _IMAGE_SUFFIXES:
            yield _decode_upload_image(data), "", []
        elif suffix == ".zip":
            yield from _zip_image_pages(data)
        elif suffix == ".pdf":
            yield from _pdf_pages(data)
        elif suffix == ".docx":
            yield from _word_pages(data)
        else:
            raise ValueError("支持的试卷格式为 JPG、JPEG、PNG、WebP、ZIP、PDF 和 DOCX")
    except (zipfile.BadZipFile, KeyError, OSError, RuntimeError, SyntaxError, cv2.error) as exc:
        raise ValueError("试卷文件损坏、加密或内容无法读取") from exc


def _clean_and_save(directory, page_num, image, corners, settings, created):
    """以原图重新净化页面，返回本次生成的图片位置及四角。"""
    corners = _canonical_corners(corners, image)
    cleaned = clean_exam_page_image(image, corners, settings)
    return _write_page_image(directory / "cleaned", page_num, cleaned, created), corners


def create_and_ingest_paper(conn, slug, files, title, exam_year="", semester="", source_label="",
                            auto_process=True):
    """原子建档并按上传顺序拆分所有文件，可在建档时生成逐页清洗预览。"""
    require_course(conn, slug)
    if not title.strip():
        raise ValueError("试卷标题不能为空")
    created, formats = [], set()
    try:
        with conn:
            paper_id = conn.execute("""INSERT INTO past_exam_papers
                (course_slug, title, exam_year, semester, source_label) VALUES (?, ?, ?, ?, ?)""",
                (slug, title.strip(), exam_year, semester, source_label)).lastrowid
            directory = paper_dir(slug, paper_id)
            count = 0
            for name, data in _limited_uploads(files):
                before = count
                suffix = Path(name).suffix.lower()
                formats.add("image" if suffix in _IMAGE_SUFFIXES else suffix.lstrip("."))
                for image, native_text, blocks in _uploaded_pages(name, data):
                    count += 1
                    original = _write_page_image(directory / "raw", count, image, created)
                    cleaned, corners, settings = "", [], {}
                    if auto_process:
                        settings = _DEFAULT_CLEAN
                        cleaned, corners = _clean_and_save(directory, count, image, None, settings, created)
                    height, width = image.shape[:2]
                    conn.execute("""INSERT INTO past_exam_pages
                        (paper_id, page_num, original_image_path, cleaned_image_path, width, height,
                         corners_json, options_json, native_text, ocr_blocks_json)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (paper_id, count, original, cleaned,
                        width, height, json.dumps(corners), json.dumps(settings), native_text,
                        json.dumps(blocks, ensure_ascii=False)))
                if before == count:
                    raise ValueError("上传的文件没有可用页面")
            if not count:
                raise ValueError("请选择至少一份试卷文件")
            input_format = next(iter(formats)) if len(formats) == 1 else "mixed"
            status = "processed" if auto_process else "uploaded"
            conn.execute("UPDATE past_exam_papers SET page_count=?, input_format=?, status=? WHERE id=?",
                         (count, input_format, status, paper_id))
            return get_paper_detail(conn, slug, paper_id)
    except Exception:
        _remove_created(created)
        raise


def _reprocess_page(conn, slug, item, corners, options, created):
    """从原图生成新版本，清除扫描页过期的 OCR 坐标并保留原生行框。"""
    directory = paper_dir(slug, item.paper_id)
    image = _decode_upload_image(stored_path(item.original_image_path).read_bytes())
    settings = _DEFAULT_CLEAN | item.options | options
    previous_corners = item.corners or None
    cleaned, corners = _clean_and_save(directory, item.page_num, image,
        previous_corners if corners is None else corners, settings, created)
    conn.execute("""UPDATE past_exam_pages SET cleaned_image_path=?, corners_json=?, options_json=?,
                    ocr_blocks_json=CASE WHEN trim(native_text)='' THEN '[]'
                    ELSE ocr_blocks_json END WHERE id=?""",
                 (cleaned, json.dumps(corners), json.dumps(settings), item.id))
    return cleaned


def process_page(conn, slug, paper_id, page_num, corners=None, **options):
    """根据新角点或清洗参数重算页面，并使旧扫描 PDF 失效。"""
    created = []
    try:
        with conn:
            conn.execute("""UPDATE past_exam_papers SET track1_pdf_path='', updated_at=CURRENT_TIMESTAMP
                            WHERE course_slug=? AND id=?""", (slug, paper_id))
            item = get_page(conn, slug, paper_id, page_num)
            _reprocess_page(conn, slug, item, corners, options, created)
            conn.execute("""UPDATE past_exam_papers SET status=CASE
                WHEN EXISTS(SELECT 1 FROM past_exam_questions WHERE paper_id=?) THEN 'extracted'
                WHEN EXISTS(SELECT 1 FROM past_exam_pages WHERE paper_id=? AND cleaned_image_path='') THEN 'uploaded'
                ELSE 'processed' END WHERE id=? AND status IN ('uploaded','processed','track1_ready')""",
                (paper_id, paper_id, paper_id))
            updated = get_page(conn, slug, paper_id, page_num)
    except Exception:
        _remove_created(created)
        raise
    if item.cleaned_image_path:
        _remove_created([stored_path(item.cleaned_image_path)])
    return updated


def _a4_canvas_png(path):
    """将清洗页等比居中放置在含 120 像素白边的 300 DPI A4 画布内。"""
    image = _decode_upload_image(stored_path(path).read_bytes())
    width, height, margin = 2480, 3508, 120
    h, w = image.shape[:2]
    scale = min((width - margin * 2) / w, (height - margin * 2) / h)
    new_w, new_h = max(1, round(w * scale)), max(1, round(h * scale))
    resized = cv2.resize(image, (new_w, new_h),
                         interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC)
    if np.array_equal(resized[:, :, 0], resized[:, :, 1]) and np.array_equal(resized[:, :, 1], resized[:, :, 2]):
        resized = resized[:, :, 0]
    x, y = (width - new_w) // 2, (height - new_h) // 2
    canvas = cv2.copyMakeBorder(resized, y, height - new_h - y, x, width - new_w - x,
                                cv2.BORDER_CONSTANT, value=(255, 255, 255))
    return _png_bytes(canvas)


def build_track1_pdf(conn, slug: str, paper_id: int) -> dict:
    """将整卷清洗页无损封装为标准 A4 扫描 PDF，必要时先清洗原始页。"""
    created = []
    output = safe_path(config.get_data_dir() / "exports" / f"past_exam_{slug}_{paper_id}_track1_scan.pdf")
    temporary = safe_path(output.with_name(f"{uuid4().hex}.tmp"))
    try:
        with ExitStack() as publication, conn:
            conn.execute("""UPDATE past_exam_papers SET updated_at=CURRENT_TIMESTAMP
                            WHERE course_slug=? AND id=?""", (slug, paper_id))
            require_paper(conn, slug, paper_id)
            images = []
            pages = conn.execute("SELECT * FROM past_exam_pages WHERE paper_id=? ORDER BY page_num", (paper_id,))
            for row in pages:
                path = row["cleaned_image_path"]
                if not path:
                    path = _reprocess_page(conn, slug, _page_item(slug, row), None, {}, created)
                # 转换器只持有路径列表，下一页开始前即可释放上一页的 A4 像素与 PNG。
                frame = safe_path(output.parent / f".{uuid4().hex}.png")
                with frame.open("xb") as stream:
                    publication.callback(frame.unlink, missing_ok=True)
                    stream.write(_a4_canvas_png(path))
                images.append(str(frame))
            if not images:
                raise ValueError("试卷没有可导出的页面")
            layout = img2pdf.get_layout_fun((img2pdf.mm_to_pt(210), img2pdf.mm_to_pt(297)))
            with temporary.open("xb") as stream:
                img2pdf.convert(*images, layout_fun=layout, outputstream=stream)
            conn.execute("UPDATE past_exam_papers SET track1_pdf_path=?, status='track1_ready' WHERE id=?",
                         (relative_path(output), paper_id))
            publication.enter_context(_publish_exam_files({output: temporary}))
    except Exception:
        _remove_created(created)
        raise
    finally:
        temporary.unlink(missing_ok=True)
    return {"paper_id": paper_id, "pdf_path": str(output), "download_url": export_url(output),
            "page_count": len(images)}

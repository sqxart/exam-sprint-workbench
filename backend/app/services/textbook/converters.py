"""教材源文档解析、OCR 与逐页转换后端。"""

import base64
import importlib.util
import io
import math
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from contextlib import contextmanager
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Protocol
from urllib.parse import quote
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import pymupdf

from ... import config
from ...models.schemas import ConverterBackendInfo
from .. import byom_client


_NUMERAL = r"[0-9零〇一二两三四五六七八九十百]+"
_CHAPTER_PREFIX = re.compile(rf"^(?:第\s*({_NUMERAL})\s*章|(?:chapter|ch\.?)\s*(\d+)\b)", re.I)


def _number(value: str) -> int | None:
    """将章号或版次中的中文数词和阿拉伯数字还原为整数。"""
    if value.isdecimal():
        return int(value)
    total = digit = 0
    digits = "零一二三四五六七八九"
    for ch in value.replace("两", "二").replace("〇", "零"):
        if ch in digits:
            digit = digits.index(ch)
        elif ch in "十百":
            total += (digit or 1) * {"十": 10, "百": 100}[ch]
            digit = 0
        else:
            return None
    return total + digit if value else None


def _chapter_numbers(code: str) -> set[int]:
    """解析考纲章码，兼容 Ch1-3、第一章、Chapter 1 和单数字。"""
    code = unicodedata.normalize("NFKC", code).strip()
    span = re.fullmatch(r"(?:ch(?:apter)?\.?\s*)?(\d+)\s*[-~–至]\s*(\d+)", code, re.I)
    if span and int(span[2]) - int(span[1]) < 1000:
        return set(range(int(span[1]), int(span[2]) + 1))
    chapter = _CHAPTER_PREFIX.match(code)
    value = _number(chapter[1] or chapter[2]) if chapter else _number(code)
    return {value} if value is not None else set()


def _compact(text: str) -> str:
    """归一全半角、空白和标点，保留连续汉字及英文数字。"""
    return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", text).casefold())


def _title_affinity(left: str, right: str) -> float:
    """比较章名，忽略目录编号、分隔符及带页码的点线。"""
    left, right = (_compact(_CHAPTER_PREFIX.sub("", re.sub(r"(?:\.{2,}|…+)\s*\d+$", "", text.strip())))
                   for text in (left, right))
    if not left or not right:
        return 0.0
    if left == right:
        return 1.0
    if min(len(left), len(right)) >= 2 and (left in right or right in left):
        return 0.9
    return SequenceMatcher(None, left, right).ratio()


_LOCAL_BACKEND = "local_pymupdf_rapidocr"
_CHAPTER_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?P<code>第\s*[零〇一二两三四五六七八九十百千\d]+\s*章|Chapter\s+\d+)"
    r"[\s:：.、\-]*(?P<title>[^\n]{0,120})$", re.I,
)
_OCR_LOCK = Lock()


@lru_cache(maxsize=1)
def _rapid_engine():
    """复用本地 CPU 识别会话，限制并行线程以减少整本扫描时的峰值内存。"""
    from rapidocr_onnxruntime import RapidOCR

    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def _ocr_image(image_bytes: bytes, ocr_runner=None) -> str:
    """将图片解码为 OpenCV 像素并按阅读顺序汇合识别结果。"""
    import cv2
    import numpy as np

    if not image_bytes:
        raise ValueError("图片为空")
    pixels = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if pixels is None:
        raise ValueError("图片无法解码")
    if ocr_runner is None:
        with _OCR_LOCK:
            result = _rapid_engine()(pixels)
    else:
        result = ocr_runner(pixels)
    if isinstance(result, tuple):
        result = result[0]
    if isinstance(result, str):
        return result.strip()
    return "\n".join(str(item[1]) for item in result or [] if len(item) >= 2)


def _page_png(page, dpi: int) -> bytes:
    """常规页面按指定分辨率渲染，特大幅面限制总像素并及时释放光栅。"""
    width, height = page.rect.width, page.rect.height
    scale = min(dpi / 72, math.sqrt(8_000_000 / max(1, width * height)),
                8192 / max(1, width, height))
    return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale),
                           colorspace=pymupdf.csRGB, alpha=False).tobytes("png")


class TextbookConverterBackend(Protocol):
    """约定转换器的就绪探测和 PDF 单页转换，调用方负责断点与文件生命周期。"""

    name: str
    description: str

    def available(self) -> bool:
        """检查本机依赖或当前服务配置。"""
        ...

    def convert(self, page, folder: Path) -> tuple[str, str]:
        """读取一个 PDF 页面，返回页面类型及原文。"""
        ...


class _LocalConverter:
    """优先保留数字文字层，仅对短文本页启动本地 OCR。"""

    name = _LOCAL_BACKEND
    description = "PyMuPDF 逐页提取文字，扫描页使用 RapidOCR，支持 PDF、DOCX、Markdown。"

    def available(self) -> bool:
        """检查本地转换所需的 PDF 和图像识别依赖。"""
        return all(importlib.util.find_spec(name) is not None
                   for name in ("pymupdf", "cv2", "rapidocr_onnxruntime"))

    def convert(self, page, folder: Path) -> tuple[str, str]:
        """保留数字原文，扫描结果为空时保留已有的稀疏文字。"""
        native = page.get_text(sort=True).strip()
        if len(re.sub(r"\s", "", native)) >= 30:
            return "digital", native
        recognized = _ocr_image(_page_png(page, 160))
        return "scan", recognized or native


class _MinerUConverter:
    """用本机 MinerU 的单页图片入口解析版式和公式。"""

    name = "mineru"
    description = "通过本机 MinerU 命令和已下载模型转换单页。"

    def available(self) -> bool:
        """检查新版或旧版命令入口。"""
        return bool(shutil.which("mineru-kit") or shutil.which("mineru"))

    def convert(self, page, folder: Path) -> tuple[str, str]:
        """将单页输入与临时结果限制在本教材目录内。"""
        from .ingest import _atomic_bytes

        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            image = config.assert_safe_write_path(Path(tmp) / "page.png")
            _atomic_bytes(image, _page_png(page, 160))
            output = config.assert_safe_write_path(Path(tmp) / "output.md")
            modern = shutil.which("mineru-kit")
            if modern:
                args = [modern, "parse", str(image), "-o", str(output)]
            else:
                args = [shutil.which("mineru"), "-p", str(image), "-o", tmp, "-b", "pipeline"]
            subprocess.run(args, cwd=tmp, env={**os.environ, "MINERU_MODEL_SOURCE": "local"},
                           check=True, timeout=180, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           **config.subprocess_window_kwargs())
            if not modern:
                output = next(Path(tmp).rglob("*.md"))
            return "mineru", output.read_text(encoding="utf-8").strip()


class _Pix2TextConverter:
    """使用本地 Pix2Text 转写文字及数学公式。"""

    name = "pix2text"
    description = "通过本机 Pix2Text 将图片中的公式与文字转成 Markdown。"

    def available(self) -> bool:
        """检查 Pix2Text 模块是否存在。"""
        return importlib.util.find_spec("pix2text") is not None

    @lru_cache(maxsize=1)
    def _engine(self):
        """复用已经初始化的数学公式识别模型。"""
        from pix2text import Pix2Text

        return Pix2Text.from_config()

    def convert(self, page, folder: Path) -> tuple[str, str]:
        """传入一页图像，保留识别器返回的公式标记。"""
        from PIL import Image

        with Image.open(io.BytesIO(_page_png(page, 160))) as image:
            text = self._engine().recognize_text_formula(image, return_text=True)
        if not isinstance(text, str):
            raise ValueError("Pix2Text 未返回文字")
        return "pix2text", text


class _ByomConverter:
    """显式选择视觉模型时，按已配置供应商的图像消息协议转写单页。"""

    name = "byom_vlm"
    description = "使用已配置的视觉模型逐页识别。仅在选择此后端时向服务发送页面。"

    def available(self) -> bool:
        """核对供应商、模型名和服务所需的认证状态。"""
        settings = byom_client.get_public_settings()
        return bool(settings.provider != "none" and settings.model.strip() and
                    (settings.has_api_key or (settings.provider == "ollama" and
                     byom_client._local_endpoint(settings.base_url or "http://127.0.0.1:11434"))))

    def convert(self, page, folder: Path) -> tuple[str, str]:
        """构造图文请求并仅提取模型正文，服务错误由管线降级处理。"""
        import httpx

        settings = byom_client._settings()
        provider, model = settings["provider"], settings["model"]
        base = (settings.get("base_url") or byom_client._DEFAULT_URLS[provider]).rstrip("/")
        key = settings.get("api_key", "")
        encoded = base64.b64encode(_page_png(page, 160)).decode("ascii")
        prompt = "逐字转写本页，保留段落与公式。仅输出教材正文。"
        headers = {}
        if provider == "gemini":
            url = f"{base}/models/{quote(model.removeprefix('models/'), safe='')}:generateContent"
            headers["x-goog-api-key"] = key
            payload = {"contents": [{"parts": [{"text": prompt},
                       {"inline_data": {"mime_type": "image/png", "data": encoded}}]}]}
        else:
            url = base + ("/api/chat" if provider == "ollama" else "/chat/completions")
            if key:
                headers["Authorization"] = "Bearer " + key
            message = {"role": "user", "content": prompt, "images": [encoded]}
            if provider != "ollama":
                message = {"role": "user", "content": [{"type": "text", "text": prompt},
                           {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}}]}
            payload = {"model": model, "messages": [message], "stream": False}
        reply = httpx.post(url, headers=headers, json=payload, timeout=settings["timeout_seconds"])
        reply.raise_for_status()
        data = reply.json()
        if provider == "gemini":
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
        elif provider == "ollama":
            text = data["message"]["content"]
        else:
            text = data["choices"][0]["message"]["content"]
        if not isinstance(text, str) or not text.strip():
            raise ValueError("视觉模型未返回文字")
        return "byom_vlm", text.replace(key, "***") if key else text


_CONVERTERS: dict[str, TextbookConverterBackend] = {
    converter.name: converter for converter in
    (_LocalConverter(), _MinerUConverter(), _Pix2TextConverter(), _ByomConverter())
}


def list_converter_backends() -> list[ConverterBackendInfo]:
    """列出已注册的转换器以及本机的实际可用状态。"""
    return [ConverterBackendInfo(name=item.name, description=item.description, available=item.available())
            for item in _CONVERTERS.values()]


def _word_lines(path: Path):
    """逐段解析 Word 正文，包括表格文字、分页符与行内换行。"""
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with ZipFile(path) as doc, doc.open("word/document.xml") as stream:
            for _, element in ElementTree.iterparse(stream, events=("end",)):
                if element.tag != ns + "p":
                    continue
                parts = []
                for node in element.iter():
                    if node.tag == ns + "t":
                        parts.append(node.text or "")
                    elif node.tag == ns + "tab":
                        parts.append("\t")
                    elif node.tag in (ns + "br", ns + "lastRenderedPageBreak"):
                        page_break = node.tag.endswith("lastRenderedPageBreak") or node.get(ns + "type") == "page"
                        parts.append("\f" if page_break else "\n")
                yield "".join(parts)
                element.clear()
    except (BadZipFile, ElementTree.ParseError, KeyError) as exc:
        raise ValueError("DOCX 正文无法读取") from exc


def _text_pages(path: Path):
    """没有物理页码的文件按显式分页或章标题生成稳定的定位页。"""
    with _text_lines(path) as lines:
        parts = []
        for line in lines:
            for i, section in enumerate(line.rstrip("\r\n").split("\f")):
                if parts and (i > 0 or _CHAPTER_HEADING.fullmatch(section)):
                    text = "\n".join(parts).strip()
                    if text:
                        yield text
                    parts = []
                parts.append(section)
        text = "\n".join(parts).strip()
        if text:
            yield text


@contextmanager
def _text_lines(path: Path):
    """在只读句柄的生命周期内迭代 Markdown 行或 Word 段落。"""
    if path.suffix.lower() == ".docx":
        yield _word_lines(path)
    else:
        with path.open(encoding="utf-8-sig") as stream:
            yield stream


@contextmanager
def _source_pages(path: Path):
    """提供总页数、书签和按原始次序的懒加载页迭代器。"""
    if path.suffix.lower() == ".pdf":
        try:
            doc = pymupdf.open(path)
        except (pymupdf.FileDataError, pymupdf.EmptyFileError) as exc:
            raise ValueError("PDF 文件无法读取") from exc
        with doc:
            if not doc.is_pdf:
                raise ValueError("输入文件不含 PDF 文档")
            if doc.needs_pass:
                raise ValueError("PDF 已加密，须先提供可读取的副本")
            yield doc.page_count, doc.get_toc(), range(doc.page_count), doc
    elif path.suffix.lower() in (".md", ".docx"):
        total = sum(1 for _ in _text_pages(path))
        yield total, [], _text_pages(path), None
    else:
        raise ValueError("教材仅支持 PDF、DOCX 或 Markdown")

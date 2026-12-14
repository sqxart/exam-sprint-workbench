"""doc_composer 数据模型定义（不依赖 FastAPI / Web UI）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

OutputFormat = Literal["md", "html", "docx", "pdf", "merge_pdf"]
PaperSize = Literal["A4", "B5", "Letter"]
PresetName = Literal["concise-quiz", "mobile-commute", "chapter-split-bundle"] | None

PRESET_FORMATS: dict[str, tuple[OutputFormat, ...]] = {
    "concise-quiz": ("docx", "pdf"),
    "mobile-commute": ("pdf", "html"),
    "chapter-split-bundle": ("merge_pdf", "pdf"),
}


def resolve_output_format(output_format: OutputFormat | None, preset: PresetName) -> OutputFormat:
    """解析预设的默认主产物，并检查显式选择的格式。"""
    if preset is None:
        return output_format or "md"
    formats = PRESET_FORMATS.get(preset)
    if formats is None:
        raise ValueError(f"不支持的导出预设：{preset}")
    if output_format is not None and output_format not in formats:
        raise ValueError(f"{preset} 支持的主产物格式为 {' / '.join(formats)}")
    return output_format or formats[0]


@dataclass(slots=True)
class ComposeItem:
    """参与汇编的单个文档、章节、笔记或题目素材。"""

    item_id: str
    title: str
    kind: str = "markdown"  # markdown | text | pdf | office | question | kb_doc
    content_markdown: str = ""
    source_path: Path | None = None
    page_ranges: str = ""
    anchor: str = ""
    source_label: str = ""
    chapter_label: str = ""
    structured: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ComposeOptions:
    """双轨汇编导出配置。"""

    title: str = "课程资料汇编"
    subtitle: str = ""
    output_format: OutputFormat = "md"
    strict: bool = False
    include_toc: bool = True
    include_page_numbers: bool = True
    paper: PaperSize = "A4"
    font_family: str | None = None
    office_converter: Callable[[Path], Path | None] | None = None
    preset: PresetName = None


@dataclass(slots=True)
class ComposeResult:
    """汇编输出与元数据记录。"""

    output_path: Path
    metadata_path: Path
    requested_format: str
    actual_format: str
    degraded: bool
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    extra_artifacts: list[dict[str, str]] = field(default_factory=list)

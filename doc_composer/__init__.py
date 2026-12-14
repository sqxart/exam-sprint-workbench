"""独立无 UI 文档汇编与格式转换子包（支持内容重排与原件 PDF 拼装）。"""

from .composer import (
    DependencyMissingError,
    compose_bundle,
    parse_page_ranges,
    probe_composer_tools,
)
from .fonts import FontSpec, detect_cjk_font
from .models import ComposeItem, ComposeOptions, ComposeResult, PresetName
from .solve_sheet import render_solve_sheet, select_packet_questions

__all__ = [
    "ComposeItem",
    "ComposeOptions",
    "ComposeResult",
    "DependencyMissingError",
    "FontSpec",
    "PresetName",
    "compose_bundle",
    "detect_cjk_font",
    "parse_page_ranges",
    "probe_composer_tools",
    "render_solve_sheet",
    "select_packet_questions",
]

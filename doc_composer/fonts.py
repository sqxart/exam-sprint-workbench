"""中文字体探测与显式路径解析，避免 Typst 依赖隐式系统字体名。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from backend.app import config


@dataclass(slots=True)
class FontSpec:
    """解析出的显式字体配置。"""

    family: str
    font_path: Path | None
    font_dir: Path | None
    source: str  # bundled | system | fallback


_CANDIDATE_FILES: tuple[tuple[str, str], ...] = (
    ("NotoSansSC-VF.ttf", "Noto Sans SC"),
    ("NotoSansCJKsc-Regular.otf", "Noto Sans CJK SC"),
    ("NotoSansCJK-Regular.ttc", "Noto Sans CJK SC"),
    ("SourceHanSansCN-Regular.otf", "Source Han Sans CN"),
    ("NotoSerifSC-VF.ttf", "Noto Serif SC"),
    ("msyh.ttc", "Microsoft YaHei"),
    ("simhei.ttf", "SimHei"),
    ("Deng.ttf", "DengXian"),
    ("simsun.ttc", "SimSun"),
    ("PingFang.ttc", "PingFang SC"),
    ("wqy-zenhei.ttc", "WenQuanYi Zen Hei"),
)


def _font_search_dirs() -> list[tuple[Path, str]]:
    """按随包字体优先、系统字体兜底的顺序返回扫描目录。"""
    repo_root = Path(__file__).resolve().parents[1]
    bundle_root = Path(getattr(sys, "_MEIPASS", repo_root))
    dirs: list[tuple[Path, str]] = []
    for bundled in dict.fromkeys((
        Path(__file__).resolve().parent / "assets" / "fonts",
        bundle_root / "assets" / "fonts",
        bundle_root / "frontend" / "public" / "fonts",
        repo_root / "assets" / "fonts",
        repo_root / "frontend" / "public" / "fonts",
    )):
        if bundled.is_dir():
            dirs.append((bundled, "bundled"))

    if sys.platform == "win32":
        windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
        fonts_dir = windir / "Fonts"
        if fonts_dir.is_dir():
            dirs.append((fonts_dir, "system"))
        local_fonts = Path.home() / "AppData" / "Local" / "Microsoft" / "Windows" / "Fonts"
        if local_fonts.is_dir():
            dirs.append((local_fonts, "system"))
    elif sys.platform == "darwin":
        for d in (Path("/System/Library/Fonts"), Path("/Library/Fonts"), Path.home() / "Library" / "Fonts"):
            if d.is_dir():
                dirs.append((d, "system"))
    else:
        for d in (
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            Path.home() / ".local" / "share" / "fonts",
        ):
            if d.is_dir():
                dirs.append((d, "system"))
    return dirs


def _typst_font_families(typst_bin: str | None, font_dir: Path) -> set[str]:
    """调用 typst fonts --font-path 验证目录中实际可见的字体族名称。"""
    if not typst_bin or not font_dir.is_dir():
        return set()
    try:
        proc = subprocess.run(
            [typst_bin, "fonts", "--font-path", str(font_dir)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            **config.subprocess_window_kwargs(),
        )
        if proc.returncode != 0:
            return set()
        return {line.strip() for line in proc.stdout.splitlines() if line.strip()}
    except (OSError, subprocess.TimeoutExpired):
        return set()


def detect_cjk_font(preferred: str | None = None, *, typst_bin: str | None = None) -> FontSpec:
    """显式探测可用的中文字体文件路径与族名，确保 Typst 编译可复现。"""
    resolved_typst = typst_bin or os.environ.get("COURSEHUB_TYPST_BIN", "").strip() or shutil.which("typst")
    search_dirs = _font_search_dirs()

    for font_dir, source in search_dirs:
        typst_families = _typst_font_families(resolved_typst, font_dir)
        candidates = list(_CANDIDATE_FILES)
        if preferred:
            candidates.sort(key=lambda item: 0 if item[1].casefold() == preferred.casefold() else 1)

        for filename, family in candidates:
            direct = font_dir / filename
            matched_file: Path | None = direct if direct.is_file() else None
            if matched_file is None and source == "system" and sys.platform != "win32":
                # Linux /usr/share/fonts 下常见嵌套子目录
                found = next(font_dir.rglob(filename), None)
                if found and found.is_file():
                    matched_file = found
            if matched_file is None:
                continue
            if typst_families and family not in typst_families:
                continue
            return FontSpec(
                family=family,
                font_path=matched_file,
                font_dir=matched_file.parent,
                source=source,
            )

    fallback_family = preferred.strip() if preferred and preferred.strip() else "Noto Sans CJK SC"
    return FontSpec(family=fallback_family, font_path=None, font_dir=None, source="fallback")

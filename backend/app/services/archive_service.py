"""受限沙箱下的 7-Zip 安全列表预检与归档解压服务（不引入 rarfile/unrar）。"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .. import config

DEFAULT_SEVEN_ZIP_PATH = Path(r"C:\Program Files\7-Zip\7z.exe")
MAX_EXTRACT_BYTES = 500 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2000
MAX_NESTING_DEPTH = 2
LIST_TIMEOUT_SEC = 60
EXTRACT_TIMEOUT_SEC = 120
SUPPORTED_ARCHIVE_SUFFIXES = {".zip", ".7z", ".rar"}

_MOJIBAKE_HINT = re.compile(r"[\ufffd\u2500-\u257f\u00c0-\u00ff]")
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_ENCRYPTED_MSG = re.compile(r"(wrong password|encrypted|data error in encrypted|enter password)", re.I)


@dataclass(slots=True)
class ArchiveExtractResult:
    """安全归档解压结果。"""

    status: str  # ok | encrypted | dependency_missing | rejected_unsafe | failed
    files: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error_code: str = ""
    message: str = ""
    skipped_encrypted: list[str] = field(default_factory=list)


def resolve_seven_zip_path() -> Path | None:
    """定位合法的 7z 可执行文件；显式拒绝 WindowsApps 别名路径，并在未显式覆盖时支持 PATH 中的 7z。"""
    configured = os.environ.get("SEVEN_ZIP_PATH", "").strip()
    if configured:
        candidate = Path(configured)
        if "windowsapps" in str(candidate).casefold():
            return None
        return candidate if candidate.is_file() else None
    if DEFAULT_SEVEN_ZIP_PATH.is_file() and "windowsapps" not in str(DEFAULT_SEVEN_ZIP_PATH).casefold():
        return DEFAULT_SEVEN_ZIP_PATH
    found = shutil.which("7z") or shutil.which("7zz")
    if found and "windowsapps" not in found.casefold():
        candidate = Path(found)
        if candidate.is_file():
            return candidate
    return None


def _is_unsafe_entry_path(raw_path: str) -> bool:
    """拦截绝对路径、盘符、空路径与任何含 .. 的路径穿越条目。"""
    if not raw_path or raw_path.startswith(("/", "\\")) or ":" in raw_path:
        return True
    normalized = raw_path.replace("\\", "/")
    posix = PurePosixPath(normalized)
    if posix.is_absolute():
        return True
    return any(part in ("..", ".") for part in posix.parts)


def _is_symlink_entry(entry: dict[str, str]) -> bool:
    """依据 7z -slt 字段判断条目是否为符号链接或重解析点。"""
    if entry.get("Symbolic Link", "").strip():
        return True
    mode = entry.get("Mode", "").strip().lower()
    if mode.startswith("l"):
        return True
    attrs = entry.get("Attributes", "").strip().upper()
    if "L" in attrs and not attrs.isdigit():
        return True
    chars = entry.get("Characteristics", "").strip().lower()
    if "symlink" in chars or "reparse" in chars:
        return True
    return False


def _parse_slt_entries(stdout: str) -> list[dict[str, str]]:
    """解析 `7z l -slt -ba` 的分段键值对输出。"""
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        if " = " in line:
            key, _, val = line.partition(" = ")
            current[key.strip()] = val.strip()
    if current:
        entries.append(current)
    return entries


def _has_zip_mojibake(paths: list[Path]) -> bool:
    """检测 zip 解压结果是否存在疑似 CP437 错解导致的中文文件名乱码。"""
    for path in paths:
        name = path.name
        if _MOJIBAKE_HINT.search(name) and not _CJK_CHAR.search(name):
            return True
    return False


def _run_7z(args: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
    """以非交互方式执行 7z 子进程，禁止读取 stdin 并控制超时。"""
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **config.subprocess_window_kwargs(),
    )


def _preflight_archive(exe: Path, archive_path: Path) -> tuple[str, str]:
    """执行 `7z l -slt -ba -pX` 预检，拦截加密包、路径穿越与炸弹超限归档。"""
    try:
        proc = _run_7z([str(exe), "l", "-slt", "-ba", "-pX", str(archive_path)], timeout=LIST_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        return "rejected_unsafe", "归档列表预检超时"

    combined = f"{proc.stdout}\n{proc.stderr}"
    if proc.returncode != 0:
        if _ENCRYPTED_MSG.search(combined):
            return "encrypted", "归档受密码保护，已跳过"
        return "failed", f"7-Zip 列表预检失败：{combined.strip()[:240]}"

    entries = _parse_slt_entries(proc.stdout)
    if len(entries) > MAX_ARCHIVE_ENTRIES:
        return "rejected_unsafe", f"归档条目数 ({len(entries)}) 超出上限 {MAX_ARCHIVE_ENTRIES}"

    total_size = 0
    for entry in entries:
        if entry.get("Encrypted", "-") == "+":
            return "encrypted", "归档包含加密条目，已跳过"
        raw_path = entry.get("Path", "")
        if _is_unsafe_entry_path(raw_path):
            return "rejected_unsafe", f"归档包含非法路径条目：{raw_path}"
        if _is_symlink_entry(entry):
            return "rejected_unsafe", f"归档包含禁止的符号链接条目：{raw_path}"
        size_str = entry.get("Size", "0").strip()
        if size_str.isdigit():
            total_size += int(size_str)
            if total_size > MAX_EXTRACT_BYTES:
                return "rejected_unsafe", f"归档声明解压总大小超出上限 {MAX_EXTRACT_BYTES} 字节"

    return "ok", ""


def _clear_dir(directory: Path) -> None:
    """安全清空目标临时目录内部文件，保留目录本身。"""
    if not directory.is_dir():
        return
    for item in list(directory.iterdir()):
        if item.is_symlink() or item.is_file():
            item.unlink(missing_ok=True)
        elif item.is_dir():
            shutil.rmtree(item)


def extract_archive_safely(
    archive_path: Path,
    dest_dir: Path,
    *,
    depth: int = 0,
    max_depth: int = MAX_NESTING_DEPTH,
) -> ArchiveExtractResult:
    """安全解压归档文件至 dest_dir，返回解压文件列表与安全/依赖状态。"""
    exe = resolve_seven_zip_path()
    if exe is None:
        configured = os.environ.get("SEVEN_ZIP_PATH", "").strip()
        msg = (
            "拒绝使用 WindowsApps 别名路径下的 7-Zip"
            if "windowsapps" in configured.casefold()
            else "未检测到可用的 7-Zip (C:\\Program Files\\7-Zip\\7z.exe)"
        )
        return ArchiveExtractResult(
            status="dependency_missing",
            error_code="DEPENDENCY_MISSING",
            message=msg,
            warnings=[msg],
        )

    pre_status, pre_msg = _preflight_archive(exe, archive_path)
    if pre_status != "ok":
        return ArchiveExtractResult(
            status=pre_status,
            message=pre_msg,
            warnings=[pre_msg] if pre_msg else [],
            skipped_encrypted=[archive_path.name] if pre_status == "encrypted" else [],
        )

    stage_dir = dest_dir / f"_extract_d{depth}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    _clear_dir(stage_dir)

    def _run_extract(extra_args: list[str] = ()) -> subprocess.CompletedProcess[str]:
        return _run_7z(
            [str(exe), "x", str(archive_path), f"-o{stage_dir}", "-y", "-bso0", "-bsp0", "-pX", *extra_args],
            timeout=EXTRACT_TIMEOUT_SEC,
        )

    try:
        proc = _run_extract()
    except subprocess.TimeoutExpired:
        _clear_dir(stage_dir)
        return ArchiveExtractResult(status="rejected_unsafe", message="归档解压超过 120 秒已中止", warnings=["归档解压超时"])

    combined = f"{proc.stdout}\n{proc.stderr}"
    if proc.returncode != 0:
        _clear_dir(stage_dir)
        if _ENCRYPTED_MSG.search(combined):
            msg = f"加密归档 {archive_path.name} 已跳过"
            return ArchiveExtractResult(status="encrypted", message=msg, warnings=[msg], skipped_encrypted=[archive_path.name])
        return ArchiveExtractResult(status="failed", message=f"归档解压失败：{combined.strip()[:240]}")

    all_entries = list(stage_dir.rglob("*"))
    extracted_items = [p for p in all_entries if p.is_file() or p.is_symlink()]
    if archive_path.suffix.lower() == ".zip" and _has_zip_mojibake(all_entries):
        _clear_dir(stage_dir)
        try:
            retry_proc = _run_extract(["-mcp=936"])
        except subprocess.TimeoutExpired:
            _clear_dir(stage_dir)
            return ArchiveExtractResult(status="rejected_unsafe", message="归档 GBK 重试解压超时")
        retry_combined = f"{retry_proc.stdout}\n{retry_proc.stderr}"
        if retry_proc.returncode != 0:
            _clear_dir(stage_dir)
            if _ENCRYPTED_MSG.search(retry_combined):
                msg = f"加密归档 {archive_path.name} 已跳过"
                return ArchiveExtractResult(
                    status="encrypted", message=msg, warnings=[msg], skipped_encrypted=[archive_path.name]
                )
            return ArchiveExtractResult(
                status="failed", message=f"归档 GBK 重试解压失败：{retry_combined.strip()[:240]}"
            )
        all_entries = list(stage_dir.rglob("*"))
        extracted_items = [p for p in all_entries if p.is_file() or p.is_symlink()]

    stage_resolved = stage_dir.resolve()
    if len(extracted_items) > MAX_ARCHIVE_ENTRIES:
        _clear_dir(stage_dir)
        return ArchiveExtractResult(status="rejected_unsafe", message="实际解压文件数超限")

    total_bytes = 0
    collected: list[Path] = []
    warnings: list[str] = []
    skipped_encrypted: list[str] = []

    for idx, item in enumerate(sorted(extracted_items)):
        if item.is_symlink():
            _clear_dir(stage_dir)
            return ArchiveExtractResult(status="rejected_unsafe", message=f"检测到非法符号链接：{item.name}")
        resolved = item.resolve()
        if not resolved.is_relative_to(stage_resolved):
            _clear_dir(stage_dir)
            return ArchiveExtractResult(status="rejected_unsafe", message=f"解压路径越界：{item.name}")
        total_bytes += item.stat().st_size
        if total_bytes > MAX_EXTRACT_BYTES:
            _clear_dir(stage_dir)
            return ArchiveExtractResult(status="rejected_unsafe", message="实际解压总大小超出 500MB 上限")

        if item.suffix.lower() in SUPPORTED_ARCHIVE_SUFFIXES and depth < max_depth:
            nested_dir = stage_dir / f"_nested_{idx}"
            nested_res = extract_archive_safely(item, nested_dir, depth=depth + 1, max_depth=max_depth)
            warnings.extend(nested_res.warnings)
            skipped_encrypted.extend(nested_res.skipped_encrypted)
            if nested_res.status == "ok":
                collected.extend(nested_res.files)
            elif nested_res.status == "encrypted":
                # 嵌套加密包跳过，保留外层其余正常文件。
                continue
            elif nested_res.status == "rejected_unsafe":
                _clear_dir(stage_dir)
                return ArchiveExtractResult(status="rejected_unsafe", message=nested_res.message, warnings=warnings)
            else:
                collected.append(item)
        else:
            collected.append(item)

    return ArchiveExtractResult(
        status="ok",
        files=collected,
        warnings=warnings,
        skipped_encrypted=skipped_encrypted,
    )

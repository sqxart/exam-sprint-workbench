"""本地存储位置与只读资料目录的写入边界。"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

try:
    from ntpath import isreserved as is_reserved_filename
except ImportError:
    _WINDOWS_RESERVED_STEMS = frozenset({
        "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    })

    def is_reserved_filename(path: str | os.PathLike[str]) -> bool:
        """兼容 Python 3.11/3.12 的 Windows 保留设备名判定。"""
        text = os.fsdecode(path)
        for part in re.split(r"[\\/]", text):
            if not part or part in (".", ".."):
                continue
            if part.endswith((" ", ".")):
                return True
            stem = part.split(".", 1)[0].rstrip(" ").upper()
            if stem in _WINDOWS_RESERVED_STEMS:
                return True
        return False

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_SOURCE_ROOT = Path(__file__).resolve().parents[2]


def _resolve_normalized(path: Path) -> Path:
    """解析真实路径（含目录链接），剥离 Windows \\\\?\\ 前缀并免疫 DeletePending 瞬态路径。"""
    resolved = path.resolve()
    if os.name == "nt":
        raw = str(resolved)
        if raw.startswith("\\\\?\\UNC\\"):
            resolved = Path("\\\\" + raw[8:])
            raw = str(resolved)
        elif raw.startswith("\\\\?\\"):
            resolved = Path(raw[4:])
            raw = str(resolved)
        # SQLite WAL 模式并发开关连接时，-wal/-shm 瞬间处于 NTFS DeletePending 状态，
        # Windows GetFinalPathNameByHandleW 会将其解析为 C:\$Extend\$Deleted\...，回退解析父目录。
        if "\\$extend\\$deleted\\" in raw.lower() and path.parent != path and path.name not in ("", ".", "..") and not path.is_symlink():
            return _resolve_normalized(path.parent) / path.name
    return resolved


def is_frozen() -> bool:
    """判断进程是否由冻结应用启动。"""
    return bool(getattr(sys, "frozen", False))


def exe_dir() -> Path:
    """返回可执行文件所在目录，源码态使用当前项目根目录。"""
    root = Path(sys.executable).resolve().parent if is_frozen() else PROJECT_ROOT
    return _resolve_normalized(root)


def resource_root() -> Path:
    """返回只读随包资源根，兼容 PyInstaller 的内部目录。"""
    if is_frozen():
        return _resolve_normalized(Path(getattr(sys, "_MEIPASS", exe_dir())))
    return _resolve_normalized(PROJECT_ROOT)


def resolve_resource_path(*parts: str) -> Path:
    """优先查找当前资源根，同时兼容外置资源及源码测试替换项目根的情形。"""
    if is_frozen():
        bundled = resource_root().joinpath(*parts)
        if bundled.exists():
            return bundled
        adjacent = exe_dir().joinpath(*parts)
        return adjacent if adjacent.exists() else bundled
    candidate = PROJECT_ROOT.joinpath(*parts)
    return candidate if candidate.exists() else _SOURCE_ROOT.joinpath(*parts)


def default_user_data_dir() -> Path:
    """返回当前用户的 CourseHub 数据目录。"""
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "CourseHub"
    return Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "CourseHub"


def _data_root() -> Path:
    """依次使用显式数据根、已有源码数据库及当前用户数据目录。"""
    env_value = os.environ.get("WORKBENCH_DATA_DIR", "").strip()
    if env_value:
        return _resolve_normalized(Path(env_value))
    legacy = PROJECT_ROOT / "workspace_data"
    if not is_frozen() and (legacy / "workbench.db").is_file():
        return _resolve_normalized(legacy)
    return _resolve_normalized(default_user_data_dir())


def subprocess_window_kwargs() -> dict[str, int]:
    """在 Windows 上禁止外部命令弹出控制台窗口。"""
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _read_local_settings() -> dict:
    """安全读取本地 settings.json，解析失败时返回空字典。"""
    settings_path = _data_root() / "settings.json"
    if not settings_path.is_file():
        return {}
    try:
        payload = json.loads(settings_path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _resolve_readonly_root(env_name: str, setting_key: str, fallback_name: str) -> Path:
    """按环境变量、本地 settings.json 与安全占位路径顺序解析只读外部源。"""
    env_value = os.environ.get(env_name, "").strip()
    if env_value:
        return Path(env_value)
    configured = _read_local_settings().get(setting_key)
    if isinstance(configured, str) and configured.strip():
        return Path(configured.strip())
    # 占位路径只参与判断，不创建目录，避免空 Path 解析到项目根目录。
    return PROJECT_ROOT / ".unconfigured" / fallback_name


def is_readonly_configured(path: Path) -> bool:
    """判断给定只读源路径是否已显式配置（非未配置占位路径）。"""
    placeholder_root = (PROJECT_ROOT / ".unconfigured").resolve()
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return str(path).strip() != "" and not resolved.is_relative_to(placeholder_root)


READONLY_REPLAY_ROOT = _resolve_readonly_root("COURSEHUB_REPLAY_ROOT", "readonly_replay_root", "replay_root")
READONLY_QUIZ_ROOT = _resolve_readonly_root("COURSEHUB_QUIZ_ROOT", "readonly_quiz_root", "quiz_root")
READONLY_ROOTS = (READONLY_REPLAY_ROOT, READONLY_QUIZ_ROOT)


def reload_readonly_roots() -> tuple[Path, Path]:
    """根据当前环境变量与 settings.json 刷新模块级只读源属性。"""
    global READONLY_REPLAY_ROOT, READONLY_QUIZ_ROOT, READONLY_ROOTS
    READONLY_REPLAY_ROOT = _resolve_readonly_root("COURSEHUB_REPLAY_ROOT", "readonly_replay_root", "replay_root")
    READONLY_QUIZ_ROOT = _resolve_readonly_root("COURSEHUB_QUIZ_ROOT", "readonly_quiz_root", "quiz_root")
    READONLY_ROOTS = (READONLY_REPLAY_ROOT, READONLY_QUIZ_ROOT)
    return READONLY_ROOTS


def assert_safe_write_path(path: Path) -> Path:
    """拒绝指向外部源或越出数据根目录的路径，包括目录链接。"""
    resolved = _resolve_normalized(path)
    if any(resolved.is_relative_to(_resolve_normalized(root)) for root in READONLY_ROOTS):
        raise PermissionError("禁止向只读外部源目录写入")
    if not resolved.is_relative_to(_data_root()):
        raise PermissionError("写入路径必须位于数据根目录内")
    return resolved


def get_data_dir() -> Path:
    """返回数据根目录并准备课程、导出和视频缓存目录。"""
    root = assert_safe_write_path(_data_root())
    for name in ("courses", "exports", "bili_cache"):
        assert_safe_write_path(root / name).mkdir(parents=True, exist_ok=True)
    return root


def get_db_path() -> Path:
    """返回工作台数据库文件路径。"""
    return get_data_dir() / "workbench.db"


def atomic_write_text(path: Path, content: str) -> Path:
    """在目标目录完成 UTF-8 临时写入，再原子替换目标文件。"""
    target = assert_safe_write_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                suffix=".tmp", dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
        os.replace(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target

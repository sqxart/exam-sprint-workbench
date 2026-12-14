"""SQLite 启动滚动备份与 .esw.zip 全量安全备份/还原服务。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import zipfile
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from ..config import assert_safe_write_path, get_data_dir, get_db_path
from ..database import CURRENT_SCHEMA_VERSION, init_db

_EXCLUDED_DIR_PARTS = {".preview_cache", ".locks", ".lo_profile", "backups", "bili_cache", "exports", "__pycache__"}
_EXCLUDED_ROOT_FILES = {
    "settings.json",
    "workbench.db",
    "workbench.db-wal",
    "workbench.db-shm",
    "workbench.db-journal",
}
_AUTO_BACKUP_PREFIX = "workbench_"
_AUTO_BACKUP_SUFFIX = ".db"
_ESW_SUFFIX = ".esw.zip"


class DatabaseBusyError(RuntimeError):
    """其他进程或后台任务占用数据库时拒绝还原。"""


_DATABASE_BUSY = "数据库正在被其他进程或后台任务使用，请关闭后重试"


@contextmanager
def _backup_workspace(data_dir: Path):
    """在数据目录内暂存数据库快照，并继承本地目录权限。"""
    path = assert_safe_write_path(data_dir / ".locks" / f"backup-{uuid4().hex}")
    path.mkdir(parents=True)
    try:
        yield path
    finally:
        shutil.rmtree(path)


@contextmanager
def _restore_lock(data_dir: Path):
    """为同一数据目录的还原操作持有跨进程独占锁，关闭句柄即释放。"""
    path = assert_safe_write_path(data_dir / ".locks" / "restore.lock")
    path.parent.mkdir(exist_ok=True)
    with path.open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise DatabaseBusyError(_DATABASE_BUSY) from exc
        yield


def _restore_database(staged_db: Path, db_path: Path) -> None:
    """检测活跃连接和任务，并在同一 SQLite 独占连接内安全覆盖主库。"""
    existing = db_path.is_file()
    try:
        with closing(sqlite3.connect(db_path, timeout=0)) as live:
            live.execute("PRAGMA locking_mode = EXCLUSIVE")
            live.execute("BEGIN EXCLUSIVE")
            has_jobs = live.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='background_jobs'"
            ).fetchone()
            if has_jobs and live.execute("SELECT 1 FROM background_jobs WHERE status='RUNNING'").fetchone():
                raise DatabaseBusyError(_DATABASE_BUSY)
            live.rollback()
            # EXCLUSIVE 模式在事务结束后仍持锁，避免检测与写回之间有新连接进入。
            if live.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise DatabaseBusyError(_DATABASE_BUSY)
            if existing:
                create_rolling_db_backup(db_path, source_connection=live)
            with closing(sqlite3.connect(staged_db)) as staged:
                staged.backup(live)
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", 0) & 0xff in (
            sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR,
            sqlite3.SQLITE_READONLY,
        ):
            raise DatabaseBusyError(_DATABASE_BUSY) from exc
        raise


def _sqlite_hot_backup(src_db: Path, dst_db: Path) -> int:
    """使用 SQLite 在线备份 API 复制一致性数据库快照并返回其 user_version。"""
    dst_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(src_db)) as src_conn:
        src_conn.execute("PRAGMA busy_timeout = 30000")
        version = int(src_conn.execute("PRAGMA user_version").fetchone()[0])
        with closing(sqlite3.connect(dst_db)) as dst_conn:
            src_conn.backup(dst_conn)
    return version


def create_rolling_db_backup(db_path: Path | None = None, keep: int = 5, *,
                             source_connection: sqlite3.Connection | None = None) -> Path | None:
    """对现有数据库创建一致性滚动备份，仅在 auto/ 下保留最近 keep 份。"""
    source = assert_safe_write_path(db_path or get_db_path())
    if not source.is_file():
        return None

    auto_dir = assert_safe_write_path(get_data_dir() / "backups" / "auto")
    auto_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    target = assert_safe_write_path(auto_dir / f"{_AUTO_BACKUP_PREFIX}{stamp}{_AUTO_BACKUP_SUFFIX}")
    counter = 1
    while target.exists():
        target = assert_safe_write_path(auto_dir / f"{_AUTO_BACKUP_PREFIX}{stamp}_{counter}{_AUTO_BACKUP_SUFFIX}")
        counter += 1

    if source_connection is None:
        _sqlite_hot_backup(source, target)
    else:
        with closing(sqlite3.connect(target)) as destination:
            source_connection.backup(destination)

    if keep > 0:
        backups = sorted(auto_dir.glob(f"{_AUTO_BACKUP_PREFIX}*{_AUTO_BACKUP_SUFFIX}"))
        stale = backups[:-keep]
        for old_file in stale:
            assert_safe_write_path(old_file).unlink(missing_ok=True)
    return target


def _is_excluded_relpath(rel: PurePosixPath) -> bool:
    """判断数据目录下相对路径是否属于缓存、密钥或运行时产物。"""
    parts = rel.parts
    if not parts:
        return True
    if any(part in _EXCLUDED_DIR_PARTS for part in parts):
        return True
    if len(parts) == 1 and parts[0] in _EXCLUDED_ROOT_FILES:
        return True
    if parts[-1].endswith((".tmp", ".db-wal", ".db-shm", ".db-journal")):
        return True
    return False


def export_esw_backup(output_dir: Path | None = None) -> tuple[Path, dict[str, Any]]:
    """导出包含一致性数据库与课程资产的 .esw.zip 备份包（排除预览缓存与密钥）。"""
    data_dir = get_data_dir()
    db_path = get_db_path()
    if not db_path.is_file():
        init_db(db_path)

    target_dir = assert_safe_write_path(output_dir or (data_dir / "exports"))
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    archive_path = assert_safe_write_path(target_dir / f"coursehub_backup_{stamp}{_ESW_SUFFIX}")
    counter = 1
    while archive_path.exists():
        archive_path = assert_safe_write_path(target_dir / f"coursehub_backup_{stamp}_{counter}{_ESW_SUFFIX}")
        counter += 1

    with _backup_workspace(data_dir) as tmp_root:
        staged_db = tmp_root / "workbench.db"
        user_version = _sqlite_hot_backup(db_path, staged_db)

        files_to_pack: list[tuple[Path, str]] = []
        for item in sorted(data_dir.rglob("*")):
            if item.is_symlink() or not item.is_file():
                continue
            rel = PurePosixPath(item.relative_to(data_dir).as_posix())
            if _is_excluded_relpath(rel):
                continue
            files_to_pack.append((item, rel.as_posix()))

        meta = {
            "format": "esw-backup-v1",
            "schema_version": user_version,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "file_count": len(files_to_pack) + 1,
        }

        tmp_zip = archive_path.with_suffix(".zip.tmp")
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(staged_db, "workbench.db")
                zf.writestr("backup_meta.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
                for src_file, arcname in files_to_pack:
                    zf.write(src_file, arcname)
            os.replace(tmp_zip, archive_path)
        finally:
            tmp_zip.unlink(missing_ok=True)

    meta["filename"] = archive_path.name
    meta["size_bytes"] = archive_path.stat().st_size
    return archive_path, meta


def _validate_zip_member(info: zipfile.ZipInfo) -> PurePosixPath:
    """校验归档条目路径安全性，拒绝路径穿越、绝对路径与符号链接。"""
    raw = info.filename
    if not raw or "\\" in raw or raw.startswith("/") or ":" in raw:
        raise ValueError(f"非法备份条目路径：{raw}")
    posix = PurePosixPath(raw)
    if posix.is_absolute() or any(part in ("", ".", "..") for part in posix.parts):
        raise ValueError(f"备份条目包含越界路径段：{raw}")
    mode = (info.external_attr >> 16) & 0o170000
    if mode == 0o120000:
        raise ValueError(f"备份包不允许包含符号链接：{raw}")
    return posix


_MAX_RESTORE_BYTES = 1024 * 1024 * 1024
_MAX_RESTORE_ENTRIES = 10000


def restore_esw_backup(zip_path: Path) -> dict[str, Any]:
    """校验并还原 .esw.zip 备份包；若备份版本过高、存在活跃任务或格式非法则拒绝。"""
    if not zip_path.is_file():
        raise FileNotFoundError("备份文件不存在")

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > _MAX_RESTORE_ENTRIES:
            raise ValueError(f"备份包条目数超出安全上限 ({_MAX_RESTORE_ENTRIES})")
        validated: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        has_db = False
        total_uncompressed = 0
        for info in infos:
            if info.is_dir():
                continue
            rel = _validate_zip_member(info)
            total_uncompressed += max(0, int(info.file_size))
            if total_uncompressed > _MAX_RESTORE_BYTES:
                raise ValueError(f"备份包声明解压总大小超出上限 ({_MAX_RESTORE_BYTES} 字节)")
            if rel.as_posix() == "workbench.db":
                has_db = True
            validated.append((info, rel))

        if not has_db:
            raise ValueError("备份包缺少核心数据库 workbench.db")

        data_dir = get_data_dir()
        db_path = assert_safe_write_path(get_db_path())
        with _restore_lock(data_dir), _backup_workspace(data_dir) as tmp_root:
            staged_db = tmp_root / "workbench.db"
            with zf.open("workbench.db") as src, staged_db.open("wb") as dst:
                shutil.copyfileobj(src, dst)

            if staged_db.stat().st_size == 0:
                raise ValueError("备份数据库 workbench.db 为空文件")

            try:
                with closing(sqlite3.connect(staged_db)) as check_conn:
                    integrity = check_conn.execute("PRAGMA integrity_check").fetchone()[0]
                    if str(integrity).lower() != "ok":
                        raise ValueError(f"备份数据库完整性校验失败：{integrity}")
                    backup_version = int(check_conn.execute("PRAGMA user_version").fetchone()[0])
                    if backup_version > CURRENT_SCHEMA_VERSION:
                        raise ValueError(
                            f"备份数据库版本 (v{backup_version}) 高于当前程序支持版本 (v{CURRENT_SCHEMA_VERSION})，已拒绝还原"
                        )
                    has_courses = check_conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='courses'"
                    ).fetchone()
                    if has_courses is None:
                        raise ValueError("备份数据库缺少核心表 courses，拒绝还原")
            except sqlite3.DatabaseError as exc:
                raise ValueError(f"备份数据库损坏或格式无效：{exc}") from exc

            init_db(staged_db)
            with closing(sqlite3.connect(staged_db)) as staged, staged:
                staged.execute(
                    """UPDATE background_jobs SET status='INTERRUPTED',
                           message='从备份还原，原运行中任务已标为中断可续跑', updated_at=CURRENT_TIMESTAMP
                       WHERE status='RUNNING'"""
                )
            for suffix in ("-wal", "-shm", "-journal"):
                assert_safe_write_path(Path(str(db_path) + suffix))
            _restore_database(staged_db, db_path)

            restored_files = 0
            for info, rel in validated:
                if rel.as_posix() in {"workbench.db", "backup_meta.json"} or _is_excluded_relpath(rel):
                    continue
                target = assert_safe_write_path(data_dir / Path(*rel.parts))
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp_file = assert_safe_write_path(target.with_name(f".restore_{target.name}.tmp"))
                try:
                    with zf.open(info) as src, tmp_file.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    os.replace(tmp_file, target)
                finally:
                    tmp_file.unlink(missing_ok=True)
                restored_files += 1

    return {
        "restored": True,
        "backup_user_version": backup_version,
        "current_schema_version": CURRENT_SCHEMA_VERSION,
        "restored_files": restored_files,
    }


def list_backups() -> dict[str, Any]:
    """列出滚动自动备份与 exports/ 下的 .esw.zip 导出包清单。"""
    data_dir = get_data_dir()
    auto_dir = data_dir / "backups" / "auto"
    exports_dir = data_dir / "exports"

    rolling = []
    if auto_dir.is_dir():
        for item in sorted(auto_dir.glob(f"{_AUTO_BACKUP_PREFIX}*{_AUTO_BACKUP_SUFFIX}"), reverse=True):
            stat = item.stat()
            rolling.append({"filename": item.name, "size_bytes": stat.st_size, "mtime_ns": stat.st_mtime_ns})

    archives = []
    if exports_dir.is_dir():
        for item in sorted(exports_dir.glob(f"*{_ESW_SUFFIX}"), reverse=True):
            stat = item.stat()
            archives.append({
                "filename": item.name,
                "size_bytes": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "download_url": f"/api/backup/download/{item.name}",
            })

    return {"rolling_backups": rolling, "esw_archives": archives}


def resolve_esw_download_path(filename: str) -> Path:
    """严格校验 .esw.zip 下载文件名并定位到 exports/ 目录内文件。"""
    if not filename or "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(_ESW_SUFFIX):
        raise PermissionError("非法的备份下载文件名")
    exports_dir = assert_safe_write_path(get_data_dir() / "exports").resolve()
    target = assert_safe_write_path(exports_dir / filename).resolve()
    if target.parent != exports_dir:
        raise PermissionError("备份文件路径越界")
    if not target.is_file():
        raise FileNotFoundError("请求的备份文件不存在")
    return target

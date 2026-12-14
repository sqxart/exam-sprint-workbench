"""工作台安全备份列表、.esw.zip 导出、下载与版本校验还原路由。"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

from ..services import backup_service

router = APIRouter(prefix="/api/backup", tags=["备份与还原"])


@router.get("/list")
def list_backup_artifacts():
    """返回本地自动滚动备份与已导出的 .esw.zip 档案列表。"""
    return backup_service.list_backups()


@router.post("/export")
def export_backup_archive():
    """生成不含预览缓存与密钥的 .esw.zip 一致性全量备份包。"""
    archive_path, meta = backup_service.export_esw_backup()
    return {
        **meta,
        "download_url": f"/api/backup/download/{archive_path.name}",
    }


@router.get("/download/{filename}")
def download_backup_archive(filename: str):
    """下载 exports/ 目录下的指定 .esw.zip 备份包。"""
    target = backup_service.resolve_esw_download_path(filename)
    return FileResponse(target, media_type="application/zip", filename=target.name)


@router.post("/restore")
async def restore_backup_archive(file: UploadFile = File(...)):
    """校验并还原上传的 .esw.zip 备份包，版本高于当前程序或损坏时返回 400。"""
    fd, tmp_name = tempfile.mkstemp(prefix="upload_esw_", suffix=".esw.zip")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            while chunk := await file.read(1024 * 1024):
                stream.write(chunk)
        return backup_service.restore_esw_backup(tmp_path)
    except (ValueError, zipfile.BadZipFile, sqlite3.DatabaseError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except backup_service.DatabaseBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(status_code=409, detail="无法写入备份，请检查存储权限及文件占用情况") from exc
    finally:
        await file.close()
        tmp_path.unlink(missing_ok=True)

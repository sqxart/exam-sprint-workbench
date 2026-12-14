"""Office 文档安全 LibreOffice 预览通道：跨进程文件锁、进程树清理、Profile 自愈与 markitdown 降级。"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .. import config

_THREAD_LOCK = threading.Lock()


def find_soffice_executable() -> str | None:
    """定位可用的 LibreOffice soffice 可执行文件路径，缺失时返回 None。"""
    env_override = os.environ.get("COURSEHUB_SOFFICE_BIN")
    if env_override is not None:
        cleaned = env_override.strip()
        if not cleaned:
            return None
        return cleaned if Path(cleaned).is_file() else None

    for name in ("soffice", "soffice.exe"):
        found = shutil.which(name)
        if found:
            return found

    for candidate in (
        Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
        Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


@contextmanager
def _acquire_soffice_lock(lock_path: Path):
    """通过全局跨进程文件锁 + 线程锁保证全机同一时刻仅有一个 soffice 实例转换。"""
    lock_path = config.assert_safe_write_path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK:
        handle = open(lock_path, "a+b")
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                handle.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            handle.close()


def _kill_process_tree(pid: int) -> None:
    """按 PID 终止整棵子进程树（Windows 使用 taskkill /PID /T /F，严禁按进程名误杀）。"""
    if pid <= 0:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            check=False,
            **config.subprocess_window_kwargs(),
        )
    else:
        import signal

        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass


def _is_valid_pdf(path: Path) -> bool:
    """校验生成产物非空且文件头以 %PDF 开头。"""
    if not path.is_file():
        return False
    try:
        if path.stat().st_size < 16:
            return False
        with path.open("rb") as stream:
            return stream.read(4) == b"%PDF"
    except OSError:
        return False


def _read_timeout_count(profile_dir: Path) -> int:
    """读取当前 LibreOffice Profile 的连续超时次数。"""
    marker = profile_dir / ".timeout_count"
    if not marker.is_file():
        return 0
    try:
        return max(0, int(marker.read_text(encoding="utf-8").strip()))
    except (OSError, ValueError):
        return 0


def _write_timeout_count(profile_dir: Path, count: int) -> None:
    """记录连续超时次数，用于触发连续 2 次超时后重建 Profile。"""
    profile_dir.mkdir(parents=True, exist_ok=True)
    marker = config.assert_safe_write_path(profile_dir / ".timeout_count")
    marker.write_text(str(max(0, count)), encoding="utf-8")


def _fallback_markitdown(src_path: Path, reason: str) -> dict[str, Any]:
    """LibreOffice 不可用或失败时，自动降级为 markitdown 提取 Markdown 简化预览。"""
    markdown_text = ""
    try:
        from markitdown import MarkItDown

        converter = MarkItDown()
        result = converter.convert(str(src_path))
        markdown_text = (getattr(result, "text_content", None) or "").strip()
    except Exception:
        markdown_text = ""

    if not markdown_text and src_path.suffix.lower() == ".docx":
        try:
            from docx import Document

            doc = Document(str(src_path))
            markdown_text = "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())
        except Exception:
            markdown_text = ""

    if not markdown_text:
        markdown_text = f"> 暂无法解析该 Office 文档的正文内容（{reason}）。请尝试下载原件到本地查看。"

    return {
        "mode": "simplified_markdown",
        "is_simplified": True,
        "notice": f"简化预览（{reason}，已自动降级为 Markdown 提取）",
        "markdown": markdown_text,
        "pdf_path": "",
        "cached": False,
    }


def _file_sha256(path: Path) -> str:
    """计算本地文件 SHA-256 摘要。"""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def convert_office_to_pdf_or_fallback(
    src_path: Path,
    *,
    sha256: str = "",
    warmup_timeout: float = 120.0,
    normal_timeout: float = 45.0,
    soffice_bin: str | None = None,
) -> dict[str, Any]:
    """将 Office 文档安全转为缓存 PDF；超时、缺失或失败时自动降级为简化 Markdown 预览。"""
    if not src_path.is_file():
        raise FileNotFoundError(f"源文件不存在：{src_path}")

    digest = (sha256 or _file_sha256(src_path)).lower()
    data_dir = config.get_data_dir()
    cache_dir = config.assert_safe_write_path(data_dir / ".preview_cache")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_pdf = config.assert_safe_write_path(cache_dir / f"{digest}.pdf")

    if _is_valid_pdf(cached_pdf):
        return {
            "mode": "pdf",
            "is_simplified": False,
            "notice": "",
            "markdown": "",
            "pdf_path": str(cached_pdf),
            "cached": True,
        }

    executable = soffice_bin if soffice_bin is not None else find_soffice_executable()
    if not executable:
        return _fallback_markitdown(src_path, "未检测到 LibreOffice soffice")

    lock_path = data_dir / ".locks" / "soffice.lock"
    profile_dir = config.assert_safe_write_path(data_dir / ".lo_profile")

    with _acquire_soffice_lock(lock_path):
        # 获取锁后再次检查缓存，避免并发请求重复转换同一份文档。
        if _is_valid_pdf(cached_pdf):
            return {
                "mode": "pdf",
                "is_simplified": False,
                "notice": "",
                "markdown": "",
                "pdf_path": str(cached_pdf),
                "cached": True,
            }

        is_warmup = not (profile_dir / "user" / "registrymodifications.xcu").is_file()
        timeout_sec = warmup_timeout if is_warmup else normal_timeout
        profile_dir.mkdir(parents=True, exist_ok=True)

        suffix = src_path.suffix.lower() or ".docx"
        with tempfile.TemporaryDirectory(prefix="coursehub_lo_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            safe_input = tmp_root / f"{digest}{suffix}"
            out_dir = tmp_root / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_path, safe_input)

            cmd = [
                executable,
                "--headless",
                "--nologo",
                "--nodefault",
                "--nofirststartwizard",
                f"-env:UserInstallation={profile_dir.resolve().as_uri()}",
                "--convert-to",
                "pdf",
                "--outdir",
                str(out_dir),
                str(safe_input),
            ]

            proc: subprocess.Popen[str] | None = None
            try:
                popen_kwargs: dict[str, Any] = {
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                    "text": True,
                    **config.subprocess_window_kwargs(),
                }
                if sys.platform != "win32":
                    popen_kwargs["start_new_session"] = True
                proc = subprocess.Popen(cmd, **popen_kwargs)
                try:
                    _, stderr_text = proc.communicate(timeout=timeout_sec)
                except subprocess.TimeoutExpired:
                    _kill_process_tree(proc.pid)
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    next_timeouts = _read_timeout_count(profile_dir) + 1
                    if next_timeouts >= 2:
                        shutil.rmtree(profile_dir, ignore_errors=True)
                        profile_dir.mkdir(parents=True, exist_ok=True)
                        _write_timeout_count(profile_dir, 0)
                    else:
                        _write_timeout_count(profile_dir, next_timeouts)
                    return _fallback_markitdown(src_path, f"LibreOffice 转换超时（>{int(timeout_sec)}s）")
            except OSError as exc:
                if proc and proc.poll() is None:
                    _kill_process_tree(proc.pid)
                return _fallback_markitdown(src_path, f"LibreOffice 启动失败：{type(exc).__name__}")

            produced_pdf = out_dir / f"{digest}.pdf"
            if proc.returncode != 0 or not _is_valid_pdf(produced_pdf):
                err_hint = (stderr_text or "").strip()[:80] if "stderr_text" in locals() else ""
                reason = f"LibreOffice 转换失败（code={proc.returncode}）" + (f"：{err_hint}" if err_hint else "")
                return _fallback_markitdown(src_path, reason)

            _write_timeout_count(profile_dir, 0)
            tmp_cache = config.assert_safe_write_path(cache_dir / f".{digest}_{os.getpid()}.pdf.tmp")
            try:
                shutil.copyfile(produced_pdf, tmp_cache)
                os.replace(tmp_cache, cached_pdf)
            finally:
                tmp_cache.unlink(missing_ok=True)

            return {
                "mode": "pdf",
                "is_simplified": False,
                "notice": "",
                "markdown": "",
                "pdf_path": str(cached_pdf),
                "cached": False,
            }

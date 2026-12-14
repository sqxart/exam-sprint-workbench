"""系统外部工具能力体检（Capability Doctor）与全局跨课知识库检索服务。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from doc_composer import probe_composer_tools

from .. import config
from ..search import kb_index
from . import archive_service, soffice_preview

BILI_WHOAMI_TIMEOUT_SECONDS = 12


def _probe_bili_cli() -> dict[str, Any]:
    """探测本机 bili CLI 的安装和登录状态，区分校验超时与未登录。"""
    env_override = os.environ.get("COURSEHUB_BILI_BIN")
    if env_override is not None:
        cleaned = env_override.strip()
        bili_bin = cleaned if cleaned and Path(cleaned).is_file() else None
    else:
        bili_bin = shutil.which("bili")

    if not bili_bin:
        return {
            "id": "bili",
            "name": "B站搜课工具 (bili CLI)",
            "available": False,
            "logged_in": False,
            "status": "red",
            "version": "",
            "affected_features": ["全网关键词自动搜课", "UP 主偏好排序检索"],
            "fallback_strategy": "无需安装 bili 即可在网课页面直接粘贴 B 站视频链接或 BV 号，通过公开分集接口免登录导入大纲。",
            "install_guide": "可选安装：pip install bilibili-cli 或使用已配置好的 bili，安装后执行 bili login 扫码登录即可启用全网自动搜课。",
            "command_hint": "bili login",
        }

    logged_in = False
    whoami_timed_out = False
    version_text = ""
    try:
        # 本地凭证满 7 天时可能触发自动刷新，为登录校验预留时间。
        proc = subprocess.run(
            [bili_bin, "whoami", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=BILI_WHOAMI_TIMEOUT_SECONDS,
            check=False,
            **config.subprocess_window_kwargs(),
        )
        if proc.returncode == 0 and proc.stdout.strip():
            payload = json.loads(proc.stdout)
            if isinstance(payload, dict) and payload.get("ok") is True:
                logged_in = True
    except subprocess.TimeoutExpired:
        whoami_timed_out = True
    except (OSError, json.JSONDecodeError):
        logged_in = False

    try:
        ver_proc = subprocess.run(
            [bili_bin, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            **config.subprocess_window_kwargs(),
        )
        if ver_proc.returncode == 0 and ver_proc.stdout.strip():
            version_text = ver_proc.stdout.strip().splitlines()[0][:60]
    except (OSError, subprocess.TimeoutExpired):
        version_text = ""

    if logged_in:
        return {
            "id": "bili",
            "name": "B站搜课工具 (bili CLI)",
            "available": True,
            "logged_in": True,
            "status": "green",
            "version": version_text or "已就绪",
            "affected_features": [],
            "fallback_strategy": "已连接 B 站 CLI 并验证登录态，同时支持直接粘贴 BV 号免登录导入。",
            "install_guide": "无需额外配置。",
            "command_hint": "bili whoami --json",
        }

    if whoami_timed_out:
        version_label = "登录校验超时"
        affected_features = ["登录态探测超时，全网关键词自动搜课状态暂未确认"]
        install_guide = "bili 登录态探测超时（如本地凭证满 7 天触发自动刷新较慢），可重跑 bili login 刷新凭据提速；不登录也不影响粘贴 BV 号使用。"
    else:
        version_label = "未登录"
        affected_features = ["全网关键词自动搜课可能受限"]
        install_guide = "在终端执行 bili login 扫码登录即可解锁全网自动搜课；不登录也不影响粘贴 BV 号使用。"

    return {
        "id": "bili",
        "name": "B站搜课工具 (bili CLI)",
        "available": True,
        "logged_in": False,
        "status": "yellow",
        "version": f"{version_text or '已安装'}（{version_label}）",
        "affected_features": affected_features,
        "fallback_strategy": "可直接在网课页面粘贴 B 站视频链接或 BV 号，免登录拉取完整分 P 目录。",
        "install_guide": install_guide,
        "command_hint": "bili login",
    }


def _probe_seven_zip() -> dict[str, Any]:
    """探测真 7z.exe（显式拒绝 WindowsApps 别名假路径）。"""
    exe = archive_service.resolve_seven_zip_path()
    which_7z = shutil.which("7z") or ""
    windowsapps_rejected = "windowsapps" in which_7z.casefold() and exe is None

    if exe is not None:
        return {
            "id": "seven_zip",
            "name": "7-Zip 安全解压 (7z.exe)",
            "available": True,
            "status": "green",
            "version": "已就绪（非 WindowsApps 真实路径）",
            "affected_features": [],
            "fallback_strategy": "支持安全列表预检及 .zip / .7z / .rar 嵌套归档解压。",
            "install_guide": "无需额外配置。",
            "command_hint": "7z l -slt",
        }

    return {
        "id": "seven_zip",
        "name": "7-Zip 安全解压 (7z.exe)",
        "available": False,
        "status": "red",
        "version": "拒绝 WindowsApps 别名" if windowsapps_rejected else "",
        "affected_features": ["学习通加密压缩包 / .rar / .7z 附件自动解压"],
        "fallback_strategy": "系统已自动降级：保留原始压缩包下载链接并索引常见文档，普通 .zip 可手动解压后扫描。",
        "install_guide": "请前往 7-zip.org 安装官方标准版至默认目录 C:\\Program Files\\7-Zip\\7z.exe（请勿使用 Microsoft Store 别名）。",
        "command_hint": "winget install 7zip.7zip",
    }


def _probe_soffice() -> dict[str, Any]:
    """探测 LibreOffice soffice  headless 转换能力。"""
    exe = soffice_preview.find_soffice_executable()
    if exe:
        return {
            "id": "soffice",
            "name": "LibreOffice 预览与拼装 (soffice)",
            "available": True,
            "status": "green",
            "version": "已就绪（跨进程锁保护）",
            "affected_features": [],
            "fallback_strategy": "支持将 .docx / .pptx / .xlsx 高保真转为 PDF 并在知识库预览或合并。",
            "install_guide": "无需额外配置。",
            "command_hint": "soffice --headless --convert-to pdf",
        }

    return {
        "id": "soffice",
        "name": "LibreOffice 预览与拼装 (soffice)",
        "available": False,
        "status": "red",
        "version": "",
        "affected_features": ["Office 课件原版分页 PDF 预览", "原件拼装直接合并 .docx/.pptx"],
        "fallback_strategy": "已自动降级为纯本地 MarkItDown / python-docx 文本与 Markdown 简化预览，正文检索与速读完全不受影响。",
        "install_guide": "可选安装 LibreOffice（winget install TheDocumentFoundation.LibreOffice），安装后重启工作台即可自动识别。",
        "command_hint": "winget install TheDocumentFoundation.LibreOffice",
    }


def _probe_pandoc(tools: dict[str, Any]) -> dict[str, Any]:
    """探测 Pandoc 文档重排导出能力。"""
    if tools["pandoc_available"]:
        return {
            "id": "pandoc",
            "name": "Pandoc Word 导出 (pandoc)",
            "available": True,
            "status": "green",
            "version": tools["pandoc_version"],
            "affected_features": [],
            "fallback_strategy": "支持将汇编讲义与题卡一键重排导出为标准 .docx 文档。",
            "install_guide": "无需额外配置。",
            "command_hint": "pandoc --version",
        }
    return {
        "id": "pandoc",
        "name": "Pandoc Word 导出 (pandoc)",
        "available": False,
        "status": "red",
        "version": "",
        "affected_features": ["汇编工作台导出 Word (.docx)"],
        "fallback_strategy": "未安装 Pandoc 时系统已自动降级导出标准 Markdown（.md），可直接用任意编辑器或 WPS/Word 打开。",
        "install_guide": "可选执行 winget install JohnMacFarlane.Pandoc 安装 Pandoc。",
        "command_hint": "winget install JohnMacFarlane.Pandoc",
    }


def _probe_typst(tools: dict[str, Any]) -> dict[str, Any]:
    """探测 Typst 学术排版 PDF 能力。"""
    if tools["typst_available"]:
        return {
            "id": "typst",
            "name": "Typst 学术排版 (typst)",
            "available": True,
            "status": "green",
            "version": tools["typst_version"],
            "affected_features": [],
            "fallback_strategy": "支持显式字体声明的高清中文学术 PDF 排版导出与试卷重排。",
            "install_guide": "无需额外配置。",
            "command_hint": "typst --version",
        }
    return {
        "id": "typst",
        "name": "Typst 学术排版 (typst)",
        "available": False,
        "status": "red",
        "version": "",
        "affected_features": ["汇编工作台生成 Typst 排版 PDF", "往年卷重排 PDF"],
        "fallback_strategy": "未安装 Typst 时已自动降级为「零外链可打印离线 HTML」，在浏览器按 Ctrl+P 即可另存为高清 PDF。",
        "install_guide": "可选执行 winget install Typst.Typst 安装 Typst。",
        "command_hint": "winget install Typst.Typst",
    }


def inspect_capabilities() -> dict[str, Any]:
    """汇总本机 5 项可选增强工具体检结果与纯本地降级方案（零隐私路径）。"""
    composer_tools = probe_composer_tools()
    items = [
        _probe_bili_cli(),
        _probe_seven_zip(),
        _probe_soffice(),
        _probe_pandoc(composer_tools),
        _probe_typst(composer_tools),
    ]
    green_count = sum(1 for item in items if item["status"] == "green")
    yellow_count = sum(1 for item in items if item["status"] == "yellow")
    red_count = sum(1 for item in items if item["status"] == "red")
    return {
        "core_ready": True,
        "summary": {
            "green": green_count,
            "yellow": yellow_count,
            "red": red_count,
            "total": len(items),
        },
        "items": items,
    }


def search_global_kb(
    conn: sqlite3.Connection,
    q: str,
    *,
    course_slug: str | None = None,
    kind: str | None = None,
    include_archived: bool = False,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """跨全部未归档课程（或指定课程）在 global_kb_fts 中极速检索并补充课程元数据。"""
    cleaned_q = (q or "").strip()
    if not cleaned_q:
        return []

    course_rows = conn.execute(
        "SELECT slug, name, short_name, is_archived, course_type FROM courses"
    ).fetchall()
    course_map = {row["slug"]: dict(row) for row in course_rows}

    raw_hits = kb_index.search(
        conn,
        course_slug=course_slug,
        q=cleaned_q,
        kind=kind,
        limit=min(100, max(limit * 3, 20)),
    )
    results: list[dict[str, Any]] = []
    for hit in raw_hits:
        cmeta = course_map.get(hit["course_slug"])
        if not cmeta:
            continue
        if not include_archived and int(cmeta.get("is_archived") or 0) == 1:
            continue
        results.append(
            {
                **hit,
                "course_name": cmeta["name"],
                "course_short_name": cmeta["short_name"] or cmeta["name"],
                "course_type": cmeta["course_type"],
            }
        )
        if len(results) >= limit:
            break
    return results

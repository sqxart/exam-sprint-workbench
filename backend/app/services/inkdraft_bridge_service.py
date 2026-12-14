"""CourseHub ↔ InkDraft 零搬运直连桥服务（Loopback HTTP 优先、CLI 降级、离线指引兜底）。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from time import monotonic
from typing import Any, Literal
from urllib.parse import quote, urlsplit
from uuid import uuid4

from .. import config
from . import assignment_packet_service
from .ingestion import redact_credentials

INKDRAFT_DEFAULT_HOST = "127.0.0.1"
INKDRAFT_PORT_START = 8775
INKDRAFT_PORT_END = 8785
PROBE_PORT_TIMEOUT_SECONDS = 0.55
PROBE_TOTAL_BUDGET_SECONDS = 1.15
HTTP_HANDOFF_TIMEOUT_SECONDS = 8.0
CLI_RENDER_TIMEOUT_SECONDS = 90

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PAPER_SIZE_PT: dict[str, tuple[float, float]] = {
    "B5": (498.9, 708.66),
    "Letter": (612.0, 792.0),
}
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HEX32_RE = re.compile(r"^[a-f0-9]{32}$")
_RENDER_FILENAME_RE = re.compile(r"^inkdraft_[a-z0-9-]+_[A-Za-z0-9._-]+\.pdf$")


class PacketNotConfirmedError(ValueError):
    """AssignmentPacket 尚未通过人工确认门禁，严禁发送至 InkDraft。"""


class PacketAccessDeniedError(PermissionError):
    """作业包路径越界或不属于当前课程。"""


class InkDraftBridgeError(RuntimeError):
    """InkDraft HTTP 推送或 CLI 渲染调用失败。"""

    def __init__(self, message: str, *, status_code: int = 502, remediation: str = "") -> None:
        self.status_code = status_code
        self.remediation = remediation
        super().__init__(message)


def _is_link_or_junction(path: Path) -> bool:
    """识别符号链接与 Windows 目录联接，阻断路径逃逸。"""
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _parse_loopback_base_url(raw_url: str) -> tuple[str, int, str] | None:
    """校验并规范化仅限本机回环的 HTTP 地址，拦截任何非 loopback 目标。"""
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return None
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "http" or parsed.username is not None or parsed.password is not None:
        return None
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS or port is None or not 1 <= port <= 65535:
        return None
    connect_host = "127.0.0.1" if host == "localhost" else host
    url_host = f"[{connect_host}]" if ":" in connect_host else connect_host
    return connect_host, port, f"http://{url_host}:{port}"


def _probe_http_endpoint(host: str, port: int, base_url: str, timeout: float) -> dict[str, Any] | None:
    """探测单个 loopback 端口是否运行真实 InkDraft Studio（严格校验 /api/health 签名）。"""
    conn = HTTPConnection(host, port, timeout=max(0.15, min(timeout, 1.2)))
    try:
        conn.request("GET", "/api/health", headers={"Accept": "application/json"})
        resp = conn.getresponse()
        raw = resp.read(16 * 1024)
        if resp.status != 200:
            return None
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            return None
        app_name = str(payload.get("app") or "")
        if "inkdraft" not in app_name.lower():
            return None
        return {
            "base_url": base_url,
            "port": port,
            "version": str(payload.get("version") or ""),
            "installed_fonts_count": int(payload.get("installed_fonts_count") or 0),
            "has_frontend_dist": bool(payload.get("has_frontend_dist", False)),
        }
    except (OSError, HTTPException, ValueError, TypeError):
        return None
    finally:
        conn.close()


def _probe_inkdraft_http() -> tuple[dict[str, Any] | None, str]:
    """在 <= 1.2s 总预算内安全探测本机 InkDraft Studio HTTP 服务（限定 loopback）。"""
    env_url = os.environ.get("COURSEHUB_INKDRAFT_URL")
    if env_url is not None:
        cleaned = env_url.strip()
        if not cleaned:
            return None, ""
        parsed = _parse_loopback_base_url(cleaned)
        if parsed is None:
            return None, "已忽略非本机回环的 COURSEHUB_INKDRAFT_URL 配置"
        host, port, base_url = parsed
        hit = _probe_http_endpoint(host, port, base_url, min(PROBE_PORT_TIMEOUT_SECONDS, 1.0))
        return hit, ""

    ports = list(range(INKDRAFT_PORT_START, INKDRAFT_PORT_END + 1))
    deadline = monotonic() + PROBE_TOTAL_BUDGET_SECONDS
    hits: dict[int, dict[str, Any]] = {}
    executor = ThreadPoolExecutor(max_workers=len(ports), thread_name_prefix="inkdraft-probe")
    try:
        futures = {
            executor.submit(
                _probe_http_endpoint,
                INKDRAFT_DEFAULT_HOST,
                port,
                f"http://{INKDRAFT_DEFAULT_HOST}:{port}",
                PROBE_PORT_TIMEOUT_SECONDS,
            ): port
            for port in ports
        }
        for future in as_completed(futures, timeout=max(0.1, deadline - monotonic())):
            port = futures[future]
            try:
                result = future.result(timeout=0)
            except Exception:  # noqa: BLE001
                result = None
            if result is not None:
                hits[port] = result
                # 若首选默认端口已命中，可提前结束扫描。
                if port == INKDRAFT_PORT_START:
                    break
    except TimeoutError:
        pass
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    if not hits:
        return None, ""
    first_port = min(hits)
    return hits[first_port], ""


def _resolve_inkdraft_cli() -> str:
    """探测本机 InkDraft CLI 或便携可执行路径，排除 WindowsApps 别名与非法链接。"""
    env_bin = os.environ.get("COURSEHUB_INKDRAFT_BIN")
    if env_bin is not None:
        cleaned = env_bin.strip()
        if not cleaned:
            return ""
        candidate = Path(cleaned)
        if candidate.is_file() and not _is_link_or_junction(candidate):
            return str(candidate.resolve())
        return ""

    for name in ("inkdraft", "inkdraft.exe"):
        found = shutil.which(name)
        if found and "windowsapps" not in found.casefold():
            path = Path(found)
            if path.is_file() and not _is_link_or_junction(path):
                return str(path.resolve())

    # 相对当前运行目录探测同级便携目录或开发工作区虚拟环境，不硬编码用户盘符。
    exe_root = config.exe_dir()
    workspace_parent = exe_root.parent
    candidates = [
        exe_root / "inkdraft.exe",
        exe_root / "inkdraft",
        workspace_parent / "inkdraft-studio" / ".venv" / "Scripts" / "inkdraft.exe",
        workspace_parent / "inkdraft-studio" / ".venv" / "bin" / "inkdraft",
        workspace_parent / "InkDraftStudio" / "inkdraft.exe",
        workspace_parent / "InkDraft" / "inkdraft.exe",
    ]
    for path in candidates:
        try:
            if path.is_file() and not _is_link_or_junction(path):
                return str(path.resolve())
        except OSError:
            continue
    return ""


def get_inkdraft_status() -> dict[str, Any]:
    """返回本机 InkDraft HTTP 服务与 CLI 可用性摘要。"""
    http_info, warning = _probe_inkdraft_http()
    cli_path = _resolve_inkdraft_cli()

    if http_info is not None:
        version = http_info["version"]
        ver_label = f" v{version}" if version else ""
        detail = f"已检测到本机 InkDraft Studio{ver_label}（{http_info['base_url']}），支持一键零搬运推送预览。"
        return {
            "available": True,
            "mode": "http",
            "base_url": http_info["base_url"],
            "cli_path": cli_path,
            "detail": detail,
            "version": version,
            "http_available": True,
            "cli_available": bool(cli_path),
        }

    if cli_path:
        detail = "未检测到运行中的 InkDraft HTTP 服务，已检测到本机 InkDraft CLI，发送时将自动回退离线渲染并保存工程。"
        if warning:
            detail = f"{warning}；{detail}"
        return {
            "available": True,
            "mode": "cli",
            "base_url": "",
            "cli_path": cli_path,
            "detail": detail,
            "version": "",
            "http_available": False,
            "cli_available": True,
        }

    detail = (
        "未检测到运行中的 InkDraft Studio（127.0.0.1:8775..8785）或本机 InkDraft CLI。"
        "请启动 InkDraft Studio，或导出作业包后手动导入。"
    )
    if warning:
        detail = f"{warning}；{detail}"
    return {
        "available": False,
        "mode": "none",
        "base_url": "",
        "cli_path": "",
        "detail": detail,
        "version": "",
        "http_available": False,
        "cli_available": False,
    }


def _exports_root() -> Path:
    """返回且验证工作台 exports 根目录。"""
    return config.assert_safe_write_path(config.get_data_dir() / "exports")


def _resolve_packet_dir(slug: str, packet_dir: str | None, packet_id: str | None) -> Path:
    """仅允许定位当前工作台 exports/ 目录下的合法 AssignmentPacket 目录，杜绝路径穿越。"""
    exports_root = _exports_root()

    if packet_dir and packet_dir.strip():
        raw = packet_dir.strip()
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = exports_root / candidate
        if candidate.name == "packet.json":
            candidate = candidate.parent
        if _is_link_or_junction(candidate):
            raise PacketAccessDeniedError("拒绝访问符号链接或目录联接作业包路径")
        try:
            resolved = config.assert_safe_write_path(candidate)
        except PermissionError as exc:
            raise PacketAccessDeniedError("作业包目录必须位于 CourseHub exports 目录内") from exc
        if resolved == exports_root or not resolved.is_relative_to(exports_root):
            raise PacketAccessDeniedError("作业包目录必须位于 CourseHub exports 目录内")
        if not resolved.is_dir() or not (resolved / "packet.json").is_file():
            raise FileNotFoundError("指定的作业包目录不存在或缺少 packet.json")
        return resolved

    if packet_id and packet_id.strip():
        pid = packet_id.strip()
        if _HEX32_RE.fullmatch(pid):
            direct = exports_root / f"sheet_{slug}_{pid}" / "packet"
            if direct.is_dir() and not _is_link_or_junction(direct) and (direct / "packet.json").is_file():
                resolved = config.assert_safe_write_path(direct)
                if resolved.is_relative_to(exports_root):
                    return resolved

        # 扫描当前课程在 exports/ 下导出的目录包，按 packet.json 中 packet_id 或目录名匹配。
        candidates: list[Path] = []
        for entry in sorted(exports_root.iterdir()):
            if _is_link_or_junction(entry) or not entry.is_dir():
                continue
            if entry.name.startswith(f"packet_{slug}_") and (entry / "packet.json").is_file():
                candidates.append(entry)
            elif entry.name.startswith(f"sheet_{slug}_") and (entry / "packet" / "packet.json").is_file():
                candidates.append(entry / "packet")

        for cand in candidates:
            if cand.name == pid:
                return config.assert_safe_write_path(cand)
            try:
                raw_json = json.loads((cand / "packet.json").read_text(encoding="utf-8-sig"))
                if isinstance(raw_json, dict) and str(raw_json.get("packet_id") or "") == pid:
                    return config.assert_safe_write_path(cand)
            except (OSError, json.JSONDecodeError):
                continue
        raise FileNotFoundError(f"未在当前课程导出目录中找到作业包：{pid}")

    raise ValueError("必须提供 packet_dir 或 packet_id")


def _extract_confirmed_markdown(packet: dict[str, Any]) -> str:
    """从已确认的 AssignmentPacket 提取可渲染 Markdown，并执行凭据脱敏。"""
    questions = packet.get("questions") or []
    range_filter = packet.get("range_filter") or {}
    selected_qids = set(range_filter.get("selected_qids") or [])

    structured = any(
        isinstance(q, dict) and ({"standard_solution", "final_answer", "detailed_explanation"} & set(q.keys()))
        for q in questions
    )
    field = "standard_solution" if structured else "answer_markdown"
    blocks: list[str] = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        qid = str(q.get("qid") or "").strip()
        if selected_qids and qid not in selected_qids:
            continue
        ans = str(q.get(field) or "").strip()
        if ans:
            blocks.append(f"## {qid}\n{redact_credentials(ans)}")

    if blocks:
        return "\n\n".join(blocks) + "\n"

    sol_md = str(packet.get("solution_markdown") or "").strip()
    if sol_md:
        return redact_credentials(sol_md) + "\n"
    raise assignment_packet_service.PacketContractError("已确认作业包缺少可渲染的解答正文")


def _load_and_verify_confirmed_packet(slug: str, packet_dir: Path) -> tuple[dict[str, Any], str]:
    """严格校验 AssignmentPacket 契约、归属课程、素材安全及人工确认门禁（严禁绕过）。"""
    try:
        packet = assignment_packet_service.read_assignment_packet(packet_dir)
    except json.JSONDecodeError as exc:
        raise assignment_packet_service.PacketContractError(f"packet.json 解析失败：{exc}") from exc

    if str(packet.get("course_slug") or "") != slug:
        raise PacketAccessDeniedError("该作业包不属于当前课程，拒绝跨课程交接")

    for question in packet.get("questions", []):
        for rel in question.get("assets", []):
            assignment_packet_service.packet_asset_path(packet_dir, rel)
        for fig in question.get("figures", []):
            if isinstance(fig, dict) and fig.get("path"):
                assignment_packet_service.packet_asset_path(packet_dir, str(fig["path"]))
    template_asset = (packet.get("render_hint") or {}).get("template_asset")
    if template_asset:
        assignment_packet_service.packet_asset_path(packet_dir, str(template_asset))

    # 安全红线：未处于 solved 或 review.human_confirmed != True 一律拒绝！
    review = packet.get("review")
    if packet.get("stage") != "solved" or not isinstance(review, dict) or review.get("human_confirmed") is not True:
        raise PacketNotConfirmedError(
            "安全门禁拦截：该作业包尚未通过人工核对确认（须满足 stage='solved' 且 review.human_confirmed=true），"
            "严禁直接发送至 InkDraft 出稿。请先人工核对解答并勾选确认后重新导出。"
        )

    markdown = _extract_confirmed_markdown(packet)
    return packet, markdown


def _build_project_id(slug: str) -> str:
    """构造满足 InkDraft project_id 规则（1~64 位安全字符）的工程编号。"""
    safe_slug = _SAFE_ID_RE.sub("-", slug).strip(".-") or "course"
    return f"ch-{safe_slug[:28]}-{uuid4().hex[:8]}"


def _fetch_preferred_inkdraft_fonts(host: str, port: int) -> tuple[str, str | None]:
    """探测 InkDraft 已安装字体，优先配对简体全字库正文体与数学辅字风。"""
    conn = HTTPConnection(host, port, timeout=2.0)
    try:
        conn.request("GET", "/api/fonts", headers={"Accept": "application/json"})
        resp = conn.getresponse()
        raw = resp.read(256 * 1024)
        if resp.status != 200:
            return "", None
        data = json.loads(raw.decode("utf-8", errors="replace"))
        installed = data.get("installed") if isinstance(data, dict) else None
        if not isinstance(installed, list) or not installed:
            return "", None
        by_id = {str(item.get("id") or ""): item for item in installed if isinstance(item, dict)}
        body_id = ""
        if "maoken" in by_id:
            body_id = "maoken"
        else:
            rec = next(
                (item for item in installed if isinstance(item, dict) and item.get("recommended_for_body")),
                installed[0],
            )
            body_id = str(rec.get("id") or "") if isinstance(rec, dict) else ""
        math_id: str | None = None
        if "chenyuluoyan" in by_id and body_id != "chenyuluoyan":
            math_id = "chenyuluoyan"
        return body_id, math_id
    except (OSError, HTTPException, ValueError):
        return "", None
    finally:
        conn.close()


def _handoff_via_http(
    base_url: str,
    slug: str,
    packet: dict[str, Any],
    markdown: str,
    *,
    paper: str,
    imaging: str,
) -> dict[str, Any]:
    """直接调用本机 InkDraft Studio HTTP API 创建 `.inkdraft.json` 工程并返回可打开链接。"""
    parsed = _parse_loopback_base_url(base_url)
    if parsed is None:
        raise InkDraftBridgeError("拒绝向非本机回环地址推送作业包", status_code=400)
    host, port, normalized_base = parsed
    body_font_id, math_font_id = _fetch_preferred_inkdraft_fonts(host, port)

    course_name = redact_credentials(str(packet.get("course_name") or slug)).strip()
    raw_title = redact_credentials(str(packet.get("title") or "已确认作业")).strip()
    project_title = f"{course_name} · {raw_title}"[:120] or "CourseHub 作业"
    project_id = _build_project_id(slug)

    hint_paper = str((packet.get("render_hint") or {}).get("paper") or "A4")
    layout_dict: dict[str, Any] = {}
    if hint_paper in _PAPER_SIZE_PT:
        w_pt, h_pt = _PAPER_SIZE_PT[hint_paper]
        layout_dict = {"page_width_pt": w_pt, "page_height_pt": h_pt}

    project_payload: dict[str, Any] = {
        "schema": "inkdraft/project",
        "schema_version": "1.0",
        "project_id": project_id,
        "title": project_title,
        "mode": "freeform",
        "body_font_id": body_font_id,
        "math_font_id": math_font_id,
        "options": {},
        "freeform": {
            "markdown": markdown,
            "layout": layout_dict,
            "realism": {
                "paper": paper,
                "imaging": imaging,
            },
            "tweaks": {},
            "view": "realism",
        },
        "template": None,
    }

    body_bytes = json.dumps(project_payload, ensure_ascii=False).encode("utf-8")
    conn = HTTPConnection(host, port, timeout=HTTP_HANDOFF_TIMEOUT_SECONDS)
    try:
        conn.request(
            "POST",
            "/api/projects",
            body=body_bytes,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        resp = conn.getresponse()
        raw = resp.read(512 * 1024)
    except (OSError, HTTPException) as exc:
        raise InkDraftBridgeError(
            f"连接本机 InkDraft Studio 失败：{exc}",
            status_code=502,
            remediation="请确认 InkDraft Studio 仍在运行，或稍后重试。",
        ) from exc
    finally:
        conn.close()

    try:
        decoded = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    except json.JSONDecodeError:
        decoded = {}

    if resp.status not in (200, 201) or not isinstance(decoded, dict) or not isinstance(decoded.get("project"), dict):
        err_detail = decoded.get("detail") if isinstance(decoded, dict) else f"HTTP {resp.status}"
        raise InkDraftBridgeError(
            f"InkDraft Studio 创建工程失败：{err_detail}",
            status_code=502,
            remediation="请检查 InkDraft Studio 版本是否支持 /api/projects 接口。",
        )

    saved = decoded["project"]
    saved_id = str(saved.get("project_id") or project_id)
    saved_title = str(saved.get("title") or project_title)
    open_url = f"{normalized_base}/?project={quote(saved_id, safe='')}"
    return {
        "ok": True,
        "mode": "http",
        "status": "handed_off",
        "packet_id": str(packet["packet_id"]),
        "base_url": normalized_base,
        "project_id": saved_id,
        "project_title": saved_title,
        "open_url": open_url,
        "output_pdf_path": "",
        "output_pdf_filename": "",
        "download_url": "",
        "page_count": None,
        "detail": f"已将已确认作业包直接推送至 InkDraft Studio，工程「{saved_title}」（{saved_id}）已就绪。",
        "guidance": "点击打开 InkDraft Studio 后，可在右上角「工程」列表中载入并调整排版与纸墨仿真。",
    }


def _handoff_via_cli(
    cli_path: str,
    slug: str,
    packet_dir: Path,
    packet: dict[str, Any],
    *,
    paper: str,
    imaging: str,
    strict: bool,
) -> dict[str, Any]:
    """HTTP 离线时回退调用本机 InkDraft CLI 渲染 PDF 并保存 `.inkdraft.json` 工程。"""
    project_id = _build_project_id(slug)
    exports_root = _exports_root()
    out_filename = f"inkdraft_{slug}_{project_id}.pdf"
    out_pdf = config.assert_safe_write_path(exports_root / out_filename)
    if out_pdf.is_relative_to(packet_dir):
        raise PacketAccessDeniedError("输出 PDF 路径严禁落入作业包目录")

    cmd = [
        cli_path,
        "render",
        "--packet",
        str(packet_dir),
        "--out",
        str(out_pdf),
        "--paper",
        paper,
        "--imaging",
        imaging,
        "--save-project",
        project_id,
        "--json",
    ]
    if strict:
        cmd.append("--strict")

    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CLI_RENDER_TIMEOUT_SECONDS,
            check=False,
            **config.subprocess_window_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        raise InkDraftBridgeError(
            "本机 InkDraft CLI 渲染超时（超过 90 秒）",
            status_code=504,
            remediation="请尝试启动 InkDraft Studio 桌面端或拆分作业内容后重试。",
        ) from exc
    except OSError as exc:
        raise InkDraftBridgeError(
            f"无法启动本机 InkDraft CLI：{exc}",
            status_code=502,
            remediation="请确认 COURSEHUB_INKDRAFT_BIN 指向有效的可执行文件。",
        ) from exc

    envelope: dict[str, Any] = {}
    for line in reversed(proc.stdout.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    envelope = parsed
                    break
            except json.JSONDecodeError:
                continue

    if proc.returncode == 0:
        data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
        saved_id = str(data.get("project_id") or project_id)
        out_path_str = str(data.get("out_path") or out_pdf)
        page_count = data.get("page_count")
        return {
            "ok": True,
            "mode": "cli",
            "status": "rendered_via_cli",
            "packet_id": str(packet["packet_id"]),
            "base_url": "",
            "project_id": saved_id,
            "project_title": str(packet.get("title") or saved_id),
            "open_url": "",
            "output_pdf_path": out_path_str,
            "output_pdf_filename": out_filename,
            "download_url": f"/api/courses/{slug}/inkdraft/renders/{out_filename}" if out_pdf.is_file() else "",
            "page_count": int(page_count) if isinstance(page_count, int) else None,
            "detail": f"InkDraft HTTP 未运行，已通过本机 InkDraft CLI 离线渲染完成并保存工程（{saved_id}）。",
            "guidance": "可直接下载生成的手写 PDF，或后续打开 InkDraft Studio 从「工程」列表加载继续微调。",
        }

    err_obj = envelope.get("error") if isinstance(envelope.get("error"), dict) else {}
    err_msg = redact_credentials(str(err_obj.get("message") or proc.stderr.strip() or f"InkDraft CLI 退出码 {proc.returncode}"))
    remediation = str(err_obj.get("remediation") or "")
    if proc.returncode == 7:
        raise PacketNotConfirmedError(err_msg)
    if proc.returncode == 6:
        raise assignment_packet_service.PacketContractError(err_msg)
    status_code = 424 if proc.returncode == 8 else 502
    raise InkDraftBridgeError(f"InkDraft CLI 渲染失败：{err_msg}", status_code=status_code, remediation=remediation)


def handoff_assignment_packet(
    slug: str,
    *,
    packet_dir: str | None = None,
    packet_id: str | None = None,
    paper: Literal["none", "white-paper", "lined-paper", "grid-paper"] = "lined-paper",
    imaging: Literal["none", "clean-scan", "desk-photo"] = "clean-scan",
    strict: bool = False,
    prefer_mode: Literal["auto", "http", "cli"] = "auto",
) -> dict[str, Any]:
    """强制校验已确认 AssignmentPacket 后，按 HTTP -> CLI -> 离线指引顺序完成交接。"""
    resolved_dir = _resolve_packet_dir(slug, packet_dir, packet_id)
    packet, markdown = _load_and_verify_confirmed_packet(slug, resolved_dir)

    status = get_inkdraft_status()
    mode = status["mode"]

    if prefer_mode == "http":
        if status["http_available"]:
            result = _handoff_via_http(status["base_url"], slug, packet, markdown, paper=paper, imaging=imaging)
            return {**result, "packet_dir": str(resolved_dir)}
        mode = "none"
    elif prefer_mode == "cli":
        if status["cli_available"]:
            result = _handoff_via_cli(
                status["cli_path"], slug, resolved_dir, packet, paper=paper, imaging=imaging, strict=strict,
            )
            return {**result, "packet_dir": str(resolved_dir)}
        mode = "none"
    elif mode == "http":
        result = _handoff_via_http(status["base_url"], slug, packet, markdown, paper=paper, imaging=imaging)
        return {**result, "packet_dir": str(resolved_dir)}
    elif mode == "cli":
        result = _handoff_via_cli(
            status["cli_path"], slug, resolved_dir, packet, paper=paper, imaging=imaging, strict=strict,
        )
        return {**result, "packet_dir": str(resolved_dir)}

    return {
        "ok": False,
        "mode": "none",
        "status": "offline_fallback",
        "packet_id": str(packet["packet_id"]),
        "packet_dir": str(resolved_dir),
        "base_url": "",
        "project_id": "",
        "project_title": str(packet.get("title") or ""),
        "open_url": "",
        "output_pdf_path": "",
        "output_pdf_filename": "",
        "download_url": "",
        "page_count": None,
        "detail": "未检测到运行中的 InkDraft Studio（127.0.0.1:8775..8785）或本机 InkDraft CLI，已保留本地已确认作业包。",
        "guidance": (
            "1. 启动 InkDraft Studio 桌面端后再次点击「一键发送到 InkDraft 预览」；"
            "2. 或直接下载 AssignmentPacket.zip，也可在命令行运行 "
            "`inkdraft render --packet <packet_dir> --out homework.pdf --json`。"
        ),
    }


def resolve_rendered_pdf_path(slug: str, filename: str) -> Path:
    """安全定位当前课程经 InkDraft CLI 产出的 PDF 文件，阻断跨课与路径穿越。"""
    if not filename.startswith(f"inkdraft_{slug}_") or not _RENDER_FILENAME_RE.fullmatch(filename):
        raise PacketAccessDeniedError("渲染成品不属于当前课程或文件名非法")
    exports_root = _exports_root()
    target = config.assert_safe_write_path(exports_root / filename)
    if target.parent != exports_root or _is_link_or_junction(target):
        raise PacketAccessDeniedError("渲染成品路径越界")
    if not target.is_file():
        raise FileNotFoundError("渲染成品 PDF 不存在")
    return target

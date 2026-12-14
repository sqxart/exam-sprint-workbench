"""读取本地同步配置，在独立暂存目录运行同步命令并导入课程资料。"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

from .. import config
from ..database import ensure_course_mutable
from . import byom_client, inbox_service
from .ingestion import redact_credentials

# 两个服务改写同一 JSON 文件，复用 BYOM 的 threading.RLock 保护整个读改写过程。
_SETTINGS_LOCK = byom_client._LOCK
_DEFAULTS = {"command_template": "", "provider": "chaoxing", "timeout_seconds": 180, "require_7z": False}
PROVIDER_PATTERN = r"^[a-zA-Z0-9_-]{1,32}$"
_SHELL_META = re.compile(r"[;&|<>`]|\$\(")
_PLACEHOLDER = re.compile(r"\{([^{}]*)\}|[{}]")
_CONTEXT_FIELDS = {"out_dir", "course_id", "class_id", "course_slug", "semester", "provider"}
_SECRET_MARKER = re.compile(
    r"\b(?:cookie|authorization|(?:[a-z]+[-_])?token|(?:api|secret)[-_]?key)\b[\s\"']*(?:[=:：]|\s)|\bsk-",
    re.IGNORECASE,
)


class SyncBridgeError(RuntimeError):
    """携带可映射为接口状态的同步失败类型与外部退出码。"""

    def __init__(self, message: str, *, error_type: str, exit_code: int | None = None):
        """保存脱敏提示及机器可读取的错误信息。"""
        super().__init__(message)
        self.error_type = error_type
        self.exit_code = exit_code


def _redact_output(text: str) -> str:
    """截去凭据标记之后的内容，兼容命令行中的独立参数和值。"""
    marker = _SECRET_MARKER.search(text)
    if marker is not None:
        text = text[:marker.start()] + "[REDACTED]"
    return redact_credentials(text)


def _read_settings(path: Path) -> dict[str, Any]:
    """读取完整设置，已有文件格式异常时保留原文件并报告错误。"""
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        raise ValueError("无法读取本地设置文件，请检查 settings.json") from None
    if not isinstance(values, dict):
        raise ValueError("本地设置文件必须是 JSON 对象")
    return values


def _effective_config(settings: dict[str, Any]) -> dict[str, Any]:
    """合并已保存配置与命令环境变量，仅选择同步相关键。"""
    stored = settings.get("external_sync")
    if not isinstance(stored, dict):
        stored = {}
    cfg = {key: stored.get(key, default) for key, default in _DEFAULTS.items()}
    override = os.environ.get("COURSEHUB_SYNC_COMMAND", "")
    if override.strip():
        cfg["command_template"] = override
    return cfg | {"env_overridden": bool(override.strip())}


def _public_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """返回公开配置，遇到疑似凭据时截断并给出固定提示。"""
    public = {key: _redact_output(value) if isinstance(value, str) else value for key, value in cfg.items()}
    if public["command_template"] != cfg["command_template"]:
        public["credential_notice"] = "同步命令疑似包含明文凭据，已隐藏相关内容，请移除命令中的凭据。"
    return public


def get_sync_config() -> dict[str, Any]:
    """返回含环境变量覆盖状态的公开同步配置。"""
    with _SETTINGS_LOCK:
        path = config.assert_safe_write_path(config.get_data_dir() / "settings.json")
        return _public_config(_effective_config(_read_settings(path)))


def update_sync_config(
    *, command_template: str = "", provider: str = "chaoxing", timeout_seconds: int = 180, require_7z: bool = False,
) -> dict[str, Any]:
    """校验并原子保存外部同步配置，保留同一文件中的其余设置。"""
    if len(command_template) > 512:
        raise ValueError("同步命令模板不能超过 512 个字符")
    if _redact_output(command_template) != command_template:
        raise ValueError("同步命令模板不得包含明文密钥、Token 或 Cookie")
    if not re.fullmatch(PROVIDER_PATTERN, provider) or not 10 <= timeout_seconds <= 900:
        raise ValueError("同步平台标识或超时设置无效")
    if command_template:
        tokens = parse_command_template(command_template)
        render_sync_argv(tokens, dict.fromkeys(_CONTEXT_FIELDS, "placeholder"))
    with _SETTINGS_LOCK:
        path = config.assert_safe_write_path(config.get_data_dir() / "settings.json")
        values = _read_settings(path)
        values["external_sync"] = {
            "command_template": command_template, "provider": provider,
            "timeout_seconds": timeout_seconds, "require_7z": require_7z,
        }
        config.atomic_write_text(path, json.dumps(values, ensure_ascii=False, indent=2))
        return _public_config(_effective_config(values))


def parse_command_template(template: str) -> list[str]:
    """按当前平台拆分模板，拒绝换行、shell 元字符和缺失的输出占位符。"""
    if not template.strip() or any(char in template for char in "\r\n\0"):
        raise ValueError("同步命令模板不能为空或包含换行、空字符")
    windows = os.name == "nt"
    try:
        tokens = shlex.split(template, posix=not windows)
    except ValueError:
        raise ValueError("同步命令模板的引号未闭合") from None
    if windows:
        # 非 POSIX 拆分保留 Windows 路径的反斜杠，也保留成对的外层引号。
        tokens = [token[1:-1] if token[:1] in ("'", '"') and token.endswith(token[0]) else token for token in tokens]
    if not tokens[0] or any(_SHELL_META.search(token) for token in tokens):
        raise ValueError("同步命令模板包含无效命令或 shell 运算符")
    if not any("{out_dir}" in token for token in tokens):
        raise ValueError("同步命令模板必须包含 {out_dir} 占位符，用于将输出限制在安全暂存目录")
    return tokens


def render_sync_argv(template_tokens: list[str], context: dict[str, str]) -> list[str]:
    """逐参数展开白名单占位符，保持替换内容为单个参数。"""

    def substitute(match: re.Match[str]) -> str:
        """只替换原模板中出现的已知字段。"""
        field = match[1]
        if field not in _CONTEXT_FIELDS or field not in context:
            raise ValueError("同步命令模板包含未知或缺失值的占位符")
        return context[field]

    argv = [_PLACEHOLDER.sub(substitute, token) for token in template_tokens]
    # Windows 会为批处理文件隐式调用命令解释器，即使 subprocess 没有启用 shell。
    if os.name == "nt" and Path(argv[0]).suffix.lower() in {".bat", ".cmd"}:
        raise ValueError("同步命令应指向可执行程序或脚本解释器")
    return argv


def prepare_sync_params(
    conn: sqlite3.Connection, slug: str, *, provider: str | None = None,
    external_course_id: str | None = None, external_class_id: str | None = None,
    external_course_name: str = "", semester: str = "", binding_id: int | None = None,
) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
    """校验可写课程和同步设置，并选定本次同步使用的课程绑定。"""
    course = ensure_course_mutable(conn, slug)
    with _SETTINGS_LOCK:
        path = config.assert_safe_write_path(config.get_data_dir() / "settings.json")
        cfg = _effective_config(_read_settings(path))
    provider = provider or cfg["provider"]
    if not isinstance(provider, str) or not re.fullmatch(PROVIDER_PATTERN, provider):
        raise ValueError("同步平台标识无效")
    if not isinstance(cfg["timeout_seconds"], int) or not 10 <= cfg["timeout_seconds"] <= 900:
        raise ValueError("同步超时设置无效")
    command = cfg["command_template"]
    if not isinstance(command, str) or not command.strip():
        raise SyncBridgeError("请先配置外部同步命令", error_type="NOT_CONFIGURED")
    tokens = parse_command_template(command)
    render_sync_argv(tokens, dict.fromkeys(_CONTEXT_FIELDS, "placeholder"))

    bindings = conn.execute(
        """SELECT * FROM course_bindings WHERE course_slug=? AND provider=?
           ORDER BY updated_at DESC, id DESC""",
        (slug, provider),
    ).fetchall()
    if external_course_id is not None:
        external_course_id = external_course_id.strip()
        if not external_course_id:
            raise ValueError("外部课程 ID 不能为空")
        # 已绑定的课程省略班级时沿用原班级，避免产生一条无班级的重复绑定。
        previous = next((row for row in bindings if row["external_course_id"] == external_course_id), None)
        if external_class_id is None:
            external_class_id = previous["external_class_id"] if previous is not None else ""
        binding = inbox_service.upsert_course_binding(
            conn, slug, provider, external_course_id, external_class_id, external_course_name, semester,
        )
    else:
        selected = next((row for row in bindings if binding_id is None or row["id"] == binding_id), None)
        if selected is None or not selected["external_course_id"]:
            raise SyncBridgeError("请先绑定该课程的外部平台课程 ID", error_type="NO_BINDING")
        binding = dict(selected)
    binding["semester"] = binding["semester"] or course["semester"] or ""
    return cfg, tokens, binding


def _read_envelope(stdout: str) -> dict[str, Any]:
    """从完整 stdout 或其最后一个非空行读取 CLI JSON 信封。"""
    output = stdout.strip()
    for candidate in (output, output.rsplit("\n", 1)[-1]):
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _find_bundle(staging_dir: Path, envelope: dict[str, Any], exit_code: int) -> Path:
    """定位暂存目录内的有效 Manifest 包，并拒绝越界路径和歧义结果。"""

    def resolve_bundle(candidate: Path) -> Path | None:
        """检查包目录与清单文件的真实路径均在暂存区内。"""
        try:
            path = candidate.resolve()
            if path.is_relative_to(staging_dir):
                manifest = (path / "manifest.json").resolve()
                if manifest.is_relative_to(staging_dir) and manifest.is_file():
                    return path
        except (OSError, ValueError, RuntimeError):
            pass
        return None

    data = envelope.get("data")
    if isinstance(data, dict):
        for key in ("bundle_dir", "out_dir"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                path = resolve_bundle(staging_dir / value)
                if path is not None:
                    return path
    root_bundle = resolve_bundle(staging_dir)
    if root_bundle is not None:
        return root_bundle
    bundles = {path for child in staging_dir.iterdir() if (path := resolve_bundle(child)) is not None}
    if len(bundles) == 1:
        return bundles.pop()
    raise SyncBridgeError("暂存目录中找不到唯一的 Manifest 资料包", error_type="SYNC_FAILED", exit_code=exit_code)


def run_external_sync_and_import(
    conn: sqlite3.Connection, slug: str, *, provider: str | None = None,
    external_course_id: str | None = None, external_class_id: str | None = None,
    external_course_name: str = "", semester: str = "", binding_id: int | None = None,
) -> dict[str, Any]:
    """执行已配置的同步程序，按退出语义导入资料并清理暂存目录。"""
    cfg, tokens, binding = prepare_sync_params(
        conn, slug, provider=provider, external_course_id=external_course_id, external_class_id=external_class_id,
        external_course_name=external_course_name, semester=semester, binding_id=binding_id,
    )
    staging_dir = config.assert_safe_write_path(config.get_data_dir() / ".sync_staging" / uuid4().hex)
    staging_dir.mkdir(parents=True, exist_ok=False)
    try:
        argv = render_sync_argv(tokens, {
            "out_dir": str(staging_dir), "course_id": binding["external_course_id"],
            "class_id": binding["external_class_id"], "course_slug": slug,
            "semester": binding["semester"], "provider": binding["provider"],
        })
        try:
            proc = subprocess.run(
                argv, cwd=str(staging_dir), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=cfg["timeout_seconds"], check=False,
                **config.subprocess_window_kwargs(),
            )
        except subprocess.TimeoutExpired:
            raise SyncBridgeError("外部同步执行超时", error_type="SYNC_FAILED") from None
        except FileNotFoundError:
            raise SyncBridgeError("找不到外部同步程序，请检查命令配置", error_type="DEPENDENCY_MISSING") from None
        except (OSError, ValueError):
            raise SyncBridgeError("无法启动外部同步程序，请检查命令配置", error_type="SYNC_FAILED") from None

        code = proc.returncode
        if code == 3:
            raise SyncBridgeError("外部平台登录态或凭据已失效（退出码 3），请先完成人工续期登录后再试",
                                  error_type="AUTH_CHALLENGE", exit_code=3)
        if code == 4:
            raise SyncBridgeError("触发外部平台风控限流（退出码 4），已立即停止同步，请稍后人工确认",
                                  error_type="ANTI_SPIDER", exit_code=4)
        envelope = _read_envelope(proc.stdout)
        if code not in (0, 9):
            error = envelope.get("error")
            parts = [f"外部同步失败（退出码 {code}）"]
            if isinstance(error, dict):
                parts.extend(_redact_output(value)[:500] for key in ("message", "remediation")
                             if isinstance(value := error.get(key), str) and value.strip())
            raise SyncBridgeError("\n".join(parts), error_type="SYNC_FAILED", exit_code=code)

        # 仅正常或部分成功退出才交由现有 Manifest 导入服务写入索引。
        bundle_dir = _find_bundle(staging_dir, envelope, code)
        try:
            result = inbox_service.import_manifest_bundle(
                conn, bundle_dir, course_slug_override=slug, require_7z=cfg["require_7z"],
            )
        except inbox_service.DependencyMissingError as exc:
            raise SyncBridgeError(_redact_output(str(exc)), error_type="DEPENDENCY_MISSING", exit_code=code) from None
        except (ValueError, OSError):
            raise SyncBridgeError("外部同步资料包无法导入，请检查清单格式与附件完整性",
                                  error_type="SYNC_FAILED", exit_code=code) from None
        return result | {"sync_exit_code": code, "partial_from_sync": code == 9}
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)

"""持久化本机模型设置，按供应商协议发送可选请求。"""

import json
from hashlib import sha256
from ipaddress import ip_address
from threading import RLock
from urllib.parse import quote, urlsplit

import httpx

try:
    import keyring
except ImportError:
    keyring = None

from .. import config
from ..models.schemas import ByomSettingsPublic, ByomSettingsUpdateRequest

_LOCK = RLock()
KEYRING_SERVICE = "CourseHub"
_CREDENTIAL_UNAVAILABLE = "系统凭据库不可用，无法安全保存、读取或清除密钥。"
_DEFAULT_URLS = {
    "openai_compatible": "https://api.openai.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
    "ollama": "http://127.0.0.1:11434",
}


def _public(values: dict, key: str, notice: str = "") -> ByomSettingsPublic:
    """仅公开掩码，并去除其他展示字段中意外重复的密钥。"""
    fields = {k: values[k] for k in ("provider", "base_url", "model", "timeout_seconds") if k in values}
    if key:
        for name in ("base_url", "model"):
            fields[name] = fields.get(name, "").replace(key, "***")
    hint = (key[:3] + "..." + key[-4:] if len(key) >= 10 else "***") if key else ""
    return ByomSettingsPublic(**fields, has_api_key=bool(key), api_key_hint=hint, credential_notice=notice)


def get_public_settings() -> ByomSettingsPublic:
    """返回界面所需的模型状态。"""
    with _LOCK:
        return _public(*_settings())


def _key_binding(values: dict) -> tuple:
    """按实际接收凭据的供应商、协议、主机和有效端口确定绑定。"""
    provider = values.get("provider", "none")
    url = urlsplit(values.get("base_url") or _DEFAULT_URLS.get(provider, ""))
    port = url.port if url.port is not None else {"https": 443, "http": 80}.get(url.scheme)
    return provider, url.scheme, url.hostname, port


def _key_account(values: dict) -> str:
    """将密钥绑定到实际接收端，避免设置写入失败后密钥被发送给旧主机。"""
    binding = json.dumps(_key_binding(values), ensure_ascii=True).encode("ascii")
    return "byom_api_key:" + sha256(binding).hexdigest()


class CredentialStoreError(ValueError):
    """凭据操作失败，仅对外传递固定提示。"""


def _credential(action: str, values: dict, *args):
    """调用系统凭据库，并隔离 KeyringError 和系统后端异常中的敏感数据。"""
    try:
        # 空后端会静默返回成功，必须在调用前排除。
        if keyring is not None and keyring.get_keyring().priority > 0:
            return getattr(keyring, action)(KEYRING_SERVICE, _key_account(values), *args)
    except Exception:
        pass
    raise CredentialStoreError(_CREDENTIAL_UNAVAILABLE)


def _write_settings(values: dict) -> None:
    """原子更新非密钥设置，并保留同文件中的其他配置。"""
    config.atomic_write_text(config.get_data_dir() / "settings.json", json.dumps(values, ensure_ascii=False, indent=2))


def _settings() -> tuple[dict, str, str]:
    """读取设置及凭据，检测到旧明文时先迁移凭据再清理文件。"""
    path = config.assert_safe_write_path(config.get_data_dir() / "settings.json")
    try:
        values = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        values = ByomSettingsUpdateRequest().model_dump(exclude={"api_key", "clear_api_key"})
    notice = ""
    had_legacy_key = "api_key" in values
    legacy_key = values.pop("api_key", "")
    try:
        if legacy_key:
            # 一并清除旧版本可能留在公开模型字段中的同一密钥。
            for name in ("model", "base_url"):
                if legacy_key in values.get(name, ""):
                    values[name] = ""
            _credential("set_password", values, legacy_key)
        key = _credential("get_password", values) or ""
    except CredentialStoreError:
        key = ""
        notice = _CREDENTIAL_UNAVAILABLE
        if legacy_key:
            notice += "旧明文字段已移除。凭据库恢复后，请重新填写密钥。"
    if had_legacy_key:
        _write_settings(values)
    return values, key, notice


def update_settings(req: ByomSettingsUpdateRequest) -> ByomSettingsPublic:
    """合并设置并原子写盘，仅在接收方相同时沿用原密钥。"""
    with _LOCK:
        previous, old_key, notice = _settings()
        patch = req.model_dump(exclude_unset=True, exclude={"api_key", "clear_api_key"})
        values = previous | patch
        # 切换模型供应商且请求仍沿用旧自定义主机时强制清空 base_url，避免新密钥误发给旧主机。
        if values.get("provider") != previous.get("provider") and (
            "base_url" not in patch or (previous.get("base_url") and patch.get("base_url") == previous.get("base_url"))
        ):
            values["base_url"] = ""
        url = values.get("base_url", "")
        if url:
            try:
                parsed = urlsplit(url)
                valid = (parsed.scheme in {"http", "https"} and parsed.hostname and not
                         (parsed.username or parsed.password or parsed.query or parsed.fragment))
                parsed.port  # 触发端口范围校验，使用固定错误消息。
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("服务地址须为无认证参数的 HTTP 或 HTTPS 地址")
        new_key = req.api_key.get_secret_value() if req.api_key else ""
        for key in (old_key, new_key):
            if key and (key in url or key in values.get("model", "")):
                raise ValueError("请从服务地址或模型名中移除密钥")
        changed_binding = _key_binding(previous) != _key_binding(values)
        if req.clear_api_key and notice:
            raise CredentialStoreError(_CREDENTIAL_UNAVAILABLE)
        key = "" if req.clear_api_key or changed_binding else old_key
        if new_key and not req.clear_api_key:
            _credential("set_password", values, new_key)
            key, notice = new_key, ""
        if old_key and (req.clear_api_key or changed_binding):
            _credential("delete_password", previous)
        _write_settings(values)
        return _public(values, key, notice)


def _offline(message: str) -> dict:
    """以统一结构返回离线降级原因。"""
    return {"ok": False, "used_llm": False, "fallback": "offline", "message": message}


def _local_endpoint(base: str) -> bool:
    """识别本机回环服务。"""
    host = urlsplit(base).hostname or ""
    if host == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def call_optional_llm(prompt: str, system_prompt: str = "") -> dict:
    """调用已配置的服务，仅提取回复正文，失败时返回离线状态。"""
    try:
        with _LOCK:
            values, key, notice = _settings()
        provider = values.get("provider", "none")
        if provider == "none":
            return _offline("已选择离线模式。")
        base = (values.get("base_url") or _DEFAULT_URLS[provider]).rstrip("/")
        model = values.get("model", "").strip()
        if not key and not (provider == "ollama" and _local_endpoint(base)):
            return _offline(notice or "尚未配置模型密钥。")
        if not model:
            return _offline("尚未指定模型。")
        headers = {}
        if provider == "gemini":
            url = f"{base}/models/{quote(model.removeprefix('models/'), safe='')}:generateContent"
            headers["x-goog-api-key"] = key
            body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
            if system_prompt:
                body["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        else:
            messages = [{"role": "system", "content": system_prompt}] if system_prompt else []
            messages.append({"role": "user", "content": prompt})
            url = base + ("/api/chat" if provider == "ollama" else "/chat/completions")
            body = {"model": model, "messages": messages, "stream": False}
            if key:
                headers["Authorization"] = "Bearer " + key
        response = httpx.post(url, headers=headers, json=body, timeout=values["timeout_seconds"])
        response.raise_for_status()
        data = response.json()
        if provider == "gemini":
            content = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
        elif provider == "ollama":
            content = data["message"]["content"]
        else:
            content = data["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            return _offline("模型未返回文本。")
        return {"ok": True, "used_llm": True, "content": content.replace(key, "***") if key else content}
    except (httpx.HTTPError, ValueError, OSError, LookupError, TypeError, AttributeError):
        # 上游错误可能回显请求头或响应体，此处只传递固定的恢复信息。
        return _offline("模型服务暂时不可用，可继续离线学习。")

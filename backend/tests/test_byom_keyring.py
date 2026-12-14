"""覆盖 BYOM 系统凭据库、历史明文清理与离线降级。"""

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from keyring.errors import KeyringError, NoKeyringError

from backend.app import config
from backend.app.models.schemas import ByomSettingsUpdateRequest
from backend.app.services import byom_client as byom


@pytest.mark.parametrize("with_key", [True, False])
def test_legacy_key_is_migrated_and_removed(conn, memory_keyring, with_key):
    """读取旧设置会清除明文键，其他配置保持原值。"""
    secret = uuid4().hex if with_key else ""
    settings = {"provider": "gemini", "model": "demo", "readonly_replay_root": "回放", "readonly_quiz_root": "题库"}
    path = config.get_data_dir() / "settings.json"
    path.write_text(json.dumps(settings | {"api_key": secret}), encoding="utf-8")

    public = byom.get_public_settings()
    assert public.has_api_key is with_key
    assert byom.get_public_settings() == public
    persisted = path.read_text(encoding="utf-8")
    if with_key and secret in persisted:
        pytest.fail("设置文件仍含旧明文密钥", pytrace=False)
    assert json.loads(persisted) == settings
    if with_key:
        assert [service for service, _ in memory_keyring] == ["CourseHub"]
        if secret not in memory_keyring.values():
            pytest.fail("凭据库缺少迁移后的密钥", pytrace=False)
    else:
        assert not memory_keyring


def test_update_migrates_and_removes_credentials_on_binding_change(conn, memory_keyring):
    """更新设置时迁移旧凭据，更换接收方或显式清除时同步删除。"""
    path = config.get_data_dir() / "settings.json"
    path.write_text(json.dumps({"provider": "gemini", "api_key": uuid4().hex}), encoding="utf-8")
    assert byom.update_settings(ByomSettingsUpdateRequest(model="demo")).has_api_key
    assert len(memory_keyring) == 1

    updated = byom.update_settings(ByomSettingsUpdateRequest(base_url="https://other.invalid"))
    assert not updated.has_api_key and not memory_keyring
    secret = uuid4().hex
    assert byom.update_settings(ByomSettingsUpdateRequest(api_key=secret)).has_api_key
    assert byom.get_public_settings().has_api_key
    persisted = path.read_text(encoding="utf-8")
    if secret in persisted:
        pytest.fail("更新把密钥写入设置文件", pytrace=False)
    assert "api_key" not in json.loads(persisted)
    assert not byom.update_settings(ByomSettingsUpdateRequest(clear_api_key=True)).has_api_key
    assert not memory_keyring


@pytest.mark.parametrize("failure", [None, "null", NoKeyringError, KeyringError])
def test_unavailable_keyring_removes_plaintext_and_refuses_saving(conn, monkeypatch, caplog, failure):
    """缺包、空后端及凭据异常均以固定信息降级并清除旧明文。"""
    secret = uuid4().hex

    def unavailable(*args):
        """模拟可能在异常中携带敏感数据的凭据后端。"""
        if failure == "null":
            pytest.fail("调用了空凭据后端", pytrace=False)
        raise failure(secret)

    backend = SimpleNamespace(priority=-1 if failure == "null" else 1)
    monkeypatch.setattr(byom, "keyring", None if failure is None else SimpleNamespace(
        get_keyring=lambda: backend, get_password=unavailable, set_password=unavailable,
    ))
    path = config.get_data_dir() / "settings.json"
    settings = {"provider": "gemini", "model": "demo", "readonly_replay_root": "回放"}
    path.write_text(json.dumps(settings | {"api_key": secret}), encoding="utf-8")

    status = byom.get_public_settings()
    assert not status.has_api_key
    assert "旧明文字段已移除" in status.credential_notice
    with pytest.raises(byom.CredentialStoreError, match="系统凭据库不可用") as rejected:
        byom.update_settings(ByomSettingsUpdateRequest(api_key=secret))
    persisted = path.read_text(encoding="utf-8")
    if any(secret in value for value in (persisted, str(rejected.value), status.model_dump_json(), caplog.text)):
        pytest.fail("凭据降级路径泄漏密钥", pytrace=False)
    assert json.loads(persisted) == settings

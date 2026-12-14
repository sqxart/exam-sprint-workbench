"""验证上下文导出、离线建档回填和三个模型协议的脱敏边界。"""

import json
import re
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from backend.app import config
from backend.app.models.schemas import ByomSettingsUpdateRequest, ContextPackRequest, OfflineProfilePatchRequest
from backend.app.services import byom_client as byom
from backend.app.services.bili_service import map_and_save_video
from backend.app.services.context_pack import generate_context_pack, generate_offline_build_prompt
from backend.app.services.ingestion import apply_offline_profile_patch


@pytest.fixture
def course(conn):
    """创建带教师原话、课程元数据及一份已扫描资料的档案。"""
    slug = "sample"
    with conn:
        conn.execute("INSERT INTO courses(slug,name) VALUES(?,?)", (slug, "计算方法"))
        conn.execute("INSERT INTO course_sources(course_slug,source_file,source_type,size_bytes,mtime_ns) VALUES(?,?,?,?,?)",
                     (slug, "课堂/第七讲.md", "markdown", 65, 1))
    return apply_offline_profile_patch(conn, slug, OfflineProfilePatchRequest(
        course=dict(textbook="数值计算教材", exam_date="2026-12-15", exam_format="闭卷", calculator_policy="允许",
                    grading="期末六成"),
        chapters=[
            dict(chapter_code="C1", title="方程求根", key_points=["二分法"], question_patterns=["写终止条件"],
                 deep_derivations=["从连续性推出区间夹逼"], evidence_items=[
                     dict(source_file="课堂/第七讲.md", source_type="markdown", locator="L7", quote="停止条件要写全。")]),
            dict(chapter_code="L", title="选考求积", syllabus_status="low_freq"),
            dict(chapter_code="X", title="上机编程", syllabus_status="excluded", exclusion_reason="卷面只要求手算。"),
        ]))


def test_context_export_modes_and_scope(conn, course):
    """核对文件、数据库及返回正文一致，两种模式的目标与禁区完整。"""
    video = {"title": "同步精讲", "parts": [{"page": 1, "part": "二分法", "duration": 60}]}
    map_and_save_video(conn, course.slug, "BV13J4m137Me", fetcher=lambda _: video)
    sprint = generate_context_pack(conn, course.slug, ContextPackRequest(pain_point="区间端点怎么更新"))
    deep = generate_context_pack(conn, course.slug, ContextPackRequest(mode="deep"))
    for pack in (sprint, deep):
        path = Path(pack.file_path)
        assert path.parent == config.get_data_dir() / "exports" and path.suffix == ".md"
        assert path.read_text(encoding="utf-8") == pack.content
        assert conn.execute("SELECT content FROM context_packs WHERE file_path=?", (str(path),)).fetchone()[0] == pack.content
        for required in ("严格考纲禁区", "上机编程", "卷面只要求手算", "停止条件要写全。", "第七讲.md（L7）",
                         "COURSE_BRIEF.md", "profile.json", str(path), "闭卷", "期末六成", "数值计算教材"):
            assert required in pack.content
    assert "限时自测" in sprint.content and "区间端点怎么更新" in sprint.content
    assert "选考求积" not in sprint.content and "?p=1" in sprint.content
    assert "选考求积" in deep.content and "从连续性推出区间夹逼" in deep.content
    assert not list(path.parent.glob("*.tmp"))
    restricted = generate_context_pack(conn, course.slug, ContextPackRequest(mode="deep", chapter_ids=[course.chapters[2].id]), False)
    assert "没有可展开" in restricted.content and restricted.file_path == ""
    with pytest.raises(ValueError):
        generate_context_pack(conn, course.slug, ContextPackRequest(chapter_ids=[99999]))
    assert conn.execute("SELECT COUNT(*) FROM context_packs").fetchone()[0] == 2


def test_offline_build_prompt_roundtrip(conn, course):
    """将提示中的 JSON 按实际回填入口写回，保留定位和已有章节。"""
    response = generate_offline_build_prompt(conn, course.slug)
    assert "一手证据样本" in response.prompt and "课堂" in response.prompt and "停止条件要写全。" in response.prompt
    raw = re.search(r"```json\s*(.*?)\s*```", response.prompt, re.S)[1]
    patch = OfflineProfilePatchRequest.model_validate_json(raw)
    refreshed = apply_offline_profile_patch(conn, course.slug, patch)
    assert refreshed.chapters == course.chapters and refreshed.evidence_count == 1


def _check_redacted(secret, *values):
    """检测原密钥时仅报告固定错误，避免失败测试泄露检测对象。"""
    if any(secret in str(v) for v in values):
        pytest.fail("公开结果含完整密钥", pytrace=False)


def test_secret_updates_fallback_and_logs(conn, monkeypatch, caplog):
    """空密钥保留、显式清除、短密钥掩码和异常降级全部走公开入口。"""
    secret = "sk-" + uuid4().hex
    req = ByomSettingsUpdateRequest(provider="openai_compatible", model="demo", api_key=secret)
    public = byom.update_settings(req)
    _check_redacted(secret, repr(req), public.model_dump_json(), caplog.text)
    assert public.has_api_key and public.api_key_hint == secret[:3] + "..." + secret[-4:]
    for empty in (None, ""):
        retained = byom.update_settings(ByomSettingsUpdateRequest(api_key=empty))
        assert retained == public
    assert byom.get_public_settings() == public and (config.get_data_dir() / "settings.json").is_file()
    def fail(*args, **kwargs):
        """模拟可能包含敏感信息的上游异常。"""
        raise httpx.ConnectError(secret)
    monkeypatch.setattr(byom.httpx, "post", fail)
    result = byom.call_optional_llm("问题")
    _check_redacted(secret, result, caplog.text)
    assert result["fallback"] == "offline"
    assert byom.update_settings(ByomSettingsUpdateRequest(api_key="短口令")).api_key_hint == "***"
    assert not byom.update_settings(ByomSettingsUpdateRequest(clear_api_key=True, api_key=secret)).has_api_key
    monkeypatch.setattr(byom.httpx, "post", lambda *a, **kw: pytest.fail("离线模式发出了请求"))
    assert byom.call_optional_llm("问题")["used_llm"] is False
    byom.update_settings(ByomSettingsUpdateRequest(provider="ollama", base_url="https://example.invalid"))
    assert byom.call_optional_llm("问题")["fallback"] == "offline"


@pytest.mark.parametrize("provider", ["openai_compatible", "gemini", "ollama"])
def test_provider_protocols(conn, monkeypatch, provider, caplog):
    """通过模拟传输核对端点、鉴权位置、消息格式与回复正文。"""
    secret = "" if provider == "ollama" else "sk-" + uuid4().hex
    byom.update_settings(ByomSettingsUpdateRequest(provider=provider, model="demo", api_key=secret))
    def post(url, *, headers, json, timeout):
        """模拟上游协议，检查密钥未进入 URL 与消息正文。"""
        if secret:
            _check_redacted(secret, url, json)
            if secret not in " ".join(headers.values()):
                pytest.fail("缺少鉴权请求头", pytrace=False)
        message = "回答" + secret
        if provider == "gemini":
            assert url.endswith("/models/demo:generateContent") and json["systemInstruction"]["parts"][0]["text"] == "老师"
            data = {"candidates": [{"content": {"parts": [{"text": message}]}}]}
        else:
            assert json["messages"] == [{"role": "system", "content": "老师"}, {"role": "user", "content": "问题"}]
            if provider == "ollama":
                assert url == "http://127.0.0.1:11434/api/chat" and not headers
                data = {"message": {"content": message}}
            else:
                assert url.endswith("/v1/chat/completions")
                data = {"choices": [{"message": {"content": message}}]}
        return httpx.Response(200, json=data, request=httpx.Request("POST", url))
    monkeypatch.setattr(byom.httpx, "post", post)
    result = byom.call_optional_llm("问题", "老师")
    assert result["used_llm"] and result["content"].startswith("回答")
    if secret:
        _check_redacted(secret, result, caplog.text)

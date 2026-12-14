"""第 2 轮止损只读复检剩余 P0/P1 闭环回归测试。"""

from pathlib import Path
from pydantic import SecretStr

from backend.app.models.schemas import (
    ByomSettingsUpdateRequest,
    PastExamQuestionItem,
    QuizOption,
)
from backend.app.services import byom_client, ingestion, mirror, past_exam_service


def test_byom_switching_provider_clears_previous_custom_base_url(tmp_path, monkeypatch):
    """切换模型供应商且未更换自定义地址时，自动清空旧主机，防止新密钥发往旧接收方。"""
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path / "data"))
    byom_client.update_settings(
        ByomSettingsUpdateRequest(
            provider="openai_compatible",
            base_url="https://proxy-a.example.com/v1",
            model="model-a",
            api_key=SecretStr("sk-secret-provider-a-123456"),
        )
    )
    switched = byom_client.update_settings(
        ByomSettingsUpdateRequest(
            provider="gemini",
            base_url="https://proxy-a.example.com/v1",
            model="gemini-2.5-flash",
            api_key=SecretStr("AIza-secret-provider-b-987654"),
        )
    )
    assert switched.provider == "gemini"
    assert switched.base_url == ""
    assert switched.has_api_key is True
    assert "987654" not in switched.api_key_hint or switched.api_key_hint.startswith("AIz...")


def test_mirror_redacts_colon_headers_and_legacy_quotes(conn):
    """历史已入库含 X-API-Key/Authorization 的证据，同步双存储镜像时仍自动脱敏。"""
    with conn:
        conn.execute("INSERT INTO courses(slug, name) VALUES('sec-demo', '安全演示')")
        conn.execute(
            """INSERT INTO evidence_items(course_slug, source_type, source_file, locator, quote)
               VALUES('sec-demo', 'asr', 'C:/demo/X-API-Key: topsecret123.txt', '00:10',
                      '期末重点 X-API-Key: super_secret_999 与 Authorization: Token abcdef888')"""
        )
    paths = mirror.sync_course_mirror(conn, "sec-demo")
    json_text = Path(paths["profile_json"]).read_text(encoding="utf-8")
    brief_text = Path(paths["course_brief"]).read_text(encoding="utf-8")
    for secret in ("super_secret_999", "abcdef888", "topsecret123"):
        assert secret not in json_text
        assert secret not in brief_text
    assert "[REDACTED]" in json_text
    assert "[REDACTED]" in brief_text
    assert "[REDACTED]" in ingestion.redact_credentials("access_token: mytok12345")


def test_past_exam_unanswered_multi_falls_back_to_self_review_short():
    """原卷无参考答案的多选题送入题库时回退为自评短答，避免客观判分永久判错。"""
    item = PastExamQuestionItem(
        id=1,
        paper_id=1,
        course_slug="probability-a",
        order_index=1,
        section_title="一、多项选择题",
        question_no="1",
        question_type="multi",
        stem="以下哪些属于连续型随机变量分布？",
        options=[QuizOption(key="A", text="正态分布"), QuizOption(key="B", text="指数分布")],
        answer_text="",
        analysis_text="",
        chapter_id=None,
        chapter_label="",
        figure_paths=[],
        figure_urls=[],
        source_page=1,
        sent_to_quiz_id=None,
    )
    card = past_exam_service._quiz_card(item)
    assert card.question_type == "short"

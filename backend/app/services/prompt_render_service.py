"""PromptEnvelope v1.0 契约校验与确定性 Markdown 渲染服务。"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import jsonschema
from jsonschema import Draft202012Validator, FormatChecker

from .. import config

_API_KEY_HINT = re.compile(
    r"(?:\b(?:sk-[A-Za-z0-9_-]{6,}|AIza[0-9A-Za-z_-]{16,})\b|"
    r"\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|cookie|authorization)\s*[:=]\s*\S+|"
    r"\bbearer\s+[A-Za-z0-9._-]{8,})",
    re.I,
)


class PromptContractError(ValueError):
    """PromptEnvelope 未通过 Schema 校验或包含敏感凭据字段。"""


def _prompt_schema_path() -> Path:
    """定位随包分发的提示词信封 Schema。"""
    return config.resolve_resource_path("contracts", "schemas", "prompt-envelope.schema.json")


def validate_prompt_envelope(envelope: dict[str, Any]) -> None:
    """按 prompt-envelope.schema.json 校验信封，并显式拒收任何 api_key/密钥泄露。"""
    if not isinstance(envelope, dict):
        raise PromptContractError("PromptEnvelope 必须是 JSON 对象")
    raw_dump = json.dumps(envelope, ensure_ascii=False)
    if '"api_key"' in raw_dump.lower() or _API_KEY_HINT.search(raw_dump):
        raise PromptContractError("PromptEnvelope 严禁包含 api_key 或任何密钥凭据")

    schema = json.loads(_prompt_schema_path().read_text(encoding="utf-8"))
    checker = FormatChecker()
    if "date-time" not in checker.checkers:
        @checker.checks("date-time")
        def _check_datetime(val: object) -> bool:
            if not isinstance(val, str):
                return True
            try:
                datetime.fromisoformat(val.replace("Z", "+00:00"))
                return True
            except ValueError:
                return False

    validator = Draft202012Validator(schema, format_checker=checker)
    try:
        validator.validate(envelope)
    except jsonschema.ValidationError as exc:
        raise PromptContractError(f"PromptEnvelope 契约校验失败：{exc.message}") from exc


def render_prompt_envelope_markdown(envelope: dict[str, Any]) -> str:
    """确定性渲染 PromptEnvelope v1.0 为 Markdown 文本（与契约黄金样本逐字节一致）。"""
    validate_prompt_envelope(envelope)

    task = envelope["task"]
    constraints = envelope["constraints"]
    fmt = task["output_contract"]

    fmt_line = f"- 输出格式：{fmt['format']}"
    if fmt.get("max_chars") is not None:
        fmt_line += f"（字数上限：{fmt['max_chars']}）"
    if fmt.get("json_schema_ref"):
        fmt_line += f"（Schema：{fmt['json_schema_ref']}）"

    lines = [
        f"# 任务指令（{task['kind']}）",
        "",
        task["instruction_markdown"],
        "",
        "## 硬性约束",
        f"- 输出语言：{constraints['language']}",
        f"- 必须引用来源定位：{'是' if constraints['cite_sources'] else '否'}",
        "- 严禁编造未给出依据的仿真模拟题：是",
        fmt_line,
        "",
        f"## 权威上下文参考（{len(envelope['context'])} 条）",
    ]
    for idx, item in enumerate(envelope["context"], start=1):
        meta = [f"来源可信度：{item['trust']}"]
        loc = item["locator"]
        if loc.get("page") is not None:
            meta.append(f"页码：p.{loc['page']}")
        if loc.get("timestamp_ms") is not None:
            meta.append(f"时间戳：{loc['timestamp_ms']}ms")
        if loc.get("anchor"):
            meta.append(f"定位：{loc['anchor']}")
        if item.get("truncated"):
            meta.append("已截断：是")
        lines.append(f"### [{idx}] {item['title']}（{'｜'.join(meta)}）")
        lines.append(item["content_markdown"])

    if envelope["assets"]:
        lines.append("")
        lines.append("## 附带图片与素材清单（请一并上传）")
        for asset in envelope["assets"]:
            lines.append(f"- {asset['rel_path']}（{asset['media_type']}）")

    return "\n".join(lines) + "\n"

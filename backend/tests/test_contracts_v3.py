"""契约真源锁定校验与标准样例往返测试。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import jsonschema
import pytest
from jsonschema import Draft202012Validator, FormatChecker

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_DIR = REPO_ROOT / "contracts"
SCHEMAS_DIR = CONTRACTS_DIR / "schemas"
VALID_DIR = CONTRACTS_DIR / "fixtures" / "valid"
INVALID_DIR = CONTRACTS_DIR / "fixtures" / "invalid"
PROMPT_GOLDEN = CONTRACTS_DIR / "fixtures" / "prompt-envelope" / "prompt_explain.expected.md"

SCHEMA_BY_PREFIX = {
    "manifest_": "course-inbox-manifest.schema.json",
    "assignment_": "assignment-packet.schema.json",
    "prompt_": "prompt-envelope.schema.json",
    "cli_": "cli-envelope.schema.json",
}


def _sha256_file(path: Path) -> str:
    """计算指定文件的十六进制 SHA-256 摘要。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _collect_managed_files(root: Path) -> dict[str, Path]:
    """收集 schemas 与 fixtures 目录下全部受管契约文件。"""
    files: dict[str, Path] = {}
    for subdir in ("schemas", "fixtures"):
        base = root / subdir
        if not base.exists():
            continue
        for item in sorted(base.rglob("*")):
            if item.is_file():
                files[item.relative_to(root).as_posix()] = item
    return files


def _resolve_schema_name(filename: str) -> str:
    """根据样例文件名前缀匹配所属契约 Schema。"""
    for prefix, schema_name in SCHEMA_BY_PREFIX.items():
        if filename.startswith(prefix):
            return schema_name
    raise AssertionError(f"无法识别样例所属 Schema：{filename}")


def _render_prompt_envelope_md(envelope: dict) -> str:
    """按契约规范确定性渲染 PromptEnvelope v1.0 Markdown 文本。"""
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


def test_contracts_pinned() -> None:
    """校验本仓 contracts/ 与 contracts.lock.json 及真源逐字节锁定一致。"""
    lock_path = CONTRACTS_DIR / "contracts.lock.json"
    assert lock_path.is_file(), f"缺少契约锁文件：{lock_path}"

    lock_payload = json.loads(lock_path.read_text(encoding="utf-8"))
    locked_files: dict[str, str] = lock_payload.get("files", {})
    assert len(locked_files) >= 20

    actual_files = _collect_managed_files(CONTRACTS_DIR)
    assert set(actual_files.keys()) == set(locked_files.keys()), "契约文件集合与锁清单不一致"

    for rel, expected_sha in locked_files.items():
        actual_sha = _sha256_file(actual_files[rel])
        assert actual_sha == expected_sha, f"契约文件被篡改或漂移：{rel}"

    upstream = Path(os.environ.get("COURSEKIT_CONTRACTS_ROOT") or REPO_ROOT.parent / "coursekit-contracts")
    if (upstream / "schemas").is_dir():
        upstream_files = _collect_managed_files(upstream)
        assert set(upstream_files.keys()) == set(locked_files.keys()), "与上游契约真源集合不一致"
        for rel, upstream_path in upstream_files.items():
            assert _sha256_file(upstream_path) == locked_files[rel], f"与上游真源内容漂移：{rel}"
    elif os.environ.get("COURSEHUB_REQUIRE_UPSTREAM_CONTRACTS") == "1":
        pytest.fail("已要求对账，但上游契约不存在。请设置 COURSEKIT_CONTRACTS_ROOT。")


def test_fixtures_roundtrip() -> None:
    """校验全部 Schema 合法性、正反例 fixture 校验、JSON 往返及黄金渲染一致性。"""
    schema_paths = sorted(SCHEMAS_DIR.glob("*.schema.json"))
    assert len(schema_paths) == 4
    for schema_path in schema_paths:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)

    valid_files = sorted(VALID_DIR.glob("*.json"))
    assert valid_files
    for fixture_path in valid_files:
        schema = json.loads((SCHEMAS_DIR / _resolve_schema_name(fixture_path.name)).read_text(encoding="utf-8"))
        raw_text = fixture_path.read_text(encoding="utf-8")
        instance = json.loads(raw_text)
        validator = Draft202012Validator(schema, format_checker=FormatChecker())
        validator.validate(instance)

        # JSON 往返序列化后仍完全通过对应契约 Schema。
        roundtripped = json.loads(json.dumps(instance, ensure_ascii=False))
        assert roundtripped == instance
        validator.validate(roundtripped)

    invalid_files = sorted(INVALID_DIR.glob("*.json"))
    assert invalid_files
    for fixture_path in invalid_files:
        schema = json.loads((SCHEMAS_DIR / _resolve_schema_name(fixture_path.name)).read_text(encoding="utf-8"))
        instance = json.loads(fixture_path.read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema, format_checker=FormatChecker())
        with pytest.raises(jsonschema.ValidationError):
            validator.validate(instance)

    assert PROMPT_GOLDEN.is_file(), f"缺少黄金渲染文件：{PROMPT_GOLDEN}"
    prompt_instance = json.loads((VALID_DIR / "prompt_explain.json").read_text(encoding="utf-8"))
    assert _render_prompt_envelope_md(prompt_instance).encode("utf-8") == PROMPT_GOLDEN.read_bytes()

"""CourseHub 统一命令行入口，严格遵守 CLIEnvelope v1.0 与 0~9 退出码契约。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

from doc_composer import DependencyMissingError as ComposerDependencyMissingError
from doc_composer.models import PRESET_FORMATS

from . import config
from .database import get_connection, init_db
from .search import kb_index
from .services import (
    assignment_packet_service,
    capabilities_service,
    composer_service,
    inbox_service,
    prompt_render_service,
)

EXIT_CODES = {
    "OK": 0,
    "INTERNAL": 1,
    "USAGE": 2,
    "AUTH_CHALLENGE": 3,
    "ANTI_SPIDER": 4,
    "BUSY": 5,
    "CONTRACT_INVALID": 6,
    "PACKET_NOT_READY": 7,
    "DEPENDENCY_MISSING": 8,
    "PARTIAL": 9,
}


def _configure_stdio() -> None:
    """确保 Windows 下 stdout/stderr 均使用无 BOM 的 UTF-8 与 LF 换行输出。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")


def build_envelope(
    *,
    status: str,
    exit_code: int,
    data: dict[str, Any] | None = None,
    error_type: str | None = None,
    message: str = "",
    remediation: str = "",
) -> dict[str, Any]:
    """构造符合 cli-envelope.schema.json 的标准响应信封。"""
    error = None
    if status != "ok":
        error = {
            "type": error_type or "INTERNAL",
            "message": message or "执行失败",
            "remediation": remediation or "请检查参数或运行日志后重试",
        }
    return {
        "schema": "coursekit/cli-envelope",
        "schema_version": "1.0",
        "status": status,
        "exit_code": exit_code,
        "data": data,
        "error": error,
    }


def _emit(envelope: dict[str, Any], as_json: bool, *, raw_text: str | None = None) -> int:
    """按 --json 或人类可读模式输出并返回退出码。"""
    if as_json:
        sys.stdout.write(json.dumps(envelope, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    else:
        if envelope["status"] == "ok":
            if raw_text is not None:
                sys.stdout.write(raw_text)
                sys.stdout.flush()
            else:
                print(json.dumps(envelope["data"], ensure_ascii=False, indent=2))
        else:
            err = envelope["error"] or {}
            print(f"[{err.get('type', 'ERROR')}] {err.get('message', '')}", file=sys.stderr)
            if err.get("remediation"):
                print(f"建议：{err['remediation']}", file=sys.stderr)
    return int(envelope["exit_code"])


class _EnvelopeArgumentParser(argparse.ArgumentParser):
    """在检测到 --json 参数时把 CLI 参数校验错误包装为 exit_code=2 信封。"""

    def __init__(self, *args: Any, json_mode: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._json_mode = json_mode

    def error(self, message: str) -> None:  # noqa: D401
        if self._json_mode or "--json" in sys.argv[1:]:
            code = _emit(
                build_envelope(
                    status="error",
                    exit_code=EXIT_CODES["USAGE"],
                    data=None,
                    error_type="USAGE",
                    message=message,
                    remediation="请运行 coursehub --help 查看合法命令与参数格式",
                ),
                as_json=True,
            )
            raise SystemExit(code)
        super().error(message)


def _cmd_reindex(args: argparse.Namespace) -> dict[str, Any]:
    """从 kb_documents 全量重建 global_kb_fts 索引。"""
    with closing(get_connection(init_db())) as conn, conn:
        result = kb_index.reindex_all(conn, course_slug=args.course)
    return build_envelope(status="ok", exit_code=EXIT_CODES["OK"], data=result)


def _cmd_import_manifest(args: argparse.Namespace) -> dict[str, Any]:
    """导入 CourseInboxManifest v1.0 目录包，并在部分失败时返回 partial (9)。"""
    bundle_dir = Path(args.bundle_dir)
    with closing(get_connection(init_db())) as conn, conn:
        result = inbox_service.import_manifest_bundle(
            conn,
            bundle_dir,
            course_slug_override=args.course,
            require_7z=args.require_7z,
        )
    if result.get("errors"):
        return build_envelope(
            status="partial",
            exit_code=EXIT_CODES["PARTIAL"],
            data=result,
            error_type="PARTIAL",
            message=f"部分条目处理失败（共 {len(result['errors'])} 项），其余已完成落盘",
            remediation="请检查 data.errors 中列出的条目详情并清理异常归档后重跑导入",
        )
    return build_envelope(status="ok", exit_code=EXIT_CODES["OK"], data=result)


def _cmd_search(args: argparse.Namespace) -> dict[str, Any]:
    """在 global_kb_fts 中检索课程资料（支持二元中文分词）。"""
    with closing(get_connection(init_db())) as conn:
        hits = capabilities_service.search_global_kb(
            conn,
            args.query,
            course_slug=args.course,
            kind=args.kind,
            include_archived=bool(args.include_archived),
            limit=args.limit,
        )
    return build_envelope(
        status="ok",
        exit_code=EXIT_CODES["OK"],
        data={
            "query": args.query,
            "course_slug": args.course,
            "kind": args.kind,
            "total": len(hits),
            "hits": hits,
        },
    )


def _parse_compose_plan(plan_arg: str) -> tuple[list[dict[str, Any]], str]:
    """解析 --plan 参数：支持 JSON 文件路径、内联 JSON 数组/对象或逗号分隔 doc_id。"""
    raw = (plan_arg or "").strip()
    if not raw:
        raise ValueError("--plan 不能为空")
    title_override = ""
    candidate_path = Path(raw)
    if candidate_path.is_file():
        payload = json.loads(candidate_path.read_text(encoding="utf-8"))
    elif raw.startswith(("[", "{")):
        payload = json.loads(raw)
    else:
        doc_ids = [part.strip() for part in raw.split(",") if part.strip()]
        if not doc_ids:
            raise ValueError("未能从 --plan 解析到任何 doc_id")
        return [{"type": "kb_doc", "doc_id": did} for did in doc_ids], ""

    if isinstance(payload, dict):
        title_override = str(payload.get("title") or "")
        items = payload.get("items")
        if not isinstance(items, list):
            raise ValueError("汇编计划 JSON 对象必须包含 items 列表")
        return items, title_override
    if isinstance(payload, list):
        return payload, title_override
    raise ValueError("汇编计划 JSON 必须是数组或含 items 的对象")


def _assert_not_readonly_out(raw_path: str | Path) -> Path:
    """拦截指向只读外部数据源目录（课堂回放 / 学习通题库）的任何 CLI 输出写入。"""
    resolved = config._resolve_normalized(Path(raw_path))
    if any(resolved.is_relative_to(config._resolve_normalized(root)) for root in config.READONLY_ROOTS):
        raise PermissionError("禁止将导出或输出文件写入只读外部源目录")
    return Path(raw_path)


def _cmd_compose(args: argparse.Namespace) -> dict[str, Any]:
    """执行 doc_composer 双轨汇编导出。"""
    if args.format is None and args.preset is None:
        raise ValueError("未指定 --preset 时，必须提供 --format")
    out_path = _assert_not_readonly_out(args.out)
    items_spec, plan_title = _parse_compose_plan(args.plan)
    with closing(get_connection(init_db())) as conn:
        result = composer_service.compose_course_materials(
            conn,
            args.course,
            items_spec=items_spec,
            output_format=args.format,
            preset=args.preset,
            title=args.title or plan_title,
            strict=bool(args.strict),
            out_path=out_path,
        )
    return build_envelope(status="ok", exit_code=EXIT_CODES["OK"], data=result)


def _cmd_export_assignment(args: argparse.Namespace) -> dict[str, Any]:
    """导出严格通过 AssignmentPacket v1.0 校验的目录包。"""
    out_dir = _assert_not_readonly_out(args.out)
    solved_path = Path(args.solved_from) if args.solved_from else None
    with closing(get_connection(init_db())) as conn:
        result = assignment_packet_service.export_assignment_packet(
            conn,
            args.course,
            source=args.source,
            item_id=args.id,
            out_dir=out_dir,
            solved_from=solved_path,
            human_confirmed=bool(args.human_confirmed),
            include_existing_answers=bool(args.include_existing_answers),
            paper=args.paper,
            create_zip=False,
        )
    return build_envelope(
        status="ok",
        exit_code=EXIT_CODES["OK"],
        data={k: v for k, v in result.items() if k != "packet"},
    )


def _cmd_prompt_render(args: argparse.Namespace) -> tuple[dict[str, Any], str]:
    """确定性渲染 PromptEnvelope v1.0 为 Markdown 文本。"""
    env_path = Path(args.envelope)
    if not env_path.is_file():
        raise FileNotFoundError(f"PromptEnvelope 文件不存在：{env_path}")
    payload = json.loads(env_path.read_text(encoding="utf-8"))
    rendered = prompt_render_service.render_prompt_envelope_markdown(payload)
    out_path_str = ""
    if args.out:
        out_path = _assert_not_readonly_out(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(rendered.encode("utf-8"))
        out_path_str = str(out_path)
    envelope = build_envelope(
        status="ok",
        exit_code=EXIT_CODES["OK"],
        data={
            "envelope_id": payload.get("envelope_id", ""),
            "out_path": out_path_str,
            "byte_length": len(rendered.encode("utf-8")),
            "rendered_markdown": rendered,
        },
    )
    return envelope, rendered


def _cmd_solve_sheet(args: argparse.Namespace) -> dict[str, Any]:
    """从数据库或本地包出稿。只有 CLI 文件参数可以读取本机解答。"""
    if args.packet_dir and (args.source or args.id):
        raise ValueError("--packet-dir 与 --source/--id 不能同时使用")
    if args.course and (not args.source or not args.id):
        raise ValueError("库内取题需要 --course、--source 和 --id")
    directory = Path(args.packet_dir) if args.packet_dir else None
    out = _assert_not_readonly_out(args.out_dir)
    target = _assert_not_readonly_out(args.packet_out or directory or out / "packet")
    payload = Path(args.solutions_from).read_text(encoding="utf-8-sig") if args.solutions_from else None
    with (closing(get_connection(init_db())) if args.course else nullcontext()) as conn:
        result = composer_service.solve_sheet(
            conn=conn, slug=args.course, source=args.source, item_id=args.id, packet_dir=directory,
            out_dir=out, packet_out=target, mode=args.mode, items_spec=args.items, chapter=args.chapter,
            solutions_payload=payload, human_confirmed=args.human_confirmed, paper=args.paper,
            with_submit_pack=args.with_submit_pack, strict=args.strict,
        )
    return build_envelope(status="ok", exit_code=0, data=result)


def _cmd_doctor(_args: argparse.Namespace) -> dict[str, Any]:
    """输出本机可选工具能力体检报告（不含任何隐私路径或凭据）。"""
    report = capabilities_service.inspect_capabilities()
    return build_envelope(status="ok", exit_code=EXIT_CODES["OK"], data=report)


def build_parser(*, json_mode: bool = False) -> _EnvelopeArgumentParser:
    """构建 coursehub 命令行参数解析器。"""
    parser = _EnvelopeArgumentParser(
        prog="coursehub",
        description="CourseHub 本地课程知识库与收件箱 CLI",
        json_mode=json_mode,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    reindex_p = sub.add_parser("reindex", help="从 kb_documents 全量重建 global_kb_fts 索引")
    reindex_p.add_argument("--course", default=None, help="仅重建指定课程 slug 的索引")
    reindex_p.add_argument("--json", action="store_true", help="输出 CLIEnvelope v1.0 JSON")
    reindex_p.set_defaults(handler=_cmd_reindex)

    import_p = sub.add_parser("import-manifest", help="导入 CourseInboxManifest v1.0 目录包")
    import_p.add_argument("bundle_dir", help="包含 manifest.json 与 blobs/ 的目录路径")
    import_p.add_argument("--course", default=None, help="显式指定映射的目标课程 slug")
    import_p.add_argument("--require-7z", action="store_true", help="遇到归档文件但缺失 7-Zip 时按错误退出(8)")
    import_p.add_argument("--json", action="store_true", help="输出 CLIEnvelope v1.0 JSON")
    import_p.set_defaults(handler=_cmd_import_manifest)

    search_p = sub.add_parser("search", help="跨课程检索 global_kb_fts 知识库")
    search_p.add_argument("query", help="检索关键词（支持中文二元词与英文短语）")
    search_p.add_argument("--course", default=None, help="限定课程 slug")
    search_p.add_argument("--kind", default=None, help="限定文档类别（如 textbook_page / inbox_material）")
    search_p.add_argument("--include-archived", action="store_true", help="是否包含已归档课程")
    search_p.add_argument("--limit", type=int, default=20, help="最多返回条数（1~100）")
    search_p.add_argument("--json", action="store_true", help="输出 CLIEnvelope v1.0 JSON")
    search_p.set_defaults(handler=_cmd_search)

    compose_p = sub.add_parser("compose", help="执行 doc_composer 双轨汇编导出")
    compose_p.add_argument("--course", required=True, help="所属课程 slug")
    compose_p.add_argument("--plan", required=True, help="JSON 文件路径、JSON 字符串或逗号分隔 doc_id")
    compose_p.add_argument(
        "--format",
        choices=["md", "html", "docx", "pdf", "merge_pdf"],
        help="输出格式，使用 --preset 时可省略",
    )
    compose_p.add_argument("--preset", choices=PRESET_FORMATS, default=None, help="题库、手机通读或分章批注预设")
    compose_p.add_argument("--out", required=True, help="输出文件路径")
    compose_p.add_argument("--title", default="", help="自定义汇编标题")
    compose_p.add_argument("--strict", action="store_true", help="缺少 pandoc/typst/soffice 时直接报错退码 8")
    compose_p.add_argument("--json", action="store_true", help="输出 CLIEnvelope v1.0 JSON")
    compose_p.set_defaults(handler=_cmd_compose)

    export_p = sub.add_parser("export-assignment", help="导出符合 AssignmentPacket v1.0 的作业包")
    export_p.add_argument("--course", required=True, help="所属课程 slug")
    export_p.add_argument("--source", required=True, choices=["homework_set", "inbox_item"], help="作业来源表")
    export_p.add_argument("--id", required=True, help="homework_set ID 或 inbox_item item_id")
    export_p.add_argument("--out", required=True, help="输出目录路径（将写入 packet.json 与 assets/）")
    export_p.add_argument("--solved-from", default=None, help="已解答 Markdown 或 JSON 文件路径")
    export_p.add_argument("--human-confirmed", action="store_true", help="显式确认已人工核对答案")
    export_p.add_argument("--include-existing-answers", action="store_true", help="自动带入题库中已录入的参考答案")
    export_p.add_argument("--paper", default="A4", choices=["A4", "B5", "Letter"], help="默认纸张规格")
    export_p.add_argument("--json", action="store_true", help="输出 CLIEnvelope v1.0 JSON")
    export_p.set_defaults(handler=_cmd_export_assignment)

    sheet = sub.add_parser("solve-sheet", help="按范围提取题单或排印 Word 与 PDF", json_mode=json_mode)
    origin = sheet.add_mutually_exclusive_group(required=True)
    origin.add_argument("--course", help="库内课程 slug")
    origin.add_argument("--packet-dir", help="已有 AssignmentPacket 目录")
    sheet.add_argument("--source", choices=["homework_set", "inbox_item"])
    sheet.add_argument("--id", help="库内作业标识")
    sheet.add_argument("--mode", choices=["extract-only", "solve-sheet"], default="solve-sheet")
    scope = sheet.add_mutually_exclusive_group()
    scope.add_argument("--items", help="精确题号或 1-based 序号范围，如 1,3,5-8")
    scope.add_argument("--chapter", help="章节名或关键词")
    sheet.add_argument("--solutions-from", help="结构化 JSON 或分区 Markdown 解答文件")
    sheet.add_argument("--out-dir", required=True, help="本次成品目录")
    sheet.add_argument("--packet-out", help="输出题包目录，已有包默认原地更新")
    sheet.add_argument("--paper", choices=["A4", "B5", "Letter"], help="默认沿用题包纸张")
    sheet.add_argument("--with-submit-pack", action="store_true", help="生成提交图片、文本与交付清单")
    sheet.add_argument("--strict", action="store_true", help="缺少 Typst 时返回 8")
    sheet.add_argument("--human-confirmed", action="store_true", help="确认已逐题核对选中范围")
    sheet.add_argument("--json", action="store_true")
    sheet.set_defaults(handler=_cmd_solve_sheet)

    prompt_p = sub.add_parser("prompt-render", help="校验并确定性渲染 PromptEnvelope v1.0 为 Markdown")
    prompt_p.add_argument("--envelope", required=True, help="PromptEnvelope JSON 文件路径")
    prompt_p.add_argument("--out", default=None, help="可选：将渲染结果写入目标 Markdown 文件")
    prompt_p.add_argument("--json", action="store_true", help="输出 CLIEnvelope v1.0 JSON")
    prompt_p.set_defaults(handler=_cmd_prompt_render)

    doctor_p = sub.add_parser("doctor", help="输出本地外部工具能力体检报告")
    doctor_p.add_argument("--json", action="store_true", help="输出 CLIEnvelope v1.0 JSON")
    doctor_p.set_defaults(handler=_cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口，捕获所有异常并映射至 0~9 标准退出码。"""
    _configure_stdio()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in raw_argv
    parser = build_parser(json_mode=as_json)
    raw_text: str | None = None
    try:
        args = parser.parse_args(raw_argv)
        as_json = bool(getattr(args, "json", as_json))
        result = args.handler(args)
        if isinstance(result, tuple):
            envelope, raw_text = result
        else:
            envelope = result
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_CODES["USAGE"]
    except (
        inbox_service.ContractValidationError,
        assignment_packet_service.PacketContractError,
        prompt_render_service.PromptContractError,
        json.JSONDecodeError,
    ) as exc:
        envelope = build_envelope(
            status="error",
            exit_code=EXIT_CODES["CONTRACT_INVALID"],
            error_type="CONTRACT_INVALID",
            message=str(exc),
            remediation="请依据 contracts/schemas/*.schema.json 修正输入载荷",
        )
    except assignment_packet_service.PacketNotReadyError as exc:
        envelope = build_envelope(
            status="error",
            exit_code=EXIT_CODES["PACKET_NOT_READY"],
            error_type="PACKET_NOT_READY",
            message=str(exc),
            remediation="请先补全所选题目的解答，核对后再使用 --human-confirmed",
        )
    except (inbox_service.DependencyMissingError, ComposerDependencyMissingError) as exc:
        envelope = build_envelope(
            status="error",
            exit_code=EXIT_CODES["DEPENDENCY_MISSING"],
            error_type="DEPENDENCY_MISSING",
            message=str(exc),
            remediation="请运行 coursehub doctor 检查缺失工具，或去掉 --strict 允许自动降级导出",
        )
    except sqlite3.OperationalError as exc:
        err_type = "BUSY" if "locked" in str(exc).lower() or "busy" in str(exc).lower() else "INTERNAL"
        envelope = build_envelope(
            status="error",
            exit_code=EXIT_CODES[err_type],
            error_type=err_type,
            message=str(exc),
            remediation="请关闭占用数据库的其他进程后重试",
        )
    except (FileNotFoundError, PermissionError, KeyError, ValueError) as exc:
        envelope = build_envelope(
            status="error",
            exit_code=EXIT_CODES["USAGE"],
            error_type="USAGE",
            message=str(exc),
            remediation="请核对传入路径、课程标识与参数格式后重试",
        )
    except Exception as exc:  # noqa: BLE001
        envelope = build_envelope(
            status="error",
            exit_code=EXIT_CODES["INTERNAL"],
            error_type="INTERNAL",
            message=str(exc) or exc.__class__.__name__,
            remediation="请检查 stderr 堆栈与数据目录状态",
        )
    return _emit(envelope, as_json, raw_text=raw_text)


if __name__ == "__main__":
    raise SystemExit(main())

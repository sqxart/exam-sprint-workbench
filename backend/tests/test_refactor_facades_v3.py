"""锁定拆包后的兼容导出、离线适配链路与中文索引行为。"""

import ast
import sqlite3
import subprocess
from pathlib import Path

import pytest

from backend.app.models import (
    bili_schemas, course_schemas, quiz_homework_schemas, schemas, textbook_exam_schemas,
)
from backend.app.search import tokens
from backend.app.services import bili_service, bili_verify, past_exam_service, textbook_service
from backend.app.services.bili import client as bili_client
from backend.app.services.bili import matcher, ranking, segments
from backend.app.services.mirror import load_course_profile
from backend.app.services.past_exam import extract, imaging, store, typst_export
from backend.app.services.seed_courses import seed_real_courses
from backend.app.services.textbook import clues, converters, ingest

_APP = Path(__file__).resolve().parents[1] / "app"
_FACADES = [
    (schemas, (course_schemas, bili_schemas, quiz_homework_schemas, textbook_exam_schemas)),
    (bili_service, (bili_client, ranking, matcher, segments)),
    (past_exam_service, (store, imaging, extract, typst_export)),
    (textbook_service, (clues, converters, ingest)),
]


@pytest.mark.parametrize(("facade", "definitions"), _FACADES)
def test_facade_reexports_definitions(facade, definitions):
    """旧入口导出领域内定义的同一个类、函数、类型别名或常量。"""
    for module in definitions:
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [node.name]
            elif isinstance(node, ast.Assign):
                names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names = [node.target.id]
            else:
                continue
            for name in names:
                assert getattr(facade, name) is getattr(module, name), f"{facade.__name__}.{name}"
                if facade is schemas:
                    assert name in schemas.__all__


def test_cross_module_facade_exports():
    """深验和教材分词旧名也保留真实定义对象。"""
    assert bili_service.deep_verify_video is bili_verify.deep_verify_video
    assert textbook_service._token_runs is ingest._token_runs is tokens.token_runs is tokens._token_runs
    assert textbook_service._index_tokens is ingest._index_tokens is tokens.index_tokens is tokens._index_tokens


def test_split_modules_stay_within_line_limits():
    """兼容入口小于 120 行，拆分后的领域模块和包入口最多 550 行。"""
    facades = {Path(module.__file__).resolve() for module, _ in _FACADES}
    folders = ("models", "services/bili", "services/past_exam", "services/textbook", "search")
    files = facades | {path for folder in folders for path in (_APP / folder).glob("*.py")}
    for path in sorted(files):
        lines = len(path.read_text(encoding="utf-8").splitlines())
        maximum = 119 if path in facades else 550
        assert lines <= maximum, f"{path.relative_to(_APP)} 有 {lines} 行，上限 {maximum} 行"


def test_search_and_mapping_use_client_stubs_without_cli(conn, tmp_path, monkeypatch):
    """离线提供器贯穿候选检索和映射入库，真实 CLI 和子进程调用均为零。"""
    seed_real_courses(conn, tmp_path / "无资料")
    profile = load_course_profile(conn, "probability-a")
    bvid = "BV1Q126Y4Eb8"
    candidate = schemas.BiliSearchCandidate(bvid=bvid, title="概率论随机变量")
    process_calls, cli_calls, search_calls, detail_calls = [], [], [], []

    def count_process(*args, **kwargs):
        """记录意外的子进程调用并阻止实际启动。"""
        process_calls.append((args, kwargs))
        pytest.fail("离线链路调用了 subprocess.run")

    def count_cli(*args, **kwargs):
        """记录意外的 B 站命令调用并阻止访问外部服务。"""
        cli_calls.append((args, kwargs))
        pytest.fail("离线链路调用了 bili CLI")

    def search(query, max_results):
        """返回一条可映射的课程视频。"""
        search_calls.append(query)
        return [candidate]

    def fetch(requested_bvid):
        """提供可归入校内章节的分集信息。"""
        detail_calls.append(requested_bvid)
        return {"bvid": bvid, "title": candidate.title, "parts": [
            {"page": 1, "part": "随机变量", "duration": 60},
        ]}

    monkeypatch.setattr(subprocess, "run", count_process)
    monkeypatch.setattr(bili_client, "_cli", count_cli)
    monkeypatch.setattr(bili_client, "run_bili_search", search)
    monkeypatch.setattr(bili_client, "fetch_bili_video_detail_and_parts", fetch)

    found = bili_service.search_and_rank_candidates(conn, profile, "sprint", max_results=1)
    assert [item.bvid for item in found] == [bvid]
    mapped = bili_service.map_and_save_video(conn, profile.slug, found[0].bvid)
    assert mapped.parts[0].part_verdict == "must_watch"
    assert load_course_profile(conn, profile.slug).bili_videos == [mapped]
    assert search_calls == [bili_service.build_bili_search_queries(profile, "sprint")[0]]
    assert detail_calls == [bvid]
    assert len(process_calls) == 0
    assert len(cli_calls) == 0


def test_shared_tokens_match_chinese_bigrams_with_unicode61(conn):
    """连续中文内的二字词可以查询，英文数字词及独立汉字仍可索引。"""
    source = "函数极限与方差，FFT2 和 A1"
    assert tokens.token_runs(source) == ["函数极限与方差", "fft2", "和", "a1"]
    assert tokens.index_tokens(source) == "函数 数极 极限 限与 与方 方差 函数极限与方差 fft2 和 a1"
    assert tokens.index_tokens("极限 方差") == "极限 极限 方差 方差"
    conn.execute("CREATE VIRTUAL TABLE temp.token_gate USING fts5(body, tokenize='unicode61')")
    conn.execute("INSERT INTO token_gate(body) VALUES (?)", (tokens.index_tokens(source),))
    for query in ("极限", "方差", "fft2", "和", "a1"):
        assert conn.execute("SELECT rowid FROM token_gate WHERE token_gate MATCH ?", (query,)).fetchone()[0] == 1

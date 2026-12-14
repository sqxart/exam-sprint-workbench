"""B-2 阶段 Batch 2 回归测试：三源命中、定时模考、A4浓缩纸、安全 soffice、5格式阅览室与 PromptEnvelope。"""

from __future__ import annotations

import hashlib
import json
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import jsonschema
import pymupdf
import pytest
from docx import Document
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from backend.app import config
from backend.app.database import get_connection
from backend.app.main import create_app
from backend.app.services import soffice_preview
from backend.app.search import kb_index


def test_triple_hit_cross_source_dedup_and_unmerge(tmp_path, monkeypatch):
    """验证同类重复不标三源命中、跨>=2类真实题源标S级且人工解除后rebuild不反弹。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))

    with TestClient(create_app()) as client:
        assert client.post("/api/courses", json={"slug": "prob-test", "name": "概率测试"}).status_code == 201

        with closing(get_connection()) as conn, conn:
            # 两道同源 homework 相似题：同类重复不得触发 S 级
            conn.execute(
                """INSERT INTO quiz_questions(
                       course_slug, question_type, stem, answer_json, source_origin, is_teacher_priority
                   ) VALUES ('prob-test', 'single', '1. 设随机变量X服从正态分布N(0,1)，求EX方差是多少？', '"0"', 'homework', 0)"""
            )
            conn.execute(
                """INSERT INTO quiz_questions(
                       course_slug, question_type, stem, answer_json, source_origin, is_teacher_priority
                   ) VALUES ('prob-test', 'single', '2. 设随机变量X服从正态分布N(0,1)，求EX方差是多少？', '"0"', 'homework', 0)"""
            )
            # 跨三类真实来源：past_exam + teacher_must(is_teacher_priority=1) + chaoxing
            q_past = conn.execute(
                """INSERT INTO quiz_questions(
                       course_slug, question_type, stem, answer_json, source_origin, is_teacher_priority
                   ) VALUES ('prob-test', 'calc', '已知二维随机变量(X,Y)的联合概率密度，求边缘密度函数及独立性判定。', '"独立"', 'past_exam', 0)"""
            ).lastrowid
            q_teacher = conn.execute(
                """INSERT INTO quiz_questions(
                       course_slug, question_type, stem, answer_json, source_origin, is_teacher_priority
                   ) VALUES ('prob-test', 'calc', '已知二维随机变量(X,Y)的联合概率密度，求边缘密度函数与独立性判定', '"独立"', 'custom', 1)"""
            ).lastrowid
            q_cx = conn.execute(
                """INSERT INTO quiz_questions(
                       course_slug, question_type, stem, answer_json, source_origin, is_teacher_priority
                   ) VALUES ('prob-test', 'calc', '已知二维随机变量(X,Y)联合概率密度，求边缘密度函数及独立性', '"独立"', 'chaoxing', 0)"""
            ).lastrowid
            for qid in (q_past, q_teacher, q_cx):
                conn.execute(
                    "INSERT INTO fsrs_states(question_id, due_at) VALUES (?, '2026-12-01T00:00:00+00:00')",
                    (qid,),
                )

        res = client.post("/api/courses/prob-test/triple-hit/rebuild")
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["cluster_count"] == 1
        cluster = data["clusters"][0]
        assert cluster["tier"] == "S"
        assert cluster["source_count"] == 3
        assert set(cluster["source_kinds"]) == {"past_exam", "teacher_must", "chaoxing"}
        assert len(cluster["members"]) == 3

        # 逐个解除两个成员后，剩余来源数不足 2，簇自动撤下
        u1 = client.post(
            f"/api/courses/prob-test/triple-hit/clusters/{cluster['id']}/unmerge",
            json={"question_id": q_cx},
        )
        assert u1.status_code == 200
        assert u1.json()["dismissed"] is False
        assert u1.json()["remaining_source_count"] == 2

        u2 = client.post(
            f"/api/courses/prob-test/triple-hit/clusters/{cluster['id']}/unmerge",
            json={"question_id": q_teacher},
        )
        assert u2.status_code == 200
        assert u2.json()["dismissed"] is True

        # 再次 rebuild 不应把已被人工拆开的题重新合并
        res_after = client.post("/api/courses/prob-test/triple-hit/rebuild").json()
        assert res_after["cluster_count"] == 0


def test_mock_exam_and_a4_cheatsheet(tmp_path, monkeypatch):
    """验证真题定时模考抽卷、客观自评判分、错题入 FSRS 与双栏 A4 浓缩纸。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))

    with TestClient(create_app()) as client:
        assert client.post("/api/courses", json={"slug": "mock-math", "name": "高数冲刺"}).status_code == 201
        client.post(
            "/api/courses/mock-math/offline-patch",
            json={
                "chapters": [
                    {
                        "chapter_code": "Ch1",
                        "title": "极限与连续",
                        "syllabus_status": "core",
                        "key_points": ["洛必达法则适用条件", "等价无穷小替换"],
                        "deep_derivations": ["lim (sin x)/x = 1"],
                    }
                ]
            },
        )
        q1 = client.post(
            "/api/courses/mock-math/quiz/questions",
            json={
                "question_type": "single",
                "stem": "当x趋近于0时，sin(x)/x的极限是？",
                "options": ["0", "1", "无穷大", "不存在"],
                "answer": "B",
                "is_teacher_priority": True,
            },
        ).json()
        q2 = client.post(
            "/api/courses/mock-math/quiz/questions",
            json={
                "question_type": "calc",
                "stem": "利用洛必达法则求极限并说明条件。",
                "answer": "需满足0/0型且导数比极限存在",
                "source_origin": "ppt_example",
            },
        ).json()

        created = client.post(
            "/api/courses/mock-math/mock-exams",
            json={"question_count": 5, "duration_minutes": 45},
        )
        assert created.status_code == 201, created.text
        session = created.json()
        assert session["status"] == "in_progress"
        # 交卷前不暴露标准答案
        assert all(q["answer"] == "" for q in session["questions"])

        # q1 答错，q2 自评 1 分（需复习）
        submitted = client.post(
            f"/api/courses/mock-math/mock-exams/{session['id']}/submit",
            json={
                "answers": {str(q1["id"]): "A"},
                "self_scores": {str(q2["id"]): 1},
                "enqueue_wrong_to_fsrs": True,
            },
        )
        assert submitted.status_code == 200, submitted.text
        sub_data = submitted.json()
        assert sub_data["status"] == "submitted"
        assert sub_data["objective_score"] == 0.0
        assert set(sub_data["wrong_question_ids"]) == {q1["id"], q2["id"]}

        # 验证错题已入 FSRS 错题本
        wrong_list = client.get("/api/courses/mock-math/quiz/questions", params={"mode": "wrongbook"}).json()
        assert {item["id"] for item in wrong_list} == {q1["id"], q2["id"]}

        # 导出双栏 A4 浓缩纸
        sheet = client.post(
            "/api/courses/mock-math/exports/cheatsheet",
            json={
                "mode": "sprint",
                "format": "html",
                "columns": 2,
                "include_triple_hit": True,
                "include_formulas": True,
                "include_wrongbook": True,
            },
        )
        assert sheet.status_code == 200
        html_body = sheet.json()["content"]
        assert "sheet-columns-2" in html_body
        assert "核心公式与术语速览" in html_body
        assert "洛必达法则适用条件" in html_body


def test_soffice_lock_timeout_taskkill_rebuild_and_fallback(tmp_path, monkeypatch):
    """验证 soffice 跨进程锁、超时 taskkill /PID /T /F、连续2次超时重建 profile 与 markitdown 降级。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))

    docx_path = tmp_path / "课程 重点 测试文档.docx"
    doc = Document()
    doc.add_heading("第一章 随机事件", level=1)
    doc.add_paragraph("条件概率公式 P(A|B) = P(AB)/P(B)")
    doc.save(str(docx_path))

    profile_dir = data_dir / ".lo_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    sentinel = profile_dir / "stale_marker.txt"
    sentinel.write_text("stale", encoding="utf-8")

    class _FakeTimeoutProc:
        pid = 42424

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd=["soffice"], timeout=timeout)

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return None

    taskkill_calls: list[list[str]] = []
    popen_cmds: list[list[str]] = []

    def fake_popen(cmd, **kwargs):
        popen_cmds.append(list(cmd))
        return _FakeTimeoutProc()

    def fake_run(cmd, **kwargs):
        taskkill_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch.object(soffice_preview.subprocess, "Popen", side_effect=fake_popen), patch.object(
        soffice_preview.subprocess, "run", side_effect=fake_run
    ), patch.object(soffice_preview.sys, "platform", "win32"):
        r1 = soffice_preview.convert_office_to_pdf_or_fallback(
            docx_path, sha256="a" * 64, warmup_timeout=1.0, normal_timeout=1.0, soffice_bin="fake_soffice.exe"
        )
        assert r1["mode"] == "simplified_markdown"
        assert r1["is_simplified"] is True
        assert "简化预览" in r1["notice"]
        assert "条件概率公式" in r1["markdown"]
        assert (data_dir / ".locks" / "soffice.lock").is_file()
        # 验证输入被复制到去中文空格的 <sha256>.docx，且 profile 用 as_uri 传递
        assert any(f"{'a' * 64}.docx" in arg for arg in popen_cmds[0])
        assert any(arg.startswith("-env:UserInstallation=file://") for arg in popen_cmds[0])
        # 验证使用 taskkill /PID /T /F 且绝不使用 /IM soffice.bin
        assert taskkill_calls[-1] == ["taskkill", "/PID", "42424", "/T", "/F"]
        assert sentinel.is_file()

        # 第二次连续超时应触发删除并重建 .lo_profile
        r2 = soffice_preview.convert_office_to_pdf_or_fallback(
            docx_path, sha256="b" * 64, warmup_timeout=1.0, normal_timeout=1.0, soffice_bin="fake_soffice.exe"
        )
        assert r2["mode"] == "simplified_markdown"
        assert not sentinel.exists()
        assert (profile_dir / ".timeout_count").read_text(encoding="utf-8") == "0"


@pytest.mark.soffice
def test_real_soffice_docx_to_pdf_preview(tmp_path, monkeypatch):
    """真机测试本机 LibreOffice soffice 将含中文名 .docx 转为有效 PDF 并命中缓存。"""
    exe = soffice_preview.find_soffice_executable()
    if not exe:
        pytest.skip("本机未安装 LibreOffice soffice")

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))

    docx_path = tmp_path / "离散数学 中文测试 讲义.docx"
    doc = Document()
    doc.add_heading("命题逻辑与等值演算", level=1)
    doc.add_paragraph("德摩根律与真值表验证。")
    doc.save(str(docx_path))

    digest = hashlib.sha256(docx_path.read_bytes()).hexdigest()
    res1 = soffice_preview.convert_office_to_pdf_or_fallback(docx_path, sha256=digest)
    assert res1["mode"] == "pdf", res1
    assert res1["is_simplified"] is False
    assert res1["cached"] is False
    cached_pdf = Path(res1["pdf_path"])
    assert cached_pdf.is_file()
    assert cached_pdf.read_bytes()[:4] == b"%PDF"

    # 二次调用直接命中 .preview_cache/<sha256>.pdf
    res2 = soffice_preview.convert_office_to_pdf_or_fallback(docx_path, sha256=digest)
    assert res2["mode"] == "pdf"
    assert res2["cached"] is True


def test_five_format_kb_reader_and_prompt_envelope(tmp_path, monkeypatch):
    """验证 5 类格式预览（PDF/Office/Markdown/图片/源码Notebook）及 PromptEnvelope v1.0 校验。"""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(data_dir))

    with TestClient(create_app()) as client:
        assert client.post("/api/courses", json={"slug": "kb-demo", "name": "知识库测试课"}).status_code == 201
        blobs = data_dir / "courses" / "kb-demo" / "inbox" / "blobs"
        blobs.mkdir(parents=True, exist_ok=True)

        # 1. PDF
        pdf_file = blobs / "sample.pdf"
        pdf_doc = pymupdf.open()
        page = pdf_doc.new_page()
        page.insert_text((72, 72), "PDF Page 1 Formula E=mc^2")
        pdf_doc.save(str(pdf_file))
        pdf_doc.close()

        # 2. Office (.docx)
        docx_file = blobs / "notes.docx"
        d = Document()
        d.add_paragraph("Office 讲义内容：贝叶斯公式")
        d.save(str(docx_file))

        # 3. Markdown
        md_file = blobs / "summary.md"
        md_file.write_text("# 公式总结\n\n$$E(X)=np$$\n", encoding="utf-8")

        # 4. Image (1x1 PNG)
        img_file = blobs / "diagram.png"
        img_file.write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
            b"\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
        )

        # 5. Notebook (.ipynb)
        nb_file = blobs / "lab1.ipynb"
        nb_file.write_text(
            json.dumps(
                {
                    "cells": [
                        {"cell_type": "markdown", "source": ["## 实验一"]},
                        {
                            "cell_type": "code",
                            "source": ["print('hello coursehub')"],
                            "outputs": [{"output_type": "stream", "text": ["hello coursehub\n"]}],
                        },
                    ]
                }
            ),
            encoding="utf-8",
        )

        def _sha(p: Path) -> str:
            return hashlib.sha256(p.read_bytes()).hexdigest()

        with closing(get_connection()) as conn, conn:
            docs = [
                ("doc-pdf", "inbox_material", "讲义.pdf", "courses/kb-demo/inbox/blobs/sample.pdf", _sha(pdf_file), "application/pdf"),
                ("doc-docx", "inbox_material", "复习提纲.docx", "courses/kb-demo/inbox/blobs/notes.docx", _sha(docx_file), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                ("doc-md", "inbox_notice", "核心公式.md", "courses/kb-demo/inbox/blobs/summary.md", _sha(md_file), "text/markdown"),
                ("doc-img", "inbox_extracted", "板书图.png", "courses/kb-demo/inbox/blobs/diagram.png", _sha(img_file), "text/plain"),
                ("doc-nb", "inbox_extracted", "实验.ipynb", "courses/kb-demo/inbox/blobs/lab1.ipynb", _sha(nb_file), "text/plain"),
            ]
            for did, kind, title, rel, sha, mtype in docs:
                kb_index.upsert(
                    conn,
                    kb_index.KBDocument(
                        doc_id=did,
                        course_slug="kb-demo",
                        kind=kind,
                        ref_id=did,
                        title=title,
                        rel_path=rel,
                        sha256=sha,
                        media_type=mtype,
                        trust_level="course_inbox",
                        content_text=title,
                    ),
                )

        listing = client.get("/api/courses/kb-demo/kb/documents").json()
        assert listing["total"] == 5
        kinds_map = {item["doc_id"]: item["preview_kind"] for item in listing["items"]}
        assert kinds_map == {
            "doc-pdf": "pdf",
            "doc-docx": "office",
            "doc-md": "markdown_text",
            "doc-img": "image",
            "doc-nb": "code_notebook",
        }

        # 1. PDF 详情与文件流
        d_pdf = client.get("/api/courses/kb-demo/kb/documents/doc-pdf").json()
        assert len(d_pdf["pages"]) == 1
        assert "Formula" in d_pdf["pages"][0]["text"]
        assert client.get(d_pdf["file_url"]).status_code == 200

        # 2. Office 预览（无 soffice 时降级简化预览）
        monkeypatch.setenv("COURSEHUB_SOFFICE_BIN", "")
        office_meta = client.get("/api/courses/kb-demo/kb/documents/doc-docx/office-preview").json()
        assert office_meta["mode"] == "simplified_markdown"
        assert "贝叶斯公式" in office_meta["markdown"]

        # 3. Markdown 全文
        d_md = client.get("/api/courses/kb-demo/kb/documents/doc-md").json()
        assert "$$E(X)=np$$" in d_md["content_text"]

        # 4. 图片流
        d_img = client.get("/api/courses/kb-demo/kb/documents/doc-img").json()
        img_resp = client.get(d_img["file_url"])
        assert img_resp.status_code == 200
        assert img_resp.headers["content-type"].startswith("image/png")

        # 5. Notebook 结构化单元格
        d_nb = client.get("/api/courses/kb-demo/kb/documents/doc-nb").json()
        assert d_nb["code_language"] == "ipynb"
        assert len(d_nb["notebook_cells"]) == 2
        assert d_nb["notebook_cells"][1]["outputs"] == ["hello coursehub\n"]

        # PromptEnvelope v1.0 生成与严格 Schema 校验
        env_resp = client.post(
            "/api/courses/kb-demo/kb/prompt-envelope",
            json={"task_kind": "explain", "doc_id": "doc-md"},
        )
        assert env_resp.status_code == 200, env_resp.text
        env = env_resp.json()["envelope"]
        assert env["delivery"] == {"mode": "clipboard", "provider": None, "model": None}
        assert "api_key" not in json.dumps(env).lower()

        schema_path = config.PROJECT_ROOT / "contracts" / "schemas" / "prompt-envelope.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(env)

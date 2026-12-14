"""10 秒开箱开源 Demo 示范课生成器（纯合成教学内容，零个人隐私、不触碰用户真实课程）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pymupdf

from .. import config
from ..database import ensure_course_mutable
from ..search import kb_index
from ..search.kb_index import KBDocument
from .mirror import sync_course_mirror
from .triple_hit_service import rebuild_triple_hit_clusters

DEMO_COURSE_SLUG = "demo-calculus"


def _write_demo_markdown(demo_dir: Path, filename: str, content: str) -> tuple[str, str, str]:
    """在工作区 demo_assets 下写入合成讲义并返回 (rel_path, sha256, content)。"""
    target = config.assert_safe_write_path(demo_dir / filename)
    config.atomic_write_text(target, content)
    raw = target.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    rel = target.relative_to(config.get_data_dir()).as_posix()
    return rel, sha, content


def _write_demo_pdf(demo_dir: Path, filename: str) -> tuple[str, str, str]:
    """使用 PyMuPDF 动态生成两页可检索中文公式 PDF 示例文档。"""
    target = config.assert_safe_write_path(demo_dir / filename)
    target.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    try:
        p1 = doc.new_page(width=595.28, height=841.89)
        p1.insert_textbox(
            pymupdf.Rect(52, 60, 540, 780),
            "微积分期末速通核心公式卡（第 1 页）\n\n"
            "1. 两个重要极限：\n"
            "   lim(x->0) sin(x)/x = 1\n"
            "   lim(x->inf) (1 + 1/x)^x = e\n\n"
            "2. 常见等价无穷小（x -> 0）：\n"
            "   sin(x) ~ x,  tan(x) ~ x,  1 - cos(x) ~ x^2 / 2\n"
            "   ln(1+x) ~ x, e^x - 1 ~ x, x - sin(x) ~ x^3 / 6\n\n"
            "3. 洛必达法则前提：仅限 0/0 或 inf/inf 型，且导数之比极限存在或为无穷大。",
            fontsize=11.5,
            fontname="china-s",
        )
        p2 = doc.new_page(width=595.28, height=841.89)
        p2.insert_textbox(
            pymupdf.Rect(52, 60, 540, 780),
            "微积分期末速通核心公式卡（第 2 页）\n\n"
            "4. 微分中值定理串联：\n"
            "   罗尔定理 -> 拉格朗日中值定理 -> 柯西中值定理\n\n"
            "5. 牛顿-莱布尼茨公式与分部积分：\n"
            "   integral_a^b f(x)dx = F(b) - F(a)\n"
            "   integral u dv = uv - integral v du（反对幂指三优先级）",
            fontsize=11.5,
            fontname="china-s",
        )
        doc.set_toc([[1, "一、极限与等价无穷小", 1], [1, "二、中值定理与分部积分", 2]])
        doc.save(target, garbage=3, deflate=True)
    finally:
        doc.close()

    raw = target.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    rel = target.relative_to(config.get_data_dir()).as_posix()
    extracted = (
        "微积分期末速通核心公式卡：两个重要极限 sin(x)/x=1；等价无穷小 x-sin(x)~x^3/6；"
        "罗尔定理与拉格朗日中值定理；牛顿-莱布尼茨公式与分部积分。"
    )
    return rel, sha, extracted


def seed_demo_course(conn: sqlite3.Connection, *, slug: str = DEMO_COURSE_SLUG) -> dict[str, Any]:
    """幂等创建纯合成开源示范课 demo-calculus，绝不修改用户已有真实课程。"""
    exam_day = (date.today() + timedelta(days=14)).isoformat()
    hw_day = (date.today() + timedelta(days=5)).isoformat()

    existing = conn.execute("SELECT is_archived FROM courses WHERE slug=?", (slug,)).fetchone()
    if existing is not None:
        ensure_course_mutable(conn, slug)

    conn.execute(
        """INSERT INTO courses(
               slug, name, short_name, textbook, teacher, exam_date, exam_format,
               calculator_policy, grading, status, course_type, semester, is_archived
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0)
           ON CONFLICT(slug) DO UPDATE SET
               name=excluded.name,
               short_name=excluded.short_name,
               textbook=excluded.textbook,
               teacher=excluded.teacher,
               exam_date=excluded.exam_date,
               exam_format=excluded.exam_format,
               calculator_policy=excluded.calculator_policy,
               grading=excluded.grading,
               course_type=excluded.course_type,
               semester=excluded.semester,
               updated_at=CURRENT_TIMESTAMP""",
        (
            slug,
            "微积分冲刺示范课（开源样例）",
            "微积分Demo",
            "《高等数学与微积分核心讲义（合成开源样例）》",
            "CourseHub 示例教研组",
            exam_day,
            "闭卷笔试（含极限计算、中值定理证明与定积分应用）",
            "禁止携带计算器",
            "平时作业 30% + 期中测验 20% + 期末考试 50%",
            "active",
            "exam_sprint",
            "2026-2027-1",
        ),
    )

    chapters_spec = [
        (
            "ch01",
            "极限与连续",
            1,
            "core",
            5,
            3.0,
            ["两个重要极限", "等价无穷小替换条件", "洛必达法则适用前提"],
            ["求 0/0 型极限", "利用泰勒公式展开求极限"],
            "课上强调：加减法中切忌随意直接做等价无穷小替换，推荐优先使用泰勒展开。",
            "",
        ),
        (
            "ch02",
            "导数与微分中值定理",
            2,
            "core",
            5,
            4.0,
            ["罗尔定理构造辅助函数", "拉格朗日中值定理", "极值与凹凸性判定"],
            ["证明存在某一点使导数为零", "不等式单调性证明"],
            "高频大题：构造函数 F(x) 后验证闭区间连续、开区间可导及端点相等。",
            "",
        ),
        (
            "ch03",
            "定积分与微积分基本定理",
            3,
            "core",
            4,
            3.5,
            ["牛顿-莱布尼茨公式", "第一类换元与分部积分", "变限积分求导"],
            ["分部积分计算", "变上限积分求极限"],
            "",
            "",
        ),
        (
            "ch04",
            "广义级数拓展（本校不考）",
            4,
            "excluded",
            1,
            0.0,
            [],
            [],
            "",
            "教学大纲已明确本学期期末不考察广义级数，速通阶段直接跳过。",
        ),
    ]

    chapter_ids: dict[str, int] = {}
    for code, title, order, status, imp, hours, kps, pats, notes, excl in chapters_spec:
        conn.execute(
            """INSERT INTO chapters(
                   course_slug, chapter_code, title, sort_order, syllabus_status,
                   importance, estimated_hours, notes, exclusion_reason,
                   key_points_json, question_patterns_json
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(course_slug, chapter_code) DO UPDATE SET
                   title=excluded.title,
                   sort_order=excluded.sort_order,
                   syllabus_status=excluded.syllabus_status,
                   importance=excluded.importance,
                   estimated_hours=excluded.estimated_hours,
                   notes=excluded.notes,
                   exclusion_reason=excluded.exclusion_reason,
                   key_points_json=excluded.key_points_json,
                   question_patterns_json=excluded.question_patterns_json""",
            (
                slug,
                code,
                title,
                order,
                status,
                imp,
                hours,
                notes,
                excl,
                json.dumps(kps, ensure_ascii=False),
                json.dumps(pats, ensure_ascii=False),
            ),
        )
        row = conn.execute(
            "SELECT id FROM chapters WHERE course_slug=? AND chapter_code=?",
            (slug, code),
        ).fetchone()
        chapter_ids[code] = int(row["id"])

    demo_dir = config.get_data_dir() / "courses" / slug / "demo_assets"
    lecture_md = (
        "# 第一章：极限求法决策树与泰勒展开（示范讲义）\n\n"
        "> 本文件为 CourseHub 离线开源示范课合成讲义，已内置 KaTeX 公式与 Mermaid 流程图离线渲染验证。\n\n"
        "## 1. 核心公式\n\n"
        "- 第一重要极限：$\\lim_{x \\to 0} \\frac{\\sin x}{x} = 1$\n"
        "- 经典真题结论：$\\lim_{x \\to 0} \\frac{x - \\sin x}{x^3} = \\frac{1}{6}$\n\n"
        "$$\\int_a^b f(x)\\,dx = F(b) - F(a)$$\n\n"
        "## 2. 极限求解决策流程图\n\n"
        "```mermaid\n"
        "flowchart TD\n"
        '  A["拿到极限计算题"] --> B{"是否为 0/0 或 ∞/∞"}\n'
        '  B -- 是 --> C["优先泰勒展开或洛必达法则"]\n'
        '  B -- 否 --> D["直接代入或使用夹逼准则"]\n'
        '  C --> E["核对无穷小阶数并验算"]\n'
        "```\n"
    )
    notes_md = (
        "# 考前速记：微分中值定理与辅助函数构造\n\n"
        "## 构造口诀\n\n"
        "1. 结论含 $f'(\\xi) + f(\\xi) = 0$ 时，构造 $F(x) = e^x f(x)$。\n"
        "2. 结论含 $x f'(x) + n f(x) = 0$ 时，构造 $F(x) = x^n f(x)$。\n"
        "3. 变上限积分 $\\Phi(x) = \\int_a^x f(t)\\,dt$ 的导数为 $f(x)$。\n"
    )

    rel_lec, sha_lec, txt_lec = _write_demo_markdown(demo_dir, "lecture_limits.md", lecture_md)
    rel_note, sha_note, txt_note = _write_demo_markdown(demo_dir, "notes_midterm.md", notes_md)
    rel_pdf, sha_pdf, txt_pdf = _write_demo_pdf(demo_dir, "sample_formulas.pdf")

    kb_docs = [
        KBDocument(
            doc_id=f"{slug}:material:lecture-limits",
            course_slug=slug,
            kind="inbox_material",
            ref_id="demo-lecture-1",
            title="第一章：极限求法决策树（含公式与流程图）",
            rel_path=rel_lec,
            sha256=sha_lec,
            media_type="text/markdown",
            chapter_id=chapter_ids["ch01"],
            trust_level="teacher_must",
            anchor="ch01#lecture-limits",
            content_text=txt_lec,
            metadata={"demo": True, "original_name": "lecture_limits.md"},
        ),
        KBDocument(
            doc_id=f"{slug}:material:notes-midterm",
            course_slug=slug,
            kind="inbox_material",
            ref_id="demo-notes-2",
            title="第二章：中值定理辅助函数构造笔记",
            rel_path=rel_note,
            sha256=sha_note,
            media_type="text/markdown",
            chapter_id=chapter_ids["ch02"],
            trust_level="note",
            anchor="ch02#notes-midterm",
            content_text=txt_note,
            metadata={"demo": True, "original_name": "notes_midterm.md"},
        ),
        KBDocument(
            doc_id=f"{slug}:material:formula-card-pdf",
            course_slug=slug,
            kind="inbox_material",
            ref_id="demo-pdf-1",
            title="微积分期末速通核心公式卡.pdf",
            rel_path=rel_pdf,
            sha256=sha_pdf,
            media_type="application/pdf",
            chapter_id=chapter_ids["ch01"],
            trust_level="ppt_example",
            anchor="ch01#p1-2",
            content_text=txt_pdf,
            metadata={"demo": True, "original_name": "sample_formulas.pdf"},
        ),
    ]
    for doc in kb_docs:
        kb_index.upsert(conn, doc)

    # 幂等写入示范作业批次、多源真题与三源命中样例
    hset = conn.execute(
        "SELECT id FROM homework_sets WHERE course_slug=? AND source_label='demo-seed'",
        (slug,),
    ).fetchone()
    if hset is None:
        set_id = conn.execute(
            """INSERT INTO homework_sets(course_slug, title, source_mode, source_label, assigned_date, notes)
               VALUES (?,?,?,?,?,?)""",
            (slug, "微积分第3周作业（极限与中值定理）", "text_paste", "demo-seed", hw_day, "开源示范课作业样例"),
        ).lastrowid
    else:
        set_id = int(hset["id"])

    existing_demo_q = conn.execute(
        "SELECT COUNT(*) FROM quiz_questions WHERE course_slug=? AND source_file='demo-seed'",
        (slug,),
    ).fetchone()[0]
    if existing_demo_q == 0:
        demo_questions = [
            (
                chapter_ids["ch01"],
                "calculation",
                "求极限 $\\lim_{x \\to 0} \\frac{x - \\sin x}{x^3}$ 的值。",
                "[]",
                json.dumps("1/6", ensure_ascii=False),
                "利用泰勒展开 $\\sin x = x - x^3/6 + o(x^3)$，分子化简为 $x^3/6$，故极限为 $1/6$。",
                "demo-seed",
                "第一章极限作业",
                "homework",
                "demo-q-hw-1",
                set_id,
                1,
            ),
            (
                chapter_ids["ch01"],
                "calculation",
                "计算极限 $\\lim_{x \\to 0} \\frac{x - \\sin x}{x^3}$。",
                "[]",
                json.dumps("1/6", ensure_ascii=False),
                "2024 年期末真题原题：洛必达两次或泰勒展开均可快速求解，注意分子不可直接用 sin x ~ x 替换。",
                "demo-seed",
                "2024期末真题第2题",
                "past_exam",
                "demo-q-exam-1",
                None,
                1,
            ),
            (
                chapter_ids["ch01"],
                "calculation",
                "【课堂例题】求极限 $\\lim_{x \\to 0} \\frac{x - \\sin x}{x^3}$ 的极限值。",
                "[]",
                json.dumps("1/6", ensure_ascii=False),
                "PPT 第 18 页重点例题，提醒加减法不可随意等价替换。",
                "demo-seed",
                "课件例题",
                "ppt_example",
                "demo-q-ppt-1",
                None,
                0,
            ),
            (
                chapter_ids["ch02"],
                "single",
                "设 $f(x)$ 在 $[0,1]$ 上连续，在 $(0,1)$ 内可导，且 $f(0)=f(1)=0$，则至少存在一点 $\\xi\\in(0,1)$ 使得：",
                json.dumps(
                    [
                        {"key": "A", "text": "f'(ξ) = 0"},
                        {"key": "B", "text": "f(ξ) = 0"},
                        {"key": "C", "text": "f''(ξ) = 0"},
                        {"key": "D", "text": "f'(ξ) = 1"},
                    ],
                    ensure_ascii=False,
                ),
                json.dumps("A", ensure_ascii=False),
                "直接满足罗尔中值定理三个条件，必存在驻点 f'(ξ)=0。",
                "demo-seed",
                "第二章中值定理作业",
                "homework",
                "demo-q-hw-2",
                set_id,
                0,
            ),
        ]
        for row_vals in demo_questions:
            conn.execute(
                """INSERT INTO quiz_questions(
                       course_slug, chapter_id, question_type, stem, options_json,
                       answer_json, explanation, source_file, section_label,
                       source_origin, external_qid, homework_set_id, is_teacher_priority
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (slug, *row_vals),
            )

    # 使用与题库相同的表默认值补齐新题和旧版遗留的示范题排期。
    conn.execute(
        """INSERT INTO fsrs_states(question_id, due_at)
           SELECT id, ? FROM quiz_questions WHERE course_slug=? AND source_file='demo-seed'
           ON CONFLICT(question_id) DO NOTHING""",
        (datetime.now(UTC).isoformat(), slug),
    )
    rebuild_triple_hit_clusters(conn, slug)

    # 幂等写入考核红线与 DDL 时间轴
    if conn.execute("SELECT COUNT(*) FROM course_redlines WHERE course_slug=?", (slug,)).fetchone()[0] == 0:
        conn.execute(
            """INSERT INTO course_redlines(course_slug, category, title, detail, source_kind, source_ref, is_manual)
               VALUES (?,?,?,?,?,?,0)""",
            (slug, "attendance", "考勤红线：无故缺勤超过 3 次取消期末考试资格", "示例教学日历提醒，按时签到。", "demo", "demo-syllabus"),
        )
        conn.execute(
            """INSERT INTO course_redlines(course_slug, category, title, detail, source_kind, source_ref, is_manual)
               VALUES (?,?,?,?,?,?,0)""",
            (slug, "format_limit", "作业规范：手写过程需展示洛必达前提验证与辅助函数构造", "避免只写答案扣步骤分。", "demo", "demo-syllabus"),
        )

    deadlines = [
        ("demo-ddl-hw1", "assignment", "微积分第3周作业提交（极限与中值定理）", f"{hw_day}T23:59:00+08:00", "示例作业截止", "可使用导出作业包功能交给 InkDraft"),
        ("demo-ddl-exam", "exam", "微积分示范课期末考试", f"{exam_day}T09:00:00+08:00", "示例期末考试", "闭卷，禁带计算器"),
    ]
    for item_id, kind, d_title, d_at, approx, notes in deadlines:
        conn.execute(
            """INSERT INTO course_deadlines(
                   course_slug, item_id, kind, title, deadline_at, approx_label,
                   year_inferred, source_kind, source_ref, notes, is_manual
               ) VALUES (?,?,?,?,?,?,0,'demo','demo-seed',?,0)
               ON CONFLICT(course_slug, item_id) DO UPDATE SET
                   title=excluded.title,
                   deadline_at=excluded.deadline_at,
                   notes=excluded.notes,
                   updated_at=CURRENT_TIMESTAMP""",
            (slug, item_id, kind, d_title, d_at, approx, notes),
        )

    sync_course_mirror(conn, slug)
    return {
        "course_slug": slug,
        "course_name": "微积分冲刺示范课（开源样例）",
        "kb_document_count": len(kb_docs),
        "homework_set_id": set_id,
        "exam_date": exam_day,
    }

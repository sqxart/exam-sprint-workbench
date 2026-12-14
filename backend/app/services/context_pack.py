"""从同一份课程快照生成考纲约束提示与离线建档提示。"""

import json
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

from .. import config
from ..config import is_reserved_filename as isreserved
from ..models.schemas import (
    ContextPackHistoryItem, ContextPackRequest, ContextPackResponse, EvidenceItem, OfflineBuildPromptResponse,
    OfflineProfilePatchRequest,
)
from .mirror import load_course_profile
from .textbook_service import search_textbook_fts


def resolve_export_path(filename: str) -> Path:
    """校验跨平台文件名与解析后的父目录，导出和下载共用同一边界。"""
    if (not filename or ".." in filename or "/" in filename or "\\" in filename or ":" in filename
            or isreserved(filename) or Path(filename).name != filename):
        raise ValueError("导出文件名无效")
    directory = config.get_data_dir() / "exports"
    target = config.assert_safe_write_path(directory / filename)
    if target.parent != directory:
        raise PermissionError("文件必须位于导出目录内")
    return target


def _course(conn, slug):
    """确认课程存在并读取档案。"""
    profile = load_course_profile(conn, slug)
    if profile is None:
        raise KeyError("课程不存在")
    return profile


def _cite(item: EvidenceItem) -> str:
    """保留可复核的原文、文件路径与页码或时间。"""
    return f"- 「{item.quote}」 — {item.source_file}（{item.locator}）"


def _exam_date(value: str) -> str:
    """按本地考试日期显示剩余天数或已结束状态。"""
    try:
        days = (date.fromisoformat(value) - date.today()).days
    except ValueError:
        return value or "待确认"
    return f"{value}（距考试 {days} 天）" if days >= 0 else f"{value}（已结束 {-days} 天）"


def _textbook_context(conn, slug: str, chapter_ids: list[int], pain_point: str) -> tuple[list[str], list[str]]:
    """优先摘录卡点所在页，再为目标章补上首个有教材原文的页码。"""
    if not chapter_ids:
        return [], []
    rows = conn.execute("""
        SELECT c.textbook_id,c.chapter_index,c.title,b.title AS book,b.verification_status,b.index_md_path
        FROM textbook_chapters c JOIN course_textbooks b ON b.id=c.textbook_id
        JOIN chapters s ON s.id=c.matched_syllabus_chapter_id AND s.course_slug=c.course_slug
        WHERE c.course_slug=? AND s.syllabus_status<>'excluded' AND s.id IN (SELECT value FROM json_each(?))
        ORDER BY s.sort_order,s.id,b.id,c.chapter_index""", (slug, json.dumps(chapter_ids)))
    chapters = {(row["textbook_id"], row["chapter_index"]): row for row in rows}
    if not chapters:
        return [], []
    paths = list(dict.fromkeys(r["index_md_path"] for r in chapters.values() if r["index_md_path"]))
    labels = {"verified": "已验真", "drift_warning": "版次存疑", "unverified": "尚未验真", "skeleton_only": "目录补页"}
    excerpts = []
    seen = set()
    remaining = 3600

    def cite(key: tuple[int, int], snippet: str) -> None:
        """保留真实页锚，去掉同页重复结果，控制整个教材区的字符预算。"""
        nonlocal remaining
        row = chapters.get(key)
        if not row:
            return
        prefix = f"[来源: {row['book']} "
        anchor, _, body = snippet.partition("\n")
        if not anchor.endswith("]") or not anchor.startswith((prefix + "P.", prefix + "实拍补页 P.")) or not body.strip():
            return
        identity = (key, anchor)
        if identity in seen:
            return
        heading = f"- {row['title']}（{labels[row['verification_status']]}） {anchor} "
        room = min(460, remaining - len(heading))
        if room < 24:
            return
        seen.add(identity)
        excerpt = heading + body.strip()[:room]
        excerpts.append(excerpt)
        remaining -= len(excerpt) + 1

    if pain_point.strip():
        for hit in search_textbook_fts(conn, slug, pain_point, limit=3, chapter_ids=chapter_ids):
            cite((hit.textbook_id, hit.chapter_index), hit.snippet)
    for key, row in chapters.items():
        if remaining < 80:
            break
        # 骨架中的 PPT/ASR 原话沿用课堂来源，不冒充书上印刷的原文。
        prefixes = (f"[来源: {row['book']} P.", f"[来源: {row['book']} 实拍补页 P.")
        first_page = conn.execute("""
            SELECT substr(content,1,800) FROM textbook_fts WHERE course_slug=? AND textbook_id=? AND chapter_index=?
            AND (instr(content,?)=1 OR instr(content,?)=1) ORDER BY rowid LIMIT 1""", (slug, *key, *prefixes)).fetchone()
        if first_page:
            cite(key, first_page[0])
    return excerpts, paths


def generate_context_pack(conn, slug: str, req: ContextPackRequest, export_file: bool = True) -> ContextPackResponse:
    """按模式和目标章节引用校内依据，同时保留完整排除清单。"""
    profile = _course(conn, slug)
    targets = set(req.chapter_ids)
    if targets.difference(c.id for c in profile.chapters):
        raise ValueError("目标章节不属于本课程")
    selected = [c for c in profile.chapters if c.syllabus_status != "excluded" and
                (c.id in targets if targets else req.mode == "deep" or c.syllabus_status == "core")]
    lines = [f"# {profile.name} · {'期末速通' if req.mode == 'sprint' else '深入伴学'}上下文",
             f"- 教材：{profile.textbook or '待确认'}", f"- 考期：{_exam_date(profile.exam_date)}",
             f"- 考试形式：{profile.exam_format or '待确认'}", f"- 计算器：{profile.calculator_policy or '待确认'}",
             f"- 评分约定：{profile.grading or '待确认'}", "", "## 【严格考纲禁区 · 严禁超纲展开】",
             "以本校证据为准。严禁引入以下章节的方法、公式与例题；卡点或网课涉及禁区时指出边界并回到目标考点。"]
    excluded = [c for c in profile.chapters if c.syllabus_status == "excluded"]
    for chapter in excluded:
        lines.append(f"- {chapter.title}：{chapter.exclusion_reason or '档案标记不考，具体依据待补充'}")
        lines.extend(_cite(e) for e in chapter.evidence_items[:2])
    if not excluded:
        lines.append("档案尚无明确排除项，遇到未核实的范围请标明待确认。")
    lines.extend(["", "## 【当前学习模式指令】"])
    if req.mode == "sprint":
        lines.append("按得分优先。先示范一道高频题的最短解题步骤，标出公式适用条件和评分点，再给一道限时自测。")
    else:
        lines.append("按概念依赖组织教学。先诊断先修知识，从定义逐步推导，解释成立条件，再用变式检验理解。")
    lines.extend(["", "## 【目标章节考点与一手溯源证据】"])
    lines.extend(_cite(e) for e in profile.evidence_items[:3])
    if not selected:
        lines.append("当前范围没有可展开的目标章节。")
    for c in selected:
        lines += [f"### {c.chapter_code} {c.title}", "考点：" + "、".join(c.key_points),
                  "高频题型：" + "、".join(c.question_patterns)]
        if req.mode == "deep":
            for label, items in (("先修", c.deep_prerequisites), ("推导", c.deep_derivations)):
                if items:
                    lines.append(label + "：" + "、".join(items))
        lines.extend(_cite(e) for e in c.evidence_items[:4])
    references = []
    for chapter in selected:
        matches = [(v, p) for v in profile.bili_videos for p in v.parts
                   if p.chapter_id == chapter.id and p.part_verdict != "skip"]
        matches.sort(key=lambda pair: (pair[0].mode_tag == req.mode, pair[1].part_verdict == "must_watch",
                                       pair[1].match_score), reverse=True)
        # 每章给出两个可直接起看的位置，完整映射可从同包列出的课程镜像查看。
        for video, part in matches[:2]:
            references.append(f"- [{video.title} · P{part.page} {part.title}]({part.jump_url}) · "
                              f"{part.duration} 秒 · {part.reason}")
    if references:
        lines.extend(["", "## 【已匹配网课精剪参考】", *references])
    textbook_excerpts, textbook_paths = _textbook_context(conn, slug, [c.id for c in selected], req.pain_point)
    if textbook_excerpts:
        lines.extend(["", "## 【指定教材验真原文与公式定义】", *textbook_excerpts])
    if req.pain_point.strip():
        lines.extend(["", "## 【当前卡点定向突破】", req.pain_point.strip(),
                      "围绕这个卡点提一个诊断问题，再用目标章节内的一道例题检验。"])
    folder = config.get_data_dir() / "courses" / profile.slug
    lines += ["", "## 【外部 Agent 直读上下文路径】", f"- `{folder / 'COURSE_BRIEF.md'}`",
              f"- `{folder / 'profile.json'}`"]
    agent_paths = [str(folder / "COURSE_BRIEF.md"), str(folder / "profile.json")]
    agent_paths.extend(textbook_paths)
    lines.extend(f"- `{p}`" for p in textbook_paths)
    created = datetime.now(UTC)
    path = None
    if export_file:
        stamp = created.strftime("%Y%m%dT%H%M%S%f") + "_" + uuid4().hex[:8]
        path = resolve_export_path(f"context_{profile.slug}_{req.mode}_{stamp}.md")
        agent_paths.append(str(path))
        lines.append(f"- `{path}`")
    content = "\n".join(lines) + "\n"
    if path is not None:
        config.atomic_write_text(path, content)
        try:
            with conn:
                conn.execute("""INSERT INTO context_packs(course_slug,mode,target,content,file_path,created_at)
                                VALUES(?,?,?,?,?,?)""", (slug, req.mode, json.dumps(req.model_dump(), ensure_ascii=False),
                                                         content, str(path), created.isoformat()))
        except Exception:
            path.unlink(missing_ok=True)
            raise
    return ContextPackResponse(course_slug=slug, mode=req.mode, content=content, file_path=str(path or ""),
                               agent_paths=agent_paths, created_at=created.isoformat())


def list_context_packs(conn, slug: str) -> list[ContextPackHistoryItem]:
    """按创建顺序倒序列出本课导出历史，仅从数据库读取预览所需的正文片段。"""
    if not conn.execute("SELECT 1 FROM courses WHERE slug=?", (slug,)).fetchone():
        raise KeyError("课程不存在")
    rows = conn.execute("""SELECT id,course_slug,mode,target,file_path,created_at,substr(content,1,200) AS preview
                           FROM context_packs WHERE course_slug=? ORDER BY id DESC""", (slug,))
    return [ContextPackHistoryItem(**dict(row)) for row in rows]


def generate_offline_build_prompt(conn, slug: str) -> OfflineBuildPromptResponse:
    """汇总扫描目录和证据，为外部模型生成可回填的有效 JSON 示例。"""
    profile = _course(conn, slug)
    directories = Counter(str(Path(s.source_file).parent) for s in profile.course_sources)
    lines = [f"# 为《{profile.name}》整理本校考试档案", "仅使用下列一手资料和摘录。缺少依据的字段请省略。"
             "引用时照录文件、定位与原话。只能访问网页时，以粘贴的摘录为依据。",
             "", "## 已扫描资料目录（文件数）"]
    lines.extend(f"- {folder}（{count}）" for folder, count in sorted(directories.items()))
    if not directories:
        lines.append("尚无扫描目录。")
    lines.extend(["", "## 已有章节编号（更新时沿用）"])
    lines.extend(f"- {c.chapter_code} {c.title}（{c.syllabus_status}）" for c in profile.chapters)
    lines.extend(["", "## 一手证据样本"])
    samples = profile.evidence_items[:4] + [e for c in profile.chapters for e in c.evidence_items[:2]]
    lines.extend(_cite(e) for e in samples)
    if not samples:
        lines.append("尚无证据样本，请先索取原件。")
    chapter = profile.chapters[0] if profile.chapters else None
    example = {"chapter_code": chapter.chapter_code if chapter else "Ch1",
               "title": chapter.title if chapter else "请填写有原件支持的章节名",
               "syllabus_status": chapter.syllabus_status if chapter else "core",
               "key_points": chapter.key_points if chapter else [], "question_patterns": chapter.question_patterns if chapter else [],
               "evidence_items": [e.model_dump(exclude={"id", "chapter_id"}) for e in chapter.evidence_items[:1]] if chapter else []}
    patch = OfflineProfilePatchRequest.model_validate({"course": {"name": profile.name}, "chapters": [example], "evidence_items": []})
    lines += ["", "## 回填格式", "只返回一个合法的 JSON 对象。章节范围取 core、low_freq 或 excluded。"
              "排除项填写 exclusion_reason。证据包含 source_type、source_file、locator、quote。"
              "不要猜测原话或日期，也不要照抄占位文字。请将返回的 JSON 复制到工作台离线建档回填入口。",
              "```json", patch.model_dump_json(exclude_unset=True, indent=2), "```"]
    return OfflineBuildPromptResponse(course_slug=slug, prompt="\n".join(lines))

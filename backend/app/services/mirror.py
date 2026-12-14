"""从同一份 SQLite 快照生成课程 JSON 与可阅读的考纲简报。"""

import json
import sqlite3
from collections import defaultdict

from .. import config
from ..models.schemas import (
    BiliPartMapping, BiliSegmentItem, BiliVideoMapping, ChapterNode, CourseProfile, CourseSourceItem, EvidenceItem,
)


def _profile(conn: sqlite3.Connection, slug: str) -> CourseProfile | None:
    """批量读取关联记录，避免逐章或逐视频重复查询。"""
    course = conn.execute("SELECT * FROM courses WHERE slug=?", (slug,)).fetchone()
    if course is None:
        return None
    evidence = defaultdict(list)
    rows = conn.execute("SELECT * FROM evidence_items WHERE course_slug=? ORDER BY id", (slug,))
    for row in rows:
        evidence[row["chapter_id"]].append(EvidenceItem(**dict(row)))
    chapters = []
    rows = conn.execute("SELECT * FROM chapters WHERE course_slug=? ORDER BY sort_order, id", (slug,))
    for row in rows:
        values = dict(row)
        del values["course_slug"]
        for key in row.keys():
            if key.endswith("_json"):
                values[key[:-5]] = json.loads(values.pop(key))
        chapters.append(ChapterNode(**values, evidence_items=evidence[row["id"]]))
    sources = [
        CourseSourceItem(**dict(row), metadata=json.loads(row["metadata_json"]))
        for row in conn.execute("SELECT * FROM course_sources WHERE course_slug=? ORDER BY source_file", (slug,))
    ]
    from .bili.match_rules import load_course_match_rules

    return CourseProfile(
        **dict(course), chapters=chapters, chapter_count=len(chapters),
        evidence_items=evidence[None], evidence_count=sum(map(len, evidence.values())),
        course_sources=sources, source_count=len(sources), bili_videos=list_course_bili_videos(conn, slug),
        bili_match_rules=load_course_match_rules(
            conn, slug, course_name=course["name"] or "", short_name=course["short_name"] or "",
        ),
    )


def _bili_values(row: sqlite3.Row) -> dict:
    """还原视频表中的结构化字段，旧库的空值或容器类型不符时沿用默认值。"""
    values = dict(row)
    for key in row.keys():
        if key.endswith("_json"):
            # 覆盖报告是对象，其余结构化列都是列表。
            fallback = {} if key == "coverage_json" else []
            raw = values.pop(key)
            try:
                decoded = json.loads(raw) if raw else fallback
            except (ValueError, TypeError):
                decoded = fallback
            values[key[:-5]] = decoded if isinstance(decoded, type(fallback)) else fallback
    return values


def core_coverage(chapters, chapter_ids):
    """按本课核心章节列表统计视频已覆盖与缺失章节。"""
    covered = [row["id"] for row in chapters if row["id"] in chapter_ids]
    return {"covered_core": len(covered), "total_core": len(chapters), "covered_chapter_ids": covered,
            "missing_chapters": [{"chapter_id": row["id"], "chapter_title": row["title"]}
                                 for row in chapters if row["id"] not in chapter_ids]}


def list_course_bili_videos(conn: sqlite3.Connection, slug: str) -> list[BiliVideoMapping]:
    """从同一快照批量还原视频、分集进度、考点覆盖与精确切片。"""
    if not conn.in_transaction:
        with conn:
            conn.execute("BEGIN")
            return list_course_bili_videos(conn, slug)
    # 分组读取切片和分集，使查询次数与课程的视频数量无关。
    segments = defaultdict(list)
    for row in conn.execute(
        "SELECT * FROM bili_segments WHERE course_slug=? ORDER BY video_id, page, start_sec, id", (slug,),
    ):
        segments[row["video_id"]].append(BiliSegmentItem(**dict(row)))
    parts = defaultdict(list)
    for row in conn.execute(
        """SELECT p.*, v.bvid AS video_bvid FROM bili_parts p JOIN bili_videos v ON v.id=p.video_id
           WHERE v.course_slug=? ORDER BY p.video_id, p.page""", (slug,),
    ):
        values = _bili_values(row)
        values["bvid"] = row["video_bvid"]
        parts[row["video_id"]].append(BiliPartMapping(
            **values,
            jump_url=f"https://www.bilibili.com/video/{row['video_bvid']}?p={row['page']}",
        ))
    # 延迟导入避免与 bili_service 循环依赖，并实时同步最新偏好标记、覆盖率与基线口碑。
    from .bili_service import assess_mapped_video, list_up_preferences, up_preference_kind
    prefs = list_up_preferences(conn, slug)
    core = conn.execute("""SELECT id,title FROM chapters WHERE course_slug=? AND syllabus_status='core'
                           ORDER BY sort_order,id""", (slug,)).fetchall()
    videos = []
    for row in conn.execute("SELECT * FROM bili_videos WHERE course_slug=? ORDER BY id", (slug,)):
        pages = parts[row["id"]]
        values = _bili_values(row)
        values["is_preferred_up"] = up_preference_kind(row["author"], prefs) == "preferred"
        if not values["coverage"].get("total_core"):
            chapter_ids = {item.chapter_id for items in (pages, segments[row["id"]]) for item in items
                           if item.part_verdict == "must_watch"}
            values["coverage"] = core_coverage(core, chapter_ids)
        video = BiliVideoMapping(
            **values, parts=pages, segments=segments[row["id"]],
            optional_duration=sum(p.duration for p in pages if p.part_verdict == "optional"),
            must_watch_count=sum(p.part_verdict == "must_watch" for p in pages),
            optional_count=sum(p.part_verdict == "optional" for p in pages),
            skip_count=sum(p.part_verdict == "skip" for p in pages), watched_count=sum(p.watched for p in pages),
        )
        if not video.quality_score and any((video.play_count, video.like_count, video.coin_count, video.favorite_count)):
            baseline = assess_mapped_video(video, values, prefs)
            video.quality_score = baseline.quality_score
            video.style_tags = baseline.style_tags
        videos.append(video)
    return videos


def load_course_profile(conn: sqlite3.Connection, slug: str) -> CourseProfile | None:
    """读取一致的课程档案，同时保留调用方已有事务。"""
    if conn.in_transaction:
        return _profile(conn, slug)
    with conn:
        conn.execute("BEGIN")
        return _profile(conn, slug)


def _cell(text: str) -> str:
    """保留表格中的原话及文件名，转义 Markdown 分栏符。"""
    return text.replace("|", r"\|").replace("\n", "<br>")


_COURSE_TYPE_LABELS = {
    "exam_sprint": "考试冲刺",
    "report_non_exam": "水课/报告考查",
    "deep_study": "深度学习",
}


def _brief(profile: CourseProfile) -> str:
    """按考纲边界列出章节，并让每条原话都能回到文件和定位。"""
    type_label = _COURSE_TYPE_LABELS.get(profile.course_type, profile.course_type)
    lines = [
        f"# {profile.name}", "", f"- 考试日期：{profile.exam_date or '待定'}",
        f"- 课程类型：{type_label}（{profile.course_type}） · 学期：{profile.semester or '未设置'} · 归档：{'是' if profile.is_archived else '否'}",
        f"- 课程状态：{profile.status}",
        f"- 资料：{profile.source_count} 份，溯源证据：{profile.evidence_count} 条",
    ]
    for label, value in (("教材", profile.textbook), ("教师", profile.teacher),
                         ("考试形式", profile.exam_format), ("计算器", profile.calculator_policy),
                         ("评分构成", profile.grading)):
        if value:
            lines.append(f"- {label}：{value}")
    for status, heading in (("core", "必考核心"), ("low_freq", "选考低频"), ("excluded", "明确不考禁区")):
        lines.extend(["", f"## {heading}", ""])
        group = [c for c in profile.chapters if c.syllabus_status == status]
        for chapter in group:
            lines.append(f"- **{chapter.chapter_code} {chapter.title}**")
            for label, value in (("考点", "；".join(chapter.key_points)),
                                 ("题型", "；".join(chapter.question_patterns)),
                                 ("范围依据", chapter.exclusion_reason), ("笔记", chapter.notes)):
                if value:
                    lines.append(f"  - {label}：{value}")
        if not group:
            lines.append("暂无记录。")
    lines.extend(["", "## 老师原话与文件溯源表", "", "| 章节 | 来源类型 | 文件 | 定位 | 原文 |",
                  "| --- | --- | --- | --- | --- |"])
    groups = [("全课", profile.evidence_items)] + [(c.title, c.evidence_items) for c in profile.chapters]
    for title, items in groups:
        for item in items:
            cells = [title, item.source_type, item.source_file, item.locator, item.quote]
            lines.append("| " + " | ".join(map(_cell, cells)) + " |")
    lines.extend(["", "## B站映射速览", ""])
    verdict = {"must_watch": "必看", "optional": "选看", "skip": "跳过"}
    for video in profile.bili_videos:
        lines.append(f"- {video.title}（{video.bvid}，必看 {video.must_watch_count}/{len(video.parts)} P，"
                     f"原片 {video.duration} 秒 → 必看 {video.effective_duration} 秒，节省 {video.saved_duration} 秒）")
        for part in video.parts:
            lines.append(f"  - P{part.page} {part.title} · {verdict[part.part_verdict]} {part.reason}".rstrip())
    if not profile.bili_videos:
        lines.append("暂无映射。")
    return "\n".join(lines) + "\n"


def sync_course_mirror(conn: sqlite3.Connection, slug: str) -> dict[str, str]:
    """用写锁串行发布快照，防止较早的扫描覆盖较新的镜像。"""
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        profile = _profile(conn, slug)
        if profile is None:
            raise KeyError(f"课程不存在：{slug}")
        # 对历史或新写入的证据原话与路径执行二次凭据脱敏，防止任何密钥落入镜像。
        from .ingestion import redact_credentials
        for item in profile.evidence_items:
            item.quote = redact_credentials(item.quote)
            item.source_file = redact_credentials(item.source_file)
        for chapter in profile.chapters:
            for item in chapter.evidence_items:
                item.quote = redact_credentials(item.quote)
                item.source_file = redact_credentials(item.source_file)
        folder = config.get_data_dir() / "courses" / profile.slug
        json_path = config.atomic_write_text(folder / "profile.json", profile.model_dump_json(indent=2) + "\n")
        brief_path = config.atomic_write_text(folder / "COURSE_BRIEF.md", _brief(profile))
        return {"profile_json": str(json_path), "course_brief": str(brief_path)}
    finally:
        if own_transaction:
            conn.rollback()  # 只持锁读取数据库，释放锁即可。

"""根据本校考纲生成期末冲刺计划和体系化伴学路线。"""

import json
import math
import sqlite3
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone

from backend.app.database import ensure_course_mutable
from backend.app.models.schemas import (
    ChapterNode,
    BiliSegmentItem,
    CourseProfile,
    HighFreqPattern,
    ModeMetrics,
    SprintPartCard,
    SprintSummary,
    SprintTaskItem,
    SprintVideoItem,
    StudyMode,
    StudyModeView,
)
from backend.app.services import bili_service, homework_service, quiz_service
from backend.app.services.mirror import load_course_profile, sync_course_mirror


_SECONDS_PER_QUESTION = 240


def _checked_speed(speed: float) -> float:
    """统一校验临时倍速与课程偏好，拒绝非有限值。"""
    if not 0.75 <= speed <= 3.0:
        raise ValueError("播放倍速须在 0.75 至 3.0 之间")
    return speed


def get_course_sprint_speed(conn: sqlite3.Connection, slug: str) -> float:
    """读取本课倍速，尚未设置时使用原速。"""
    row = conn.execute("SELECT pref_value FROM app_preferences WHERE pref_key=?",
                       (f"sprint_speed:{slug}",)).fetchone()
    return _checked_speed(float(row[0])) if row else 1.0


def set_course_sprint_speed(conn: sqlite3.Connection, slug: str, speed: float) -> float:
    """仅为未归档的已建档课程保存倍速，重复设置覆盖原值。"""
    speed = _checked_speed(speed)
    ensure_course_mutable(conn, slug)
    with conn:
        # 课程存在性与偏好写入共享同一次 SQLite 写操作。
        saved = conn.execute("""INSERT INTO app_preferences(pref_key,pref_value)
            SELECT ?,? FROM courses WHERE slug=? ON CONFLICT(pref_key) DO UPDATE
            SET pref_value=excluded.pref_value,updated_at=CURRENT_TIMESTAMP""",
            (f"sprint_speed:{slug}", str(speed), slug))
        if not saved.rowcount:
            raise KeyError("课程不存在")
    return speed


def toggle_sprint_part(conn: sqlite3.Connection, slug: str, chapter_id: int, passed: bool) -> ChapterNode:
    """在同一写锁下更新本章掌握状态、发布镜像并读取结果。"""
    ensure_course_mutable(conn, slug)
    with conn:
        changed = conn.execute("UPDATE chapters SET mastery_status=? WHERE course_slug=? AND id=?",
                               ("mastered" if passed else "in_progress", slug, chapter_id))
        if not changed.rowcount:
            raise KeyError("本课程中没有该章节")
        sync_course_mirror(conn, slug)
        return next(c for c in load_course_profile(conn, slug).chapters if c.id == chapter_id)


def _attach_videos(conn, profile: CourseProfile, cards: dict[int, SprintPartCard], speed: float) -> None:
    """按视频、章节和分集匹配切片，再把学习项放入对应角色的列表。"""
    prefs = bili_service.list_up_preferences(conn, profile.slug)
    videos = [v for v in profile.bili_videos if bili_service.up_preference_kind(v.author, prefs) != "blocked"]
    suggested = {
        (gap.chapter_id, filler.get("bvid"), filler.get("page"), filler.get("start_sec"))
        for video in videos if video.role == "primary"
        for gap in video.subtopic_gaps for filler in gap.suggested_fillers
    }
    # 先收齐主课真正可看的章节，补洞课自身不能改变后续补洞项的资格。
    primary_covered = set()
    for video in sorted(videos, key=lambda v: v.role != "primary"):
        # 尊重手工跳过整集的决定，其他分集只在同章已有切片时让位。
        skipped = {p.page for p in video.parts if p.manual_override and p.part_verdict == "skip"}
        sliced = {(s.chapter_id, s.page) for s in video.segments}
        for item in [*video.segments, *video.parts]:
            card = cards.get(item.chapter_id)
            if card is None or item.page in skipped or item.part_verdict == "skip":
                continue
            url = f"https://www.bilibili.com/video/{video.bvid}?p={item.page}"
            if isinstance(item, BiliSegmentItem):
                seconds = max(0, item.end_sec - item.start_sec)
                entry = SprintVideoItem(
                    item_type="segment", item_id=item.id, start_sec=item.start_sec, end_sec=item.end_sec,
                    title=item.topic_label, source=item.source, priority_score=item.priority_score,
                    keyframe_url=item.keyframe_url, jump_url=f"{url}&t={item.start_sec}",
                    video_title=video.title, bvid=video.bvid,
                )
            else:
                if (item.chapter_id, item.page) in sliced:
                    continue
                seconds = max(0, item.duration)
                entry = SprintVideoItem(item_type="part", item_id=item.page, end_sec=seconds, title=item.title,
                                        priority_score=item.match_score, jump_url=url,
                                        video_title=video.title, bvid=video.bvid)
            entry.page, entry.role, entry.author = item.page, video.role, video.author
            entry.part_verdict, entry.watched = item.part_verdict, item.watched
            entry.raw_seconds, entry.speed_seconds = seconds, math.ceil(seconds / speed)
            if video.role == "gap_filler" and item.chapter_id in primary_covered:
                target = (item.chapter_id, video.bvid, item.page)
                # 精确到切片起点。旧整集建议可能省略起点，或按零秒存储。
                if (*target, entry.start_sec) not in suggested and not (
                    entry.item_type == "part" and (*target, None) in suggested
                ):
                    entry.part_verdict = "optional"
            if video.role == "drill_backup":
                card.drill_backup_items.append(entry)
            elif entry.part_verdict == "must_watch":
                card.must_watch_items.append(entry)
                if video.role == "primary":
                    primary_covered.add(item.chapter_id)
            else:
                card.optional_items.append(entry)


def _sprint_cards(conn, profile: CourseProfile, speed: float) -> list[SprintPartCard]:
    """将考纲章节、作业热度、可播放项和带错题状态的题卡按章装配。"""
    weights = {w.chapter_id: w for w in homework_service.compute_chapter_homework_weights(conn, profile.slug)}
    cards = {}
    chapters = {c.id: c for c in profile.chapters if c.syllabus_status != "excluded"}
    for chapter in chapters.values():
        weight = weights[chapter.id]
        base = 100 if chapter.syllabus_status == "core" else 40
        cards[chapter.id] = SprintPartCard(
            part_index=0, chapter_id=chapter.id, chapter_code=chapter.chapter_code, title=chapter.title,
            syllabus_status=chapter.syllabus_status, importance=chapter.importance, mastery_status=chapter.mastery_status,
            passed=chapter.mastery_status == "mastered", key_points=chapter.key_points,
            question_patterns=chapter.question_patterns, homework_count=weight.homework_count,
            past_exam_count=weight.past_exam_count, teacher_priority_count=weight.teacher_priority_count,
            homework_heat=weight.homework_heat, heat_label=weight.heat_label,
            priority_weight=base + chapter.importance * 12 + weight.homework_heat * 0.6 + weight.teacher_priority_count * 8,
        )
    _attach_videos(conn, profile, cards, speed)
    # 复用题库的联表与反序列化，不受练习列表默认分页的限制。
    rows = conn.execute(quiz_service._QUESTIONS + """
        WHERE q.course_slug=? AND q.chapter_id IS NOT NULL AND q.source_origin IN ('homework','past_exam')
        ORDER BY CASE WHEN q.source_origin='homework' THEN q.is_teacher_priority ELSE 0 END DESC,
                 s.in_wrongbook DESC,q.id""", (profile.slug,))
    for row in rows:
        card = cards.get(row["chapter_id"])
        if card:
            questions = card.homework_questions if row["source_origin"] == "homework" else card.past_exam_questions
            questions.append(quiz_service._item(row))
    # 档案已按 sort_order、id 排序，稳定排序保留同权章节的授课先后。
    ordered = sorted(cards.values(), key=lambda c: (c.syllabus_status != "core", -c.priority_weight, -c.importance))
    for index, card in enumerate(ordered, 1):
        card.part_index = index
        items = card.must_watch_items
        items.sort(key=lambda i: (i.role != "primary", -i.priority_score, i.page, i.start_sec))
        card.has_video_coverage = bool(items or card.optional_items)
        card.raw_video_seconds = sum(i.raw_seconds for i in items)
        card.speed_video_seconds = sum(i.speed_seconds for i in items)
        if not card.passed:
            card.remaining_video_raw_seconds = sum(i.raw_seconds for i in items if not i.watched)
            card.remaining_video_speed_seconds = sum(i.speed_seconds for i in items if not i.watched)
            count = len(card.homework_questions) + len(card.past_exam_questions)
            card.estimated_practice_seconds = min(25 * 60, count * _SECONDS_PER_QUESTION)
            hours = chapters[card.chapter_id].estimated_hours
            if not card.has_video_coverage and 0 < hours < 25 / 60:
                # 纯做题的短章再按档案学时封顶，无题时保持零负荷。
                card.estimated_practice_seconds = min(card.estimated_practice_seconds, math.ceil(hours * 3600))
            card.total_speed_seconds = card.remaining_video_speed_seconds + card.estimated_practice_seconds
    return ordered


def _apply_budget(cards: list[SprintPartCard], summary: SprintSummary, minutes: int) -> None:
    """先划定动笔配额，再挑选整段放得下的视频和入选章的代表题。"""
    pending = [c for c in cards if not c.passed]
    count = sum(len(c.homework_questions) + len(c.past_exam_questions) for c in pending)
    ratio = 0.28 if count >= 10 else 0.25 if count >= 4 else 0.20
    seconds = minutes * 60
    practice = min(int(seconds * 0.30), max(60, round(seconds * ratio)))
    available = seconds - practice
    summary.budget_minutes, summary.budget_active = minutes, True
    summary.budget_practice_seconds, summary.budget_video_seconds = practice, available
    summary.budget_practice_ratio = practice / seconds
    candidates = []
    for card in cards:
        card.budget_included = False
        for item in [*card.must_watch_items, *card.optional_items, *card.drill_backup_items]:
            item.is_budget_selected = False
        if card.passed:
            continue
        for item in card.must_watch_items:
            value = card.priority_weight * (1.25 if item.item_type == "segment" else 1.0)
            value *= 1.15 if item.role == "primary" else 1.0
            item.value_density = (value + item.priority_score) / max(item.speed_seconds, 60)
            candidates.append((card, item))
    # 全部已看时允许复习；遇到超长项继续向后找能装入预算的候选。
    unseen = [(c, i) for c, i in candidates if not i.watched]
    for card, item in sorted(unseen or candidates, key=lambda pair: -pair[1].value_density):
        if item.speed_seconds <= available:
            item.is_budget_selected = card.budget_included = True
            available -= item.speed_seconds
            summary.budget_selected_video_count += 1

    practice_only = next((c for c in pending if c.syllabus_status == "core" and not c.has_video_coverage
                          and (c.homework_questions or c.past_exam_questions)), None)
    questions = [(c, q) for c in pending if c.budget_included or c is practice_only
                 for q in [*c.homework_questions, *c.past_exam_questions]]
    questions.sort(key=lambda pair: (not pair[1].is_teacher_priority, not pair[1].fsrs.in_wrongbook,
                                     pair[0].part_index, pair[1].id))
    for card, question in questions[:practice // _SECONDS_PER_QUESTION]:
        card.budget_included = True
        card.budget_question_ids.append(question.id)
        summary.budget_selected_question_count += 1
    summary.budget_note = (
        f"{minutes} 分钟急救计划：视频上限 {summary.budget_video_seconds / 60:g} 分钟，"
        f"入选 {summary.budget_selected_video_count} 项；动笔预留 {practice / 60:g} 分钟"
        f"（{summary.budget_practice_ratio:.0%}），安排 {summary.budget_selected_question_count} 道对应作业或真题。"
    )
    if not summary.budget_selected_question_count:
        summary.budget_note += "预留时间用于动笔整理或例题演练。"


def _sprint_summary(cards: list[SprintPartCard], speed: float, budget_minutes: int | None) -> SprintSummary:
    """从卡片的逐项折算结果汇总时长，保证顶部与章节显示一致。"""
    summary = SprintSummary(
        completed_parts=sum(c.passed for c in cards), total_parts=len(cards), playback_speed=speed,
        watched_video_items=sum(i.watched for c in cards for i in c.must_watch_items),
        total_video_items=sum(len(c.must_watch_items) for c in cards),
        total_raw_seconds=sum(c.raw_video_seconds for c in cards),
        total_speed_seconds=sum(c.speed_video_seconds for c in cards),
        remaining_raw_seconds=sum(c.remaining_video_raw_seconds for c in cards),
        remaining_video_speed_seconds=sum(c.remaining_video_speed_seconds for c in cards),
        remaining_practice_seconds=sum(c.estimated_practice_seconds for c in cards),
        remaining_speed_seconds=sum(c.total_speed_seconds for c in cards),
    )
    if budget_minutes is not None and budget_minutes > 0:
        _apply_budget(cards, summary, budget_minutes)
    return summary


def _read_task(row: sqlite3.Row) -> SprintTaskItem:
    """将数据库中的日期、章节列表与打卡记录还原为每日任务。"""
    return SprintTaskItem(
        id=row["id"],
        course_slug=row["course_slug"],
        day_index=row["day_index"],
        target_date=row["target_date"],
        title=row["title"],
        focus_chapters=json.loads(row["focus_chapters_json"]),
        action_items=json.loads(row["action_items_json"]),
        estimated_minutes=row["estimated_minutes"],
        completed=bool(row["completed"]),
        completed_at=row["completed_at"],
    )


def _chapter_group(chapters: list[ChapterNode], index: int, slots: int) -> list[ChapterNode]:
    """按顺序分配各章，章节较少时轮换重练，章节较多时均匀分组。"""
    if len(chapters) < slots:
        return [chapters[index % len(chapters)]] if chapters else []
    start = index * len(chapters) // slots
    end = (index + 1) * len(chapters) // slots
    return chapters[start:end]


def _make_plan(
    slug: str,
    chapters: list[ChapterNode],
    start: date,
    days: int,
    retrospective: bool,
) -> list[SprintTaskItem]:
    """先攻坚核心章节，再安排跨章练习，收尾阶段复盘套卷和错题。"""
    pending = [c for c in chapters if c.mastery_status != "mastered"]
    core = [c for c in pending if c.syllabus_status == "core"]
    optional = [c for c in pending if c.syllabus_status == "low_freq"]
    priority = core or pending or chapters
    core_days = days * 3 // 4
    review_days = min(2, days - core_days)
    practice_days = days - core_days - review_days
    plan = []
    for day in range(days):
        if day < core_days:
            focus = _chapter_group(priority, day, core_days)
            title = "考后重做核心题" if retrospective else "章节攻坚"
            actions = []
            for chapter in focus:
                # 再次轮到同一章时更换练习，避免重复第一轮题型。
                turn = day // len(priority)
                exercises = chapter.question_patterns or chapter.key_points
                prompt = exercises[turn % len(exercises)] if exercises else "重做本章例题"
                actions.append(f"{chapter.title}：{prompt}，记录卡点并订正。")
            if not actions:
                actions.append("核对考纲，用课堂例题整理待补知识点。")
        elif day < core_days + practice_days:
            focus = _chapter_group(optional or priority, day - core_days, practice_days)
            title = "跨章练习与薄弱点补练"
            actions = [f"{c.title}：从作业选一道变式题，写出解题步骤。" for c in focus]
            if not actions:
                actions.append("从最近的作业中选取易错题并限时重做。")
        elif day == days - review_days:
            focus = []
            title = "套卷模拟" if review_days == 2 else "套卷模拟与错题清零"
            actions = ["按考试要求独立限时完成一套题，对照答案逐题归因。"]
            if review_days == 1:
                actions.append("遮住答案重做错题，复核公式、条件与记号。")
        else:
            focus = []
            title = "错题清零"
            actions = ["重做模拟卷错题，复核易错条件和课堂记号。"]
        plan.append(SprintTaskItem(
            course_slug=slug,
            day_index=day + 1,
            target_date=(start + timedelta(days=day)).isoformat(),
            title=title,
            focus_chapters=[c.title for c in focus],
            action_items=actions,
            estimated_minutes=90,
        ))
    return plan


def _sprint_plan(
    conn: sqlite3.Connection,
    slug: str,
    chapters: list[ChapterNode],
    start: date,
    remaining: int | None,
    retrospective: bool,
    regenerate: bool,
    excluded_titles: set[str],
) -> list[SprintTaskItem]:
    """沿用已落库日程，发现待办含不考章节时只更新未完成的任务。"""
    query = "SELECT * FROM sprint_tasks WHERE course_slug=? ORDER BY day_index"
    def needs_refresh(rows):
        """打卡历史可以保留当时的考纲，只有待办引用已排除章节才需重排。"""
        return any(not row["completed"] and excluded_titles.intersection(json.loads(row["focus_chapters_json"]))
                   for row in rows)

    if not regenerate:
        rows = conn.execute(query, (slug,)).fetchall()
        if rows and not needs_refresh(rows):
            return [_read_task(row) for row in rows]
    else:
        ensure_course_mutable(conn, slug)
    with conn:
        # 在写锁内复核，避免并发首次访问以不同参考日期生成两套日程。
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if regenerate:
            conn.execute("DELETE FROM sprint_tasks WHERE course_slug=?", (slug,))
        rows = conn.execute(query, (slug,)).fetchall()
        if not rows:
            days = 7 if retrospective or remaining is None else max(3, min(14, remaining))
            tasks = _make_plan(slug, chapters, start, days, retrospective)
            conn.executemany(
                """INSERT INTO sprint_tasks
                    (course_slug, day_index, target_date, title, focus_chapters_json,
                     action_items_json, estimated_minutes)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                [
                    (slug, task.day_index, task.target_date, task.title,
                     json.dumps(task.focus_chapters, ensure_ascii=False),
                     json.dumps(task.action_items, ensure_ascii=False), task.estimated_minutes)
                    for task in tasks
                ],
            )
            rows = conn.execute(query, (slug,)).fetchall()
        elif needs_refresh(rows):
            tasks = _make_plan(slug, chapters, date.fromisoformat(rows[0]["target_date"]), len(rows), retrospective)
            conn.executemany("""UPDATE sprint_tasks SET title=?,focus_chapters_json=?,action_items_json=?,
                              estimated_minutes=? WHERE course_slug=? AND day_index=? AND completed=0""",
                             [(task.title, json.dumps(task.focus_chapters, ensure_ascii=False),
                               json.dumps(task.action_items, ensure_ascii=False), task.estimated_minutes, slug,
                               task.day_index) for task, row in zip(tasks, rows) if not row["completed"]])
            rows = conn.execute(query, (slug,)).fetchall()
    return [_read_task(row) for row in rows]


def _deep_route(slug: str, chapters: list[ChapterNode]) -> list[SprintTaskItem]:
    """以各章的前置知识、推导和拓展练习组成三个伴学阶段。"""
    route = []
    stages = [
        ("补足前置知识", "deep_prerequisites"),
        ("重建原理推导", "deep_derivations"),
        ("完成拓展练习", "deep_extensions"),
    ]
    for index, (title, field) in enumerate(stages, start=1):
        actions = []
        focus = []
        for chapter in chapters:
            points = getattr(chapter, field)
            if points:
                focus.append(chapter.title)
                actions.extend(f"{chapter.title}：{point}" for point in points)
        route.append(SprintTaskItem(
            course_slug=slug, day_index=index, title=title, focus_chapters=focus,
            action_items=actions, estimated_minutes=30 * len(actions),
        ))
    return route


def build_study_mode_view(
    conn: sqlite3.Connection,
    slug: str,
    mode: StudyMode,
    reference_date: date | None = None,
    regenerate_tasks: bool = False,
    speed: float | None = None,
    budget_minutes: int | None = None,
) -> StudyModeView:
    """按考纲生成速通闯关或伴学视图，临时倍速与预算仅用于当前请求。"""
    if mode not in ("sprint", "deep"):
        raise ValueError("学习模式必须为 sprint 或 deep")
    # 章节、题卡、热度与观看记录来自同一读快照，随后再按需生成任务。
    with nullcontext() if conn.in_transaction else conn:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        profile = load_course_profile(conn, slug)
        if profile is None:
            raise KeyError(f"课程不存在：{slug}")
        playback = get_course_sprint_speed(conn, slug) if speed is None else _checked_speed(speed)
        cards = _sprint_cards(conn, profile, playback) if mode == "sprint" else []
    summary = _sprint_summary(cards, playback, budget_minutes if mode == "sprint" else None)

    today = reference_date or date.today()
    try:
        remaining = (date.fromisoformat(profile.exam_date) - today).days
    except ValueError:
        remaining = None
    past = remaining is not None and remaining < 0
    chapters = sorted(profile.chapters, key=lambda c: c.sort_order)
    patterns = []
    pruned = []
    completed = 0
    task_count = 0
    if mode == "sprint":
        visible = sorted(
            (c for c in chapters if c.syllabus_status != "excluded"),
            key=lambda c: (c.syllabus_status != "core", -c.importance, c.sort_order),
        )
        pruned = [c for c in chapters if c.syllabus_status == "excluded"]
        for chapter in visible:
            if chapter.syllabus_status == "core":
                patterns.extend(
                    HighFreqPattern(
                        chapter_id=chapter.id, chapter_title=chapter.title, pattern=pattern,
                        mastery_status=chapter.mastery_status,
                        evidence_count=len(chapter.evidence_items),
                    )
                    for pattern in dict.fromkeys(chapter.question_patterns)
                )
        plan = _sprint_plan(conn, slug, visible, today, remaining,
                            past or profile.status == "completed", regenerate_tasks, {c.title for c in pruned})
        completed = sum(task.completed for task in plan)
        task_count = len(plan)
    else:
        visible = [
            c.model_copy(update={"study_note": "本校不考·体系拓展"})
            if c.syllabus_status == "excluded" else c for c in chapters
        ]
        plan = _deep_route(slug, visible)

    return StudyModeView(
        course_slug=slug, mode=mode, days_remaining=remaining, is_past_exam=past,
        visible_chapters=visible, pruned_chapters=pruned, high_freq_patterns=patterns,
        daily_plan=plan, sprint_parts=cards, sprint_summary=summary, playback_speed=playback,
        metrics=ModeMetrics(
            saved_hours=sum(c.estimated_hours for c in pruned),
            completion_rate=round(100 * completed / task_count, 2) if task_count else 0,
            visible_count=len(visible), pruned_count=len(pruned),
            completed_tasks=completed, total_tasks=task_count,
        ),
    )


def toggle_sprint_task(
    conn: sqlite3.Connection, slug: str, task_id: int, completed: bool,
) -> SprintTaskItem:
    """按课程与任务编号打卡或撤回，重复打卡保留首次完成时间。"""
    ensure_course_mutable(conn, slug)
    timestamp = datetime.now(timezone.utc).isoformat() if completed else ""
    with conn:
        row = conn.execute(
            """UPDATE sprint_tasks SET completed=?,
                      completed_at=CASE WHEN completed=1 AND ?=1 THEN completed_at ELSE ? END
                WHERE course_slug=? AND id=? RETURNING *""",
            (int(completed), int(completed), timestamp, slug, task_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"课程 {slug} 中未找到任务 {task_id}")
    return _read_task(row)

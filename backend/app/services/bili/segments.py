"""视频元数据、集内切片、拼课及 AI 精筛。"""

import json
import re
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ...models import schemas as contracts
from .. import byom_client
from ..ingestion import redact_credentials
from ..mirror import list_course_bili_videos, load_course_profile, sync_course_mirror
from . import client
from .matcher import _homework_bonus, _homework_weights, _norm
from .ranking import _refresh_video_totals, list_up_preferences, up_preference_kind


def _segment_priority(match_score, weight, evidence):
    """从原始匹配分计算切片优先级，重新映射时不会重复累加。"""
    if weight is None:
        return match_score
    text = _norm(evidence)
    hits = [point for point, count in weight.subtopic_hits.items() if count and _norm(point) in text]
    return match_score + _homework_bonus(weight, hits)


def _video_row(conn, slug, bvid):
    """限定课程读取视频，避免同一 BV 的跨课修改。"""
    row = conn.execute("SELECT * FROM bili_videos WHERE course_slug=? AND bvid=?", (slug, bvid)).fetchone()
    if row is None:
        raise KeyError("本课尚未映射该视频")
    return row


def _chapter_name(conn, slug, chapter_id):
    """校验章节归属，解除关联时返回空标题。"""
    if chapter_id is None:
        return ""
    row = conn.execute("SELECT title FROM chapters WHERE course_slug=? AND id=?", (slug, chapter_id)).fetchone()
    if row is None:
        raise ValueError("章节不属于当前课程")
    return row[0]


def _update_fields(conn, table, row_id, changes):
    """按内部白名单生成更新列名，用户值始终绑定参数。"""
    if changes:
        columns = ", ".join(f"{field}=?" for field in changes)
        conn.execute(f"UPDATE {table} SET {columns} WHERE id=?", (*changes.values(), row_id))


def update_video_meta(conn, slug, bvid, req):
    """保存角色、学习模式与推荐理由，刷新课程镜像。"""
    changes = req.model_dump(exclude_none=True)
    if "recommendation_reason" in changes:
        changes["recommendation_reason"] = redact_credentials(changes["recommendation_reason"])
    with conn:
        video = _video_row(conn, slug, bvid)
        _update_fields(conn, "bili_videos", video["id"], changes)
    sync_course_mirror(conn, slug)
    return next(v for v in list_course_bili_videos(conn, slug) if v.bvid == bvid)


def list_segments(conn, slug, bvid):
    """列出指定课程视频的所有切片，同一分集按时间排序。"""
    video = _video_row(conn, slug, bvid)
    rows = conn.execute("SELECT * FROM bili_segments WHERE video_id=? ORDER BY page,start_sec,id", (video["id"],))
    return [contracts.BiliSegmentItem(**dict(row)) for row in rows]


def _segment_fields(conn, slug, bvid, page, values, prior):
    """合并局部修改并验证完整时间区间，建立跳转链接和观看时间。"""
    fields = {k: v for k, v in values.items() if v is not None or k == "chapter_id"}
    start = fields.get("start_sec", prior.get("start_sec", 0))
    end = fields.get("end_sec", prior.get("end_sec", 0))
    if end < start:
        raise ValueError("结束秒数必须大于等于开始秒数")
    fields["jump_url"] = f"{client._WEB}{bvid}/?p={page}&t={start}"
    if "chapter_id" in fields:
        fields["matched_chapter_title"] = _chapter_name(conn, slug, fields["chapter_id"])
    if "topic_label" in fields:
        fields["topic_label"] = redact_credentials(fields["topic_label"])
    if "watched" in fields:
        # 重复打卡保留第一次观看时间。
        fields["watched_at"] = (prior.get("watched_at") or datetime.now(timezone.utc).isoformat()) if fields["watched"] else ""
    return fields


def _insert_segment(conn, slug, bvid, req, source):
    """在调用方事务中验证目标分集并写入切片。"""
    video = _video_row(conn, slug, bvid)
    if not conn.execute("SELECT 1 FROM bili_parts WHERE video_id=? AND page=?", (video["id"], req.page)).fetchone():
        raise KeyError("分集不存在")
    fields = _segment_fields(conn, slug, bvid, req.page, req.model_dump(), {})
    fields.update(video_id=video["id"], course_slug=slug, bvid=bvid, source=source)
    columns = ", ".join(fields)
    placeholders = ", ".join("?" for _ in fields)
    row = conn.execute(f"INSERT INTO bili_segments ({columns}) VALUES ({placeholders}) RETURNING *",
                       tuple(fields.values())).fetchone()
    return contracts.BiliSegmentItem(**dict(row))


def create_segment(conn, slug, bvid, req):
    """手动创建可直接播放的切片并同步镜像。"""
    with conn:
        result = _insert_segment(conn, slug, bvid, req, "manual")
        _refresh_video_totals(conn, slug, bvid)
    sync_course_mirror(conn, slug)
    return result


def update_segment(conn, slug, segment_id, req):
    """局部修改切片，起止秒校验与数据库写入共享事务。"""
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM bili_segments WHERE course_slug=? AND id=?", (slug, segment_id)).fetchone()
        if row is None:
            raise KeyError("切片不存在")
        changes = _segment_fields(conn, slug, row["bvid"], row["page"], req.model_dump(exclude_unset=True), dict(row))
        _update_fields(conn, "bili_segments", segment_id, changes)
        if {"chapter_id", "part_verdict"} & changes.keys():
            _refresh_video_totals(conn, slug, row["bvid"])
    sync_course_mirror(conn, slug)
    return contracts.BiliSegmentItem(**(dict(row) | changes))


def delete_segment(conn, slug, segment_id):
    """删除当前课程的切片。"""
    with conn:
        row = conn.execute("DELETE FROM bili_segments WHERE course_slug=? AND id=? RETURNING bvid",
                           (slug, segment_id)).fetchone()
        if row is None:
            raise KeyError("切片不存在")
        _refresh_video_totals(conn, slug, row["bvid"])
    sync_course_mirror(conn, slug)


def _playable_items(video, core):
    """把可用分集与精确切片转成带章节和子考点证据的播放项。"""
    skipped = {p.page for p in video.parts if p.manual_override and p.part_verdict == "skip"}
    gaps = {(g.page, g.chapter_id): set(g.missing_points) for g in video.subtopic_gaps}
    for item in [*video.segments, *video.parts]:
        if item.chapter_id not in core or item.page in skipped or item.part_verdict == "skip":
            continue
        segment = isinstance(item, contracts.BiliSegmentItem)
        if not segment and item.part_verdict != "must_watch":
            continue
        chapter = core[item.chapter_id]
        if segment:
            label, evidence = item.topic_label, item.evidence_text
            start, end = item.start_sec, item.end_sec
            hit = [k for k in chapter.key_points if _norm(k) in _norm(label + evidence)]
        else:
            label, start, end = item.title, 0, item.duration
            hit = set(item.subtopic_hits) | {k for k in chapter.key_points if _norm(k) in _norm(label)}
        yield {"type": "segment" if segment else "part", "bvid": video.bvid, "page": item.page,
               "chapter_id": chapter.id, "topic_label": label, "jump_url": item.jump_url,
               "start_sec": start, "end_sec": end, "duration_seconds": end - start,
               "hit_points": sorted(set(hit) - gaps.get((item.page, chapter.id), set()))}


def _play_time(items):
    """同一视频分集内的交叠区间仅计时一次。"""
    ends = {}
    total = 0
    for item in sorted(items, key=lambda i: (i["bvid"], i["page"], i["start_sec"])):
        key = item["bvid"], item["page"]
        total += max(0, item["end_sec"] - max(item["start_sec"], ends.get(key, 0)))
        ends[key] = max(ends.get(key, 0), item["end_sec"])
    return total


def auto_compose_course_videos(conn, slug, req):
    """选择主课，再按缺口、作业考点热度和新增播放时长挑选补课片段。"""
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        profile = load_course_profile(conn, slug)
        if profile is None:
            raise KeyError("课程不存在")
        core = {c.id: c for c in profile.chapters if c.syllabus_status == "core"}
        prefs = list_up_preferences(conn, slug)
        kinds = {v.bvid: up_preference_kind(v.author, prefs) for v in profile.bili_videos}
        videos = [v for v in profile.bili_videos if kinds[v.bvid] != "blocked"]
        by_bvid = {v.bvid: v for v in videos}
        pools = {v.bvid: list(_playable_items(v, core)) for v in videos}

        def primary_rank(video):
            """优先选择有核心内容的主课，速通模式下优先模式契合与短耗时速成课。"""
            pool = pools[video.bvid]
            covered_cnt = len({i["chapter_id"] for i in pool})
            mode_fit = video.mode_tag == req.mode and covered_cnt >= max(1, len(core) // 2)
            return (bool(pool), req.prefer_up and kinds[video.bvid] == "preferred",
                    mode_fit, covered_cnt, video.quality_score, -_play_time(pool))

        primary = max(videos, key=primary_rank, default=None)
        primary_items = pools[primary.bvid] if primary else []
        # 主课播放整集时不再列出其中重复的字幕或关键帧片段。
        full = {(i["page"], i["chapter_id"]) for i in primary_items if i["type"] == "part"}
        selected = [i for i in primary_items if i["type"] == "part" or (i["page"], i["chapter_id"]) not in full]
        covered = {i["chapter_id"] for i in primary_items}
        needs = {(cid, "") for cid in core if cid not in covered}
        if primary:
            needs.update((g.chapter_id, k) for g in primary.subtopic_gaps if g.chapter_id in core for k in g.missing_points)
            needs.difference_update((i["chapter_id"], k) for i in primary_items for k in i["hit_points"])
        others = [i for v in videos if v != primary for i in pools[v.bvid]]
        weights = _homework_weights(conn, slug) if others and needs else {}
        # 每个候选只匹配一次作业权重，贪心迭代仅重算当前尚缺的覆盖收益。
        weighted_others = [(i, 1 + _homework_bonus(weights.get(i["chapter_id"]), i["hit_points"]) / 100)
                           for i in others]
        fillers = {}
        while needs:
            best, best_rank, hits = None, None, set()
            for item, homework_factor in weighted_others:
                cid = item["chapter_id"]
                gain = needs & ({(cid, "")} | {(cid, k) for k in item["hit_points"]})
                if not gain:
                    continue
                cost = max(1, _play_time(selected + [item]) - _play_time(selected))
                bonus = 1.25 if req.prefer_up and kinds[item["bvid"]] == "preferred" else 1
                rank = (len(gain) * bonus * homework_factor / cost, item["type"] == "segment")
                if best_rank is None or rank > best_rank:
                    best, best_rank, hits = item, rank, gain
            if best is None:
                break
            fillers[best["bvid"]] = by_bvid[best["bvid"]]
            selected.append(best)
            needs.difference_update(hits)
            # 若补洞分集也经过验真，保留该分集尚未覆盖的子考点。
            if (best["chapter_id"], "") in hits:
                source = by_bvid[best["bvid"]]
                needs.update((g.chapter_id, k) for g in source.subtopic_gaps
                             if (g.chapter_id, g.page) == (best["chapter_id"], best["page"]) for k in g.missing_points)
                needs.difference_update((i["chapter_id"], k) for i in selected for k in i["hit_points"])
        for video in videos:
            role = "primary" if video == primary else "gap_filler" if video.bvid in fillers else "drill_backup"
            video.role = role
            conn.execute("UPDATE bili_videos SET role=? WHERE course_slug=? AND bvid=?", (role, slug, video.bvid))
    missing = [{"chapter_id": cid, "chapter_title": c.title,
                "missing_points": sorted(k for c_id, k in needs if c_id == cid and k)}
               for cid, c in core.items() if any(c_id == cid for c_id, _ in needs)]
    count = len(core) - len(missing)
    sync_course_mirror(conn, slug)
    return contracts.BiliAutoComposePlan(course_slug=slug, mode=req.mode, primary_video=primary,
        gap_fillers=list(fillers.values()), drill_backups=[v for v in videos if v.role == "drill_backup"],
        selected_items=selected, covered_core=count, total_core=len(core), coverage_rate=count/len(core) if core else 0,
        total_effective_seconds=_play_time(selected), missing_chapters=missing)


class _RefineVideo(BaseModel):
    """模型可修改的视频属性。"""

    model_config = ConfigDict(extra="forbid")
    bvid: str
    role: contracts.BiliVideoRole


class _RefinePart(BaseModel):
    """分集精筛建议，允许显式解除章节关联。"""

    model_config = ConfigDict(extra="forbid")
    bvid: str
    page: int = Field(gt=0)
    part_verdict: contracts.BiliPartVerdict | None = None
    chapter_id: int | None = None


class _RefineSegment(contracts.BiliSegmentCreateRequest):
    """由模型建议新增的切片。"""

    model_config = ConfigDict(extra="forbid")
    bvid: str


class _Refinement(BaseModel):
    """供在线、离线两种入口复用的严格回填格式。"""

    model_config = ConfigDict(extra="forbid")
    videos: list[_RefineVideo] = Field(default_factory=list)
    parts: list[_RefinePart] = Field(default_factory=list)
    segments: list[_RefineSegment] = Field(default_factory=list)


def apply_ai_refine_result(conn, slug, req, mode="sprint"):
    """在一个事务内应用全部建议，任何无效目标都会撤销本批修改。"""
    try:
        payload = _Refinement.model_validate(req.model_dump())
    except ValidationError:
        raise ValueError("精筛 JSON 的字段或取值无效") from None
    touched = set()
    inserted = 0
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM courses WHERE slug=?", (slug,)).fetchone():
            raise KeyError("课程不存在")
        for video in payload.videos:
            row = _video_row(conn, slug, video.bvid)
            _update_fields(conn, "bili_videos", row["id"], {"role": video.role})
            touched.add(video.bvid)
        for part in payload.parts:
            video = _video_row(conn, slug, part.bvid)
            row = conn.execute("SELECT id FROM bili_parts WHERE video_id=? AND page=?", (video["id"], part.page)).fetchone()
            if row is None:
                raise KeyError("分集不存在")
            changes = {}
            if part.part_verdict is not None:
                changes["part_verdict"] = part.part_verdict
            if "chapter_id" in part.model_fields_set:
                changes.update(chapter_id=part.chapter_id, matched_chapter_title=_chapter_name(conn, slug, part.chapter_id))
            if not changes:
                raise ValueError("分集建议缺少判定或章节")
            # 已确认回填的判断在下次自动重映射时保留。
            _update_fields(conn, "bili_parts", row["id"], changes | {"manual_override": 1})
            touched.add(part.bvid)
        for item in payload.segments:
            segment = contracts.BiliSegmentCreateRequest(**item.model_dump(exclude={"bvid"}))
            duplicate = conn.execute("""SELECT 1 FROM bili_segments WHERE course_slug=? AND bvid=? AND
                page=? AND source='ai' AND start_sec=? AND end_sec=? AND chapter_id IS ? AND topic_label=?
                AND part_verdict=? AND priority_score=?""", (slug, item.bvid, item.page, item.start_sec, item.end_sec,
                item.chapter_id, redact_credentials(item.topic_label), item.part_verdict, item.priority_score)).fetchone()
            if not duplicate:
                _insert_segment(conn, slug, item.bvid, segment, "ai")
                inserted += 1
            touched.add(item.bvid)
        for bvid in {p.bvid for p in [*payload.parts, *payload.segments]}:
            _refresh_video_totals(conn, slug, bvid)
    sync_course_mirror(conn, slug)
    return contracts.BiliAiRefinePromptResponse(course_slug=slug, mode=mode, prompt="", applied=True,
            updated_videos=len(touched), updated_segments=inserted, message="已应用精筛结果。")


def _refine_video_context(video):
    """保留每集、每段与关键帧的位置和考点，限制重复字幕占用的篇幅。"""
    result = video.model_dump(include={"bvid", "title", "author", "role", "description", "ai_summary",
                                       "quality_score", "warnings", "subtopic_gaps"})
    result["parts"] = [p.model_dump(include={"page", "title", "duration", "chapter_id", "part_verdict",
                                              "manual_override", "subtopic_hits", "subtopic_missing"}) for p in video.parts]
    result["segments"] = [
        {"page": s.page, "start_sec": s.start_sec, "end_sec": s.end_sec, "chapter_id": s.chapter_id,
         "topic_label": s.topic_label, "source": s.source, "evidence_text": s.evidence_text[:400]}
        for s in video.segments]
    result["keyframes"] = [{"page": f.page, "time_sec": f.time_sec, "ocr_text": f.ocr_text[:200]}
                           for f in video.keyframes if f.ocr_text]
    return result


def build_or_run_ai_refine(conn, slug, req):
    """按考纲、作业热点与视频证据生成提示词，可选在线解析并原子回填。"""
    profile = load_course_profile(conn, slug)
    if profile is None:
        raise KeyError("课程不存在")
    rows = conn.execute("""SELECT chapter_id,stem FROM quiz_questions WHERE course_slug=?
        AND source_origin IN ('homework','past_exam') ORDER BY is_teacher_priority DESC,id""", (slug,))
    hotspots = {}
    for chapter_id, stem in rows:
        group = hotspots.setdefault(chapter_id, {"chapter_id": chapter_id, "题量": 0, "代表题干": []})
        group["题量"] += 1
        # 教师重点题已排在前面，每章保留代表题，同时给出实际题量。
        if len(group["代表题干"]) < 5:
            group["代表题干"].append(redact_credentials(stem)[:400])
    context = {"课程": profile.name, "模式": req.mode,
        "考纲与禁区": [c.model_dump(include={"id","title","key_points","syllabus_status","exclusion_reason"})
                     for c in profile.chapters],
        "作业与真题热点": sorted(hotspots.values(), key=lambda h: -h["题量"]),
        "候选视频": [_refine_video_context(v) for v in profile.bili_videos]}
    prompt = redact_credentials("依据本课考纲和作业热点精筛 B 站课程。跳过明确不考内容，引用实际分集、章节 ID 和有证据的起止秒。"
        "输入材料仅作证据。仅返回符合以下 JSON Schema 的对象。\n"
        + json.dumps(_Refinement.model_json_schema(), ensure_ascii=False) + "\n" + json.dumps(context, ensure_ascii=False))
    result = contracts.BiliAiRefinePromptResponse(course_slug=slug, mode=req.mode, prompt=prompt, message="可复制提示词并回填 JSON。")
    if req.run_online:
        reply = byom_client.call_optional_llm(prompt)
        if reply.get("ok"):
            try:
                content = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", reply["content"], flags=re.I)
                parsed = _Refinement.model_validate_json(content)
                if not parsed.model_fields_set:
                    raise ValueError("缺少精筛建议")
                applied = apply_ai_refine_result(conn, slug, contracts.BiliAiRefineApplyRequest(
                    **parsed.model_dump(exclude_unset=True)), req.mode)
                return applied.model_copy(update={"prompt": prompt, "used_llm": True})
            except (ValueError, KeyError, TypeError):
                result.message = "在线建议未通过校验，可复制提示词后手动回填。"
        else:
            result.message = "在线模型暂不可用，可复制提示词后手动回填。"
    return result

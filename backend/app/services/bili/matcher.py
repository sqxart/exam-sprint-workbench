"""章节术语匹配、分集映射与时间轴目录。"""

import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

from ... import config
from ...models.schemas import (
    BiliExclusionBoundaryRule, BiliMatchRules, BiliPartMapping, BiliPartProgressRequest,
    BiliSearchCandidate, BiliVideoMapping, ChapterNode, StudyMode,
)
from ..ingestion import redact_credentials
from ..mirror import list_course_bili_videos, load_course_profile, sync_course_mirror
from . import client
from .match_rules import (
    builtin_boundary_pairs, builtin_topic_lines, compile_match_rules, default_global_match_rules,
    load_course_match_rules, rescore_course_bili_videos, save_course_match_rules,
    suggest_course_match_rules,
)
from .ranking import (
    _assess, _import_scope_evidence, _norm, _recommendations, _refresh_video_totals, _seed_choice,
    list_up_preferences,
)


_TIMESTAMP = re.compile(r"(?<![\d:])(?:\d{1,2}:)?\d{1,2}:[0-5]\d(?![\d:])")


def extract_timestamp_toc(description, comments, duration_seconds):
    """解析目录中的前置或后置时间戳，以后一条起点作为本段终点。"""
    entries = {}
    for text in [description or "", *client._comment_texts(comments)]:
        for line in text.splitlines():
            stamps = list(_TIMESTAMP.finditer(line))
            suffix_times = bool(stamps and line[:stamps[0].start()].strip() and
                                not line[stamps[-1].end():].strip(" \t、，,;；：:-—【】（）()[]"))
            for index, stamp in enumerate(stamps):
                start = client._seconds(stamp.group())
                # 总时长未知时，最后一个时间戳仅作定位点。
                if duration_seconds and start >= duration_seconds:
                    continue
                right = stamps[index + 1].start() if index + 1 < len(stamps) else len(line)
                left = stamps[index - 1].end() if index else 0
                topic = line[left:stamp.start()] if suffix_times else line[stamp.end():right]
                topic = topic.strip(" \t、，,;；：:-—【】（）()[]")
                if topic:
                    entries.setdefault(start, topic)
    starts = sorted(entries)
    return [{"start_sec": start, "end_sec": starts[i+1] if i+1 < len(starts) else duration_seconds or start,
             "topic_label": entries[start]} for i, start in enumerate(starts)]


def _book_terms(conn, profile):
    """收集当前课程声明的书名、作者与版次线索。"""
    texts = [profile.textbook]
    for row in conn.execute("SELECT title,authors,edition FROM course_textbooks WHERE course_slug=?", (profile.slug,)):
        texts.extend(row)
    terms = set()
    for value in texts:
        terms.update(t for t in re.split(r"[\W_]+", value) if len(t) >= 2)
        terms.update(re.findall(r"浙大|浙江大学|盛骤|屈婉玲|左孝凌|同济|第[一二三四五六七八九十\d]+版", value))
    if terms & {"浙大", "浙江大学"}:
        terms.update(("浙大", "浙江大学"))
    return terms


# 兼容导出内置预设展开后的常量；运行时默认读取课程级 BiliMatchRules。
_TOPICS = builtin_topic_lines()
_GROUPS = [tuple(line.split()) for line in _TOPICS]
_OVERVIEW = re.compile("绪论|导学|导读|总复习|复习串讲|课程介绍|课程说明|考前串讲|学习指南")
_GENERIC = {"方法", "定义", "计算", "基本", "性质", "例题", "习题", "分析", "应用", "考试", "第一章",
            "第二章", "第三章", "基本概念", "及其", "问题", "公式", "专题", "分布"}
_BOUNDARIES = builtin_boundary_pairs()


def _boundary_term_hit(title: str, terms: list[str]) -> str:
    """按长度降序检查标题是否命中排雷短语，保留斜杠和根号等精确数学符号。"""
    literal = unicodedata.normalize("NFKC", title).lower().replace(" ", "")
    normalized = _subject_tokens(title)
    for term in sorted(terms, key=len, reverse=True):
        if len(term) < 2:
            continue
        if any(ch in term for ch in "/√"):
            hit = unicodedata.normalize("NFKC", term).lower() in literal
        else:
            hit = _norm(term) in normalized
        if hit:
            return term
    return ""


def _exclusion_hit(title, chapter, boundaries=None):
    """在本校已有排除章节内寻找明确边界，普通词干重合仅用于正向推荐。"""
    scope = _subject_tokens(chapter.title)
    active = default_global_match_rules().exclusion_boundaries if boundaries is None else boundaries
    terms = []
    for item in active:
        anchors = item.anchors if isinstance(item, BiliExclusionBoundaryRule) else item[0].split()
        variants = item.variants if isinstance(item, BiliExclusionBoundaryRule) else item[1].split()
        if anchors and any(_norm(a) in scope for a in anchors):
            terms.extend(variants)
    if not terms:
        terms = [chapter.title, *chapter.key_points]
    normalized = _subject_tokens(title)
    if re.sub(r"^(?:第?[\d一二三四五六七八九十]+[章节讲]?)", "", normalized) == "力学" and "力学" in scope:
        return "力学"
    return _boundary_term_hit(title, terms)


def _global_exclusion_hit(title: str, boundaries: list[BiliExclusionBoundaryRule]) -> tuple[str, str]:
    """检查未绑定特定排除章节的课程级通用超纲排除词。"""
    best_term = ""
    best_reason = ""
    for item in boundaries:
        if item.anchors or not item.variants:
            continue
        hit = _boundary_term_hit(title, item.variants)
        if hit and len(hit) > len(best_term):
            best_term = hit
            best_reason = item.reason
    return best_term, best_reason


def _subject_tokens(text):
    """识别代数单字主题，避免将环路、区域等词误判为代数。"""
    normalized = _norm(text)
    if re.search(r"(?:^|[\s、，,：:·\-\d章讲节])(?:群|环|域)(?:$|[\s、，,的与和论])|有限群|交换环|有限域", text):
        normalized += "群环域"
    if re.search(r"(?:^|[\d\s、])关系(?:$|[-：]|的基础)", text):
        normalized += "二元关系"
    if re.search(r"(?<![A-Za-z])(?:max|min)\s*[\(\[\{（]", text, re.I):
        normalized += "极大极小"
    return normalized


def _score(title, chapter, groups=None, boosts=None):
    """优先取章节名的独立命中，再用考点和题型补充同义词与短语证据。"""
    active_groups = _GROUPS if groups is None else groups
    active_boosts = default_global_match_rules().chapter_boosts if boosts is None else boosts
    weights = {}
    fields = [(chapter.title, 5), *((x, 4) for x in chapter.key_points), *((x, 3) for x in chapter.question_patterns)]
    for raw, weight in fields:
        subject = _subject_tokens(raw)
        for group in active_groups:
            if any(t in title for t in group) and any(t in subject for t in group):
                term = max((t for t in group if t in title), key=len)
                weights[term] = max(weights.get(term, 0), weight + int(term in subject))
        for word in re.split(r"[、与和及或，；：\s（）/]+", raw):
            term = _norm(word)
            if len(term) >= 2 and term in title and term not in _GENERIC and not term.isdecimal():
                weights[term] = max(weights.get(term, 0), weight + 1)
        # 对字典外的学科术语保留连续短语命中；较弱的短语仅供选看。
        for size in (5, 4, 3):
            matches = [title[i:i+size] for i in range(len(title)-size+1)
                       if title[i:i+size] in subject and title[i:i+size] not in _GENERIC
                       and re.fullmatch(r"[\u4e00-\u9fff]+", title[i:i+size])]
            if matches:
                term = matches[0]
                weights[term] = max(weights.get(term, 0), min(weight, size))
                break
    # 嵌套子串只算一次，避免长标题因同一证据重复加权。
    ranked = sorted(weights, key=lambda x: (weights[x], len(x)), reverse=True)
    hits = []
    for term in ranked:
        if not any(term in prior or prior in term for prior in hits):
            hits.append(term)
    if not hits:
        return 0, []
    score = weights[hits[0]] + 0.65 * sum(weights[x] for x in hits[1:3])
    # 应用课程级跨章加权与消歧规则（满足章节与标题条件时生效第一条）。
    chapter_norm = _norm(chapter.title)
    for rule in active_boosts:
        if rule.chapter_include and not all(_norm(k) in chapter_norm for k in rule.chapter_include):
            continue
        if any(_norm(k) in chapter_norm for k in rule.chapter_exclude):
            continue
        if rule.title_any and not any(_norm(k) in title for k in rule.title_any):
            continue
        if any(_norm(k) in title for k in rule.title_exclude):
            continue
        score += rule.bonus
        break
    return score, hits[:3]


def _course_terms(text):
    """从课程短句提取独立词组和连续中文短语，保留外语缩写。"""
    for word in re.findall(r"[\u4e00-\u9fff]+|[A-Za-z][A-Za-z0-9_-]+", text):
        for phrase in re.split(r"的|包括|以及|、|并且|与|使用|求解|根据|掌握|计算下列", word):
            phrase = _norm(phrase)
            if len(phrase) < 2 or phrase in _GENERIC:
                continue
            yield phrase, 1
            # 教师原话和题干未必有分词边界，允许用连续三至五字定位。
            if len(phrase) > 4 and not phrase.isascii():
                for size in (3, 4, 5):
                    for i in range(len(phrase)-size+1):
                        token = phrase[i:i+size]
                        if token not in _GENERIC:
                            yield token, 0.6


_COURSE_NOISE_TERMS = {
    "概率论", "数理统计", "离散数学", "大学物理", "数值分析", "计算方法", "马克思主义",
    "速成课", "期末考试", "期中考试", "不挂科", "同学们", "大家好", "知识点", "一个大题",
    "第四章", "第五章", "第六章", "第七章", "第八章", "第九章", "第十章", "max", "min",
}


def build_course_term_index(conn, profile, match_rules: BiliMatchRules | None = None):
    """按章节汇总考纲、教材、教师原话和作业真题的加权术语，并过滤跨章泛用词。"""
    index = {c.id: {} for c in profile.chapters}
    active_rules = match_rules if match_rules is not None else getattr(profile, "bili_match_rules", None)
    _, _, _, custom_noise = compile_match_rules(active_rules)
    course_stops = set(_COURSE_NOISE_TERMS) | custom_noise | {
        _norm(x) for x in (profile.name, profile.short_name) if x and len(_norm(x)) >= 2
    }

    def add(chapter_id, text, weight):
        """保留术语在该章的最强材料权重，忽略整门课通用的停用短语。"""
        terms = index.get(chapter_id)
        if terms is not None:
            for token, strength in _course_terms(text):
                if token in course_stops or any(stop in token for stop in course_stops if len(stop) >= 3):
                    continue
                terms[token] = max(terms.get(token, 0), weight * strength)

    for chapter in profile.chapters:
        for text in [chapter.title, *chapter.key_points, *chapter.question_patterns]:
            add(chapter.id, text, 4.8)
    for chapter_id, title in conn.execute("""SELECT matched_syllabus_chapter_id,title FROM textbook_chapters
                                           WHERE course_slug=?""", (profile.slug,)):
        add(chapter_id, title, 5.4)
    for chapter_id, quote in conn.execute("SELECT chapter_id,quote FROM evidence_items WHERE course_slug=?",
                                         (profile.slug,)):
        if chapter_id is None:
            # 无明确归章的原话，仅在引述了唯一章名时作为该章的补充词源。
            identified = [c.id for c in profile.chapters if _norm(c.title) in _norm(quote)]
            if len(identified) != 1:
                continue
            chapter_id = identified[0]
        add(chapter_id, quote, 5.0)
    stems_per_chapter = Counter()
    document_counts = defaultdict(Counter)
    for chapter_id, stem in conn.execute("""SELECT chapter_id,stem FROM quiz_questions WHERE course_slug=?
            AND chapter_id IS NOT NULL AND source_origin IN ('homework','past_exam')""", (profile.slug,)):
        stems_per_chapter[chapter_id] += 1
        document_counts[chapter_id].update({token for token, _ in _course_terms(stem)})
        add(chapter_id, stem, 5.4)
    # 剔除在多个章节普遍出现的通用词，避免掩盖单章独有术语。
    if len(index) >= 3:
        spread = Counter(token for terms in index.values() for token in terms)
        common = {token for token, freq in spread.items() if freq >= 3}
        for terms in index.values():
            for token in common:
                terms.pop(token, None)
    # 多道独立题目反复出现的词组优先；每章题量只用于打破相近分数。
    for chapter_id, count in stems_per_chapter.items():
        for term in index.get(chapter_id, {}):
            repeats = max(0, document_counts[chapter_id][term] - 1)
            index[chapter_id][term] += min(0.5, math.log1p(count)/4) + min(1.5, math.log1p(repeats))
    return index


def match_part_to_chapters(
    part_title: str,
    chapters: list[ChapterNode],
    mode: StudyMode,
    dynamic_terms=None,
    match_rules: BiliMatchRules | None = None,
) -> dict:
    """给出可追溯的最佳章节、分数和剪枝理由；考纲禁区与课程超纲排雷优先。"""
    groups, boundaries, boosts, _ = compile_match_rules(match_rules)
    title = _subject_tokens(part_title)
    ranked = []
    excluded_hits = []
    for chapter in chapters:
        weights = (dynamic_terms or {}).get(chapter.id, {})
        dynamic = max(((weight, term) for term, weight in weights.items() if term in title),
                      default=(0, ""))
        if chapter.syllabus_status == "excluded":
            term = _exclusion_hit(part_title, chapter, boundaries)
            if not term and dynamic[0] >= 4.5:
                # 预置或课程锚定的精确边界优先，避免宽词命中相邻的核心章节。
                scope = _subject_tokens(chapter.title)
                if not any(_norm(a) in scope for item in boundaries for a in item.anchors):
                    term = dynamic[1]
            if term:
                excluded_hits.append(((6, [term]), chapter))
        else:
            score, hits = _score(title, chapter, groups, boosts)
            if dynamic[0] > score:
                score, hits = dynamic[0], [dynamic[1]]
            ranked.append(((score, hits), chapter))
    excluded = max(excluded_hits, key=lambda item: len(item[0][1][0]), default=None)
    best = max(ranked, key=lambda item: item[0][0], default=None)
    if excluded and not (best and best[1].syllabus_status == "core" and best[0][0] > 2 * excluded[0][0]):
        best = excluded
    elif not excluded:
        global_term, global_reason = _global_exclusion_hit(part_title, boundaries)
        if global_term and not (best and best[1].syllabus_status == "core" and best[0][0] > 12):
            return dict(
                chapter_id=None,
                matched_chapter_title="课程超纲排雷",
                match_score=6.0,
                part_verdict="skip",
                reason=f"命中课程超纲排除词“{global_term}”。本校排除依据：{global_reason or '课程匹配规则标记为超纲/跳过。'}",
            )
    if not best or not best[0][0]:
        return dict(chapter_id=None, matched_chapter_title="", match_score=0.0, part_verdict="optional",
                    reason="标题缺少可定位到本校考点的术语，按需选看。")
    (score, hits), chapter = best
    reason = f"《{chapter.title}》命中“{'、'.join(hits)}”。"
    if chapter.syllabus_status == "excluded":
        verdict = "skip"
        reason += "本校排除依据：" + (chapter.exclusion_reason or "课程档案标记为不考。")
    elif _OVERVIEW.search(part_title):
        verdict = "optional"
        reason += "导学或综合复习，按需回顾。"
    elif chapter.syllabus_status == "low_freq" or score < (4.5 if mode == "sprint" else 4):
        verdict = "optional"
        reason += "低频考点或仅有弱匹配，补弱选看。"
    else:
        verdict = "must_watch"
        reason += "属于本校核心考点。"
    return dict(chapter_id=chapter.id, matched_chapter_title=chapter.title, match_score=round(score, 2),
                part_verdict=verdict, reason=reason)


def _homework_weights(conn, slug):
    """批量读取本课权重，延迟导入以复用作业服务的归章逻辑。"""
    from ..homework_service import compute_chapter_homework_weights
    return {w.chapter_id: w for w in compute_chapter_homework_weights(conn, slug)}


def _homework_bonus(weight, hit_points):
    """按章节热度、老师重点及命中的子考点题数增加收益。"""
    if weight is None:
        return 0.0
    return (weight.homework_heat * 0.25 + weight.teacher_priority_count * 4.0
            + sum(weight.subtopic_hits.get(point, 0) for point in hit_points) * 2.0)


def _save_timestamp_toc(conn, video_id, bvid, profile, first, mode, terms, bundle, match_rules=None):
    """将视频级时间目录绑定到首 P；重复映射更新已有目录项并保留打卡。"""
    from .segments import _segment_priority
    if not ("description" in bundle or "comments" in bundle):
        return
    toc = extract_timestamp_toc(bundle.get("description"), bundle.get("comments"), first.duration)
    weights = _homework_weights(conn, profile.slug) if toc else {}
    existing = {row["start_sec"]: row["id"] for row in conn.execute("""SELECT id,start_sec FROM bili_segments
                WHERE video_id=? AND page=? AND source='desc_comment'""", (video_id,first.page))}
    for item in toc:
        start, end, topic = item["start_sec"], item["end_sec"], item["topic_label"]
        match = match_part_to_chapters(topic, profile.chapters, mode, terms, match_rules)
        priority = _segment_priority(match["match_score"], weights.get(match["chapter_id"]), topic)
        data = (end,match["chapter_id"],match["matched_chapter_title"],topic,priority,match["part_verdict"],
                f"{client._WEB}{bvid}/?p={first.page}&t={start}",topic)
        old_id = existing.pop(start, None)
        if old_id is None:
            conn.execute("""INSERT INTO bili_segments(end_sec,chapter_id,matched_chapter_title,topic_label,priority_score,
                part_verdict,jump_url,evidence_text,video_id,course_slug,bvid,page,start_sec,source)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'desc_comment')""", (*data,video_id,profile.slug,bvid,first.page,start))
        else:
            conn.execute("""UPDATE bili_segments SET end_sec=?,chapter_id=?,matched_chapter_title=?,topic_label=?,
                         priority_score=?,part_verdict=?,jump_url=?,evidence_text=? WHERE id=?""", (*data,old_id))
    conn.executemany("DELETE FROM bili_segments WHERE id=? AND watched=0", [(i,) for i in existing.values()])


def map_and_save_video(conn, slug: str, bvid: str, mode: StudyMode = "sprint", source_origin: str = "bili_cli",
                       recommendation_reason: str = "", fetcher=None, l1_fetcher=None) -> BiliVideoMapping:
    """在一次事务内替换映射字段，保留同一分集的观看时间和笔记。"""
    if not client._BV.fullmatch(bvid) or mode not in ("sprint", "deep"):
        raise ValueError("视频编号或模式无效")
    detail = (fetcher or client.fetch_bili_video_detail_and_parts)(bvid)
    raw_parts = client._pages((detail or {}).get("parts"))
    if not raw_parts:
        raise ValueError("视频分集资料暂不可用")
    # 所有网络请求放在写事务外；注入的本地适配器也可直接提供 L1 字段。
    bundle = dict(detail)
    if (l1_fetcher or client.fetch_bili_video_l1_bundle is not client._CLI_L1_PROVIDER
            or (fetcher is None and client.fetch_bili_video_detail_and_parts is client._CLI_DETAIL_PROVIDER)):
        bundle.update((l1_fetcher or client.fetch_bili_video_l1_bundle)(bvid) or {})
    for field in ("author","description","ai_summary"):
        if field in bundle:
            bundle[field] = redact_credentials(str(bundle[field] or ""))
    recommendation_reason = redact_credentials(recommendation_reason)
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        profile = load_course_profile(conn, slug)
        if profile is None:
            raise KeyError("课程不存在")
        previous = next((v for v in profile.bili_videos if v.bvid == bvid), None)
        if previous and len(previous.parts) > 1 and detail.get("single_part_fallback"):
            return previous
        terms = build_course_term_index(conn, profile, profile.bili_match_rules)
        parts = [BiliPartMapping(page=p["page"], title=p["part"], duration=p["duration"], cid=p["cid"],
                                 **match_part_to_chapters(p["part"], profile.chapters, mode, terms, profile.bili_match_rules))
                 for p in raw_parts]
        duration = client._seconds(detail.get("duration_seconds") or detail.get("duration")) or sum(p.duration for p in parts)
        effective = sum(p.duration for p in parts if p.part_verdict == "must_watch")
        # 部分上游总时长按集舍入，使用足以容纳必看分集的总长。
        duration = max(duration, effective)
        video_id = conn.execute("""INSERT INTO bili_videos(course_slug,bvid,title,duration,author,play_count,
            mode_tag,source_origin,recommendation_reason,effective_duration,saved_duration,url,fetched_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(course_slug,bvid) DO UPDATE SET title=excluded.title,
            duration=excluded.duration,author=excluded.author,play_count=excluded.play_count,mode_tag=excluded.mode_tag,
            source_origin=excluded.source_origin,recommendation_reason=excluded.recommendation_reason,
            effective_duration=excluded.effective_duration,saved_duration=excluded.saved_duration,
            url=excluded.url,fetched_at=excluded.fetched_at RETURNING id""",
            (slug, bvid, detail.get("title") or bvid, duration, detail.get("author", ""), detail.get("play_count", 0),
             mode, source_origin, recommendation_reason, effective, duration-effective, client._WEB+bvid,
             detail.get("fetched_at") or datetime.now(timezone.utc).isoformat())).fetchone()[0]
        conn.executemany("""INSERT INTO bili_parts(video_id,bvid,page,title,duration,chapter_id,matched_chapter_title,
            match_score,part_verdict,reason,cid) VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(video_id,page) DO UPDATE SET
            bvid=excluded.bvid,title=excluded.title,duration=excluded.duration,
            cid=CASE WHEN excluded.cid>0 THEN excluded.cid ELSE cid END,
            chapter_id=CASE WHEN manual_override THEN chapter_id ELSE excluded.chapter_id END,
            matched_chapter_title=CASE WHEN manual_override THEN matched_chapter_title ELSE excluded.matched_chapter_title END,
            match_score=CASE WHEN manual_override THEN match_score ELSE excluded.match_score END,
            part_verdict=CASE WHEN manual_override THEN part_verdict ELSE excluded.part_verdict END,
            reason=CASE WHEN manual_override THEN reason ELSE excluded.reason END""",
            [(video_id, bvid, p.page, p.title, p.duration, p.chapter_id, p.matched_chapter_title, p.match_score,
              p.part_verdict, p.reason, p.cid) for p in parts])
        pages = {p.page for p in parts}
        if previous:
            for old in previous.parts:
                if old.page not in pages:
                    if old.watched or old.timestamp_notes or old.manual_override or any(s.page == old.page for s in previous.segments):
                        raise ValueError("上游分集清单缺少已打卡或带笔记的分集，已保留原映射")
                    conn.execute("DELETE FROM bili_parts WHERE video_id=? AND page=?", (video_id, old.page))
        candidate = BiliSearchCandidate(bvid=bvid,title=detail.get("title") or bvid,
                                        author=detail.get("author") or "",duration_seconds=duration,
                                        play_count=detail.get("play_count") or 0)
        # 上游暂时缺失详情时沿用旧 L1 证据，避免一次降级清空历史统计与目录。
        if previous:
            for field in ("like_count","coin_count","favorite_count","description","ai_summary"):
                bundle.setdefault(field, getattr(previous, field))
            if "comments" not in bundle:
                old_comments = conn.execute("SELECT comments_json FROM bili_videos WHERE id=?", (video_id,)).fetchone()[0]
                bundle["comments"] = json.loads(old_comments or "[]")
        assessment = _assess(candidate,bundle,mode,list_up_preferences(conn,slug),_book_terms(conn,profile),len(parts))
        conn.execute("""UPDATE bili_videos SET author=?,play_count=?,like_count=?,coin_count=?,favorite_count=?,
            quality_score=?,style_tags_json=?,textbook_match_note=?,warnings_json=?,is_preferred_up=?,role=?,
            description=?,ai_summary=?,comments_json=? WHERE id=?""",
            (assessment.author,assessment.play_count,assessment.like_count,assessment.coin_count,assessment.favorite_count,
             assessment.quality_score,json.dumps(assessment.style_tags,ensure_ascii=False),assessment.textbook_match_note,
             json.dumps([w.model_dump() for w in assessment.warnings],ensure_ascii=False),assessment.is_preferred_up,
             previous.role if previous else assessment.role_hint,bundle.get("description") or "",bundle.get("ai_summary") or "",
             json.dumps(client._comment_texts(bundle.get("comments")),ensure_ascii=False),video_id))
        _save_timestamp_toc(conn, video_id, bvid, profile, parts[0], mode, terms, bundle, profile.bili_match_rules)
        _refresh_video_totals(conn, slug, bvid)
        result = next(v for v in list_course_bili_videos(conn, slug) if v.bvid == bvid)
    sync_course_mirror(conn, slug)
    return result


def update_part_progress(conn, slug: str, bvid: str, page: int, req: BiliPartProgressRequest) -> BiliPartMapping:
    """独立更新观看状态和时间戳笔记；重复打卡保留首次观看时间。"""
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT p.id,p.watched_at FROM bili_parts p JOIN bili_videos v ON v.id=p.video_id
                              WHERE v.course_slug=? AND v.bvid=? AND p.page=?""", (slug, bvid, page)).fetchone()
        if row is None:
            raise KeyError("课程视频分集不存在")
        if req.watched is not None:
            when = (row["watched_at"] or datetime.now(timezone.utc).isoformat()) if req.watched else ""
            conn.execute("UPDATE bili_parts SET watched=?,watched_at=? WHERE id=?", (req.watched, when, row["id"]))
        if req.timestamp_notes is not None:
            notes = json.dumps([n.model_dump() | {"text": redact_credentials(n.text),
                               "time_label": redact_credentials(n.time_label)} for n in req.timestamp_notes],
                               ensure_ascii=False)
            conn.execute("UPDATE bili_parts SET timestamp_notes_json=? WHERE id=?", (notes, row["id"]))
        if "chapter_id" in req.model_fields_set:
            chapter = conn.execute("SELECT title FROM chapters WHERE course_slug=? AND id=?", (slug,req.chapter_id)).fetchone()
            if req.chapter_id is not None and chapter is None:
                raise ValueError("章节不属于当前课程")
            # 显式 null 用于解绑；省略字段则保留原章节。
            conn.execute("""UPDATE bili_parts SET chapter_id=?,matched_chapter_title=?,manual_override=1,
                         reason='人工调整章节',match_score=0 WHERE id=?""",
                         (req.chapter_id,chapter[0] if chapter else "",row["id"]))
        if req.part_verdict is not None:
            conn.execute("UPDATE bili_parts SET part_verdict=?,manual_override=1,reason='人工调整判定' WHERE id=?",
                         (req.part_verdict,row["id"]))
        if req.part_verdict is not None or "chapter_id" in req.model_fields_set:
            _refresh_video_totals(conn, slug, bvid)
        part = next(p for v in list_course_bili_videos(conn, slug) if v.bvid == bvid for p in v.parts if p.page == page)
    sync_course_mirror(conn, slug)
    return part


def import_recommended_md(conn, md_path: Path, slug_filter: str | None = None, fetcher=None) -> list[BiliVideoMapping]:
    """只读解析推荐清单，按课程去重，逐项保存成功获取的视频。"""
    lines = Path(md_path).read_text(encoding="utf-8-sig").splitlines()
    entries = _recommendations(lines)
    if slug_filter in (None, "discrete-math") and any(s == "discrete-math" for s, _ in entries):
        _import_scope_evidence(conn, lines, Path(md_path))
    results = []
    for (slug, bvid), (title, mode) in entries.items():
        if slug_filter and slug_filter != slug:
            continue
        try:
            results.append(map_and_save_video(conn, slug, bvid, mode, "recommended_md", title, fetcher))
        except ValueError:
            client._warn("recommendation", "video_unavailable")
    return results


def seed_real_bili_mappings(conn, recommended_md: Path | None = None) -> dict:
    """分别选择三门待考课的速通和伴学视频，再核对清单导入数量。"""
    summary = {"courses": {}, "missing": []}
    for slug in ("probability-a", "physics-a2", "marxism-basic"):
        profile = load_course_profile(conn, slug)
        used = set()
        for mode in ("sprint", "deep"):
            video = _seed_choice(conn, profile, mode, used) if profile else None
            if video is None:
                summary["missing"].append(f"{slug}/{mode}")
            else:
                used.add(video.bvid)
        summary["courses"][slug] = len(used)
    path = recommended_md or config.READONLY_REPLAY_ROOT / "B站网课推荐.md"
    if path.is_file():
        expected = _recommendations(path.read_text(encoding="utf-8-sig").splitlines())
        imported = import_recommended_md(conn, path)
        summary["recommended"] = len(imported)
        imported_ids = {v.bvid for v in imported}
        summary["missing"].extend(f"{s}/{bv}" for s, bv in expected if bv not in imported_ids)
        summary["missing"].extend(f"{v.bvid}/分集未核实" for v in imported if len(v.parts) == 1 and
                                  not client._cached("video:" + v.bvid))
    else:
        summary["recommended"] = 0
        summary["missing"].append("B站网课推荐.md")
    return summary

"""课程级 B 站分 P 匹配规则持久化、重算刷新与纯本地离线词条提取。"""

import json
import re
from collections import Counter
from datetime import datetime, timezone

from ...database import ensure_course_mutable
from ...models.schemas import (
    BiliChapterBoostRule,
    BiliExclusionBoundaryRule,
    BiliMatchRules,
    BiliMatchRulesSaveResponse,
    BiliMatchRulesSuggestRequest,
    BiliMatchRulesSuggestResponse,
    BiliMatchRulesUpdateRequest,
    BiliTopicGroupRule,
)
from ..ingestion import redact_credentials
from ..mirror import load_course_profile, sync_course_mirror
from .match_presets import (
    builtin_boundary_pairs,
    builtin_topic_lines,
    default_course_match_rules,
    default_global_match_rules,
    detect_preset_id,
)
from .ranking import _norm, _refresh_video_totals

MATCH_RULES_PREF_PREFIX = "bili_match_rules:"

_SUGGEST_STOP_WORDS = {
    "方法", "定义", "计算", "基本", "性质", "例题", "习题", "分析", "应用", "考试", "第一章",
    "第二章", "第三章", "基本概念", "及其", "问题", "公式", "专题", "分布", "概述", "简介",
    "导论", "绪论", "引论", "总结", "小结", "复习", "总复习", "冲刺", "速通", "速成", "课程",
    "教材", "目录", "重点", "难点", "考点", "知识点", "题型", "答案", "解析", "参考答案",
    "作业", "平时作业", "课后作业", "通知", "课件", "讲义", "笔记", "转写", "录屏", "视频",
    "资料", "文档", "附件", "内容", "部分", "章节", "单元", "内容简介", "思考题", "练习题",
    "复习题", "模拟题", "真题", "试卷", "期末", "期中", "说明", "要求", "范围", "情况",
    "关系", "条件", "结果", "过程", "结论", "特点", "作用", "意义", "原理", "理论", "概念",
    "基础", "拓展", "补充", "综合", "实例", "案例", "讲解", "精讲", "入门", "提升",
    "第一", "第二", "第三", "第四", "第五", "第六", "第七", "第八", "第九", "第十",
    "同学们", "大家好", "本节课", "这一章", "下一章", "主要内容", "学习目标",
}

_LEADING_CHAPTER_NO = re.compile(
    r"^(?:第\s*[\d一二三四五六七八九十百零]+\s*[章节讲篇单元部回]|[Cc]h(?:apter)?\s*[\d\.A-Za-z\-]+|"
    r"[Uu]nit\s*\d+|[Pp]art\s*\d+|\d+(?:\.\d+)+|\d+[、.．\-—:：]|[一二三四五六七八九十]+[、.．]|"
    r"[（(][\d一二三四五六七八九十]+[)）])[\s：:、.\-—·]*"
)
_FILE_NOISE = re.compile(
    r"(?:\.(?:pdf|pptx?|docx?|md|txt|jpe?g|png|mp4|zip|rar|7z)$|"
    r"\b20\d{2}[-_./]\d{1,2}[-_./]\d{1,2}\b|\b\d{1,2}-\d{1,2}\s+\d{2}-\d{2}(?:-\d{2}){1,2}\b)",
    re.I,
)
_CARRIER_SUFFIX = re.compile(r"(?:课件|讲义|笔记|转写稿?|习题课|复习资料|参考答案|作业|通知|PPT|PDF)+$", re.I)
_SPLIT_MAJOR = re.compile(r"[、；;，,。！？!?\n\r/\|（）()【】\[\]《》<>“”\"'：:]+")
_SPLIT_CONNECTOR = re.compile(r"(?:以及|及其|和|与|及|的|之)")
_MD_HEADING = re.compile(r"^(?:#{1,4}\s+|第\s*[\d一二三四五六七八九十]+[章节讲]\s+|\d+(?:\.\d+)+\s+)(.+)$")
_KEY_LINE = re.compile(r"(?:重点|必考|核心|考点|概念|定理|定律|公式|定义|主题)[:：]\s*([^\n。！？]{2,48})")
_NEG_AFTER = re.compile(
    r"(?:明确|本学期|期末|本次|考试)?(?:不考|不含|不包含|不涉及|不作要求|不要求掌握|跳过|删去|删除|超纲|非考试范围)"
    r"(?:的|内容|部分|章节|有)?[:：]?\s*([^\n。！？;；]{2,42})"
)
_NEG_BEFORE = re.compile(
    r"([^\n。！？,，;；:：]{2,26}?)\s*(?:不考|不作要求|不要求掌握|超纲|不在考试范围|跳过不讲)"
)


def _clean_term(raw: str, *, allow_symbols: bool = False) -> str:
    """执行凭据脱敏、首尾裁剪与长度保护，避免污染词典与镜像。"""
    text = redact_credentials(str(raw or "")).strip()
    if not text:
        return ""
    if not allow_symbols:
        text = re.sub(r"\s+", " ", text)
    return text[:60]


def _dedup_terms(values: list[str], *, allow_symbols: bool = False) -> list[str]:
    """按规范化键去重并保留原始展示写法。"""
    seen: set[str] = set()
    result: list[str] = []
    for raw in values:
        item = _clean_term(raw, allow_symbols=allow_symbols)
        key = item.lower() if (allow_symbols and any(ch in item for ch in "/√")) else _norm(item)
        if not item or not key or key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def sanitize_match_rules(
    topic_groups: list[BiliTopicGroupRule],
    exclusion_boundaries: list[BiliExclusionBoundaryRule],
    chapter_boosts: list[BiliChapterBoostRule],
    noise_terms: list[str],
    *,
    use_builtin_defaults: bool,
    is_customized: bool,
    preset_id: str = "",
    updated_at: str = "",
) -> BiliMatchRules:
    """清洗并合并重复词条，确保落盘与运行态规则结构稳定。"""
    merged_groups: dict[str, BiliTopicGroupRule] = {}
    for group in topic_groups:
        topic = _clean_term(group.topic)
        topic_key = _norm(topic)
        if not topic or not topic_key:
            continue
        synonyms = [t for t in _dedup_terms(group.synonyms) if _norm(t) != topic_key]
        hint = _clean_term(group.chapter_hint)
        if topic_key in merged_groups:
            existing = merged_groups[topic_key]
            existing.synonyms = [t for t in _dedup_terms([*existing.synonyms, *synonyms]) if _norm(t) != topic_key]
            if not existing.chapter_hint and hint:
                existing.chapter_hint = hint
        else:
            merged_groups[topic_key] = BiliTopicGroupRule(topic=topic, synonyms=synonyms, chapter_hint=hint)

    cleaned_boundaries: list[BiliExclusionBoundaryRule] = []
    seen_boundaries: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
    for item in exclusion_boundaries:
        anchors = _dedup_terms(item.anchors)
        variants = _dedup_terms(item.variants, allow_symbols=True)
        if not variants:
            continue
        sig = (tuple(sorted(_norm(a) for a in anchors)), tuple(sorted(v.lower() for v in variants)))
        if sig in seen_boundaries:
            continue
        seen_boundaries.add(sig)
        cleaned_boundaries.append(
            BiliExclusionBoundaryRule(anchors=anchors, variants=variants, reason=_clean_term(item.reason)[:160])
        )

    cleaned_boosts: list[BiliChapterBoostRule] = []
    for boost in chapter_boosts:
        chapter_include = _dedup_terms(boost.chapter_include)
        title_any = _dedup_terms(boost.title_any)
        if not chapter_include or not title_any:
            continue
        cleaned_boosts.append(
            BiliChapterBoostRule(
                chapter_include=chapter_include,
                chapter_exclude=_dedup_terms(boost.chapter_exclude),
                title_any=title_any,
                title_exclude=_dedup_terms(boost.title_exclude),
                bonus=round(float(boost.bonus), 2),
            )
        )

    return BiliMatchRules(
        topic_groups=list(merged_groups.values()),
        exclusion_boundaries=cleaned_boundaries,
        chapter_boosts=cleaned_boosts,
        noise_terms=_dedup_terms(noise_terms),
        use_builtin_defaults=bool(use_builtin_defaults),
        is_customized=bool(is_customized),
        preset_id=preset_id,
        updated_at=updated_at,
    )


def compile_match_rules(
    rules: BiliMatchRules | None,
) -> tuple[list[tuple[str, ...]], list[BiliExclusionBoundaryRule], list[BiliChapterBoostRule], set[str]]:
    """将课程级规则与可选内置兜底编译为匹配引擎直接使用的运行时集合。"""
    active = rules if rules is not None else default_global_match_rules()
    groups: list[tuple[str, ...]] = []
    seen_groups: set[tuple[str, ...]] = set()
    boundaries: list[BiliExclusionBoundaryRule] = []
    boosts: list[BiliChapterBoostRule] = []
    noise: set[str] = set()

    def _append_rules(source: BiliMatchRules) -> None:
        for group in source.topic_groups:
            tokens = tuple(dict.fromkeys(_norm(t) for t in (group.topic, *group.synonyms) if _norm(t)))
            if tokens and tokens not in seen_groups:
                seen_groups.add(tokens)
                groups.append(tokens)
        boundaries.extend(source.exclusion_boundaries)
        boosts.extend(source.chapter_boosts)
        noise.update(_norm(t) for t in source.noise_terms if _norm(t))

    _append_rules(active)
    if active.use_builtin_defaults:
        _append_rules(default_global_match_rules())
    return groups, boundaries, boosts, noise


def load_course_match_rules(conn, slug: str, *, course_name: str = "", short_name: str = "") -> BiliMatchRules:
    """从 SQLite 读取课程级匹配规则；未自定义时回退到对应学科预设。"""
    if not course_name and not short_name:
        course = conn.execute("SELECT name, short_name FROM courses WHERE slug=?", (slug,)).fetchone()
        if course is not None:
            course_name, short_name = course["name"] or "", course["short_name"] or ""
    preset_id = detect_preset_id(slug, course_name, short_name)
    row = conn.execute(
        "SELECT pref_value, updated_at FROM app_preferences WHERE pref_key=?",
        (MATCH_RULES_PREF_PREFIX + slug,),
    ).fetchone()
    if row is not None and row["pref_value"]:
        try:
            parsed = BiliMatchRules.model_validate_json(row["pref_value"])
            return sanitize_match_rules(
                parsed.topic_groups,
                parsed.exclusion_boundaries,
                parsed.chapter_boosts,
                parsed.noise_terms,
                use_builtin_defaults=parsed.use_builtin_defaults,
                is_customized=True,
                preset_id=parsed.preset_id or preset_id,
                updated_at=parsed.updated_at or row["updated_at"] or "",
            )
        except (ValueError, TypeError):
            pass
    return default_course_match_rules(slug, course_name, short_name)


def rescore_course_bili_videos(conn, slug: str, match_rules: BiliMatchRules | None = None) -> tuple[int, int, int]:
    """按最新课程匹配规则重算所有已入库分 P 与目录切片，保留人工锁定分 P 与打卡。"""
    from .matcher import _homework_weights, build_course_term_index, match_part_to_chapters
    from .segments import _segment_priority

    profile = load_course_profile(conn, slug)
    if profile is None:
        raise KeyError("课程不存在")
    rules = match_rules if match_rules is not None else profile.bili_match_rules
    terms = build_course_term_index(conn, profile, rules)
    weights = _homework_weights(conn, slug) if profile.bili_videos else {}
    rescored_videos = rescored_parts = preserved_manual = 0
    for video in profile.bili_videos:
        row = conn.execute("SELECT id FROM bili_videos WHERE course_slug=? AND bvid=?", (slug, video.bvid)).fetchone()
        if row is None:
            continue
        video_id = row["id"]
        rescored_videos += 1
        for part in video.parts:
            if part.manual_override:
                preserved_manual += 1
                continue
            match = match_part_to_chapters(part.title, profile.chapters, video.mode_tag, terms, rules)
            conn.execute(
                """UPDATE bili_parts SET chapter_id=?, matched_chapter_title=?, match_score=?,
                   part_verdict=?, reason=? WHERE video_id=? AND page=?""",
                (
                    match["chapter_id"], match["matched_chapter_title"], match["match_score"],
                    match["part_verdict"], match["reason"], video_id, part.page,
                ),
            )
            rescored_parts += 1
        for segment in video.segments:
            if segment.source != "desc_comment":
                continue
            match = match_part_to_chapters(segment.topic_label, profile.chapters, video.mode_tag, terms, rules)
            priority = _segment_priority(match["match_score"], weights.get(match["chapter_id"]), segment.topic_label)
            conn.execute(
                """UPDATE bili_segments SET chapter_id=?, matched_chapter_title=?, priority_score=?, part_verdict=?
                   WHERE id=?""",
                (match["chapter_id"], match["matched_chapter_title"], priority, match["part_verdict"], segment.id),
            )
        _refresh_video_totals(conn, slug, video.bvid)
    return rescored_videos, rescored_parts, preserved_manual


def save_course_match_rules(conn, slug: str, req: BiliMatchRulesUpdateRequest) -> BiliMatchRulesSaveResponse:
    """持久化课程匹配规则至 SQLite 与 profile.json，并按需重算已有分 P 判定。"""
    rescored_videos = rescored_parts = preserved_manual = 0
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        course = ensure_course_mutable(conn, slug)
        preset_id = detect_preset_id(slug, course["name"], course["short_name"])
        pref_key = MATCH_RULES_PREF_PREFIX + slug
        if req.reset_to_default:
            conn.execute("DELETE FROM app_preferences WHERE pref_key=?", (pref_key,))
            saved = default_course_match_rules(slug, course["name"], course["short_name"])
        else:
            now = datetime.now(timezone.utc).isoformat()
            saved = sanitize_match_rules(
                req.topic_groups,
                req.exclusion_boundaries,
                req.chapter_boosts,
                req.noise_terms,
                use_builtin_defaults=req.use_builtin_defaults,
                is_customized=True,
                preset_id=preset_id,
                updated_at=now,
            )
            conn.execute(
                """INSERT INTO app_preferences(pref_key, pref_value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(pref_key) DO UPDATE SET pref_value=excluded.pref_value, updated_at=excluded.updated_at""",
                (pref_key, saved.model_dump_json(), now),
            )
        if req.rescore_videos:
            rescored_videos, rescored_parts, preserved_manual = rescore_course_bili_videos(conn, slug, saved)
    sync_course_mirror(conn, slug)
    return BiliMatchRulesSaveResponse(
        course_slug=slug,
        rules=saved,
        rescored_videos=rescored_videos,
        rescored_parts=rescored_parts,
        preserved_manual_parts=preserved_manual,
    )


def _clean_heading_text(raw: str) -> str:
    """移除章节号、日期和文档后缀，保留纯学科标题短语。"""
    text = _FILE_NOISE.sub(" ", redact_credentials(str(raw or "")).strip()).strip()
    prev = None
    while text != prev:
        prev = text
        text = _LEADING_CHAPTER_NO.sub("", text).strip()
    return re.sub(r"\s+", " ", _CARRIER_SUFFIX.sub("", text).strip(" -_—·:："))


def _extract_phrases(text: str, stops: set[str]) -> list[str]:
    """从标题、考点或摘要句中切分干净的候选术语短语。"""
    cleaned = _clean_heading_text(text)
    if not cleaned:
        return []
    phrases: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        item = _clean_heading_text(candidate)
        key = _norm(item)
        if not item or not key or key in seen or key in stops:
            return
        if key.isdecimal() or re.fullmatch(r"\d+(?:min|sec|h|小时|分钟|讲|章|节|题|页)", key):
            return
        if not (2 <= len(key) <= (18 if key.isascii() else 12)):
            return
        seen.add(key)
        phrases.append(item)

    for chunk in _SPLIT_MAJOR.split(cleaned):
        chunk = chunk.strip(" -_—·")
        if not chunk:
            continue
        _add(chunk)
        if len(_norm(chunk)) > 6:
            for sub in _SPLIT_CONNECTOR.split(chunk):
                _add(sub.strip(" -_—·"))
    return phrases


def _extract_exclusion_candidates(text: str, stops: set[str], core_keys: set[str]) -> list[tuple[list[str], str]]:
    """离线识别通知、摘要与证据中的“不考/超纲/跳过”边界短语，按线索聚合。"""
    found: list[tuple[list[str], str]] = []
    seen: set[str] = set()
    snippet_text = redact_credentials(str(text or ""))
    for pattern in (_NEG_AFTER, _NEG_BEFORE):
        for match in pattern.finditer(snippet_text):
            raw_phrase = match.group(1).strip(" 的、，,;；:：()（）【】")
            quote = match.group(0).strip()[:56]
            terms: list[str] = []
            for chunk in _SPLIT_MAJOR.split(raw_phrase):
                chunk = chunk.strip(" -_—·")
                if not chunk:
                    continue
                subs = [s.strip(" -_—·") for s in _SPLIT_CONNECTOR.split(chunk) if s.strip(" -_—·")]
                for part in (subs if len(subs) >= 2 else [chunk]):
                    for term in _extract_phrases(part, stops):
                        key = _norm(term)
                        if key in seen or key in core_keys:
                            continue
                        seen.add(key)
                        terms.append(term)
            if terms:
                found.append((terms, quote))
    return found


def suggest_course_match_rules(
    conn,
    slug: str,
    req: BiliMatchRulesSuggestRequest | None = None,
) -> BiliMatchRulesSuggestResponse:
    """纯本地离线从考纲章节、教材目录与知识库标题/摘要提取推荐匹配词条与排雷词。"""
    options = req or BiliMatchRulesSuggestRequest()
    profile = load_course_profile(conn, slug)
    if profile is None:
        raise KeyError("课程不存在")

    stops = {_norm(w) for w in _SUGGEST_STOP_WORDS} | {
        _norm(x) for x in (profile.name, profile.short_name) if _norm(x)
    }
    core_keys: set[str] = set()
    chapter_groups: dict[int, BiliTopicGroupRule] = {}
    excluded_by_chapter: dict[int, BiliExclusionBoundaryRule] = {}

    ordered_chapters = sorted(
        profile.chapters, key=lambda c: (c.syllabus_status == "low_freq", -c.importance, c.sort_order, c.id),
    )
    for chapter in ordered_chapters:
        title_terms = _extract_phrases(chapter.title, stops)
        point_terms = [t for p in (*chapter.key_points, *chapter.question_patterns) for t in _extract_phrases(p, stops)]
        if chapter.syllabus_status == "excluded":
            anchors = _dedup_terms(title_terms[:3] or [_clean_heading_text(chapter.title)])
            reason_terms = [t for g, _ in _extract_exclusion_candidates(chapter.exclusion_reason, stops, core_keys) for t in g]
            variants = _dedup_terms([*title_terms, *point_terms, *reason_terms], allow_symbols=True)
            if variants:
                excluded_by_chapter[chapter.id] = BiliExclusionBoundaryRule(
                    anchors=anchors,
                    variants=variants[:14],
                    reason=_clean_term(chapter.exclusion_reason) or f"考纲标记《{chapter.title}》为明确不考",
                )
            continue
        if chapter.syllabus_status == "core":
            core_keys.update(_norm(t) for t in (*title_terms, *point_terms))
        topic = title_terms[0] if title_terms else _clean_heading_text(chapter.title)
        if not _norm(topic):
            continue
        synonyms = [t for t in _dedup_terms([*title_terms[1:], *point_terms]) if _norm(t) != _norm(topic)]
        chapter_groups[chapter.id] = BiliTopicGroupRule(
            topic=topic, synonyms=synonyms[:12], chapter_hint=f"{chapter.chapter_code} {chapter.title}".strip(),
        )

    unmatched_scores: Counter[str] = Counter()
    unmatched_display: dict[str, str] = {}
    unmatched_source: dict[str, str] = {}

    def _record_extra(term: str, weight: int, source_label: str) -> None:
        key = _norm(term)
        if key and key not in stops:
            unmatched_scores[key] += weight
            unmatched_display.setdefault(key, term)
            unmatched_source.setdefault(key, source_label)

    tb_rows = conn.execute(
        "SELECT title, excerpt, matched_syllabus_chapter_id FROM textbook_chapters WHERE course_slug=?", (slug,),
    ).fetchall()
    for row in tb_rows:
        cid = row["matched_syllabus_chapter_id"]
        terms = _extract_phrases(row["title"] or "", stops)
        for line in (row["excerpt"] or "").splitlines()[:8]:
            terms.extend(_extract_phrases(line, stops)[:2])
        if cid in chapter_groups:
            group = chapter_groups[cid]
            group.synonyms = [t for t in _dedup_terms([*group.synonyms, *terms]) if _norm(t) != _norm(group.topic)][:14]
        elif cid in excluded_by_chapter:
            excluded_by_chapter[cid].variants = _dedup_terms([*excluded_by_chapter[cid].variants, *terms], allow_symbols=True)[:16]
        else:
            for term in terms[:3]:
                _record_extra(term, 4, "教材目录")

    toc_entries_count = 0
    for row in conn.execute("SELECT official_toc_json FROM course_textbooks WHERE course_slug=?", (slug,)):
        try:
            toc = json.loads(row["official_toc_json"] or "[]")
        except ValueError:
            toc = []
        if isinstance(toc, list):
            for entry in toc:
                toc_entries_count += 1
                raw_title = entry.get("title", "") if isinstance(entry, dict) else str(entry)
                for term in _extract_phrases(raw_title, stops)[:2]:
                    _record_extra(term, 3, "教材官方目录")

    kb_rows = conn.execute(
        "SELECT title, chapter_id, kind, content_text FROM kb_documents WHERE course_slug=? AND is_deleted=0 ORDER BY updated_at DESC LIMIT 80",
        (slug,),
    ).fetchall()
    extra_exclusions: list[BiliExclusionBoundaryRule] = []
    seen_excl_keys: set[str] = {_norm(v) for b in excluded_by_chapter.values() for v in b.variants}

    for row in kb_rows:
        cid = row["chapter_id"]
        title_terms = _extract_phrases(row["title"] or "", stops)
        snippet = (row["content_text"] or "")[:2000]
        summary_terms: list[str] = []
        for line in snippet.splitlines()[:40]:
            stripped = line.strip()
            if not stripped:
                continue
            heading = _MD_HEADING.match(stripped)
            if heading:
                summary_terms.extend(_extract_phrases(heading.group(1), stops)[:2])
            for key_hit in _KEY_LINE.finditer(stripped):
                summary_terms.extend(_extract_phrases(key_hit.group(1), stops)[:3])
        if cid in chapter_groups:
            group = chapter_groups[cid]
            group.synonyms = [t for t in _dedup_terms([*group.synonyms, *title_terms[:3], *summary_terms[:6]]) if _norm(t) != _norm(group.topic)][:14]
        elif cid in excluded_by_chapter:
            excluded_by_chapter[cid].variants = _dedup_terms(
                [*excluded_by_chapter[cid].variants, *title_terms[:3], *summary_terms[:4]], allow_symbols=True,
            )[:16]
        else:
            for term in title_terms[:3]:
                _record_extra(term, 3, "知识库标题")
            for term in summary_terms[:8]:
                _record_extra(term, 2, "知识库摘要")
        for terms, quote in _extract_exclusion_candidates(snippet, stops, core_keys):
            fresh = [t for t in terms if _norm(t) not in seen_excl_keys]
            if fresh:
                seen_excl_keys.update(_norm(t) for t in fresh)
                extra_exclusions.append(BiliExclusionBoundaryRule(anchors=[], variants=fresh[:8], reason=f"知识库线索：{quote}"))

    ev_rows = conn.execute("SELECT chapter_id, quote FROM evidence_items WHERE course_slug=?", (slug,)).fetchall()
    for row in ev_rows:
        for terms, quote in _extract_exclusion_candidates(row["quote"] or "", stops, core_keys):
            fresh = [t for t in terms if _norm(t) not in seen_excl_keys]
            if fresh:
                seen_excl_keys.update(_norm(t) for t in fresh)
                extra_exclusions.append(BiliExclusionBoundaryRule(anchors=[], variants=fresh[:8], reason=f"考纲证据：{quote}"))

    existing_keys = {_norm(t) for g in chapter_groups.values() for t in (g.topic, *g.synonyms)} | seen_excl_keys
    suggested_topics = list(chapter_groups.values())
    for key, _score in unmatched_scores.most_common():
        if len(suggested_topics) >= options.max_topic_groups:
            break
        if key not in existing_keys:
            existing_keys.add(key)
            suggested_topics.append(BiliTopicGroupRule(topic=unmatched_display[key], synonyms=[], chapter_hint=unmatched_source.get(key, "课程资料")))

    suggested_exclusions = [*excluded_by_chapter.values(), *extra_exclusions][: options.max_exclusion_rules]
    scanned = {
        "chapters": len(profile.chapters), "textbook_chapters": len(tb_rows),
        "textbook_toc_entries": toc_entries_count, "kb_documents": len(kb_rows), "evidence_items": len(ev_rows),
    }
    summary = (
        f"已离线扫描 {scanned['chapters']} 个考纲章节、{scanned['textbook_chapters']} 条教材章节"
        f"（官方目录 {scanned['textbook_toc_entries']} 项）、{scanned['kb_documents']} 份知识库文档"
        f"与 {scanned['evidence_items']} 条证据，提取 {len(suggested_topics)} 组主题词与 {len(suggested_exclusions)} 条超纲排雷建议。"
    )
    return BiliMatchRulesSuggestResponse(
        course_slug=slug, topic_groups=suggested_topics[: options.max_topic_groups],
        exclusion_boundaries=suggested_exclusions, noise_terms=[], sources_scanned=scanned, summary=summary,
    )


__all__ = [
    "MATCH_RULES_PREF_PREFIX", "builtin_boundary_pairs", "builtin_topic_lines", "compile_match_rules",
    "default_course_match_rules", "default_global_match_rules", "detect_preset_id",
    "load_course_match_rules", "rescore_course_bili_videos", "sanitize_match_rules",
    "save_course_match_rules", "suggest_course_match_rules",
]

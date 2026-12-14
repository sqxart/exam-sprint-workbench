"""作者偏好、候选排序和推荐资料归类。"""

import json
import math
import re
import subprocess
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import httpx

from ...models.schemas import (
    BiliSearchCandidate, BiliUpPreferenceItem, BiliWarningItem, CourseProfile,
    OfflineProfilePatchRequest, StudyMode,
)
from ..ingestion import _apply_patch, redact_credentials
from ..mirror import core_coverage, list_course_bili_videos, load_course_profile, sync_course_mirror
from . import client


def seed_default_up_preferences(conn):
    """首次安装时一次性写入常用讲师，保留之后的删除选择。"""
    with conn:
        # 抢占标记和插入名单位于同一事务，并发启动也只执行一次。
        inserted = conn.execute("""INSERT OR IGNORE INTO app_preferences(pref_key,pref_value)
                                   VALUES('bili_default_ups_seeded','1')""").rowcount
        if inserted:
            conn.executemany("""INSERT OR IGNORE INTO bili_up_preferences(up_name,kind,priority)
                                VALUES(?,'preferred',?)""", [("框框老师", 20), ("宋浩", 18), ("蜂考", 16), ("猴博士", 15)])


def list_up_preferences(conn, course_slug=None):
    """按优先级列出全局与当前课程共用的讲师设置。"""
    rows = conn.execute("SELECT * FROM bili_up_preferences WHERE scope IN ('global',?) ORDER BY priority DESC,id",
                        (course_slug,))
    return [BiliUpPreferenceItem(**dict(row)) for row in rows]


def _sync_preference_flags(conn, scope):
    """按最新讲师偏好名单同步受影响课程的偏好标记。"""
    slugs = [row[0] for row in conn.execute(
        "SELECT DISTINCT course_slug FROM bili_videos WHERE ?='global' OR course_slug=?", (scope, scope))]
    for slug in slugs:
        prefs = list_up_preferences(conn, slug)
        videos = conn.execute("SELECT id,author FROM bili_videos WHERE course_slug=?", (slug,)).fetchall()
        conn.executemany("UPDATE bili_videos SET is_preferred_up=? WHERE id=?",
                         [(up_preference_kind(row["author"], prefs) == "preferred", row["id"]) for row in videos])
    return slugs


def upsert_up_preference(conn, req):
    """保存一条全局或课程讲师设置并返回完整记录。"""
    with conn:
        if req.scope != "global" and not conn.execute("SELECT 1 FROM courses WHERE slug=?", (req.scope,)).fetchone():
            raise KeyError("课程不存在")
        row = conn.execute("""INSERT INTO bili_up_preferences(scope,up_name,uid,kind,priority,note)
                              VALUES(?,?,?,?,?,?) ON CONFLICT(scope,up_name,kind) DO UPDATE SET
                              uid=excluded.uid,priority=excluded.priority,note=excluded.note RETURNING *""",
                           (req.scope, redact_credentials(req.up_name), redact_credentials(req.uid), req.kind,
                            req.priority, redact_credentials(req.note))).fetchone()
        slugs = _sync_preference_flags(conn, req.scope)
    for slug in slugs:
        sync_course_mirror(conn, slug)
    return BiliUpPreferenceItem(**dict(row))


# 保留旧函数名别名，兼容现有调用方与测试。
add_up_preference = upsert_up_preference


def delete_up_preference(conn, pref_id):
    """删除指定偏好或屏蔽记录，并同步刷新受影响课程的偏好标记。"""
    with conn:
        row = conn.execute("DELETE FROM bili_up_preferences WHERE id=? RETURNING scope", (pref_id,)).fetchone()
        if row is None:
            raise KeyError("讲师设置不存在")
        slugs = _sync_preference_flags(conn, row["scope"])
    for slug in slugs:
        sync_course_mirror(conn, slug)


def _norm(text):
    """统一全半角、大小写和连接号。"""
    return re.sub(r"[^\w\u4e00-\u9fff]", "", unicodedata.normalize("NFKC", text).lower())


def up_preference_kind(author, prefs, uid=""):
    """按规范化名称子串或精确 UID 匹配，冲突时采用黑名单。"""
    name = _norm(author)
    kinds = {p.kind for p in prefs if (p.uid and p.uid in (str(uid), author)) or
             ((term := _norm(p.up_name)) and (term == name or len(term) >= 2 and term in name))}
    return "blocked" if "blocked" in kinds else "preferred" if "preferred" in kinds else None


_STYLES = {"题型套路速成": r"题型|套路|速成|速通|突击|冲刺|不挂科",
           "例题带刷": r"例题|刷题|真题|习题|带练", "系统精讲": r"系统|精讲|全套|全集|慕课|全程",
           "偏考研拔高": r"考研|竞赛|拔高|数一"}
_WARNINGS = {"卖课/引流": ("high", r"加群|买课|卖课|引流|试听|完整版在|私信领"),
             "缺章": ("high", r"没讲|缺了|少了第|只讲到|缺章"),
             "考研太深": ("medium", r"考研|数一|太难|超纲|竞赛"),
             "公式勘误": ("medium", r"勘误|写错了|口误|符号错|少了个负号")}


def _assess(candidate, bundle, mode, prefs, books, part_count=0):
    """结合相对互动率、课程讲法、教材线索与热评证据计算口碑分。"""
    from .matcher import extract_timestamp_toc

    comments = client._comment_texts(bundle.get("comments"))
    sources = [("description", bundle.get("description") or ""), ("ai_summary", bundle.get("ai_summary") or ""),
               *(("comment", text) for text in comments)]
    content = "\n".join([candidate.title, *(text for _, text in sources)])
    stats = bundle.get("stats") or {}
    views = client._seconds(stats.get("view") or bundle.get("play_count")) or candidate.play_count
    counts = {f"{k}_count": client._seconds(stats.get(k) or bundle.get(k+"_count")) for k in ("favorite","coin","like")}
    rates = {k.replace("count", "rate"): value / max(views, 1) for k, value in counts.items()}
    author = bundle.get("author") or (bundle.get("owner") or {}).get("name") or candidate.author
    preferred = up_preference_kind(author, prefs, bundle.get("uid", "")) == "preferred"
    tags = [tag for tag, pattern in _STYLES.items() if re.search(pattern, content)]
    warnings = []
    for tag, (severity, pattern) in _WARNINGS.items():
        for source, text in sources:
            match = re.search(pattern, text)
            if match:
                warnings.append(BiliWarningItem(tag=tag, severity=severity, source=source,
                                                snippet=text[max(0, match.start()-18):match.end()+32]))
                break
    matched = sorted((term for term in books if term in content), key=lambda t: (-len(t), t))
    drift = re.search(r"不同教材|教材不同|记号不同|考研版|符号不同", content)
    editions = set(re.findall(r"第[一二三四五六七八九十\d]+版", content))
    expected = {term for term in books if re.fullmatch(r"第[一二三四五六七八九十\d]+版", term)}
    if editions and expected and editions.isdisjoint(expected):
        drift = True
    note = "教材或版次有差异，请核对公式记号" if drift else ("同教材线索：" + "、".join(matched[:3]) if matched else "")
    aligned = set(tags) & ({"题型套路速成","例题带刷"} if mode == "sprint" else {"系统精讲"})
    # 各项独立封顶，使小众高收藏课也能超过高播放、低互动的候选。
    score = (min(13, 2*math.log10(1+views)) + min(24, rates["favorite_rate"]*300)
             + min(18, rates["coin_rate"]*400) + min(12, rates["like_rate"]*120)
             + 8*bool(aligned) + 7*bool(matched and not drift) + 18*preferred
             - sum(9 if w.severity == "high" else 3 for w in warnings))
    toc = extract_timestamp_toc(bundle.get("description"), comments, candidate.duration_seconds)
    if "系统精讲" in tags or part_count >= 5 or "题型套路速成" in tags:
        role = "primary"
    elif "例题带刷" in tags:
        role = "drill_backup"
    else:
        role = "gap_filler" if part_count == 1 or 0 < candidate.duration_seconds < 1800 else "primary"
    return candidate.model_copy(update=dict(**counts, **rates, author=author, play_count=views,
        quality_score=round(max(0, min(100, score)), 2), style_tags=tags, textbook_match_note=note,
        warnings=warnings, role_hint=role, is_preferred_up=preferred, has_timestamp_toc=bool(toc), toc_count=len(toc)))


def assess_mapped_video(video, bundle, prefs, books=()):
    """按最新互动数据、偏好名单与教材线索重新评估已入库视频。"""
    candidate = BiliSearchCandidate(bvid=video.bvid, title=video.title, author=video.author,
                                    play_count=video.play_count, duration_seconds=video.duration)
    return _assess(candidate, bundle, video.mode_tag, prefs, books, len(video.parts))


def refresh_course_bili_metadata(conn, slug, *, fetcher=None):
    """批量刷新本课已入库视频的互动口碑、排雷、偏好与覆盖，保留全部打卡与切片。"""
    from .matcher import _book_terms

    profile = load_course_profile(conn, slug)
    if profile is None:
        raise KeyError("课程不存在")
    # 外部网络抓取放在写锁之外，避免长耗时请求阻塞 SQLite 事务。
    fetch = fetcher or client.fetch_bili_video_l1_bundle
    bundles = {video.bvid: fetch(video.bvid) or {} for video in profile.bili_videos}
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        profile = load_course_profile(conn, slug)
        if profile is None:
            raise KeyError("课程不存在")
        prefs = list_up_preferences(conn, slug)
        books = _book_terms(conn, profile)
        for video in profile.bili_videos:
            if video.bvid not in bundles:
                continue
            fresh = bundles[video.bvid]
            row = conn.execute("SELECT comments_json FROM bili_videos WHERE course_slug=? AND bvid=?",
                               (slug, video.bvid)).fetchone()
            try:
                comments = json.loads(row["comments_json"] or "[]")
            except ValueError:
                comments = []
            bundle = {"comments": comments, **fresh}
            for field in ("author", "description", "ai_summary"):
                bundle[field] = redact_credentials(str(fresh.get(field) or getattr(video, field)))
            for field in ("like_count", "coin_count", "favorite_count"):
                bundle.setdefault(field, getattr(video, field))
            result = assess_mapped_video(video, bundle, prefs, books)
            conn.execute("""UPDATE bili_videos SET author=?,play_count=?,like_count=?,coin_count=?,favorite_count=?,
                quality_score=?,style_tags_json=?,textbook_match_note=?,warnings_json=?,is_preferred_up=?,
                description=?,ai_summary=?,comments_json=? WHERE course_slug=? AND bvid=?""",
                (result.author, result.play_count, result.like_count, result.coin_count, result.favorite_count,
                 result.quality_score, json.dumps(result.style_tags, ensure_ascii=False), result.textbook_match_note,
                 json.dumps([w.model_dump() for w in result.warnings], ensure_ascii=False), result.is_preferred_up,
                 bundle["description"], bundle["ai_summary"], json.dumps(client._comment_texts(bundle.get("comments")),
                 ensure_ascii=False), slug, video.bvid))
            _refresh_video_totals(conn, slug, video.bvid)
    sync_course_mirror(conn, slug)
    return list_course_bili_videos(conn, slug)


def search_and_rank_candidates(conn, profile, mode, query=None, max_results=10, include_preferred_ups=True,
                               enrich_l1=True, *, runner=None, l1_fetcher=None, executed_queries=None):
    """合并检索与相关讲师投稿，在黑名单过滤后按本课口碑分排序。"""
    from .matcher import _book_terms, _norm

    prefs = list_up_preferences(conn, profile.slug)
    query = redact_credentials((query or "").strip())
    terms = [query] if query else build_bili_search_queries(profile, mode)
    candidates = {}
    options = {"runner": runner} if runner else {}
    for term in terms:
        if executed_queries is not None:
            executed_queries.append(term)
        for item in client.run_bili_search(term, max_results, **options):
            if up_preference_kind(item.author, prefs) != "blocked":
                candidates.setdefault(item.bvid, item)
        if len(candidates) >= max_results:
            break
    # 接入已有的离线搜索提供器时，仅在调用方也提供详情适配器时启用二次请求。
    external = runner is not None or client.run_bili_search is client._CLI_SEARCH_PROVIDER
    if include_preferred_ups and not query and (external or client.fetch_up_videos is not client._CLI_UP_PROVIDER):
        name = profile.short_name or profile.name
        preferred = {p.up_name: p.uid or p.up_name for p in prefs if up_preference_kind(p.up_name, prefs, p.uid) == "preferred"}
        keywords = [_norm(k) for k in (name, profile.name, *(c.title for c in profile.chapters)) if k]
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = []
            for up, uid in preferred.items():
                term = f"{up} {name}"
                if executed_queries is not None:
                    executed_queries.append(term)
                jobs.append((pool.submit(client.run_bili_search, term, max_results, **options), False))
                jobs.append((pool.submit(client.fetch_up_videos, uid, **options), True))
            for job, is_upload in jobs:
                try:
                    suggestions = job.result()
                except (OSError, ValueError, subprocess.SubprocessError, httpx.HTTPError):
                    client._warn("up_videos", "unavailable")
                    continue
                for item in suggestions:
                    # 偏好 UP 主投稿与定向搜索结果须命中本课名称或章节关键词，防止跨学科串课。
                    if not any(k in _norm(item.title) for k in keywords):
                        continue
                    if up_preference_kind(item.author, prefs) != "blocked":
                        candidates.setdefault(item.bvid, item)
    pool_items = sorted(candidates.values(), key=lambda c: up_preference_kind(c.author, prefs) == "preferred",
                        reverse=True)
    bundles = {}
    if enrich_l1 and (external or l1_fetcher or client.fetch_bili_video_l1_bundle is not client._CLI_L1_PROVIDER):
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = {item.bvid: pool.submit(l1_fetcher or client.fetch_bili_video_l1_bundle, item.bvid,
                                          **({} if l1_fetcher else options)) for item in pool_items[:12]}
            for bvid, job in jobs.items():
                try:
                    bundles[bvid] = job.result() or {}
                except (OSError, ValueError, subprocess.SubprocessError, httpx.HTTPError):
                    client._warn("video_l1", "unavailable")
    books = _book_terms(conn, profile)
    ranked = []
    for item in pool_items:
        bundle = bundles.get(item.bvid, {})
        result = _assess(item, bundle, mode, prefs, books)
        if up_preference_kind(result.author, prefs, bundle.get("uid", "")) != "blocked":
            ranked.append(result)
    return sorted(ranked, key=lambda c: c.quality_score, reverse=True)[:max_results]


def build_bili_search_queries(profile: CourseProfile, mode: StudyMode) -> list[str]:
    """按课程简称、主专题与教材生成三条不同学习目标的查询。"""
    name = profile.short_name or profile.name
    core = sorted((c for c in profile.chapters if c.syllabus_status == "core"), key=lambda c: -c.importance)
    topic = {"physics-a2": "电磁学", "probability-a": "数理统计", "marxism-basic": "基本原理"}.get(
        profile.slug, core[0].title if core else "")
    if mode == "sprint":
        return [f"{name} {topic} 期末速成", f"{profile.name} 期末不挂科", f"{name} 3小时速通"]
    school = profile.textbook or {"marxism-basic": "高校", "probability-a": "浙江大学",
                                  "physics-a2": "北京大学"}.get(profile.slug, "大学")
    subject = topic if profile.slug == "physics-a2" else profile.name
    return [f"{name} {topic} 慕课", f"{subject} {school} 完整版", f"{name} {topic} 系统精讲"]


def _refresh_video_totals(conn, slug, bvid):
    """从实际分 P 判定和精确切片重算有效时长与核心考纲覆盖。"""
    video = conn.execute("SELECT id,duration FROM bili_videos WHERE course_slug=? AND bvid=?", (slug,bvid)).fetchone()
    if video is None:
        raise KeyError("视频不存在")
    chapter_ids = {row[0] for row in conn.execute("""SELECT chapter_id FROM bili_parts WHERE video_id=?
        AND part_verdict='must_watch' UNION SELECT chapter_id FROM bili_segments WHERE video_id=?
        AND part_verdict='must_watch'""", (video["id"],video["id"]))}
    chapters = conn.execute("SELECT id,title FROM chapters WHERE course_slug=? AND syllabus_status='core' ORDER BY sort_order,id",
                            (slug,)).fetchall()
    coverage = core_coverage(chapters, chapter_ids)
    effective = conn.execute("SELECT COALESCE(SUM(duration),0) FROM bili_parts WHERE video_id=? AND part_verdict='must_watch'",
                             (video["id"],)).fetchone()[0]
    conn.execute("""UPDATE bili_videos SET duration=MAX(duration,?),effective_duration=?,saved_duration=MAX(0,duration-?),
                    coverage_json=? WHERE id=?""", (effective,effective,effective,json.dumps(coverage,ensure_ascii=False),video["id"]))


_COURSE_HEADINGS = {"数值计算方法": "numerical-methods", "离散数学": "discrete-math"}


def _recommendations(lines):
    """按课程标题与条目上下文识别 BV，合并同一条目的正文和链接。"""
    entries = {}
    slug, title, mode = None, "", "sprint"
    for line in lines:
        line = line.strip()
        heading = re.match(r"^#{1,6}\s+(.+)", line)
        section = heading[1] if heading else ""
        if heading:
            found = next((course for name, course in _COURSE_HEADINGS.items() if name in section), None)
            if found:
                slug, title, mode = found, "", "sprint"
            elif line.startswith("## ") and "增补" not in line and "速成专区" not in line:
                slug, title = None, ""
            if "系统学习" in section or "伴学" in section or "主推" == section:
                mode = "deep"
            elif "速成" in section or "突击" in section:
                mode = "sprint"
        if re.match(r"^(?:\d+[.、]\s*|[-*]\s+)?\*\*", line) or re.match(r"^\d+[.、]", line):
            bold = re.search(r"\*\*(.+?)\*\*", line)
            title = bold[1] if bold else re.sub(r"^\d+[.、]\s*", "", line).split("http")[0].strip()
            for name, course in _COURSE_HEADINGS.items():
                if name in title:
                    slug = course
        if slug:
            for match in client._BV.finditer(line):
                bvid = match[0]
                entries.setdefault((slug, bvid), (title or section or bvid, mode))
    return entries


def _import_scope_evidence(conn, lines, path):
    """从推荐清单的明确排除条款补齐离散数学档案缺失的范围依据。"""
    for number, line in enumerate(lines, 1):
        if not re.search("不含代数系统|不考代数系统", line):
            continue
        existing = conn.execute("""SELECT 1 FROM chapters WHERE course_slug='discrete-math'
                                   AND (title LIKE '%代数系统%' OR title LIKE '%代数结构%')""").fetchone()
        if existing:
            return
        quote = line.strip().lstrip("> ").replace("**", "")
        patch = OfflineProfilePatchRequest(chapters=[dict(
            chapter_code="Ch10-algebra", title="代数系统（群、环、域）", sort_order=10, syllabus_status="excluded",
            exclusion_reason=quote, key_points=["群", "环", "域"], evidence_items=[dict(
                source_type="markdown", source_file=str(path.resolve()), locator=f"第 {number} 行", quote=line.strip())])])
        with conn:
            _apply_patch(conn, "discrete-math", patch)
        sync_course_mirror(conn, "discrete-math")
        return


def _seed_choice(conn, profile, mode, used):
    """按学习模式和课程相关性选择至少命中一个核心考点的多集视频。"""
    from .matcher import map_and_save_video, match_part_to_chapters

    names = {"probability-a": ("概率",), "physics-a2": ("物理", "电磁学"), "marxism-basic": ("马原", "马克思主义")}
    candidates = {}
    for query in build_bili_search_queries(profile, mode):
        for c in client.run_bili_search(query):
            if c.bvid not in used and any(n in c.title for n in names[profile.slug]):
                candidates.setdefault(c.bvid, c)
    def priority(candidate):
        """优先选符合模式的课程标题，再考虑时长和播放量。"""
        title = candidate.title
        crash = bool(re.search("速成|速通|冲刺|突击|不挂科|考前", title))
        structured = bool(re.search("精讲|慕课|全集|教学视频|大学$|全程", title))
        on_topic = profile.slug != "physics-a2" or ("电磁" in title and not re.search("高中|高考|实验平台|AP物理", title))
        return (on_topic, crash if mode == "sprint" else not crash, structured if mode == "deep" else "期末" in title,
                candidate.duration_seconds >= 3600, candidate.play_count)

    for candidate in sorted(candidates.values(), key=priority, reverse=True):
        detail = client.fetch_bili_video_detail_and_parts(candidate.bvid)
        if len(detail.get("parts", [])) < 2:
            continue
        if not any(match_part_to_chapters(p["part"], profile.chapters, mode)["part_verdict"] == "must_watch"
                   for p in detail["parts"]):
            continue
        reason = "期末速通，按本校核心考点精剪。" if mode == "sprint" else "体系伴学，可按章回看讲授过程。"
        return map_and_save_video(conn, profile.slug, candidate.bvid, mode, recommendation_reason=reason,
                                  fetcher=lambda _: detail, l1_fetcher=client.fetch_bili_video_l1_bundle)
    return None

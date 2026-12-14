"""把分 P 字幕和预览图转为可定位的课程证据与补课建议。"""

import io
import json
import math
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import httpx
from PIL import Image

from .. import config
from ..models.schemas import BiliDeepVerifyRequest, BiliDeepVerifyResult, BiliKeyframePreview, BiliSubtopicGap
from . import byom_client
from .ingestion import redact_credentials
from .mirror import list_course_bili_videos, load_course_profile, sync_course_mirror
from .textbook_service import _ocr_image


def keyframe_path(slug: str, bvid: str, filename: str) -> Path:
    """按课程、视频及预览图文件名白名单定位数据根内的文件。"""
    if not (re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug)
            and re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid)
            and re.fullmatch(r"p[1-9][0-9]*_[0-9]+\.jpg", filename)):
        raise PermissionError("关键帧路径无效")
    # 跟随文件系统链接后仍须位于所属视频的目录下。
    folder = config.get_data_dir() / "courses" / slug / "bili_keyframes" / bvid
    target = config.assert_safe_write_path(folder / filename)
    if target != folder / filename:
        raise PermissionError("关键帧路径无效")
    return target


def _cdn_url(value):
    """仅从平台返回的 HTTPS 资源地址读取图片或字幕。"""
    url = "https:" + value if value.startswith("//") else value
    parsed = urlsplit(url)
    # 字幕和雪碧图均来自 B 站的媒体 CDN，不允许上游指定任意本机或第三方服务。
    domains = ("hdslb.com", "bilivideo.com", "bilivideo.cn", "biliimg.com", "bilibili.com")
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.username or parsed.password
            or not any(host == domain or host.endswith("." + domain) for domain in domains)):
        raise ValueError("媒体地址无效")
    return url


def _public_data(getter, endpoint, params=None):
    """读取公开接口数据，业务错误不携带上游正文。"""
    from .bili_service import _HEADERS

    response = getter(endpoint, params=params, headers=_HEADERS, timeout=15)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("code", 0) != 0:
        raise ValueError("视频接口不可用")
    return payload.get("data", payload)


def _subtitles(bvid, part, cid, runner, getter):
    """读取本集字幕；CLI 只返回第一集，其余集按各自 cid 查询。"""
    from .bili_service import _cli

    if part.page == 1:
        data = _cli(["video", bvid, "-st"], 15, runner)
        subtitle = (data or {}).get("subtitle") or {}
        items = subtitle.get("items") or []
    elif cid:
        data = _public_data(getter, "https://api.bilibili.com/x/player/v2", {"bvid": bvid, "cid": cid})
        tracks = (data.get("subtitle") or {}).get("subtitles") or []
        tracks = sorted(tracks, key=lambda t: not str(t.get("lan", "")).startswith("zh"))
        if not tracks:
            return []
        items = _public_data(getter, _cdn_url(tracks[0]["subtitle_url"])).get("body", [])
    else:
        return []
    lines = []
    for item in items:
        try:
            start = max(0, int(float(item["from"])))
            end = math.ceil(float(item["to"]))
            content = redact_credentials(str(item["content"]).strip())
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if part.duration:
            end = min(end, part.duration)
        if content and end > start:
            lines.append((start, end, content, ""))
    return sorted(lines)


def _sample_frames(bvid, cid, part, limit, getter, ocr_runner, warnings):
    """等间隔抽取实际雪碧图格位，返回预览信息和独立的 JPEG 字节。"""
    from .bili_service import _HEADERS

    meta = _public_data(getter, "https://api.bilibili.com/x/player/videoshot",
                        {"bvid": bvid, "cid": cid, "index": 1})
    cols, rows = int(meta.get("img_x_len") or 10), int(meta.get("img_y_len") or 10)
    urls = meta.get("image") or []
    times = list(meta.get("index") or [])
    if not urls or not times or min(cols, rows) < 1:
        return [], False
    capacity = cols * rows
    # 某些清单在第一帧之前多列出一个零秒起点。
    if times[0] == 0 and (len(times) == capacity * len(urls) + 1 or times[:2] == [0, 0]):
        times = times[1:]
    slots = []
    for pos, timestamp in enumerate(times[:capacity * len(urls)]):
        sec = int(timestamp)
        if sec >= 0 and (not part.duration or sec < part.duration) and (not slots or sec > slots[-1][1]):
            slots.append((pos, sec))
    count = min(len(slots), limit)
    chosen = [slots[round(i * (len(slots)-1) / max(1, count-1))] for i in range(count)]
    result = []
    sheet_index, sheet = None, None
    ocr_available = True
    for index, sec in chosen:
        page_index, tile = divmod(index, capacity)
        # 同一张拼图只下载和解码一次。
        if page_index != sheet_index:
            response = getter(_cdn_url(urls[page_index]), headers=_HEADERS, timeout=15)
            response.raise_for_status()
            with Image.open(io.BytesIO(response.content)) as raw:
                sheet = raw.convert("RGB")
            sheet_index = page_index
        w = int(meta.get("img_x_size") or sheet.width // cols)
        h = int(meta.get("img_y_size") or sheet.height // rows)
        x, y = tile % cols * w, tile // cols * h
        if min(w, h) < 1 or x+w > sheet.width or y+h > sheet.height:
            continue
        stream = io.BytesIO()
        sheet.crop((x, y, x+w, y+h)).save(stream, format="JPEG", quality=90)
        binary = stream.getvalue()
        text = ""
        if ocr_available:
            try:
                text = redact_credentials(_ocr_image(binary, ocr_runner))
            except Exception:
                # 可选推理库有多种后端异常；预览仍可独立保存，不输出模型错误正文。
                warnings.append(f"P{part.page} OCR 不可用，已保留关键帧。")
                ocr_available = False
        result.append((sec, text, binary))
    return result, ocr_available


def _write_frame(path, binary):
    """在相同目录原子发布图片，避免浏览器读到未写完的 JPEG。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(binary)
            handle.close()
            os.replace(temporary, path)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


_PROMOTION = re.compile(r"讲义|公众号|关注|支持|研发上线|扫码|二维码|加群|微信|私信|免费领|三连|团队研发")
_INTRO = re.compile(r"大家好|绪论|导学|系列课|课程介绍|目录|本节由我来给大家讲")
_WORKED_CONTENT = re.compile(r"例题[一二三四五\d：:]|例如|代入|解得|求解下|证明如下|计算如下|[=＝⇒]")


def _clean_ocr_text(text: str) -> str:
    """逐行移除推广水印和孤立符号，保留可供核对的原文行序。"""
    return "\n".join(line.strip() for line in text.splitlines()
                     if re.search(r"[^\W_]", line) and not _PROMOTION.search(line))


def _timeline_segments(lines, profile, mode, terms, source):
    """从清洗后的证据归章，按相邻时间合并同章、同判定的讲解。"""
    from .bili_service import _norm, match_part_to_chapters

    windowed = source == "subtitle" and len(lines) > 10
    windows = []
    for start, end, raw, url in lines:
        content = _clean_ocr_text(raw)
        # 分窗前剔除导学页，避免同窗后面的正式讲解把开场也算成必看。
        if not content or (start < 120 and _INTRO.search(content) and not _WORKED_CONTENT.search(content)):
            continue
        if windowed and windows:
            first, last, previous, link = windows[-1]
            if end - first <= 45 and start - last <= 10:
                windows[-1] = (first, max(last, end), previous + "\n" + content, link)
                continue
        windows.append((start, end, content, url))

    chapters = {chapter.id: chapter for chapter in profile.chapters}
    segments = []
    tolerance = 50 if windowed else (8 if source == "subtitle" else 0)
    for start, end, content, url in windows:
        match = match_part_to_chapters(content, profile.chapters, mode, terms, profile.bili_match_rules)
        cid = match["chapter_id"]
        if not cid and (windowed or source == "videoshot_ocr"):
            continue
        last = segments[-1] if segments else None
        if (last and last["chapter_id"] == cid and last["part_verdict"] == match["part_verdict"]
                and start <= last["end_sec"] + tolerance and (cid or end - last["start_sec"] <= 90)):
            last["end_sec"] = max(last["end_sec"], end)
            last["evidence_text"] = (last["evidence_text"] + "\n" + content)[:1200]
            last["priority_score"] = max(last["priority_score"], match["match_score"])
            continue
        chapter = chapters.get(cid)
        title = match["matched_chapter_title"]
        hits = []
        if chapter:
            body = _norm(content)
            candidates = [*chapter.key_points, *chapter.question_patterns, *(terms or {}).get(cid, {})]
            for term in candidates:
                label = " ".join(term.split())
                normalized = _norm(label)
                if normalized and normalized in body and label != title and label not in hits:
                    hits.append(label)
                    if len(hits) == 3:
                        break
        detail = " / ".join(hits) or ("板书精讲" if source == "videoshot_ocr" else "讲解切片")
        segments.append(dict(start_sec=start, end_sec=end, chapter_id=cid,
                             matched_chapter_title=title, topic_label=f"{title} · {detail}"[:80] if title else detail,
                             priority_score=match["match_score"], part_verdict=match["part_verdict"],
                             evidence_text=content[:1200], keyframe_url=url))
    return segments


def _store_segments(conn, slug, video_id, bvid, page, source, segments):
    """仅替换成功采集的同来源区间，保留相同起点的打卡与其他来源记录。"""
    previous = {r["start_sec"]: r["id"] for r in conn.execute(
        "SELECT id,start_sec FROM bili_segments WHERE video_id=? AND page=? AND source=?", (video_id, page, source))}
    for seg in segments:
        row_id = previous.pop(seg["start_sec"], None)
        values = dict(seg, page=page, source=source, video_id=video_id, course_slug=slug, bvid=bvid,
                      jump_url=f"https://www.bilibili.com/video/{bvid}/?p={page}&t={seg['start_sec']}")
        # 仅使用内部生成的字段名，用户文本一律通过参数传递。
        if row_id is None:
            conn.execute(f"INSERT INTO bili_segments({','.join(values)}) VALUES(:{',:'.join(values)})", values)
        else:
            fields = ",".join(f"{key}=:{key}" for key in values)
            conn.execute(f"UPDATE bili_segments SET {fields} WHERE id=:row_id", dict(values, row_id=row_id))
    conn.executemany("DELETE FROM bili_segments WHERE id=?", [(i,) for i in previous.values()])


def _fillers(videos, chapter_id, missing):
    """从其他视频选择确有缺失考点证据的切片或分集，优先精确跳转。"""
    from .bili_service import _norm

    candidates = []
    for video in videos:
        for item in [*video.segments, *video.parts]:
            if item.part_verdict == "skip" or item.chapter_id not in (chapter_id, None):
                continue
            segment = hasattr(item, "start_sec")
            label = item.topic_label if segment else item.title
            body = label + (" " + item.evidence_text if segment else " " + " ".join(item.subtopic_hits))
            hits = {point for point in missing if _norm(point) in _norm(body)}
            if hits:
                suggested = dict(bvid=video.bvid, page=item.page, start_sec=item.start_sec if segment else 0,
                                 jump_url=item.jump_url, topic_label=label)
                candidates.append((not segment, video.role != "gap_filler", -len(hits), suggested, hits))
    result, needed = [], set(missing)
    for _, _, _, suggested, hits in sorted(candidates, key=lambda c: c[:3]):
        if needed.intersection(hits):
            result.append(suggested)
            needed.difference_update(hits)
    return result


def _scan_gaps(conn, slug, video_id, profile, selected, description, requested):
    """按集核验标题及切片所指的核心章，用实际内容记录命中或缺失。"""
    from .bili_service import _norm, list_up_preferences, up_preference_kind

    video = next(v for v in list_course_bili_videos(conn, slug) if v.bvid == selected.bvid)
    chapters = {c.id: c for c in profile.chapters if c.syllabus_status == "core"}
    prefs = list_up_preferences(conn, slug)
    alternatives = [v for v in profile.bili_videos
                    if v.bvid != video.bvid and up_preference_kind(v.author, prefs) != "blocked"]
    gaps = [g for g in selected.subtopic_gaps if g.page not in requested]
    for part in video.parts:
        if part.page not in requested:
            continue
        segments = [s for s in video.segments if s.page == part.page]
        frames = [f.ocr_text for f in video.keyframes if f.page == part.page]
        # 整部简介无法定位多分集，多个分集分别采用本集证据。
        content = " ".join([*(s.evidence_text for s in segments if s.source in
                               ("desc_comment", "subtitle", "videoshot_ocr")), *frames])
        if len(video.parts) == 1:
            content += " " + description
        body = _norm(content)
        hits, missing = [], []
        for chapter_id in dict.fromkeys([part.chapter_id, *(s.chapter_id for s in segments)]):
            chapter = chapters.get(chapter_id)
            if not chapter:
                continue
            found = [p for p in chapter.key_points if _norm(p) and _norm(p) in body]
            absent = [p for p in chapter.key_points if p not in found]
            hits.extend(found)
            missing.extend(absent)
            if absent:
                gaps.append(BiliSubtopicGap(chapter_id=chapter_id, chapter_title=chapter.title, page=part.page,
                                            missing_points=absent, hit_points=found,
                                            suggested_fillers=_fillers(alternatives, chapter_id, absent)))
        conn.execute("UPDATE bili_parts SET subtopic_hits_json=?,subtopic_missing_json=? WHERE video_id=? AND page=?",
                     (json.dumps(hits, ensure_ascii=False), json.dumps(missing, ensure_ascii=False), video_id, part.page))
    return gaps


def _label_segments(segments):
    """按请求用已配置模型缩短 OCR 片段标题，仅接受对应位置的字符串。"""
    if not segments:
        return
    texts = [s["evidence_text"][:1800] for s in segments]
    result = byom_client.call_optional_llm(json.dumps(texts, ensure_ascii=False),
        "输入是课堂 OCR 文本数组。依序归纳每项的考点短标题，仅返回等长 JSON 字符串数组。")
    if result.get("ok"):
        try:
            labels = json.loads(result["content"])
        except (ValueError, KeyError):
            return
        if isinstance(labels, list) and len(labels) == len(segments):
            for segment, label in zip(segments, labels):
                if isinstance(label, str) and label.strip():
                    segment["topic_label"] = redact_credentials(label.strip()[:80])


def deep_verify_video(conn, slug: str, bvid: str, req: BiliDeepVerifyRequest, *,
                      runner=None, getter=None, ocr_runner=None) -> BiliDeepVerifyResult:
    """并行证据渠道按集独立降级，统一发布新切片、预览图和子考点缺口。"""
    from .bili_service import _api, build_course_term_index, _homework_weights, _refresh_video_totals, _segment_priority

    profile = load_course_profile(conn, slug)
    video = next((v for v in profile.bili_videos if v.bvid == bvid), None) if profile else None
    if not video:
        raise KeyError("课程视频不存在")
    pages = {p.page for p in video.parts}
    requested = pages if req.pages is None else set(req.pages)
    if not requested or not requested.issubset(pages):
        raise ValueError("请指定本视频已有的分集")
    parts = [p for p in video.parts if p.page in requested]
    terms = build_course_term_index(conn, profile, profile.bili_match_rules)
    getter = getter or httpx.get
    cids = {p.page: p.cid for p in parts}
    warnings = []
    if any(not p.cid and (req.use_videoshot or (req.use_subtitle and p.page != 1)) for p in parts):
        raw = _api("player/pagelist", bvid, 15, getter)
        if isinstance(raw, list):
            for entry in raw:
                try:
                    page, cid = int(entry["page"]), int(entry["cid"])
                except (KeyError, ValueError, TypeError):
                    continue
                if page in requested and cid > 0:
                    cids[page] = cid
    updates, frames, failed_ocr = {}, {}, set()
    for part in parts:
        if req.use_subtitle:
            try:
                lines = _subtitles(bvid, part, cids[part.page], runner or subprocess.run, getter)
            except (httpx.HTTPError, OSError, TypeError, ValueError, AttributeError, KeyError):
                lines = []
            if lines:
                updates[part.page, "subtitle"] = _timeline_segments(lines, profile, video.mode_tag, terms, "subtitle")
            else:
                warnings.append(f"P{part.page} 暂无可用字幕。")
        if not req.use_videoshot:
            continue
        snapshots = []
        if cids[part.page]:
            try:
                snapshots, complete = _sample_frames(bvid, cids[part.page], part, req.max_frames_per_page,
                                                      getter, ocr_runner, warnings)
                if not complete:
                    failed_ocr.add(part.page)
            except (httpx.HTTPError, OSError, TypeError, ValueError, KeyError, AttributeError, OverflowError):
                pass
        if not snapshots:
            warnings.append(f"P{part.page} 暂无可用预览图。")
            continue
        frames[part.page] = []
        ocr_lines = []
        for i, (sec, text, binary) in enumerate(snapshots):
            filename = f"p{part.page}_{sec}.jpg"
            url = f"/api/bili/keyframes/{slug}/{bvid}/{filename}"
            frame = BiliKeyframePreview(page=part.page, time_sec=sec, time_label=f"{sec//60}:{sec%60:02d}",
                                        image_url=url, ocr_text=text)
            frames[part.page].append((frame, binary))
            end = snapshots[i+1][0] if i+1 < len(snapshots) else (part.duration or sec+1)
            if text and end > sec:
                ocr_lines.append((sec, end, text, url))
        if ocr_lines and part.page not in failed_ocr:
            segments = _timeline_segments(ocr_lines, profile, video.mode_tag, terms, "videoshot_ocr")
            if req.use_byom_vlm:
                _label_segments(segments)
            updates[part.page, "videoshot_ocr"] = segments

    # 慢速外部调用结束后才取得写锁，合并其他请求已经发布的分集信息。
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id,description,comments_json FROM bili_videos WHERE course_slug=? AND bvid=?",
                           (slug, bvid)).fetchone()
        if row is None:
            raise KeyError("课程视频不存在")
        video_id = row["id"]
        current = next(v for v in list_course_bili_videos(conn, slug) if v.bvid == bvid)
        current_pages = {p.page:p for p in current.parts}
        if any(p.page not in current_pages or (current_pages[p.page].cid and cids[p.page]
               and current_pages[p.page].cid != cids[p.page]) for p in parts):
            raise ValueError("分集已变化，请重新验真")
        for page, cid in cids.items():
            if cid:
                conn.execute("UPDATE bili_parts SET cid=? WHERE video_id=? AND page=?", (cid, video_id, page))
        # 用合并后的整段证据评分，单次验真只读取一次全课作业权重。
        weights = _homework_weights(conn, slug) if updates else {}
        for (page, source), segments in updates.items():
            for seg in segments:
                seg["priority_score"] = _segment_priority(
                    seg["priority_score"], weights.get(seg["chapter_id"]), seg["evidence_text"])
            _store_segments(conn, slug, video_id, bvid, page, source, segments)
        # 本次 OCR 中断时保留旧版完整的帧与证据，首次采集仍可发布预览图。
        for page in failed_ocr:
            if any(f.page == page and f.ocr_text for f in current.keyframes):
                frames.pop(page, None)
        previews = [f.model_dump() for f in current.keyframes if f.page not in frames]
        for items in frames.values():
            for frame, binary in items:
                _write_frame(keyframe_path(slug, bvid, f"p{frame.page}_{frame.time_sec}.jpg"), binary)
                previews.append(frame.model_dump())
        previews.sort(key=lambda f: (f["page"], f["time_sec"]))
        conn.execute("UPDATE bili_videos SET keyframes_json=? WHERE id=?",
                     (json.dumps(previews, ensure_ascii=False), video_id))
        verified_pages = set(frames) | {p for p, source in updates}
        if not current.deep_verified:
            verified_pages.update(s.page for s in current.segments if s.source == "desc_comment" and s.page in requested)
            if len(parts) == len(current.parts) == 1 and row["description"]:
                verified_pages.add(parts[0].page)
        gaps = current.subtopic_gaps
        if verified_pages:
            gaps = _scan_gaps(conn, slug, video_id, profile, current, row["description"], verified_pages)
            conn.execute("UPDATE bili_videos SET deep_verified=1,deep_verified_at=?,subtopic_gaps_json=? WHERE id=?",
                         (datetime.now(timezone.utc).isoformat(), json.dumps([g.model_dump() for g in gaps],
                                                                           ensure_ascii=False), video_id))
        _refresh_video_totals(conn, slug, bvid)
        updated = next(v for v in list_course_bili_videos(conn, slug) if v.bvid == bvid)
    sync_course_mirror(conn, slug)
    return BiliDeepVerifyResult(bvid=bvid, video=updated, subtopic_gaps=gaps, warnings=warnings,
        subtitle_segments=sum(len(s) for (p, kind), s in updates.items() if kind == "subtitle"),
        ocr_segments=sum(len(s) for (p, kind), s in updates.items() if kind == "videoshot_ocr"),
        desc_segments=sum(s.source == "desc_comment" and s.page in requested for s in updated.segments),
        keyframes_saved=sum(len(items) for items in frames.values()))

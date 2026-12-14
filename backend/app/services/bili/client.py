"""B 站 CLI、公开接口与读取缓存。"""

import hashlib
import html
import json
import logging
import os
import re
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone

import httpx

from ... import config
from ...database import get_connection, init_db
from ...models.schemas import BiliSearchCandidate
from ..ingestion import redact_credentials


_LOG = logging.getLogger("backend.app.services.bili_service")
_BV = re.compile(r"BV[0-9A-Za-z]{10}(?![0-9A-Za-z])")
_WEB = "https://www.bilibili.com/video/"
_API = "https://api.bilibili.com/x/"
_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
            "Referer": "https://www.bilibili.com"}


def _warn(operation: str, reason: str) -> None:
    """输出可聚合的错误分类，忽略外部错误正文与请求参数。"""
    _LOG.warning("视频适配器降级 [%s/%s]", operation, reason, extra={"operation": operation, "reason": reason})


def _seconds(value) -> int:
    """解析秒数、累计分钟及小时格式。"""
    fields = str(value or 0).split(":")
    if len(fields) > 3 or any(not s.isdecimal() for s in fields):
        return 0
    total = 0
    for field in fields:
        total = total * 60 + int(field)
    return total


def _cache_file(key):
    """使用查询指纹作为镜像文件名。"""
    return config.get_data_dir() / "bili_cache" / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def _cached(key):
    """仅返回未过期的数据库记录，镜像缺失时一并恢复。"""
    path = config.get_db_path()
    if not path.exists():
        init_db(path)
    with closing(get_connection(path)) as conn:
        row = conn.execute("SELECT response_json FROM bili_search_cache WHERE cache_key=? AND expires_at>CURRENT_TIMESTAMP",
                           (key,)).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row[0])
    except ValueError:
        return None
    mirror = _cache_file(key)
    if not mirror.exists():
        config.atomic_write_text(mirror, row[0])
    return data


def _cache(key, data, hours):
    """在同一写锁内更新缓存有效期及可读镜像。"""
    raw = json.dumps(data, ensure_ascii=False)
    with closing(get_connection()) as conn, conn:
        conn.execute("""INSERT INTO bili_search_cache(cache_key,response_json,expires_at)
                        VALUES(?,?,datetime('now',?))
                        ON CONFLICT(cache_key) DO UPDATE SET response_json=excluded.response_json,
                        expires_at=excluded.expires_at, created_at=CURRENT_TIMESTAMP""", (key, raw, f"+{hours} hours"))
        config.atomic_write_text(_cache_file(key), raw)


def _cli(args, timeout, runner):
    """读取命令的 JSON 数据字段，并捕获不可用、超时及协议错误。"""
    try:
        res = runner(["bili", *args, "--json"], capture_output=True, encoding="utf-8", errors="replace",
                     timeout=timeout, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                     **config.subprocess_window_kwargs())
        payload = json.loads(res.stdout)
        if res.returncode == 0 and isinstance(payload, dict) and payload.get("ok") is True:
            return payload.get("data")
        _warn(args[0], "upstream_error")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError) as exc:
        _warn(args[0], type(exc).__name__)
    return None


def run_bili_search(query: str, max_results: int = 8, timeout: int = 20, *, runner=None) -> list[BiliSearchCandidate]:
    """检索 B 站候选视频，成功结果保留十二小时。"""
    query = redact_credentials(query.strip())
    if not query or max_results <= 0:
        return []
    key = f"search:{max_results}:{query}"
    cached = _cached(key)
    if cached is not None:
        return [BiliSearchCandidate(**row) for row in cached]
    rows = _cli(["search", "--type", "video", query, "-n", str(max_results)], timeout, runner or subprocess.run)
    if not isinstance(rows, list):
        return []
    results = []
    for row in rows[:max_results]:
        if not isinstance(row, dict) or not _BV.fullmatch(str(row.get("bvid", ""))) or not row.get("title"):
            continue
        bvid = row["bvid"]
        results.append(BiliSearchCandidate(
            bvid=bvid, title=redact_credentials(html.unescape(re.sub("<[^>]+>", "", str(row["title"])))),
            author=redact_credentials(str(row.get("author") or "")), play_count=_seconds(row.get("play")),
            duration_seconds=_seconds(row.get("duration")), url=_WEB + bvid,
        ))
    _cache(key, [v.model_dump() for v in results], 12)
    return results


_CLI_SEARCH_PROVIDER = run_bili_search


def _comment_texts(comments):
    """从结构化热评中仅保留前二十条可读正文。"""
    texts = []
    if isinstance(comments, str):
        comments = [comments]
    if not isinstance(comments, list):
        return []
    for comment in (comments or [])[:20]:
        if isinstance(comment, dict):
            comment = comment.get("message") or comment.get("content", "")
            if isinstance(comment, dict):
                comment = comment.get("message", "")
        if isinstance(comment, str) and comment.strip():
            texts.append(redact_credentials(comment.strip()))
    return texts


def fetch_bili_video_l1_bundle(bvid, timeout=15, *, runner=None):
    """获取公开视频统计、简介、AI 摘要和热评，成功结果缓存一天。"""
    if not _BV.fullmatch(bvid):
        raise ValueError("BV 号格式无效")
    key = "video_l1:" + bvid
    cached = _cached(key)
    if cached is not None:
        return cached
    raw = _cli(["video", bvid, "--ai", "-c"], timeout, runner or subprocess.run)
    if not isinstance(raw, dict):
        return {}
    video = raw.get("video", raw)
    if not isinstance(video, dict) or not video:
        return {}
    stats = video.get("stats") or video.get("stat")
    stats = stats if isinstance(stats, dict) else {}
    owner = video.get("owner")
    owner = owner if isinstance(owner, dict) else {}
    bundle = {"stats": {k: _seconds(stats.get(k)) for k in ("view", "like", "coin", "favorite")},
              "author": redact_credentials(str(owner.get("name") or "")), "uid": str(owner.get("id") or owner.get("mid") or ""),
              "description": redact_credentials(str(video.get("description") or video.get("desc") or "")),
              "ai_summary": redact_credentials(str(raw.get("ai_summary") or "")), "comments": _comment_texts(raw.get("comments"))}
    _cache(key, bundle, 24)
    return bundle


def fetch_up_videos(up_name_or_uid, max_results=6, timeout=15, *, runner=None):
    """从指定讲师的最新投稿提取候选，缺失的作者名以查询值回填。"""
    up_name_or_uid = redact_credentials(str(up_name_or_uid).strip())
    if not up_name_or_uid or max_results <= 0:
        return []
    key = f"up:{max_results}:{up_name_or_uid}"
    cached = _cached(key)
    if cached is not None:
        return [BiliSearchCandidate(**v) for v in cached]
    rows = _cli(["user-videos", up_name_or_uid, "-n", str(max_results)], timeout, runner or subprocess.run)
    if not isinstance(rows, list):
        return []
    results = []
    for row in rows[:max_results]:
        if not isinstance(row, dict) or not _BV.fullmatch(str(row.get("bvid"))) or not row.get("title"):
            continue
        owner = row.get("owner") if isinstance(row.get("owner"), dict) else {}
        stats = row.get("stats") if isinstance(row.get("stats"), dict) else {}
        results.append(BiliSearchCandidate(
            bvid=row["bvid"], title=redact_credentials(row["title"]),
            author=redact_credentials(owner.get("name") or up_name_or_uid),
            play_count=_seconds(stats.get("view") or row.get("play")),
            duration_seconds=_seconds(row.get("duration_seconds") or row.get("duration")), url=_WEB+row["bvid"],
            source_channel="up_videos"))
    _cache(key, [v.model_dump() for v in results], 12)
    return results


_CLI_UP_PROVIDER = fetch_up_videos
_CLI_L1_PROVIDER = fetch_bili_video_l1_bundle


def _api(endpoint, bvid, timeout, getter):
    """请求公开接口，只接受成功业务状态的数据。"""
    try:
        response = getter(_API + endpoint, params={"bvid": bvid}, headers=_HEADERS, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, dict) and payload.get("code") == 0:
            return payload.get("data")
        _warn(endpoint, "upstream_error")
    except (httpx.HTTPError, OSError, ValueError) as exc:
        _warn(endpoint, type(exc).__name__)
    return None


def _pages(raw) -> list[dict]:
    """检查分集清单完整性，避免半份响应覆盖原映射。"""
    if not isinstance(raw, list):
        return []
    result = []
    seen = set()
    for row in raw:
        if not isinstance(row, dict):
            return []
        page = _seconds(row.get("page"))
        title = row.get("part") or row.get("title")
        if not page or page in seen or not isinstance(title, str) or not title.strip():
            return []
        seen.add(page)
        # 老缓存没有 cid，缺失值交给深度验真按需补拉。
        result.append({"page": page, "part": redact_credentials(title.strip()), "duration": _seconds(row.get("duration")),
                       "cid": _seconds(row.get("cid"))})
    return sorted(result, key=lambda p: p["page"])


def fetch_bili_video_detail_and_parts(bvid: str, timeout: int = 15, *, runner=None, getter=None, page_fallback=None) -> dict:
    """合并 CLI 元数据与公开分集清单，完整结果缓存一天。"""
    if not _BV.fullmatch(bvid):
        raise ValueError("BV 号格式无效")
    key = "video:" + bvid
    cached = _cached(key)
    if cached is not None:
        return cached
    if getter is None and runner is None and page_fallback is None:
        page_fallback = _sdk_pagelist
    raw = _cli(["video", bvid], timeout, runner or subprocess.run)
    meta = raw.get("video", raw) if isinstance(raw, dict) else {}
    getter = getter or httpx.get
    parts = _pages(_api("player/pagelist", bvid, timeout, getter))
    if not isinstance(meta, dict) or not meta.get("title"):
        raw = _api("web-interface/view", bvid, timeout, getter)
        meta = raw if isinstance(raw, dict) else {}
        parts = parts or _pages(meta.get("pages"))
    if not parts and page_fallback:
        parts = _pages(page_fallback(bvid, timeout))
    if not meta.get("title") and not parts:
        return {}
    title = redact_credentials(meta.get("title") or bvid)
    duration = _seconds(meta.get("duration_seconds") or meta.get("duration")) or sum(p["duration"] for p in parts)
    owner = meta.get("owner")
    stats = meta.get("stats") or meta.get("stat")
    detail = {"bvid": bvid, "title": title, "duration_seconds": duration,
              "author": redact_credentials(str(owner.get("name", ""))) if isinstance(owner, dict) else "",
              "play_count": _seconds(stats.get("view")) if isinstance(stats, dict) else 0,
              "url": _WEB + bvid, "fetched_at": datetime.now(timezone.utc).isoformat(),
              "parts": parts or [{"page": 1, "part": title, "duration": duration}], "single_part_fallback": not parts}
    if isinstance(stats, dict):
        detail["stats"] = {k: _seconds(stats[k]) for k in ("view", "like", "coin", "favorite") if k in stats}
    if meta.get("desc") or meta.get("description"):
        detail["description"] = redact_credentials(str(meta.get("desc") or meta["description"]))
    if parts and meta.get("title"):
        _cache(key, detail, 24)
    return detail


_CLI_DETAIL_PROVIDER = fetch_bili_video_detail_and_parts


def _sdk_pagelist(bvid, timeout):
    """实跑时用本机 bili 的匿名 SDK 重试同一公开分集接口，限制子进程总时长。"""
    if config.is_frozen():
        # 冻结时 sys.executable 指向桌面程序，无法作为 Python 解释器使用。
        _warn("sdk_pagelist", "unavailable")
        return []
    script = ("import asyncio,json,sys; from bilibili_api.video import Video; "
              "print(json.dumps(asyncio.run(Video(bvid=sys.argv[1]).get_pages()),ensure_ascii=True))")
    try:
        res = subprocess.run([sys.executable, "-X", "utf8", "-c", script, bvid],
                             capture_output=True, encoding="utf-8", timeout=timeout,
                             **config.subprocess_window_kwargs())
        if res.returncode == 0:
            return json.loads(res.stdout)
    except (subprocess.SubprocessError, OSError, ValueError):
        pass
    _warn("sdk_pagelist", "unavailable")
    return []

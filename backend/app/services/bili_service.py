"""B 站服务的兼容导入入口及真实课程建档命令。"""

import argparse
import hashlib
import html
import json
import logging
import math
import os
import re
import subprocess
import sys
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .. import config
from ..models import schemas as contracts
from . import byom_client
from ..database import get_connection, init_db
from ..models.schemas import (
    BiliPartMapping, BiliPartProgressRequest, BiliSearchCandidate, BiliVideoMapping,
    BiliUpPreferenceItem, BiliWarningItem, ChapterNode, CourseProfile, OfflineProfilePatchRequest,
    StudyMode,
)
from .bili_verify import deep_verify_video
from .ingestion import _apply_patch, redact_credentials
from .mirror import core_coverage, list_course_bili_videos, load_course_profile, sync_course_mirror
from .bili import (
    _LOG, _BV, _WEB, _API, _HEADERS, _warn, _seconds, _cache_file, _cached, _cache, _cli,
    run_bili_search, _CLI_SEARCH_PROVIDER, seed_default_up_preferences, list_up_preferences,
    _sync_preference_flags, upsert_up_preference, add_up_preference, delete_up_preference,
    up_preference_kind, _comment_texts, fetch_bili_video_l1_bundle, fetch_up_videos, _CLI_UP_PROVIDER,
    _CLI_L1_PROVIDER, _TIMESTAMP, extract_timestamp_toc, _STYLES, _WARNINGS, _book_terms, _assess,
    assess_mapped_video, refresh_course_bili_metadata, search_and_rank_candidates, _api, _pages,
    fetch_bili_video_detail_and_parts, _CLI_DETAIL_PROVIDER, build_bili_search_queries, _TOPICS,
    _GROUPS, _OVERVIEW, _GENERIC, _BOUNDARIES, _boundary_term_hit, _exclusion_hit, _global_exclusion_hit,
    _norm, _subject_tokens, _score, _course_terms, _COURSE_NOISE_TERMS, build_course_term_index,
    match_part_to_chapters, _refresh_video_totals, _homework_weights, _homework_bonus, _segment_priority,
    _save_timestamp_toc, rescore_course_bili_videos, map_and_save_video, update_part_progress,
    load_course_match_rules, save_course_match_rules, suggest_course_match_rules, default_course_match_rules,
    default_global_match_rules, compile_match_rules, sanitize_match_rules, detect_preset_id,
    MATCH_RULES_PREF_PREFIX, _COURSE_HEADINGS, _recommendations,
    _import_scope_evidence, import_recommended_md, _sdk_pagelist, _seed_choice, seed_real_bili_mappings,
    _video_row, _chapter_name, _update_fields, update_video_meta, list_segments, _segment_fields,
    _insert_segment, create_segment, update_segment, delete_segment, _playable_items, _play_time,
    auto_compose_course_videos, _RefineVideo, _RefinePart, _RefineSegment, _Refinement,
    apply_ai_refine_result, _refine_video_context, build_or_run_ai_refine,
)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="将 B 站真实课程按分集映射到本校考纲")
    parser.add_argument("--seed-real", action="store_true", required=True)
    parser.parse_args()
    with closing(get_connection(init_db())) as connection:
        report = seed_real_bili_mappings(connection)
        print(json.dumps(report, ensure_ascii=False, indent=2))
    sys.exit(1 if report["missing"] else 0)

"""汇总 B 站数据获取、检索排序、分集映射与切片服务。"""

from .client import (
    _LOG, _BV, _WEB, _API, _HEADERS, _warn, _seconds, _cache_file, _cached, _cache, _cli,
    run_bili_search, _CLI_SEARCH_PROVIDER, _comment_texts, fetch_bili_video_l1_bundle, fetch_up_videos,
    _CLI_UP_PROVIDER, _CLI_L1_PROVIDER, _api, _pages, fetch_bili_video_detail_and_parts,
    _CLI_DETAIL_PROVIDER, _sdk_pagelist,
)
from .ranking import (
    seed_default_up_preferences, list_up_preferences, _sync_preference_flags, upsert_up_preference,
    add_up_preference, delete_up_preference, up_preference_kind, _STYLES, _WARNINGS, _assess,
    assess_mapped_video, refresh_course_bili_metadata, search_and_rank_candidates,
    build_bili_search_queries, _refresh_video_totals, _COURSE_HEADINGS, _recommendations,
    _import_scope_evidence, _seed_choice,
)
from .match_rules import (
    MATCH_RULES_PREF_PREFIX, builtin_boundary_pairs, builtin_topic_lines, compile_match_rules,
    default_course_match_rules, default_global_match_rules, detect_preset_id,
    load_course_match_rules, rescore_course_bili_videos, sanitize_match_rules,
    save_course_match_rules, suggest_course_match_rules,
)
from .matcher import (
    _TIMESTAMP, extract_timestamp_toc, _book_terms, _TOPICS, _GROUPS, _OVERVIEW, _GENERIC, _BOUNDARIES,
    _boundary_term_hit, _exclusion_hit, _global_exclusion_hit, _norm, _subject_tokens, _score,
    _course_terms, build_course_term_index, _COURSE_NOISE_TERMS, match_part_to_chapters,
    _homework_weights, _homework_bonus, _save_timestamp_toc,
    map_and_save_video, update_part_progress, import_recommended_md, seed_real_bili_mappings,
)
from .segments import (
    _segment_priority, _video_row, _chapter_name, _update_fields, update_video_meta, list_segments, _segment_fields,
    _insert_segment, create_segment, update_segment, delete_segment, _playable_items, _play_time,
    auto_compose_course_videos, _RefineVideo, _RefinePart, _RefineSegment, _Refinement,
    apply_ai_refine_result, _refine_video_context, build_or_run_ai_refine,
)

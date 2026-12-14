"""教材知识库服务的兼容导入入口。"""

import base64
import gc
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unicodedata
from contextlib import ExitStack, contextmanager
from difflib import SequenceMatcher
from functools import lru_cache
from glob import escape as glob_escape
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import Protocol
from urllib.parse import quote
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

import pymupdf

from .. import config
from ..models.schemas import (
    AcquisitionLink, ConverterBackendInfo, MatchedTextbookChapter, PdfVerificationReport,
    TextbookAcquisitionGuide, TextbookChapterDetail, TextbookChapterSummary, TextbookClue,
    TextbookDetail, TextbookIngestResult, TextbookLockRequest, TextbookSearchHit,
)
from . import byom_client
from .ingestion import extract_text_from_file, located_lines
from .mirror import sync_course_mirror
from ..search.tokens import _HAN, _index_tokens, _token_runs
from .textbook import (
    _course_row, _book_row, get_textbook_chapter, _book_detail, list_textbooks, _CLUE_WORDS,
    _course_aliases, _read_clue_files, _lecture_order, mine_textbook_clues, _ISBN_CANDIDATE,
    _clean_isbn, _valid_isbn, _isbn_identity, _isbn_candidates, parse_isbn_from_image,
    lock_textbook_edition, _NUMERAL, _CHAPTER_PREFIX, _EDITION, _THEOREM, _number, _chapter_numbers,
    _compact, _title_affinity, _match_course_chapter, _sample_pdf, _edition_number, _reference_marks,
    _chapter_report, verify_candidate_pdf, _library_search_links, _local_candidates,
    get_acquisition_guide, _LOCAL_BACKEND, _CHAPTER_HEADING, _OCR_LOCK, _rapid_engine, _ocr_image,
    _page_png, TextbookConverterBackend, _LocalConverter, _MinerUConverter, _Pix2TextConverter,
    _ByomConverter, _CONVERTERS, list_converter_backends, _atomic_bytes, _word_lines, _text_pages,
    _text_lines, _source_pages, _artifact_path, _book_folder, _write_transaction, _boundaries,
    _index_block, _chapter_key, _photo_block, _chapter_blocks, _publish, _start_source, _check_source,
    ingest_textbook_file, build_skeleton_kb, supplement_page_photo, _search_snippet,
    search_textbook_fts,
)

"""往年卷处理服务的兼容导入入口。"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import zipfile
from bisect import bisect_right
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from uuid import uuid4

import cv2
import img2pdf
import numpy as np
import pymupdf
from docx import Document
from docx.oxml.ns import qn
from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError

from .. import config
from ..models.schemas import (
    PastExamPageItem, PastExamPaperDetail, PastExamPaperSummary, PastExamQuestionItem,
    PastExamQuestionUpdate, QuizQuestionCreateRequest,
)
from . import quiz_service
from .bili_service import match_part_to_chapters
from .mirror import load_course_profile
from .past_exam import (
    MAX_UPLOAD_BYTES, MAX_UNPACKED_BYTES, safe_path, relative_path, stored_path, paper_dir, export_url,
    _asset_url, require_course, _PAPERS, require_paper, _paper_summary, list_papers, _page_item,
    get_page, _question_item, list_questions, get_paper_detail, update_question, _SECTION, _PAPER_TITLE,
    _NUMBER, _OPTION, _ANNOTATION, _KEY_TITLE, _KEY_ITEM, _KIND_LABEL, _multi_answer, _ExamDraft,
    _split_paper, _question_fields, _ocr_blocks, _native_lines, _figure_crops, _publish_exam_files,
    _match_chapter, _reconciled_fields, _question_pairs, _save_extracted, extract_and_segment_questions,
    _quiz_card, send_questions_to_quiz, _typ_string, _typ_text, _typ_source, build_track2_typst_pdfs,
    _FULL_FRAME, _IMAGE_SUFFIXES, _DEFAULT_CLEAN, _ordered_quad, _has_paper_edge,
    detect_document_corners, _canonical_corners, _deskew_scan, clean_exam_page_image,
    _decode_upload_image, _text_box, _pdf_pages, _preview_font, _word_math, _word_content,
    _wrap_word_line, _word_image, _word_pages, _zip_image_pages, _uploaded_pages, _limited_uploads,
    _png_bytes, _write_page_image, _clean_and_save, _remove_created, create_and_ingest_paper,
    _reprocess_page, process_page, _a4_canvas_png, build_track1_pdf,
    detect_paper_question_blocks, split_paper_questions_to_quiz,
)

"""汇总往年卷存储、页面处理、切题与 Typst 导出服务。"""

from .store import (
    MAX_UPLOAD_BYTES, MAX_UNPACKED_BYTES, safe_path, relative_path, stored_path, paper_dir, export_url,
    _asset_url, require_course, _PAPERS, require_paper, _paper_summary, list_papers, _page_item,
    get_page, _question_item, list_questions, get_paper_detail, update_question, _KIND_LABEL,
    _multi_answer, _publish_exam_files, _quiz_card, send_questions_to_quiz,
    _limited_uploads, _png_bytes, _write_page_image, _remove_created,
)
from .imaging import (
    _FULL_FRAME, _IMAGE_SUFFIXES, _DEFAULT_CLEAN, _ordered_quad, _has_paper_edge,
    detect_document_corners, _canonical_corners, _deskew_scan, clean_exam_page_image,
    _decode_upload_image, _text_box, _pdf_pages, _preview_font, _word_content,
    _wrap_word_line, _word_image, _word_pages, _zip_image_pages, _uploaded_pages, _clean_and_save,
    create_and_ingest_paper, _reprocess_page, process_page, _a4_canvas_png, build_track1_pdf,
)
from .extract import (
    _SECTION, _PAPER_TITLE, _NUMBER, _OPTION, _ANNOTATION, _KEY_TITLE, _KEY_ITEM, _ExamDraft,
    _split_paper, _question_fields, _ocr_blocks, _word_math, _native_lines, _figure_crops, _match_chapter,
    _reconciled_fields, _question_pairs, _save_extracted, extract_and_segment_questions,
)
from .split_crop import detect_paper_question_blocks, split_paper_questions_to_quiz
from .typst_export import _typ_string, _typ_text, _typ_source, build_track2_typst_pdfs

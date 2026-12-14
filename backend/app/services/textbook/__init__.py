"""汇总教材线索、文档转换与知识库入库服务。"""

from .clues import (
    _course_row, _book_row, get_textbook_chapter, _book_detail, list_textbooks, _CLUE_WORDS,
    _course_aliases, _read_clue_files, _lecture_order, mine_textbook_clues, _ISBN_CANDIDATE,
    _clean_isbn, _valid_isbn, _isbn_identity, _isbn_candidates, parse_isbn_from_image,
    lock_textbook_edition, _EDITION, _THEOREM, _edition_number, _reference_marks, _chapter_report,
    _sample_pdf, verify_candidate_pdf, _library_search_links, _local_candidates, get_acquisition_guide,
)
from .converters import (
    _NUMERAL, _CHAPTER_PREFIX, _number, _chapter_numbers, _compact, _title_affinity,
    _LOCAL_BACKEND, _CHAPTER_HEADING, _OCR_LOCK, _rapid_engine, _ocr_image, _page_png,
    TextbookConverterBackend, _LocalConverter, _MinerUConverter, _Pix2TextConverter, _ByomConverter,
    _CONVERTERS, list_converter_backends, _word_lines, _text_pages, _text_lines, _source_pages,
)
from .ingest import (
    _match_course_chapter, _atomic_bytes, _artifact_path, _book_folder, _write_transaction, _boundaries,
    _index_block, _chapter_key, _photo_block, _chapter_blocks, _publish, _start_source, _check_source,
    ingest_textbook_file, build_skeleton_kb, supplement_page_photo, _search_snippet,
    search_textbook_fts,
)
from ...search.tokens import _HAN, _index_tokens, _token_runs

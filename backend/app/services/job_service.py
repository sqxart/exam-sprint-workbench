"""SQLite WAL 轻量单 Worker 后台任务队列与实时进度通知服务。"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from ..database import CourseArchivedError, get_connection, init_db
from ..models.schemas import BiliDeepVerifyRequest
from . import bili_verify, inbox_service, past_exam_service, sync_bridge_service, textbook_service

JOB_STATUSES = ("PENDING", "RUNNING", "COMPLETED", "FAILED", "INTERRUPTED", "CANCELLED")
TERMINAL_STATUSES = {"COMPLETED", "FAILED", "INTERRUPTED", "CANCELLED"}
SUPPORTED_JOB_TYPES = (
    "textbook_ingest",
    "bili_deep_verify",
    "past_exam_extract",
    "manifest_import",
    "external_sync_import",
)


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    """将 background_jobs 数据库行转换为对外 JSON 字典。"""
    if row is None:
        return None
    item = dict(row)
    for src_key, dst_key, default in (
        ("payload_json", "payload", {}),
        ("result_json", "result", {}),
    ):
        raw = item.pop(src_key, "{}")
        try:
            item[dst_key] = json.loads(raw or "{}")
        except json.JSONDecodeError:
            item[dst_key] = default
    return item


def mark_interrupted_on_startup(conn: sqlite3.Connection) -> int:
    """服务启动时将遗留 RUNNING 状态任务标为 INTERRUPTED，保留续跑入口。"""
    cur = conn.execute(
        """UPDATE background_jobs
           SET status='INTERRUPTED',
               message=CASE WHEN message='' THEN '服务上次重启导致任务中断，可点击续跑' ELSE message END,
               updated_at=CURRENT_TIMESTAMP
           WHERE status='RUNNING'"""
    )
    return int(cur.rowcount or 0)


def get_job(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    """按 ID 查询单个后台任务，不存在时抛出 KeyError。"""
    row = conn.execute("SELECT * FROM background_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise KeyError("后台任务不存在")
    return _row_to_dict(row)  # type: ignore[return-value]


def list_jobs(
    conn: sqlite3.Connection,
    *,
    course_slug: str | None = None,
    status: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """按创建时间倒序列出后台任务记录。"""
    clauses = ["1=1"]
    params: list[Any] = []
    if course_slug:
        clauses.append("course_slug = ?")
        params.append(course_slug)
    if status:
        clauses.append("status = ?")
        params.append(status)
    rows = conn.execute(
        f"SELECT * FROM background_jobs WHERE {' AND '.join(clauses)} ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (*params, max(1, min(limit, 100))),
    ).fetchall()
    return [_row_to_dict(row) for row in rows if row is not None]


def enqueue_job(
    conn: sqlite3.Connection,
    job_type: str,
    *,
    course_slug: str = "",
    title: str = "",
    payload: dict[str, Any] | None = None,
    progress_total: int = 1,
    notify: bool = True,
) -> dict[str, Any]:
    """将受支持的异步重型任务写入 background_jobs 并唤醒单 Worker 执行。"""
    if job_type not in SUPPORTED_JOB_TYPES:
        raise ValueError(f"不支持的后台任务类型：{job_type}")
    if course_slug:
        course_row = conn.execute("SELECT is_archived FROM courses WHERE slug = ?", (course_slug,)).fetchone()
        if course_row is not None and int(course_row["is_archived"] or 0) == 1:
            raise CourseArchivedError("课程已归档，请先取消归档后再执行后台任务")
    job_id = uuid4().hex[:16]
    default_titles = {
        "textbook_ingest": "教材拆章与索引构建",
        "bili_deep_verify": "B 站分集字幕与关键帧核验",
        "past_exam_extract": "往年卷 OCR 切题与对齐",
        "manifest_import": "课程收件箱 Manifest 批量导入",
        "external_sync_import": "外部资料增量同步与导入",
    }
    row = conn.execute(
        """INSERT INTO background_jobs(
               id, course_slug, job_type, title, status, progress_current, progress_total,
               message, payload_json
           ) VALUES (?,?,?,?, 'PENDING', 0, ?, '等待后台执行…', ?)
           RETURNING *""",
        (
            job_id,
            course_slug,
            job_type,
            title or default_titles[job_type],
            max(1, int(progress_total)),
            json.dumps(payload or {}, ensure_ascii=False),
        ),
    ).fetchone()
    result = _row_to_dict(row)
    if notify:
        job_runner.notify_change()
    return result  # type: ignore[return-value]


def resume_job(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    """将 INTERRUPTED 或 FAILED 任务重置为 PENDING 并唤醒 Worker 续跑。"""
    job = get_job(conn, job_id)
    if job["status"] not in ("INTERRUPTED", "FAILED"):
        raise ValueError(f"当前状态 {job['status']} 不支持续跑")
    row = conn.execute(
        """UPDATE background_jobs
           SET status='PENDING', error_text='', message='已重新排队等待续跑…',
               finished_at='', updated_at=CURRENT_TIMESTAMP
           WHERE id=?
           RETURNING *""",
        (job_id,),
    ).fetchone()
    job_runner.notify_change()
    return _row_to_dict(row)  # type: ignore[return-value]


def cancel_job(conn: sqlite3.Connection, job_id: str) -> dict[str, Any]:
    """取消尚未完成的 PENDING/INTERRUPTED 任务（RUNNING 任务标记取消状态）。"""
    job = get_job(conn, job_id)
    if job["status"] in ("COMPLETED", "CANCELLED"):
        return job
    row = conn.execute(
        """UPDATE background_jobs
           SET status='CANCELLED', message='任务已取消',
               finished_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP
           WHERE id=?
           RETURNING *""",
        (job_id,),
    ).fetchone()
    job_runner.notify_change()
    return _row_to_dict(row)  # type: ignore[return-value]


class BackgroundJobRunner:
    """单进程单一后台 Worker 线程管理器，通过 BEGIN IMMEDIATE 抢占 SQLite 任务。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._seq = 0
        self._db_path: Path | None = None

    def notify_change(self) -> None:
        """唤醒等待中的 Worker 或 SSE 订阅方。"""
        with self._cond:
            self._seq += 1
            self._cond.notify_all()

    def current_seq(self) -> int:
        """返回当前状态变化序号。"""
        with self._lock:
            return self._seq

    def wait_for_change(self, last_seq: int, timeout: float = 1.0) -> int:
        """阻塞等待状态版本号变化或超时，供 SSE 生成器使用。"""
        with self._cond:
            if self._seq == last_seq:
                self._cond.wait(timeout=timeout)
            return self._seq

    def start(self, db_path: Path | None = None) -> None:
        """在服务启动时清理遗留 RUNNING 任务并拉起唯一 Worker 线程。"""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._db_path = db_path or init_db()
            with closing(get_connection(self._db_path)) as conn, conn:
                mark_interrupted_on_startup(conn)
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="coursehub-job-worker",
                daemon=True,
            )
            self._thread.start()
            self._seq += 1
            self._cond.notify_all()

    def stop(self, timeout: float = 5.0) -> None:
        """通知 Worker 停止并等待当前线程安全退出。"""
        with self._lock:
            self._stop_event.set()
            thread = self._thread
            self._cond.notify_all()
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            self._thread = None
            self._db_path = None

    def _open_conn(self) -> sqlite3.Connection:
        """为 Worker 线程创建独立的 SQLite 连接。"""
        return get_connection(self._db_path)

    def _claim_next_job(self) -> dict[str, Any] | None:
        """严格使用 BEGIN IMMEDIATE 原子抢占一条 PENDING 任务后立即提交释放写锁。"""
        with closing(self._open_conn()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT id FROM background_jobs
                   WHERE status = 'PENDING'
                   ORDER BY created_at ASC, rowid ASC
                   LIMIT 1"""
            ).fetchone()
            if row is None:
                conn.rollback()
                return None
            claimed = conn.execute(
                """UPDATE background_jobs
                   SET status='RUNNING',
                       started_at=CASE WHEN started_at='' THEN CURRENT_TIMESTAMP ELSE started_at END,
                       updated_at=CURRENT_TIMESTAMP,
                       message='正在处理…'
                   WHERE id=? AND status='PENDING'
                   RETURNING *""",
                (row["id"],),
            ).fetchone()
            conn.commit()
            return _row_to_dict(claimed)

    def _report_progress(self, job_id: str, current: int, total: int, message: str) -> None:
        """实时将进度写回 SQLite 并通知 SSE 订阅方。"""
        with closing(self._open_conn()) as conn, conn:
            conn.execute(
                """UPDATE background_jobs
                   SET progress_current=?, progress_total=?, message=?, updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='RUNNING'""",
                (int(current), max(1, int(total)), message, job_id),
            )
        self.notify_change()

    def _finish_job(
        self,
        job_id: str,
        *,
        status: str,
        result: dict[str, Any] | None = None,
        error_text: str = "",
        message: str = "",
        progress_current: int | None = None,
        progress_total: int | None = None,
    ) -> None:
        """写回终态结果（若任务已被用户取消则保留 CANCELLED 状态）。"""
        with closing(self._open_conn()) as conn, conn:
            cur = conn.execute("SELECT status, progress_total FROM background_jobs WHERE id=?", (job_id,)).fetchone()
            if cur is None or cur["status"] == "CANCELLED":
                self.notify_change()
                return
            final_total = progress_total if progress_total is not None else max(1, int(cur["progress_total"] or 1))
            final_current = (
                progress_current
                if progress_current is not None
                else (final_total if status == "COMPLETED" else 0)
            )
            conn.execute(
                """UPDATE background_jobs
                   SET status=?,
                       progress_current=?,
                       progress_total=?,
                       message=?,
                       result_json=?,
                       error_text=?,
                       finished_at=CURRENT_TIMESTAMP,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (
                    status,
                    int(final_current),
                    int(final_total),
                    message,
                    json.dumps(result or {}, ensure_ascii=False),
                    error_text,
                    job_id,
                ),
            )
        self.notify_change()

    def _execute_job(self, job: dict[str, Any]) -> None:
        """按 job_type 分发执行真实业务处理函数，使用每线程独立连接。"""
        job_id = job["id"]
        job_type = job["job_type"]
        slug = job["course_slug"]
        payload = job.get("payload") or {}
        total = max(1, int(job.get("progress_total") or 1))
        self.notify_change()

        handlers: dict[str, Callable[[], tuple[dict[str, Any], int, int, str]]] = {}

        def run_textbook() -> tuple[dict[str, Any], int, int, str]:
            self._report_progress(job_id, 0, total, "正在解析教材页面与目录边界…")
            with closing(self._open_conn()) as conn:
                res = textbook_service.ingest_textbook_file(
                    conn,
                    slug,
                    payload["file_path"],
                    textbook_id=payload.get("textbook_id"),
                    chunk_size=int(payload.get("chunk_size", 12)),
                    max_pages=payload.get("max_pages"),
                    backend=payload.get("backend", "local_pymupdf_rapidocr"),
                    allow_small_chunks=bool(payload.get("allow_small_chunks", False)),
                )
            done = max(1, res.processed_pages)
            return res.model_dump(), done, max(done, res.total_pages), f"教材入库完成（{res.processed_pages}/{res.total_pages} 页）"

        def run_bili_verify() -> tuple[dict[str, Any], int, int, str]:
            self._report_progress(job_id, 0, 1, "正在核验 B 站字幕与雪碧图关键帧…")
            req = BiliDeepVerifyRequest(**(payload.get("request") or {}))
            with closing(self._open_conn()) as conn:
                res = bili_verify.deep_verify_video(conn, slug, payload["bvid"], req)
            total_segs = res.subtitle_segments + res.ocr_segments + res.desc_segments
            return res.model_dump(), 1, 1, f"深验完成：提取 {total_segs} 条考点切片"

        def run_past_exam() -> tuple[dict[str, Any], int, int, str]:
            self._report_progress(job_id, 0, 1, "正在切分往年卷题目并匹配章节…")
            with closing(self._open_conn()) as conn:
                items = past_exam_service.extract_and_segment_questions(conn, slug, int(payload["paper_id"]))
            return (
                {"questions": [item.model_dump() for item in items], "count": len(items)},
                1,
                1,
                f"试卷切题完成：共 {len(items)} 道题",
            )

        def run_manifest() -> tuple[dict[str, Any], int, int, str]:
            self._report_progress(job_id, 0, 1, "正在校验并导入 CourseInboxManifest…")
            with closing(self._open_conn()) as conn, conn:
                res = inbox_service.import_manifest_bundle(
                    conn,
                    Path(payload["bundle_dir"]),
                    course_slug_override=payload.get("course_slug") or None,
                    require_7z=bool(payload.get("require_7z", False)),
                )
            msg = f"导入完成：新增 {res['created']}，更新 {res['updated']}，跳过 {res['skipped']}"
            return res, 1, 1, msg

        def run_external_sync() -> tuple[dict[str, Any], int, int, str]:
            """执行课程同步与导入，并在事务提交后返回完成进度。"""
            self._report_progress(job_id, 0, 2, "正在执行外部同步器拉取最新课程资料…")
            with closing(self._open_conn()) as conn, conn:
                res = sync_bridge_service.run_external_sync_and_import(
                    conn, slug, provider=payload.get("provider"), binding_id=payload.get("binding_id"),
                )
            msg = f"同步导入完成：新增 {res['created']}，更新 {res['updated']}，跳过 {res['skipped']}"
            return res, 2, 2, msg

        handlers.update({
            "textbook_ingest": run_textbook,
            "bili_deep_verify": run_bili_verify,
            "past_exam_extract": run_past_exam,
            "manifest_import": run_manifest,
            "external_sync_import": run_external_sync,
        })

        try:
            handler = handlers.get(job_type)
            if handler is None:
                raise ValueError(f"未注册的任务处理器：{job_type}")
            result_data, done_cur, done_total, done_msg = handler()
            self._finish_job(
                job_id,
                status="COMPLETED",
                result=result_data,
                message=done_msg,
                progress_current=done_cur,
                progress_total=done_total,
            )
        except sync_bridge_service.SyncBridgeError as exc:
            # 异步任务保留与同步接口一致的失败类型与退出码。
            self._finish_job(
                job_id, status="FAILED", result={"error_type": exc.error_type, "exit_code": exc.exit_code},
                error_text=str(exc), message=f"任务执行失败：{exc}",
            )
        except Exception as exc:  # noqa: BLE001
            self._finish_job(
                job_id,
                status="FAILED",
                error_text=str(exc) or exc.__class__.__name__,
                message=f"任务执行失败：{exc}",
            )

    def _worker_loop(self) -> None:
        """唯一后台消费循环，空闲时阻塞在条件变量上直至被入队或停机唤醒。"""
        while not self._stop_event.is_set():
            seq_before = self.current_seq()
            try:
                job = self._claim_next_job()
            except Exception:  # noqa: BLE001
                job = None
            if job is not None:
                self._execute_job(job)
                continue
            with self._cond:
                if not self._stop_event.is_set() and self._seq == seq_before:
                    self._cond.wait(timeout=5.0)


job_runner = BackgroundJobRunner()

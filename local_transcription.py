"""Durable, account-store-scoped transcription queue for the local workbench."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid4

import config
import llm
import public_demo
from audio_recognition import UnusableAudio, recognize
from classroom import MAX_AUDIO_BYTES, object_name, public_job, validate_audio_file

LOG = logging.getLogger(__name__)
LEASE_SECONDS = 120
RETENTION_SECONDS = 7 * 86400
TERMINAL = "('completed', 'failed')"
_queue_lock = threading.Lock()
_pending: deque[Path] = deque()
_scheduled: set[Path] = set()
_worker: threading.Thread | None = None


def available() -> bool:
    return not config.CLOUD and not public_demo.active.get() and find_spec("faster_whisper") is not None


def _store() -> Path:
    if not available():
        raise llm.AppError("local_transcription_unavailable", "本机尚未安装录音转写组件。")
    return (config.tmp_dir() / "transcriptions").resolve()


@contextmanager
def _connect(store: Path):
    store.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store / "jobs.db", timeout=8)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, filename TEXT NOT NULL, extension TEXT NOT NULL, size_bytes INTEGER NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL, finished_at REAL, duration_seconds REAL,
            error_code TEXT, transcript TEXT, segments TEXT, attempts INTEGER NOT NULL DEFAULT 0,
            lease_until REAL
        )""")
        yield conn


def submit(filename: str | None, size: int | None, stream: BinaryIO) -> dict:
    store = _store()
    extension = validate_audio_file(filename, size)
    job_id = str(uuid4())
    created_at = datetime.now(timezone.utc).isoformat()
    store.mkdir(parents=True, exist_ok=True)
    source = store / object_name(job_id, extension)
    total = 0
    try:
        with source.open("xb") as destination:
            while chunk := stream.read(1024 * 1024):
                total += len(chunk)
                if total > size or total > MAX_AUDIO_BYTES:
                    raise llm.AppError("audio_too_large", "录音超过允许的大小。")
                destination.write(chunk)
        if total != size:
            raise llm.AppError("audio_upload_incomplete", "录音未完整接收，请重新上传。")
        with _connect(store) as conn:
            conn.execute(
                "INSERT INTO jobs (id, filename, extension, size_bytes, status, created_at)"
                " VALUES (?, ?, ?, ?, 'queued', ?)",
                (job_id, filename, extension, size, created_at),
            )
            result = public_job(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
    except Exception:
        source.unlink(missing_ok=True)
        raise
    _schedule(store)
    return result


def list_jobs() -> list[dict]:
    store = _store()
    _schedule(store)
    with _connect(store) as conn:
        rows = conn.execute(
            "SELECT id, filename, size_bytes, status, created_at, duration_seconds, error_code"
            " FROM jobs ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
        return [public_job(row) for row in rows]


def read_job(job_id: str) -> dict:
    store = _store()
    try:
        job_id = str(UUID(job_id))
    except ValueError:
        raise llm.AppError("invalid_request", "转写任务编号无效。") from None
    with _connect(store) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise llm.AppError("transcription_not_found", "找不到此转写任务。")
    if row["status"] in ("queued", "processing"):
        _schedule(store)
    data = dict(row)
    if data["segments"] is not None:
        data["segments"] = json.loads(data["segments"])
    return public_job(data, include_text=True)


def _schedule(store: Path) -> None:
    global _worker
    with _queue_lock:
        if store not in _scheduled:
            _scheduled.add(store)
            _pending.append(store)
        if _worker is None:
            _worker = threading.Thread(target=_drain, name="local-transcription", daemon=True)
            _worker.start()


def _claim(store: Path):
    now = time.time()
    with _connect(store) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE jobs SET status = 'failed', error_code = 'audio_worker_interrupted', finished_at = ?"
            " WHERE status = 'processing' AND lease_until <= ? AND attempts >= 2", (now, now),
        )
        row = conn.execute(
            "SELECT id FROM jobs WHERE status = 'queued' OR (status = 'processing' AND lease_until <= ?)"
            " ORDER BY created_at LIMIT 1", (now,),
        ).fetchone()
        if row is None:
            return None
        return conn.execute(
            "UPDATE jobs SET status = 'processing', attempts = attempts + 1, lease_until = ?"
            " WHERE id = ? RETURNING *", (now + LEASE_SECONDS, row["id"]),
        ).fetchone()


def _drain() -> None:
    global _worker
    while True:
        with _queue_lock:
            if not _pending:
                _worker = None
                return
            store = _pending.popleft()
        try:
            _cleanup(store)
            while True:
                with _queue_lock:
                    job = _claim(store)
                    if job is None:
                        _cleanup(store)
                        _scheduled.remove(store)
                        break
                _process(store, job)
        except (sqlite3.Error, OSError):
            LOG.exception("Local transcription queue could not access its store")
            with _queue_lock:
                _scheduled.discard(store)


def _process(store: Path, job: sqlite3.Row) -> None:
    source = store / object_name(job["id"], job["extension"])
    stop = threading.Event()

    def renew():
        while not stop.wait(30):
            try:
                with _connect(store) as conn:
                    now = time.time()
                    updated = conn.execute(
                        "UPDATE jobs SET lease_until = ? WHERE id = ? AND attempts = ?"
                        " AND status = 'processing' AND lease_until > ?",
                        (now + LEASE_SECONDS, job["id"], job["attempts"], now),
                    ).rowcount
                if not updated:
                    return
            except (sqlite3.Error, OSError):
                LOG.warning("Could not renew local transcription lease")

    heartbeat = threading.Thread(target=renew, daemon=True)
    heartbeat.start()
    text = segments = duration = error = None
    try:
        if not source.is_file():
            raise UnusableAudio("audio_source_missing")
        text, segments, duration = recognize(source, job["extension"])
    except UnusableAudio as problem:
        error = problem.code
    except Exception:
        LOG.exception("Local speech recognition failed")
        error = "audio_recognition_failed"
    finally:
        stop.set()
        heartbeat.join()
    with _connect(store) as conn:
        now = time.time()
        saved = conn.execute(
            "UPDATE jobs SET status = ?, transcript = ?, segments = ?, duration_seconds = ?,"
            " error_code = ?, finished_at = ?, lease_until = NULL"
            " WHERE id = ? AND attempts = ? AND status = 'processing' AND lease_until > ?",
            ("failed" if error else "completed", text,
             json.dumps(segments, ensure_ascii=False) if segments is not None else None,
             duration, error, now, job["id"], job["attempts"], now),
        ).rowcount
    if saved:
        try:
            source.unlink(missing_ok=True)
        except OSError:
            LOG.warning("Could not remove a local audio file yet")


def _cleanup(store: Path) -> None:
    with _connect(store) as conn:
        for row in conn.execute(f"SELECT id, extension, finished_at FROM jobs WHERE status IN {TERMINAL}").fetchall():
            try:
                (store / object_name(row["id"], row["extension"])).unlink(missing_ok=True)
            except OSError:
                continue
            if row["finished_at"] <= time.time() - RETENTION_SECONDS:
                conn.execute("DELETE FROM jobs WHERE id = ?", (row["id"],))

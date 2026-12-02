"""Online feedback receipts and account-scoped audio jobs."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import PurePath
from uuid import UUID, uuid4

import cloud_db
import cloud_files
import config
import db
import llm
import public_demo

MAX_AUDIO_BYTES = 45 * 1024 * 1024
MAX_AUDIO_SECONDS = 90 * 60
AUDIO_TYPES = {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav"}


def available(feature: str) -> bool:
    return bool(config.CLOUD and not public_demo.active.get()
                and os.environ.get(f"ZHIXU_{feature.upper()}_ENABLED") == "1")


def _require(feature: str) -> None:
    if not available(feature) or not cloud_db.current_account():
        raise llm.AppError("online_feature_unavailable", "当前工作台尚未启用此功能。")


def _uuid(value, label: str) -> str:
    try:
        return str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        raise llm.AppError("invalid_request", f"{label}无效。") from None


def submit_feedback(data: dict) -> dict:
    _require("feedback")
    request_id = _uuid(data.get("request_id"), "反馈请求编号")
    message = data.get("message")
    if not isinstance(message, str) or not 1 <= len(message.strip()) <= 4000 or "\0" in message:
        raise llm.AppError("invalid_request", "请输入 1–4000 字的问题描述。")
    with db.connect() as conn:
        saved = conn.execute(
            "INSERT INTO feedback (request_id, message) VALUES (?, ?)"
            " ON CONFLICT (owner_id, request_id) DO NOTHING RETURNING id",
            (request_id, message.strip()),
        ).fetchone()
        if saved is None:
            saved = conn.execute("SELECT id FROM feedback WHERE request_id = ?", (request_id,)).fetchone()
        return {"feedback_id": str(saved["id"])}


def object_name(job_id, extension: str) -> str:
    return f"{job_id}{extension}"


def _job(conn, job_id: str, *, lock: bool = False) -> dict:
    row = conn.execute("SELECT * FROM transcription_jobs WHERE id = ?"
                       + (" FOR UPDATE" if lock else ""), (job_id,)).fetchone()
    if row is None:
        raise llm.AppError("transcription_not_found", "找不到此转写任务。")
    return row


def public_job(row: dict, *, include_text: bool = False) -> dict:
    result = {key: row[key] for key in ("id", "filename", "size_bytes", "status",
                                       "created_at", "duration_seconds", "error_code")}
    if include_text and row["status"] == "completed":
        result.update(text=row["transcript"], segments=row["segments"])
    return result


def validate_audio_file(filename: str | None, size: int | None) -> str:
    if (not isinstance(filename, str) or not 1 <= len(filename) <= 255
            or any(ord(char) < 32 or char in "/\\" for char in filename)):
        raise llm.AppError("invalid_request", "录音文件名无效。")
    extension = PurePath(filename).suffix.lower()
    if extension not in AUDIO_TYPES:
        raise llm.AppError("audio_unsupported", "请选择 MP3、M4A 或 WAV 录音。")
    if type(size) is not int or not 0 < size <= MAX_AUDIO_BYTES:
        raise llm.AppError("audio_too_large", "请选择非空且不超过 45 MiB 的录音。")
    return extension


def begin_transcription(data: dict) -> dict:
    _require("transcription")
    filename, size = data.get("filename"), data.get("size_bytes")
    extension = validate_audio_file(filename, size)
    resume = data.get("id")
    with db.connect() as conn:
        if resume is not None:
            job_id = _uuid(resume, "转写任务编号")
            row = _job(conn, job_id, lock=True)
            if row["filename"] != filename or row["size_bytes"] != size:
                raise llm.AppError("audio_upload_conflict", "请选择这个任务原来的录音文件。")
            if row["status"] != "uploading":
                return {"job": public_job(row)}
            if row["created_at"] <= datetime.now(timezone.utc) - timedelta(hours=24):
                raise llm.AppError("audio_upload_expired", "上传任务已过期，请重新选择录音。")
        else:
            job_id = str(uuid4())
            row = conn.execute(
                "INSERT INTO transcription_jobs (id, filename, extension, size_bytes, status)"
                " VALUES (?, ?, ?, ?, 'uploading') RETURNING *",
                (job_id, filename, extension, size),
            ).fetchone()
        upload = cloud_files.audio_upload(object_name(job_id, extension))
        return {"job": public_job(row), "upload": {**upload, "content_type": AUDIO_TYPES[extension]}}


def complete_upload(job_id: str) -> dict:
    _require("transcription")
    job_id = _uuid(job_id, "转写任务编号")
    with db.connect() as conn:
        row = _job(conn, job_id, lock=True)
        if row["status"] != "uploading":
            return public_job(row)
        if row["created_at"] <= datetime.now(timezone.utc) - timedelta(hours=24):
            raise llm.AppError("audio_upload_expired", "上传任务已过期，请重新选择录音。")
        try:
            size = cloud_files.audio_size(object_name(job_id, row["extension"]))
        except FileNotFoundError:
            raise llm.AppError("audio_upload_incomplete", "录音尚未上传完成。") from None
        if size != row["size_bytes"]:
            raise llm.AppError("audio_upload_conflict", "录音大小与申请不一致，请重新上传。")
        conn.execute("UPDATE transcription_jobs SET status = 'queued' WHERE id = ?", (job_id,))
        return public_job({**row, "status": "queued"})


def transcriptions() -> list[dict]:
    _require("transcription")
    return [public_job(row) for row in db.q(
        "SELECT id, filename, size_bytes, status, created_at, duration_seconds, error_code"
        " FROM transcription_jobs ORDER BY created_at DESC LIMIT 30"
    )]


def transcription(job_id: str) -> dict:
    _require("transcription")
    with db.connect() as conn:
        return public_job(_job(conn, _uuid(job_id, "转写任务编号")), include_text=True)

"""Private background worker for the hosted classroom audio queue."""
from __future__ import annotations

import logging
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import httpx
import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from audio_recognition import UnusableAudio, recognize
from classroom import MAX_AUDIO_BYTES, object_name
from cloud_files import AUDIO_BUCKET

LOG = logging.getLogger(__name__)
LEASE = "interval '3 minutes'"
TERMINAL = "'completed', 'failed'"


@contextmanager
def connect():
    dsn = os.environ["ZHIXU_AUDIO_DATABASE_URL"]
    if conninfo_to_dict(dsn).get("user", "").split(".", 1)[0] != "zhixu_audio_worker":
        raise RuntimeError("Use the restricted zhixu_audio_worker role")
    with psycopg.connect(dsn, row_factory=dict_row, sslmode="require",
                         connect_timeout=8, prepare_threshold=None) as conn:
        yield conn


class AudioStorage:
    def __init__(self, client: httpx.Client):
        self.client = client
        self.base = os.environ["SUPABASE_URL"].rstrip("/")
        self.key = os.environ.get("SUPABASE_PUBLISHABLE_KEY") or os.environ["SUPABASE_ANON_KEY"]
        self.login = {"email": os.environ["ZHIXU_AUDIO_WORKER_EMAIL"],
                      "password": os.environ["ZHIXU_AUDIO_WORKER_PASSWORD"]}
        self.token = ""
        self.refresh_at = 0

    def headers(self):
        if time.monotonic() >= self.refresh_at:
            response = self.client.post(self.base + "/auth/v1/token",
                                        params={"grant_type": "password"},
                                        headers={"apikey": self.key}, json=self.login)
            response.raise_for_status()
            result = response.json()
            if result["user"]["app_metadata"].get("zhixu_audio_worker") is not True:
                raise RuntimeError("Storage user lacks the audio worker claim")
            self.token = result["access_token"]
            self.refresh_at = time.monotonic() + max(1, int(result["expires_in"]) - 60)
        return {"apikey": self.key, "authorization": f"Bearer {self.token}", "accept-encoding": "identity"}

    @staticmethod
    def key_for(job: dict) -> str:
        return f"{job['owner_id']}/{object_name(job['id'], job['extension'])}"

    def download(self, job: dict, target: Path) -> None:
        route = "/storage/v1/object/authenticated/" + AUDIO_BUCKET + "/" + quote(self.key_for(job), safe="/")
        size = 0
        with self.client.stream("GET", self.base + route, headers=self.headers()) as response:
            response.raise_for_status()
            with target.open("wb") as file:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > min(job["size_bytes"], MAX_AUDIO_BYTES):
                        raise UnusableAudio("audio_size_mismatch")
                    file.write(chunk)
        if size != job["size_bytes"]:
            raise UnusableAudio("audio_size_mismatch")

    def remove(self, job: dict) -> None:
        response = self.client.request("DELETE", self.base + "/storage/v1/object/" + AUDIO_BUCKET,
                                       headers=self.headers(), json={"prefixes": [self.key_for(job)]})
        response.raise_for_status()


def claim() -> dict | None:
    with connect() as conn:
        return conn.execute(
            "WITH next_job AS (SELECT id FROM zhixu.transcription_jobs"
            " WHERE attempts < 2 AND (status = 'queued' OR (status = 'processing' AND lease_until <= now()))"
            " ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)"
            " UPDATE zhixu.transcription_jobs AS job SET status = 'processing', attempts = attempts + 1,"
            f" lease_id = %s, lease_until = now() + {LEASE}"
            " FROM next_job WHERE job.id = next_job.id RETURNING job.*", (uuid4(),),
        ).fetchone()


@contextmanager
def heartbeat(job: dict):
    stop = threading.Event()

    def renew():
        while not stop.wait(30):
            try:
                with connect() as conn:
                    renewed = conn.execute(
                        f"UPDATE zhixu.transcription_jobs SET lease_until = now() + {LEASE}"
                        " WHERE id = %s AND lease_id = %s AND status = 'processing' AND lease_until > now()",
                        (job["id"], job["lease_id"]),
                    ).rowcount
                if not renewed:
                    return
            except psycopg.Error as error:
                LOG.warning("Could not renew audio lease (%s)", type(error).__name__)

    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def finish(job: dict, text=None, segments=None, duration=None, error=None) -> None:
    with connect() as conn:
        status = "failed" if error else "completed"
        conn.execute(
            "UPDATE zhixu.transcription_jobs SET status = %s, transcript = %s, segments = %s,"
            " duration_seconds = %s, error_code = %s, finished_at = now(), cleanup_at = now(),"
            " lease_id = NULL, lease_until = NULL"
            " WHERE id = %s AND lease_id = %s AND status = 'processing' AND lease_until > now()",
            (status, text, Jsonb(segments) if segments is not None else None, duration, error,
             job["id"], job["lease_id"]),
        )


def maintain(storage: AudioStorage) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE zhixu.transcription_jobs SET status = 'failed', finished_at = now(), cleanup_at = now(),"
            " error_code = CASE WHEN status = 'uploading' THEN 'audio_upload_expired' ELSE 'audio_worker_interrupted' END,"
            " lease_id = NULL, lease_until = NULL"
            " WHERE (status = 'uploading' AND created_at <= now() - interval '24 hours')"
            " OR (status = 'processing' AND attempts = 2 AND lease_until <= now())"
        )
        objects = conn.execute(
            "SELECT id, owner_id, extension, created_at, error_code FROM zhixu.transcription_jobs"
            " WHERE cleanup_at <= now() ORDER BY cleanup_at LIMIT 20"
        ).fetchall()
    for job in objects:
        try:
            storage.remove(job)
        except httpx.HTTPError as error:
            LOG.warning("Audio cleanup will be retried (%s)", type(error).__name__)
            schedule = "now() + interval '5 minutes'"
        else:
            # A signed TUS upload already started before expiry can finish later.
            schedule = ("CASE WHEN created_at + interval '51 hours' > now()"
                        " THEN created_at + interval '51 hours' END"
                        if job["error_code"] == "audio_upload_expired" else "NULL")
        with connect() as conn:
            conn.execute(f"UPDATE zhixu.transcription_jobs SET cleanup_at = {schedule} WHERE id = %s", (job["id"],))
    with connect() as conn:
        conn.execute(
            f"DELETE FROM zhixu.transcription_jobs WHERE status IN ({TERMINAL})"
            " AND cleanup_at IS NULL AND finished_at <= now() - interval '7 days'"
        )
        conn.execute(
            "UPDATE zhixu.transcription_jobs SET transcript = NULL, segments = NULL, status = 'failed',"
            " error_code = 'audio_result_expired' WHERE status = 'completed'"
            " AND finished_at <= now() - interval '7 days'"
        )


def process(storage: AudioStorage, job: dict) -> None:
    with heartbeat(job), tempfile.TemporaryDirectory(prefix="zhixu-transcription-") as directory:
        source = Path(directory) / object_name(job["id"], job["extension"])
        try:
            storage.download(job, source)
            text, segments, duration = recognize(source, job["extension"])
        except UnusableAudio as error:
            finish(job, error=error.code)
        except (OSError, RuntimeError, httpx.HTTPError) as error:
            LOG.warning("Audio recognition failed (%s)", type(error).__name__)
            finish(job, error="audio_recognition_failed")
        else:
            finish(job, text, segments, duration)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with httpx.Client(timeout=60, follow_redirects=False, trust_env=False) as client:
        storage = AudioStorage(client)
        storage.headers()
        LOG.info("Classroom transcription worker started")
        while True:
            try:
                maintain(storage)
                job = claim()
                if job:
                    process(storage, job)
                    continue
            except (psycopg.Error, httpx.HTTPError) as error:
                LOG.warning("Audio queue temporarily unavailable (%s)", type(error).__name__)
            time.sleep(5)


if __name__ == "__main__":
    main()

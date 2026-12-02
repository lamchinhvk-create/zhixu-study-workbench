"""Private Supabase Storage operations scoped to the current signed-in account."""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from uuid import UUID

import httpx

import db
import public_demo
from auth import _public_key, _valid_url

BUCKET = "zhixu-files"
AUDIO_BUCKET = "zhixu-audio"
MAX_FILE_BYTES = 20 * 1024 * 1024
DOWNLOAD_TTL_SECONDS = 60
_OCTET_STREAM = "application/octet-stream"
_SEGMENT = re.compile(r"[A-Za-z0-9._ -]+")
_TOKEN = re.compile(r"[A-Za-z0-9._-]+")
_account: ContextVar[tuple[str, str] | None] = ContextVar("storage_account", default=None)


class StorageError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _unavailable() -> StorageError:
    return StorageError(503, "storage_unavailable", "云端文件服务暂不可用，请稍后重试。")


def _too_large() -> StorageError:
    return StorageError(413, "file_too_large", "云端文件最大支持 20 MB。")


@contextmanager
def use_account(user_id: str, access_token: str):
    """Bind the authenticated user's credentials for this request and its workers."""
    if not access_token or not _TOKEN.fullmatch(access_token):
        raise StorageError(401, "storage_session_required", "请重新登录后访问云端文件。")
    scope = _account.set((str(UUID(user_id)), access_token))
    try:
        yield
    finally:
        _account.reset(scope)


def active() -> bool:
    return _account.get() is not None


def _current_account() -> tuple[str, str]:
    account = _account.get()
    if account is None:
        raise StorageError(401, "storage_session_required", "请登录后访问云端文件。")
    return account


def _key(relative_key: str) -> str:
    user_id, _ = _current_account()
    if (len(relative_key) > 1024 - len(user_id) - 1 or
            any(part in (".", "..") or not _SEGMENT.fullmatch(part)
                for part in relative_key.split("/"))):
        raise StorageError(400, "invalid_storage_key", "云端文件路径无效。")
    return f"{user_id}/{relative_key}"


def _object_path(route: str, key: str, bucket: str = BUCKET) -> str:
    return f"/object{route}/{bucket}/{quote(key, safe='/')}"


def _response_error(response: httpx.Response) -> Exception:
    status = response.status_code
    try:
        response.read()
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        code = payload.get("code")
        if code == "NoSuchBucket" or payload.get("message") == "Bucket not found":
            return StorageError(503, "storage_not_configured", "云端文件存储尚未配置完成。")
        if code == "NoSuchKey" or payload.get("message") == "Object not found":
            return FileNotFoundError("云端文件不存在。")
        # Legacy Storage errors put the actual status in the response body.
        try:
            status = int(payload.get("statusCode", status))
        except (ValueError, TypeError):
            pass
    if status == 401:
        return StorageError(401, "storage_session_required", "请重新登录后访问云端文件。")
    if status == 403:
        return StorageError(403, "storage_forbidden", "当前账号无法访问此云端文件。")
    if status == 409:
        return StorageError(409, "storage_conflict", "云端文件已存在，请重新选择文件。")
    if status == 413:
        return _too_large()
    if status == 429:
        return StorageError(429, "storage_rate_limited", "云端文件操作过于频繁，请稍后重试。")
    return _unavailable()


@contextmanager
def _request(method: str, path: str, *, headers: dict | None = None, **kwargs):
    _, access_token = _current_account()
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    key = (os.environ.get("SUPABASE_PUBLISHABLE_KEY", "").strip()
           or os.environ.get("SUPABASE_ANON_KEY", "").strip())
    if not _valid_url(url) or not _public_key(key):
        raise StorageError(503, "storage_not_configured", "云端文件存储尚未配置完成。")
    base = f"{url}/storage/v1"
    request_headers = {
        "apikey": key,
        "authorization": f"Bearer {access_token}",
        "accept-encoding": "identity",
        **(headers or {}),
    }
    try:
        with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
            with client.stream(method, base + path, headers=request_headers, **kwargs) as response:
                if not response.is_success:
                    raise _response_error(response)
                yield base, response
    except (httpx.HTTPError, httpx.InvalidURL):
        raise _unavailable() from None


def put(relative_key: str, content: bytes) -> None:
    if public_demo.active.get():
        if len(content) > public_demo.MAX_FILE_BYTES:
            raise StorageError(413, "file_too_large", "演示版单份文件最多 3.9 MB。")
        with db.connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_setting('zhixu.owner_id'), 0))")
            used = conn.execute("SELECT COALESCE(SUM(octet_length(content)), 0) AS size"
                                " FROM demo_files WHERE path <> ?", (relative_key,)).fetchone()["size"]
            if used + len(content) > 12_000_000:
                raise StorageError(413, "file_too_large", "此演示工作区已用完 12 MB，请先删除不再使用的文件。")
            conn.execute("INSERT INTO demo_files (path, content) VALUES (?, ?)"
                         " ON CONFLICT (owner_id, path) DO UPDATE SET content = excluded.content",
                         (relative_key, content))
        return
    if len(content) > MAX_FILE_BYTES:
        raise _too_large()
    path = _object_path("", _key(relative_key))
    headers = {
        "content-type": _OCTET_STREAM,
        "cache-control": "private, no-store",
        "x-upsert": "true",
    }
    with _request("POST", path, headers=headers, content=content):
        pass


def read(relative_key: str) -> bytes:
    if public_demo.active.get():
        row = db.q1("SELECT content FROM demo_files WHERE path = ?", (relative_key,))
        if row is None:
            raise FileNotFoundError(relative_key)
        return bytes(row["content"])
    path = _object_path("/authenticated", _key(relative_key))
    with _request("GET", path) as (_, response):
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise _unavailable()
        content = bytearray()
        for chunk in response.iter_bytes():
            if len(content) + len(chunk) > MAX_FILE_BYTES:
                raise _too_large()
            content.extend(chunk)
        return bytes(content)


def remove(relative_key: str) -> None:
    if public_demo.active.get():
        db.x("DELETE FROM demo_files WHERE path = ?", (relative_key,))
        return
    try:
        with _request("DELETE", f"/object/{BUCKET}", json={"prefixes": [_key(relative_key)]}):
            pass
    except FileNotFoundError:
        pass


def _signed_url(base: str, response: httpx.Response, field: str, path: str,
                filename: str | None = None) -> str:
    try:
        response.read()
        signed = urlsplit(response.json()[field])
        token, = parse_qs(signed.query)["token"]
    except (ValueError, TypeError, KeyError, AttributeError):
        raise _unavailable() from None
    if (signed.scheme or signed.netloc or signed.fragment or
            unquote(signed.path) != unquote(path) or not _TOKEN.fullmatch(token)):
        raise _unavailable()
    params = {"token": token}
    if filename is not None:
        params["download"] = re.sub(r"[\x00-\x1f\x7f]", "", filename) or "download"
    return f"{base}{path}?{urlencode(params)}"


def signed_download(relative_key: str, filename: str | None = None) -> str:
    path = _object_path("/sign", _key(relative_key))
    with _request("POST", path, json={"expiresIn": DOWNLOAD_TTL_SECONDS}) as (base, response):
        return _signed_url(base, response, "signedURL", path, filename)


def signed_upload(relative_key: str) -> dict:
    """Issue a PUT URL for a server-generated key, with overwrites disabled."""
    path = _object_path("/upload/sign", _key(relative_key))
    with _request("POST", path) as (base, response):
        url = _signed_url(base, response, "url", path)
    return {"url": url, "method": "PUT", "headers": {"content-type": _OCTET_STREAM}}


def audio_upload(relative_key: str) -> dict:
    """Sign one audio object for Supabase's signed TUS endpoint."""
    key = _key(relative_key)
    path = _object_path("/upload/sign", key, AUDIO_BUCKET)
    with _request("POST", path) as (base, response):
        url = _signed_url(base, response, "url", path)
    project = urlsplit(base)
    hosted = re.fullmatch(r"([a-z0-9-]+)\.supabase\.co", project.netloc)
    storage_host = f"{hosted[1]}.storage.supabase.co" if hosted else project.netloc
    return {
        "endpoint": f"{project.scheme}://{storage_host}/storage/v1/upload/resumable/sign",
        "token": parse_qs(urlsplit(url).query)["token"][0],
        "bucket": AUDIO_BUCKET,
        "object": key,
    }


def audio_size(relative_key: str) -> int:
    path = _object_path("/info", _key(relative_key), AUDIO_BUCKET)
    try:
        with _request("GET", path) as (_, response):
            response.read()
            payload = response.json()
        size = int(payload["size"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise _unavailable() from None
    if size < 0:
        raise _unavailable()
    return size

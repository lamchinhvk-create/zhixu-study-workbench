"""FastAPI 入口与全部 HTTP 路由（唯一注册处）。

只做：读请求 → 调模块 → 落库/转错误 → 返回 JSON。
解析、切块、检索、模型调用、DOCX/PDF 生成都在各自模块里。
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import tempfile
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Body, FastAPI, File, Form, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.concurrency import run_in_threadpool

import auth
import account_models
import classroom
import cloud_db
import cloud_files
import config
import db
import llm
import local_transcription
import mindmap
import notes
import officedoc
import paper
import public_demo
import quiz
import rag
import tree

ERROR_STATUS = {
    "invalid_request": 400,
    "online_feature_unavailable": 503,
    "local_transcription_unavailable": 503,
    "audio_unsupported": 415,
    "audio_too_large": 413,
    "audio_upload_conflict": 409,
    "audio_upload_incomplete": 409,
    "audio_upload_expired": 410,
    "transcription_not_found": 404,
    "zone_duplicate": 409,
    "zone_not_found": 404,
    "zone_not_empty": 409,
    "node_not_found": 404,
    "node_not_empty": 409,
    "document_unsupported": 415,
    "document_not_found": 404,
    "page_not_found": 404,
    "page_preview_unavailable": 503,
    "document_too_large": 413,
    "document_parse_failed": 422,
    "duplicate_document": 409,
    "conversation_not_found": 404,
    "note_not_found": 404,
    "model_not_configured": 400,
    "model_request_failed": 502,
    "model_output_invalid": 502,
    "insufficient_evidence": 422,
    "pdf_engine_unavailable": 500,
    "paper_version_mismatch": 409,
    "paper_check_required": 409,
    "export_not_ready": 409,
    "account_keys_unavailable": 503,
    "internal_error": 500,
}

GENERAL_KNOWLEDGE_NOTE = "本次未找到课件依据，以下为通用讲解。"
NO_CITE = "模型没有给出可核对的资料引用，本次回答不作为资料结论。"
QUIZ_SHORT = "当前知识区的资料不足以生成 6 道题。"
MINDMAP_SHORT = "当前资料不足以生成导图。"

_pdf_engine: dict = {"engine": "none", "message": ""}


def _pdf_engine_now() -> str:
    """只读取缓存。COM 自检只在 POST /api/settings/pdf-test 中执行，避免 GET 被 Word 自动化阻塞。"""
    return _pdf_engine["engine"]


def _url(path: str | None) -> str | None:
    if not path:
        return None
    return "/exports/" + Path(path).name


def _row(row) -> dict:
    return dict(row) if row is not None else {}


def _body(payload: dict | None) -> dict:
    return payload if isinstance(payload, dict) else {}


_FOLLOWUP_START = (
    "为什么", "怎么", "如何", "还有", "继续", "再", "然后", "所以",
    "那", "这", "它", "他", "她", "举例", "详细", "展开", "解释",
)
_FOLLOWUP_REFERENCE = re.compile(r"(它们|他们|她们|它|这个|那个|这些|那些|上述|前面|刚才|这里|其中|这种|上面|该)")


def _recent_chat_history(conversation_id: str) -> list[dict]:
    """读取同会话最近消息，仅供模型理解追问；事实依据仍来自本轮 evidence。"""
    rows = db.q(
        "WITH turns AS (SELECT role, content, status, rowid,"
        " LEAD(role) OVER (ORDER BY rowid) AS next_role, LEAD(status) OVER (ORDER BY rowid) AS next_status"
        " FROM messages WHERE conversation_id = ?)"
        " SELECT role, content, status FROM turns"
        " WHERE (role = 'user' AND status = 'answered' AND next_role = 'assistant'"
        " AND next_status IN ('answered', 'partial', 'general_knowledge'))"
        " OR (role = 'assistant' AND status IN ('answered', 'partial', 'general_knowledge'))"
        " ORDER BY rowid DESC LIMIT ?",
        (conversation_id, int(config.CHAT_HISTORY_MAX_MESSAGES)),
    )
    history: list[dict] = []
    for row in reversed(rows):
        text = " ".join((row["content"] or "").split())
        if not text:
            continue
        if len(text) > config.CHAT_HISTORY_MAX_CHARS:
            text = text[:config.CHAT_HISTORY_MAX_CHARS].rstrip() + "…"
        history.append({"role": row["role"], "content": text})
    return history


def _history_user_content(question: str, history: list[dict]) -> str:
    if not history:
        return question
    lines = [
        "【同会话最近对话｜仅用于理解指代、条件和延续讲解；不是资料事实来源】",
    ]
    for message in history:
        label = "学生" if message["role"] == "user" else "助教"
        lines.append(f"{label}：{message['content']}")
    lines.extend(["【当前问题】", question])
    return "\n".join(lines)


def _needs_followup_context(question: str) -> bool:
    text = question.strip()
    if len(text) <= 12 or text.startswith(_FOLLOWUP_START):
        return True
    return len(text) <= 80 and bool(_FOLLOWUP_REFERENCE.search(text))


def _retrieval_query(question: str, history: list[dict]) -> str:
    """追问时补入上一轮学生问题作为检索主题，减少“它/这个”等指代丢失。"""
    if not _needs_followup_context(question):
        return question
    previous = ""
    for message in reversed(history):
        if message["role"] == "user":
            previous = message["content"].strip()
            break
    if not previous or previous == question.strip():
        return question
    previous = previous[:config.CHAT_HISTORY_QUERY_EXTRA_CHARS].strip()
    return f"{previous}\n{question}"


@asynccontextmanager
async def lifespan(app: FastAPI):
    login = app.state.auth = auth.Auth()
    if not config.CLOUD and login.configured:
        db.prepare_account_stores(login.primary, login.user_ids)
        for user_id in sorted(login.user_ids):
            with config.use_store(config.account_dir(user_id)):
                initialize_store()
    elif not config.CLOUD and not login.required:
        initialize_store()
    if not config.CLOUD and (login.configured or not login.required):
        config.ensure_config_security()
    for key in config.SKILL_FILES:
        llm.load_skill(key)
    yield


def initialize_store() -> None:
    db.init_db()
    if not db.fts5_available():
        raise RuntimeError("SQLite FTS5 不可用：请使用带 FTS5 的 Python 3.11")
    rag.refresh_page_indexes()


app = FastAPI(title="知序", lifespan=lifespan)
app.state.auth = auth.Auth()

_VENDOR_DIR = config.WEB_DIR / "vendor"
if _VENDOR_DIR.is_dir():
    app.mount("/vendor", StaticFiles(directory=str(_VENDOR_DIR)), name="vendor")

_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1", "testserver"}
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
_WORKSPACE_ASSETS = {
    "workspace.js": "application/javascript",
    "workspace.css": "text/css",
    "workspace-theme.css": "text/css",
}
_PUBLIC_ROUTES = {
    ("GET", "/"), ("GET", "/api/auth/session"),
    ("POST", "/api/auth/login"), ("POST", "/api/auth/logout"),
    ("GET", "/vendor/tus/tus.min.js"),
    *(("GET", f"/workspace-assets/{name}") for name in _WORKSPACE_ASSETS),
}
_LOCAL_PRIMARY_ROUTES = {
    ("PUT", "/api/settings"), ("POST", "/api/settings/test"), ("POST", "/api/settings/pdf-test"),
}


def _host_name(value: str) -> str:
    host = (value or "").strip().lower()
    if not host:
        return ""
    if host.startswith("["):
        return host.split("]", 1)[0].lstrip("[")
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _request_guard_error(host: str, origin: str | None, sec_fetch_site: str | None,
                         content_length: str | None, *,
                         public_demo_navigation: bool = False,
                         local_audio_upload: bool = False) -> tuple[int, str, str] | None:
    allowed_hosts = set(_ALLOWED_HOSTS)
    if config.CLOUD:
        allowed_hosts.update(_host_name(os.environ[key]) for key in (
            "VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL", "VERCEL_BRANCH_URL", "ZHIXU_PUBLIC_HOST",
        ) if os.environ.get(key))
    if _host_name(host) not in allowed_hosts:
        return 403, "request_forbidden", "仅允许本机访问。"
    if (sec_fetch_site or "").lower() == "cross-site" and not public_demo_navigation:
        return 403, "request_forbidden", "跨站请求被拒绝。"
    if origin:
        try:
            if urlparse(origin).netloc.lower() != host.lower():
                return 403, "request_forbidden", "请求来源与当前服务不一致。"
        except ValueError:
            return 403, "request_forbidden", "请求来源无效。"
    try:
        length = int(content_length or 0)
    except ValueError:
        length = 0
    if config.CLOUD and length > config.CLOUD_REQUEST_BYTES:
        return 413, "invalid_request", "在线接口请求体超过 4MB。"
    if local_audio_upload:
        if length <= 0:
            return 411, "invalid_request", "请从录音上传入口选择文件后上传。"
        if length > classroom.MAX_AUDIO_BYTES + 64 * 1024:
            return 413, "audio_too_large", "本机录音上传上限为 45 MiB。"
        return None
    if length > config.REQUEST_MAX_BYTES:
        return 413, "invalid_request", "请求体超过 25MB 上限。"
    return None


def _auth_error(exc: auth.AuthError) -> JSONResponse:
    return JSONResponse({"error": {"code": exc.code, "message": exc.message}}, status_code=exc.status)


class LocalRequestGuard:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        route = (request.method, request.url.path)
        public_demo_navigation = (
            config.CLOUD
            and route in {("GET", "/demo"), ("GET", "/demo/")}
            and request.headers.get("sec-fetch-mode") == "navigate"
            and request.headers.get("sec-fetch-dest") == "document"
        )

        async def send_response(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for key, value in _SECURITY_HEADERS.items():
                    headers.setdefault(key, value)
                headers["Cache-Control"] = "no-store"
            await send(message)

        blocked = _request_guard_error(
            request.headers.get("host", ""),
            request.headers.get("origin"),
            request.headers.get("sec-fetch-site"),
            request.headers.get("content-length"),
            public_demo_navigation=public_demo_navigation,
            local_audio_upload=not config.CLOUD and route == ("POST", "/api/transcriptions/file"),
        )
        if blocked is not None:
            status, code, message = blocked
            await _auth_error(auth.AuthError(status, code, message))(scope, receive, send_response)
            return

        if request.url.path in ("/demo", "/demo/") or request.url.path.startswith(("/demo/api/", "/demo/exports/")):
            await self.public_demo_request(request, scope, receive, send_response)
            return

        login = request.app.state.auth
        user = None
        try:
            if route == ("GET", "/api/auth/session"):
                user = await login.user_for(request.cookies.get(auth.COOKIE))
            elif (login.required or config.CLOUD) and route not in _PUBLIC_ROUTES and not (
                route[0] == "GET" and route[1].startswith("/vendor/katex/")
            ):
                if not login.configured:
                    raise auth.not_configured()
                user = await login.user_for(request.cookies.get(auth.COOKIE))
                if user is None:
                    raise auth.AuthError(401, "auth_required", "请先登录知序。")
                if config.CLOUD and not os.environ.get("ZHIXU_DATABASE_URL"):
                    raise auth.AuthError(503, "database_not_configured", "在线数据库尚未配置完成。")
                if config.CLOUD and route == ("POST", "/api/settings/pdf-test"):
                    raise auth.AuthError(403, "primary_required", "PDF 转换自检仅在本机可用。")
                if not config.CLOUD and route in _LOCAL_PRIMARY_ROUTES and not user.is_primary:
                    raise auth.AuthError(403, "primary_required", "此设置由主账号管理。")
            if config.CLOUD and not request.url.path.startswith("/api/auth/"):
                claimed = (request.headers.get("X-Zhixu-Account-ID") or "").strip()
                if claimed and (user is None or user.id != claimed):
                    raise auth.AuthError(401, "auth_session_changed", "登录账号已变化，请刷新页面后重试。")
        except auth.AuthError as exc:
            await _auth_error(exc)(scope, receive, send_response)
            return
        request.state.auth_user = user
        if config.CLOUD and user is not None:
            with tempfile.TemporaryDirectory(prefix="zhixu-") as work:
                with (config.use_store(Path(work)), cloud_db.use_account(user.id),
                      cloud_files.use_account(user.id, user.access_token)):
                    config.ensure_dirs()
                    await self.app(scope, receive, send_response)
            return
        root = config.account_dir(user.id) if user is not None else None
        # Keep the account bound until the ASGI response stream and file transfer finish.
        with config.use_store(root):
            await self.app(scope, receive, send_response)

    async def public_demo_request(self, request, scope, receive, send):
        local_demo = not config.CLOUD and os.environ.get("ZHIXU_LOCAL_DEMO") == "1"
        if not local_demo and (not config.CLOUD or not public_demo.enabled()):
            await _auth_error(auth.AuthError(503, "demo_unavailable", "公网演示暂不可用。"))(scope, receive, send)
            return
        path = request.url.path.removeprefix("/demo") or "/"
        if path == "/" and request.method == "GET":
            filename = "index.html" if local_demo else "demo.html"
            await _frontend_page(filename)(scope, receive, send)
            return
        session = ("local", None) if local_demo else public_demo.session_for(request.cookies.get(public_demo.COOKIE))
        visitor, expires_at = session or (None, None)
        if path == "/api/auth/session" and request.method == "GET":
            cookie = None
            if visitor is None:
                visitor, expires_at, cookie = public_demo.create_session()
                with cloud_db.use_account(visitor, demo_expires_at=expires_at):
                    await run_in_threadpool(public_demo.seed)
            response = JSONResponse({"mode": "public_demo", "authenticated": True, "cloud": True,
                                     "user": {"id": visitor}})
            if cookie:
                response.set_cookie(public_demo.COOKIE, cookie, max_age=public_demo.TTL, path="/demo",
                                    httponly=True, secure=True, samesite="strict")
            await response(scope, receive, send)
            return
        if visitor is None:
            await _auth_error(auth.AuthError(401, "auth_required", "请刷新页面以重新打开演示。"))(scope, receive, send)
            return
        if path.startswith(("/api/auth/", "/api/settings")) or path == "/api/documents/upload-url":
            await _auth_error(auth.AuthError(403, "request_forbidden", "此操作需要使用账号版。"))(scope, receive, send)
            return
        token = public_demo.active.set(True)
        try:
            demo_scope = {**scope, "path": path, "raw_path": path.encode("utf-8")}
            if local_demo:
                await self.app(demo_scope, receive, send)
                return
            with (tempfile.TemporaryDirectory(prefix="zhixu-demo-") as work,
                  config.use_store(Path(work)), cloud_db.use_account(visitor, demo_expires_at=expires_at)):
                config.ensure_dirs()
                await self.app(demo_scope, receive, send)
        finally:
            public_demo.active.reset(token)


app.add_middleware(LocalRequestGuard)


@app.exception_handler(llm.AppError)
async def _app_error(_: Request, exc: llm.AppError):
    return JSONResponse(
        {"error": {"code": exc.code, "message": exc.message}},
        status_code=ERROR_STATUS.get(exc.code, 500),
    )


@app.exception_handler(cloud_files.StorageError)
async def _storage_error(_: Request, exc: cloud_files.StorageError):
    return _auth_error(auth.AuthError(exc.status, exc.code, exc.message))


@app.exception_handler(cloud_db.DemoSessionExpired)
async def _expired_demo(_: Request, exc: cloud_db.DemoSessionExpired):
    return _auth_error(auth.AuthError(401, "auth_required", "请刷新页面以重新打开演示。"))


@app.exception_handler(Exception)
async def _unhandled(_: Request, exc: Exception):
    return JSONResponse(
        {"error": {"code": "internal_error", "message": f"内部错误：{exc.__class__.__name__}"}},
        status_code=500,
    )


# ---------- 1-5 健康与设置 ----------

@app.get("/api/auth/session")
async def auth_session(request: Request):
    return _session_status(request.app.state.auth, request.state.auth_user)


def _session_status(login, user):
    status = login.status(user)
    if user is not None and config.CLOUD:
        status["features"] = {
            feature: True for feature in ("feedback", "transcription") if classroom.available(feature)
        }
    return status


@app.post("/api/auth/login")
async def auth_login(request: Request, response: Response):
    login = request.app.state.auth
    if not login.configured:
        return _auth_error(auth.not_configured())
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        return _auth_error(auth.AuthError(400, "invalid_request", "登录请求须使用 JSON 格式。"))
    try:
        data = _body(await request.json())
    except (ValueError, UnicodeError):
        data = {}
    email, password = data.get("email"), data.get("password")
    if (not isinstance(email, str) or not 0 < len(email.strip()) <= 254
            or not isinstance(password, str) or not 0 < len(password) <= 1024):
        return _auth_error(auth.AuthError(400, "invalid_request", "请输入有效的邮箱和密码。"))
    try:
        token, user = await login.sign_in(email.strip(), password, request.cookies.get(auth.COOKIE))
    except auth.AuthError as exc:
        return _auth_error(exc)
    response.set_cookie(auth.COOKIE, token, max_age=user.session_seconds, httponly=True,
                        samesite="strict", secure=config.CLOUD or request.url.scheme == "https")
    return _session_status(login, user)


@app.post("/api/feedback")
def submit_feedback(payload: dict | None = Body(default=None)):
    return classroom.submit_feedback(_body(payload))


@app.post("/api/transcriptions", status_code=201)
def begin_transcription(payload: dict | None = Body(default=None)):
    return classroom.begin_transcription(_body(payload))


@app.post("/api/transcriptions/file", status_code=202)
def upload_local_transcription(file: UploadFile = File(...)):
    return local_transcription.submit(file.filename, file.size, file.file)


@app.get("/api/transcriptions")
def list_transcriptions():
    return classroom.transcriptions() if config.CLOUD else local_transcription.list_jobs()


@app.get("/api/transcriptions/{job_id}")
def read_transcription(job_id: str):
    return classroom.transcription(job_id) if config.CLOUD else local_transcription.read_job(job_id)


@app.post("/api/transcriptions/{job_id}/complete-upload", status_code=202)
def complete_transcription_upload(job_id: str):
    return classroom.complete_upload(job_id)


@app.post("/api/auth/logout")
async def auth_logout(request: Request, response: Response):
    login = request.app.state.auth
    try:
        await login.sign_out(request.cookies.get(auth.COOKIE))
    except auth.AuthError as exc:
        return _auth_error(exc)
    response.delete_cookie(auth.COOKIE, httponly=True, samesite="strict",
                           secure=config.CLOUD or request.url.scheme == "https")
    return login.status()


@app.get("/api/health")
def health():
    try:
        llm.get_model_config()
        configured = True
    except llm.AppError:
        configured = False
    return {
        "ok": True,
        "model_configured": configured,
        "pdf_engine": _pdf_engine_now(),
        "fts5": not config.CLOUD,
        "cloud": config.CLOUD,
        "public_demo": public_demo.active.get(),
        "local_transcription": local_transcription.available(),
    }


@app.get("/api/settings")
def get_settings():
    usage = [_row(r) for r in db.q("SELECT * FROM usage_logs ORDER BY created_at DESC LIMIT 20")]
    if config.CLOUD:
        return {
            **account_models.metadata(),
            "cloud": True,
            "pdf_engine": _pdf_engine_now(),
            "usage": usage,
        }
    cfg = config.load_config()
    return {
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "api_key_masked": config.masked_key(),
        "pdf_engine": _pdf_engine_now(),
        "usage": usage,
    }


@app.put("/api/settings")
def put_settings(payload: object = Body(default=None)):
    data = _body(payload)
    if config.CLOUD:
        account_models.save(data)
        return {"ok": True}
    base_url = data.get("base_url")
    model = data.get("model")
    api_key = data.get("api_key")
    if not isinstance(base_url, str) or not isinstance(model, str):
        raise llm.AppError("invalid_request", "base_url 与 model 必须是字符串。")
    cfg = {"base_url": base_url.strip(), "model": model.strip()}
    if isinstance(api_key, str) and api_key.strip():
        cfg["api_key"] = api_key.strip()
    try:
        config.save_config(cfg)
    except RuntimeError as exc:
        raise llm.AppError("internal_error", str(exc)) from exc
    return {"ok": True}


@app.post("/api/settings/test")
def settings_test():
    ok, message = llm.test_connection()
    return {"ok": ok, "message": message}


@app.post("/api/settings/pdf-test")
def settings_pdf_test():
    try:
        result = officedoc.selftest()
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "engine": "none", "message": f"{exc.__class__.__name__}: {exc}"}
    _pdf_engine["engine"] = result.get("engine") or "none"
    _pdf_engine["message"] = result.get("message") or ""
    return result


# ---------- 6-9 知识区 ----------

def _zone_name(raw) -> str:
    if not isinstance(raw, str):
        raise llm.AppError("invalid_request", "知识区名称必须是字符串。")
    name = raw.strip()
    if not (1 <= len(name) <= 20):
        raise llm.AppError("invalid_request", "知识区名称需为 1–20 个字符。")
    return name


@app.get("/api/zones")
def list_zones():
    rows = db.q(
        "SELECT z.id, z.name, z.created_at, COUNT(d.id) AS doc_count "
        "FROM zones z LEFT JOIN documents d ON d.zone_id = z.id GROUP BY z.id ORDER BY z.created_at ASC"
    )
    return [dict(r) for r in rows]


@app.post("/api/zones")
def create_zone(payload: dict | None = Body(default=None)):
    name = _zone_name(_body(payload).get("name"))
    if db.q1("SELECT id FROM zones WHERE name = ?", (name,)):
        raise llm.AppError("zone_duplicate", "知识区名称已存在。")
    zone_id = db.new_id()
    now = db.now()
    db.x("INSERT INTO zones (id, name, created_at) VALUES (?,?,?)", (zone_id, name, now))
    return {"id": zone_id, "name": name, "created_at": now}


@app.patch("/api/zones/{zone_id}")
def rename_zone(zone_id: str, payload: dict | None = Body(default=None)):
    if not db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)):
        raise llm.AppError("zone_not_found", "知识区不存在。")
    name = _zone_name(_body(payload).get("name"))
    other = db.q1("SELECT id FROM zones WHERE name = ? AND id <> ?", (name, zone_id))
    if other:
        raise llm.AppError("zone_duplicate", "知识区名称已存在。")
    db.x("UPDATE zones SET name = ? WHERE id = ?", (name, zone_id))
    return {"id": zone_id, "name": name}


@app.delete("/api/zones/{zone_id}")
def delete_zone(zone_id: str):
    if not db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)):
        raise llm.AppError("zone_not_found", "知识区不存在。")
    count = db.q1("SELECT COUNT(*) AS c FROM documents WHERE zone_id = ?", (zone_id,))["c"]
    if count:
        raise llm.AppError("zone_not_empty", "知识区下还有资料，请先删除资料。")
    node_count = db.q1("SELECT COUNT(*) AS c FROM knowledge_nodes WHERE zone_id = ?", (zone_id,))["c"]
    conv_count = db.q1("SELECT COUNT(*) AS c FROM conversations WHERE zone_id = ?", (zone_id,))["c"]
    if node_count or conv_count:
        raise llm.AppError("zone_not_empty", "知识区下还有知识节点或会话，请先清理。")
    db.x("DELETE FROM zones WHERE id = ?", (zone_id,))
    return Response(status_code=204)


# ---------- 9.1 知识树 ----------

@app.get("/api/nodes")
def list_nodes(zone_id: str = ""):
    if zone_id and not db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)):
        raise llm.AppError("zone_not_found", "知识区不存在。")
    return tree.list_nodes(zone_id or None)


@app.post("/api/nodes")
def create_node(payload: dict | None = Body(default=None)):
    data = _body(payload)
    zone_id = data.get("zone_id")
    if not isinstance(zone_id, str):
        raise llm.AppError("invalid_request", "zone_id 必须是字符串。")
    parent_id = data.get("parent_id")
    if parent_id is not None and not isinstance(parent_id, str):
        raise llm.AppError("invalid_request", "parent_id 必须是字符串或空值。")
    return tree.create_node(zone_id, parent_id, data.get("name"))


@app.patch("/api/nodes/{node_id}")
def rename_node(node_id: str, payload: dict | None = Body(default=None)):
    return tree.rename_node(node_id, _body(payload).get("name"))


@app.delete("/api/nodes/{node_id}")
def delete_node(node_id: str):
    tree.delete_node(node_id)
    return Response(status_code=204)


# ---------- 10-13 资料 ----------

def _ext(filename: str) -> str:
    return Path(filename).suffix.lower()


@app.post("/api/documents")
async def upload_document(
    file: UploadFile = File(...),
    zone_id: str = Form(...),
    node_id: str = Form(""),
):
    guest = public_demo.active.get()
    if config.CLOUD and not guest:
        raise llm.AppError("invalid_request", "在线资料请使用直传入口。")
    if not db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)):
        raise llm.AppError("zone_not_found", "知识区不存在。")
    node_id = node_id.strip() or None
    tree.ensure_zone_node(zone_id, node_id)
    ext = _ext(file.filename or "")
    if ext not in config.SUPPORTED_DOC_EXTS:
        raise llm.AppError("document_unsupported", f"不支持的资料格式：{ext or '未知'}。")
    content = await file.read()
    if guest and len(content) > public_demo.MAX_FILE_BYTES:
        raise llm.AppError("document_too_large", "演示版单份资料最多 3.9 MB。")
    if len(content) > config.UPLOAD_MAX_BYTES:
        raise llm.AppError("document_too_large", "文件超过 20MB 上限。")
    sha = hashlib.sha256(content).hexdigest()
    dup = db.q1("SELECT id FROM documents WHERE zone_id = ? AND sha256 = ?", (zone_id, sha))
    if dup:
        raise llm.AppError("duplicate_document", "该知识区已存在相同内容的资料。")
    doc_id = db.new_id()
    saved = config.upload_dir() / f"{doc_id}{ext}"
    if guest and config.CLOUD:
        cloud_files.put(f"uploads/{saved.name}", content)
    saved.write_bytes(content)
    db.x(
        "INSERT INTO documents (id, zone_id, node_id, filename, ext, size, sha256, status, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (doc_id, zone_id, node_id, file.filename or f"未命名{ext}", ext, len(content), sha, "parsing", db.now()),
    )
    return _index_upload(doc_id)


def _index_upload(doc_id: str) -> dict:
    try:
        result = rag.parse_and_index(doc_id)
        return {
            "document_id": doc_id,
            "status": result["status"],
            "warning": result.get("warning"),
            "quality": result.get("quality", 1.0),
            "quality_note": result.get("quality_note") or "",
        }
    except Exception as exc:  # noqa: BLE001 - 解析失败必须落库可见
        error_text = f"{exc.__class__.__name__}: {exc}"[:500]
        quality_note = ("解析失败：" + error_text)[:500]
        db.x(
            "UPDATE documents SET status='failed', error=?, quality=0.0, quality_note=? WHERE id = ?",
            (error_text, quality_note, doc_id),
        )
        return {
            "document_id": doc_id,
            "status": "failed",
            "warning": None,
            "quality": 0.0,
            "quality_note": quality_note,
        }


@app.post("/api/documents/upload-url")
def issue_document_upload(payload: dict | None = Body(default=None)):
    if not config.CLOUD:
        raise llm.AppError("invalid_request", "本机资料请使用普通上传入口。")
    data = _body(payload)
    zone_id, node_id, filename, size = (data.get(key) for key in ("zone_id", "node_id", "filename", "size"))
    if (not isinstance(zone_id, str) or (node_id is not None and not isinstance(node_id, str))
            or not isinstance(filename, str) or not 1 <= len(filename) <= 255 or "\0" in filename):
        raise llm.AppError("invalid_request", "资料名称或所属知识区无效。")
    if type(size) is not int or not 0 < size <= config.UPLOAD_MAX_BYTES:
        raise llm.AppError("document_too_large", "请选择非空且不超过 20MB 的资料。")
    if not db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)):
        raise llm.AppError("zone_not_found", "知识区不存在。")
    node_id = (node_id or "").strip() or None
    tree.ensure_zone_node(zone_id, node_id)
    ext = _ext(filename)
    if ext not in config.SUPPORTED_DOC_EXTS:
        raise llm.AppError("document_unsupported", "不支持的资料格式。")
    doc_id = db.new_id()
    upload = cloud_files.signed_upload(f"uploads/{doc_id}{ext}")
    db.x(
        "INSERT INTO documents (id, zone_id, node_id, filename, ext, size, sha256, status, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (doc_id, zone_id, node_id, filename, ext, size, "", "uploading", db.now()),
    )
    return {"document_id": doc_id, **upload}


@app.post("/api/documents/{document_id}/complete-upload")
def complete_document_upload(document_id: str):
    if not config.CLOUD:
        raise llm.AppError("invalid_request", "本机资料无需确认直传。")
    return _complete_cloud_document(document_id)


def _locked_document(conn, document_id: str):
    return conn.execute("SELECT * FROM documents WHERE id = ? FOR UPDATE", (document_id,)).fetchone()


def _index_locked_cloud_document(conn, row, *, reindex: bool = False, content: bytes | None = None) -> dict:
    document_id = row["id"]
    fields = ("status", "warning", "quality", "quality_note", "chunk_count")
    if row["status"] != "parsing" and not reindex:
        return {"document_id": document_id, **{key: row[key] for key in fields}}
    path = config.upload_dir() / f"{document_id}{row['ext']}"
    if content is None:
        try:
            content = cloud_files.read(f"uploads/{path.name}")
        except FileNotFoundError as exc:
            raise llm.AppError("document_not_found", "云端原件不存在。") from exc
        if len(content) != row["size"] or hashlib.sha256(content).hexdigest() != row["sha256"]:
            raise llm.AppError("invalid_request", "云端原件内容与资料记录不一致，请删除后重传。")
    path.write_bytes(content)
    result = rag.index_cloud_upload(conn, row, path)
    return {"document_id": document_id, **{key: result[key] for key in fields}}


def _complete_cloud_document(document_id: str, *, reindex: bool = False) -> dict:
    with db.connect() as conn:
        row = _locked_document(conn, document_id)
        if not row:
            raise llm.AppError("document_not_found", "资料不存在。")
        if row["status"] != "uploading":
            return _index_locked_cloud_document(conn, row, reindex=reindex)
        key = f"uploads/{document_id}{row['ext']}"
        try:
            content = cloud_files.read(key)
        except FileNotFoundError as exc:
            raise llm.AppError("invalid_request", "文件尚未上传完成。") from exc
        if len(content) != row["size"]:
            raise llm.AppError("invalid_request", "上传文件长度与申请不一致，请删除后重传。")
        digest = hashlib.sha256(content).hexdigest()
        conn.execute("SELECT id FROM zones WHERE id = ? FOR UPDATE", (row["zone_id"],))
        duplicate = conn.execute(
            "SELECT id FROM documents WHERE zone_id = ? AND sha256 = ?", (row["zone_id"], digest),
        ).fetchone() is not None
        if duplicate:
            cloud_files.remove(key)
            conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
        else:
            conn.execute("UPDATE documents SET sha256 = ?, status = 'parsing' WHERE id = ?",
                         (digest, document_id))
    if duplicate:
        raise llm.AppError("duplicate_document", "该知识区已存在相同内容的资料。")
    # Confirmation is durable. A retry can acquire the same lock and read the original.
    with db.connect() as conn:
        row = _locked_document(conn, document_id)
        if row is None:
            raise llm.AppError("document_not_found", "资料不存在。")
        return _index_locked_cloud_document(conn, row, content=content)


@app.get("/api/documents")
def list_documents(zone_id: str = "", node_id: str = ""):
    if not zone_id:
        if node_id:
            raise llm.AppError("invalid_request", "按节点筛选资料时必须同时提供知识区。")
        return [dict(r) for r in db.q("SELECT * FROM documents ORDER BY created_at DESC")]
    if not db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)):
        raise llm.AppError("zone_not_found", "知识区不存在。")
    node_id = node_id.strip() or None
    if not node_id:
        rows = db.q("SELECT * FROM documents WHERE zone_id = ? ORDER BY created_at DESC", (zone_id,))
        return [dict(r) for r in rows]
    document_ids = tree.scope_document_ids(zone_id, node_id) or []
    if not document_ids:
        return []
    placeholders = ",".join("?" for _ in document_ids)
    rows = db.q(
        f"SELECT * FROM documents WHERE zone_id = ? AND id IN ({placeholders}) ORDER BY created_at DESC",
        (zone_id, *document_ids),
    )
    return [dict(r) for r in rows]


@app.patch("/api/documents/{document_id}/node")
def move_document_node(document_id: str, payload: dict | None = Body(default=None)):
    node_id = _body(payload).get("node_id")
    if node_id is not None and not isinstance(node_id, str):
        raise llm.AppError("invalid_request", "node_id 必须是字符串或空值。")
    node_id = node_id.strip() if isinstance(node_id, str) else None
    return tree.move_document(document_id, node_id or None)


@app.post("/api/documents/{document_id}/reindex")
def reindex_document(document_id: str):
    if config.CLOUD:
        result = _complete_cloud_document(document_id, reindex=True)
    else:
        result = rag.reindex(document_id)
    return {"status": result["status"], "chunk_count": result.get("chunk_count") or 0}


@app.delete("/api/documents/{document_id}")
def delete_document(document_id: str):
    if config.CLOUD:
        with db.connect() as conn:
            row = _locked_document(conn, document_id)
            if not row:
                raise llm.AppError("invalid_request", "资料不存在。")
            key = f"uploads/{document_id}{row['ext']}"
            if public_demo.active.get():
                conn.execute("DELETE FROM demo_files WHERE path = ?", (key,))
            else:
                cloud_files.remove(key)
            rag.delete_document_data(document_id, conn=conn)
            conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
        return Response(status_code=204)
    row = db.q1("SELECT * FROM documents WHERE id = ?", (document_id,))
    if not row:
        raise llm.AppError("invalid_request", "资料不存在。")
    rag.delete_document_data(document_id)
    saved = config.upload_dir() / f"{document_id}{row['ext']}"
    if saved.exists():
        saved.unlink()
    db.x("DELETE FROM documents WHERE id = ?", (document_id,))
    return Response(status_code=204)


# ---------- 14-18 会话与聊天 ----------

def _conversation(conversation_id: str):
    row = db.q1("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
    if not row:
        raise llm.AppError("conversation_not_found", "会话不存在。")
    return row


def _cloud_materialize(document_id: str, ext: str) -> Path:
    filename = f"{document_id}{ext}"
    target = config.upload_dir() / filename
    try:
        target.write_bytes(cloud_files.read(f"uploads/{filename}"))
    except FileNotFoundError as exc:
        raise llm.AppError("document_not_found", "云端原件不存在。") from exc
    return target


def _scoped_preview_document(conversation_id: str, document_id: str) -> tuple[dict, Path]:
    row = db.q1(
        "WITH RECURSIVE target AS (SELECT zone_id, node_id FROM conversations WHERE id = ?),"
        " scope(id) AS ("
        " SELECT n.id FROM knowledge_nodes n JOIN target t ON n.id = t.node_id AND n.zone_id = t.zone_id"
        " UNION SELECT n.id FROM knowledge_nodes n JOIN scope s ON n.parent_id = s.id"
        " JOIN target t ON n.zone_id = t.zone_id"
        ") SELECT d.* FROM target t LEFT JOIN documents d"
        " ON d.id = ? AND d.zone_id = t.zone_id"
        " AND (t.node_id IS NULL OR d.node_id IN (SELECT id FROM scope))",
        (conversation_id, document_id),
    )
    if row is None:
        raise llm.AppError("conversation_not_found", "会话不存在。")
    if row["id"] and row["ext"] in rag.PAGE_PREVIEW_EXTS:
        path = config.upload_dir() / f"{row['id']}{row['ext']}"
        if config.CLOUD or path.is_file():
            return dict(row), path
    raise llm.AppError("document_not_found", "当前会话范围内找不到此资料。")


def _scoped_preview_page(conversation_id: str, document_id: str, page_number: int) -> tuple[dict, Path]:
    document, path = _scoped_preview_document(conversation_id, document_id)
    if not 1 <= page_number <= (document["page_count"] or 0):
        raise llm.AppError("page_not_found", "原文件中没有这页。")
    return document, path


@app.get("/api/conversations/{conversation_id}/documents/{document_id}/original")
def download_source_document(conversation_id: str, document_id: str):
    document, path = _scoped_preview_document(conversation_id, document_id)
    if config.CLOUD and public_demo.active.get():
        path = _cloud_materialize(document_id, document["ext"])
    elif config.CLOUD:
        try:
            return RedirectResponse(cloud_files.signed_download(f"uploads/{path.name}", document["filename"]))
        except FileNotFoundError as exc:
            raise llm.AppError("document_not_found", "云端原件不存在。") from exc
    return FileResponse(path, filename=document["filename"])


# The caller checks conversation and document access before consulting either cache.
# The owner and immutable content digest keep cached bytes scoped to the original upload.
@lru_cache(maxsize=3)
def _cloud_preview_source(owner: str, document_id: str, digest: str, ext: str) -> bytes:
    return cloud_files.read(f"uploads/{document_id}{ext}")


@lru_cache(maxsize=12)
def _cloud_pdf_preview(owner: str, document_id: str, digest: str, page_number: int) -> bytes:
    source = _cloud_preview_source(owner, document_id, digest, ".pdf")
    return rag.pdf_page_preview(source, page_number)


def _cloud_pptx_image(source: bytes, page_number: int) -> bytes:
    image = officedoc.pptx_slide_preview(source, page_number)
    if len(image) > 4 * 1024 * 1024:
        raise llm.AppError("page_preview_unavailable", "幻灯片预览较大，请查看本页文字或下载原文件。")
    return image


@lru_cache(maxsize=8)
def _cloud_pptx_preview(owner: str, document_id: str, digest: str, page_number: int) -> bytes:
    source = _cloud_preview_source(owner, document_id, digest, ".pptx")
    return _cloud_pptx_image(source, page_number)


@app.get("/api/conversations/{conversation_id}/documents/{document_id}/pages/{page_number}/preview")
def preview_source_page(conversation_id: str, document_id: str, page_number: int):
    document, path = _scoped_preview_page(conversation_id, document_id, page_number)
    owner = cloud_db.current_account() if config.CLOUD and not public_demo.active.get() else None
    if document["ext"] == ".pptx":
        try:
            if owner and document["sha256"]:
                image = _cloud_pptx_preview(owner, document_id, document["sha256"], page_number)
            elif config.CLOUD:
                image = _cloud_pptx_image(cloud_files.read(f"uploads/{path.name}"), page_number)
            else:
                image = officedoc.pptx_slide_preview(path, page_number)
        except FileNotFoundError as exc:
            raise llm.AppError("document_not_found", "云端原件不存在。") from exc
        if image.lstrip().startswith(b"<svg"):
            return Response(image, media_type="image/svg+xml", headers={
                "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox",
            })
    else:
        try:
            if owner and document["sha256"]:
                image = _cloud_pdf_preview(owner, document_id, document["sha256"], page_number)
            else:
                if config.CLOUD:
                    path = _cloud_materialize(document_id, document["ext"])
                image = rag.pdf_page_preview(path, page_number)
        except FileNotFoundError as exc:
            raise llm.AppError("document_not_found", "云端原件不存在。") from exc
        except (OSError, RuntimeError) as exc:
            raise llm.AppError("page_preview_unavailable", "无法预览 PDF。请打开原文件查看。") from exc
    return Response(image, media_type="image/png")


@app.get("/api/conversations/{conversation_id}/documents/{document_id}/pages/{page_number}/text")
def preview_source_page_text(conversation_id: str, document_id: str, page_number: int):
    document, _ = _scoped_preview_page(conversation_id, document_id, page_number)
    items = rag.page_items(document, page_number)
    return {"text": "\n\n".join(item["text"] for item in items)}


@app.get("/api/conversations")
def list_conversations(zone_id: str = ""):
    sql = (
        "SELECT c.id, c.zone_id, c.node_id, c.title, c.created_at, COUNT(m.id) AS message_count "
        "FROM conversations c LEFT JOIN messages m ON m.conversation_id = c.id "
    )
    params: tuple = ()
    if zone_id:
        sql += "WHERE c.zone_id = ? "
        params = (zone_id,)
    sql += "GROUP BY c.id ORDER BY c.created_at DESC"
    return [dict(r) for r in db.q(sql, params)]


@app.post("/api/conversations")
def create_conversation(payload: dict | None = Body(default=None)):
    data = _body(payload)
    zone_id = data.get("zone_id")
    if not isinstance(zone_id, str) or not db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)):
        raise llm.AppError("zone_not_found", "知识区不存在。")
    node_id = data.get("node_id")
    if node_id is not None and not isinstance(node_id, str):
        raise llm.AppError("invalid_request", "node_id 必须是字符串或空值。")
    node_id = node_id.strip() if isinstance(node_id, str) else None
    tree.ensure_zone_node(zone_id, node_id or None)
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        title = "新会话"
    title = title.strip()[:60]
    conv_id = db.new_id()
    now = db.now()
    db.x(
        "INSERT INTO conversations (id, zone_id, node_id, title, created_at) VALUES (?,?,?,?,?)",
        (conv_id, zone_id, node_id or None, title, now),
    )
    return {"id": conv_id, "zone_id": zone_id, "node_id": node_id or None, "title": title, "created_at": now}


@app.delete("/api/conversations/{conversation_id}")
def delete_conversation(conversation_id: str):
    with db.connect() as conn:
        _lock_conversation(conn, conversation_id)
        conn.execute("DELETE FROM citations WHERE message_id IN (SELECT id FROM messages WHERE conversation_id = ?)",
                     (conversation_id,))
        conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conversation_id,))
        conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
    return Response(status_code=204)


def _lock_conversation(conn, conversation_id: str) -> None:
    if not config.CLOUD:
        # Reserve the SQLite write transaction before checking the conversation.
        conn.execute("BEGIN IMMEDIATE")
    query = "SELECT id FROM conversations WHERE id = ?" + (" FOR UPDATE" if config.CLOUD else "")
    if conn.execute(query, (conversation_id,)).fetchone() is None:
        raise llm.AppError("conversation_not_found", "会话不存在。")


def _citation_payload(conn, message_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT c.id AS citation_id, c.chunk_id, c.document_id, c.page, c.heading_path,"
        " c.snippet, c.text_hash, d.filename"
        " FROM citations c LEFT JOIN documents d ON d.id = c.document_id"
        " WHERE c.message_id = ? ORDER BY c.rowid ASC",
        (message_id,),
    ).fetchall()
    payload = []
    for r in rows:
        text = None
        source_state = "snapshot"
        page = r["page"]
        heading = r["heading_path"]
        if r["text_hash"]:
            exact = conn.execute(
                "SELECT text, page, heading_path, archived FROM chunk_sources"
                " WHERE document_id = ? AND text_sha256 = ? ORDER BY archived ASC, page ASC LIMIT 1",
                (r["document_id"], r["text_hash"]),
            ).fetchone()
            if exact is not None:
                text = exact["text"]
                page = exact["page"] if exact["page"] is not None else page
                heading = exact["heading_path"] or heading
                source_state = "snapshot" if exact["archived"] else "current"
            elif r["filename"]:
                nearby = conn.execute(
                    "SELECT text, page, heading_path FROM chunks"
                    " WHERE document_id = ? AND heading_path = ? ORDER BY ordinal ASC LIMIT 1",
                    (r["document_id"], heading or ""),
                ).fetchone()
                if nearby is None:
                    nearby = conn.execute(
                        "SELECT text, page, heading_path FROM chunks"
                        " WHERE document_id = ? ORDER BY ordinal ASC LIMIT 1",
                        (r["document_id"],),
                    ).fetchone()
                if nearby is not None:
                    text = nearby["text"]
                    page = nearby["page"] if nearby["page"] is not None else page
                    heading = nearby["heading_path"] or heading
                    source_state = "drifted"
                else:
                    source_state = "missing"
            else:
                source_state = "missing"
        elif r["chunk_id"]:
            old = db.q1("SELECT text, page, heading_path, archived FROM chunk_sources WHERE id = ?", (r["chunk_id"],))
            if old is not None:
                text = old["text"]
                page = old["page"] if old["page"] is not None else page
                heading = old["heading_path"] or heading
                source_state = "snapshot" if old["archived"] else "current"
            else:
                source_state = "missing" if not r["filename"] else "snapshot"
        elif not r["filename"]:
            source_state = "missing"

        payload.append({
            "document_id": r["document_id"],
            "filename": r["filename"] or "",
            "page": page,
            "heading_path": heading,
            "snippet": r["snippet"] or "",
            "text": text,
            "source_state": source_state,
            "drifted": source_state == "drifted",
            "citation_id": r["citation_id"],
            "chunk_id": r["chunk_id"],
        })
    return payload


@app.get("/api/conversations/{conversation_id}/messages")
def list_messages(conversation_id: str):
    _conversation(conversation_id)
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at ASC, rowid ASC",
                            (conversation_id,)).fetchall()
        return [
            {
                "id": r["id"],
                "role": r["role"],
                "content": r["content"],
                "status": r["status"],
                "created_at": r["created_at"],
                "retrieved_pages": json.loads(r["retrieved_pages"]),
                "citations": _citation_payload(conn, r["id"]),
            }
            for r in rows
        ]


def _insert_message(conn, conversation_id: str, message: dict):
    conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, status, retrieved_pages, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (message["id"], conversation_id, message["role"], message["content"], message["status"],
         json.dumps(message.get("retrieved_pages", []), ensure_ascii=False), message["created_at"]),
    )


def _retrieved_pages(items: list[dict]) -> list[dict]:
    pages = {}
    for item in items:
        if (item["ext"] not in rag.PAGE_PREVIEW_EXTS or item["page_index_version"] != rag.PAGE_INDEX_VERSION
                or not item["page"]):
            continue
        key = (item["document_id"], item["page"])
        if key not in pages:
            pages[key] = {field: item[field] for field in ("document_id", "filename", "ext", "page")}
    return list(pages.values())


@app.post("/api/chat")
def chat(payload: dict | None = Body(default=None), stream: bool = False):
    data = _body(payload)
    conversation_id = data.get("conversation_id")
    question = data.get("question")
    if not isinstance(question, str) or not question.strip():
        raise llm.AppError("invalid_request", "问题不能为空。")
    question = question.strip()
    if len(question) > 4000:
        raise llm.AppError("invalid_request", "问题长度不能超过 4000 字。")
    conv = _conversation(conversation_id)
    zone_id = conv["zone_id"]
    history = _recent_chat_history(conversation_id)
    if "source_document_id" in data or "source_page" in data:
        document_id, page = data.get("source_document_id"), data.get("source_page")
        if not isinstance(document_id, str) or not document_id.strip() or type(page) is not int:
            raise llm.AppError("invalid_request", "请同时指定有效的资料和页码。")
        document, _ = _scoped_preview_page(conversation_id, document_id, page)
        items = rag.page_items(document, page, limit=config.RETRIEVE_FINAL)
        if not items:
            raise llm.AppError("invalid_request", "这页没有可供问答的文本，请切换页面或取消本页提问。")
    else:
        document_ids = tree.scope_document_ids(zone_id, conv["node_id"])
        items = rag.retrieve(zone_id, _retrieval_query(question, history), document_ids=document_ids)

    pages = _retrieved_pages(items)
    message = {
        "id": db.new_id(), "role": "user", "content": question, "status": "pending",
        "created_at": db.now(), "retrieved_pages": pages,
    }
    if stream:
        return StreamingResponse(
            _chat_events(message, conversation_id, zone_id, history, items),
            media_type="application/x-ndjson",
        )
    answer = _answer_chat_turn(message, conversation_id, zone_id, history, items)
    return {**answer, "retrieved_pages": pages}


def _chat_events(message: dict, conversation_id: str, zone_id: str, history: list[dict], items: list[dict]):
    yield json.dumps({"type": "retrieved", "message": message}, ensure_ascii=False) + "\n"
    try:
        result = _answer_chat_turn(message, conversation_id, zone_id, history, items)
        event = {"type": "answer", "result": result}
    except llm.AppError as exc:
        event = {"type": "error", "error": {"code": exc.code, "message": exc.message}}
    except Exception:
        logging.getLogger(__name__).exception("Chat generation failed")
        event = {"type": "error", "error": {"code": "internal_error", "message": "生成回答时发生内部错误。"}}
    yield json.dumps(event, ensure_ascii=False) + "\n"


def _answer_chat_turn(message: dict, conversation_id: str, zone_id: str, history: list[dict], items: list[dict]) -> dict:
    try:
        return _answer_chat(conversation_id, zone_id, message["content"], history, items, user_message=message)
    except Exception:
        try:
            with db.connect() as conn:
                _lock_conversation(conn, conversation_id)
                _insert_message(conn, conversation_id, {**message, "status": "error", "created_at": db.now()})
        except llm.AppError as exc:
            if exc.code != "conversation_not_found":
                logging.getLogger(__name__).exception("Could not record failed chat turn")
        except Exception:
            logging.getLogger(__name__).exception("Could not record failed chat turn")
        raise


def _answer_chat(conversation_id: str, zone_id: str, question: str, history: list[dict], items: list[dict],
                 *, user_message: dict | None = None) -> dict:
    evidence_pack, mapping = rag.build_evidence(zone_id, conversation_id, items)
    if mapping:
        instructions = (
            "以下是宿主提供的课程证据包。请把其中的 evidence 作为本课程的首要依据，"
            "可以综合多个片段、用自己的话讲解、举例和补充教学说明。"
            "课件未覆盖的基础背景如需补充，必须标注“课件外补充：”，不得为补充内容编造引用。"
            "引用课件事实时使用 [e1] 形式，citations 只能填写实际使用的有效 evidence_id："
        )
    else:
        instructions = (
            "本轮没有检索到课件证据。请直接用通用知识教学生，按问题需要解释原理、给出步骤或举例。"
            "status 填 general_knowledge，citations 填空数组。正文直接开始讲解，来源提示由网站添加。"
            "不要把对话历史当成课件依据，也不要添加课件引用。以下是空证据包："
        )
    if public_demo.active.get():
        hits = list(mapping.items())[:3]
        extracts = "\n\n".join(f"[{key}] {rag.snippet(item['text'], 330)}" for key, item in hits)
        obj = {"status": "answered" if hits else "insufficient_evidence",
               "answer": "演示版检索摘录\n\n" + extracts if hits else
               "暂未找到匹配资料。可试试搜索“梯度下降”或“学习率”。",
               "citations": [key for key, _ in hits]}
        usage = {}
    else:
        obj, usage = llm.chat_json(
            "rag",
            _history_user_content(question, history),
            kind="chat",
            system_extra=instructions + "\n" + json.dumps(evidence_pack, ensure_ascii=False),
            max_tokens=config.CHAT_MAX_TOKENS,
            temperature=config.CHAT_TEMPERATURE,
        )
    status = obj.get("status")
    allowed_statuses = ("answered", "partial", "insufficient_evidence", "needs_parse", "blocked_scope")
    if not mapping:
        allowed_statuses += ("general_knowledge",)
    if status not in allowed_statuses:
        raise llm.AppError("model_output_invalid", "模型返回了未定义的 status。")
    answer = obj.get("answer")
    if not isinstance(answer, str):
        raise llm.AppError("model_output_invalid", "模型返回的 answer 无效。")
    if not mapping:
        answer = re.sub(r"\[e[0-9]+\]", "", answer, flags=re.IGNORECASE)
    answer = answer.strip()
    if not answer:
        raise llm.AppError("model_output_invalid", "模型返回的 answer 为空。")
    raw_citations = obj.get("citations")
    valid_ids = [cid for cid in (raw_citations if isinstance(raw_citations, list) else [])
                 if isinstance(cid, str) and cid in mapping]
    if not mapping and not public_demo.active.get():
        status = "general_knowledge"
        answer = f"{GENERAL_KNOWLEDGE_NOTE}\n\n{answer}"
    elif status == "answered" and not valid_ids:
        status = "insufficient_evidence"
        answer = NO_CITE
    message_id = db.new_id()
    with db.connect() as conn:
        _lock_conversation(conn, conversation_id)
        committed_at = db.now()
        if user_message is not None:
            conn.execute(
                "UPDATE conversations SET title = ? WHERE id = ? AND NOT EXISTS"
                " (SELECT 1 FROM messages WHERE conversation_id = ? AND role = 'user' AND status = 'answered')",
                (question[:20], conversation_id, conversation_id),
            )
            _insert_message(conn, conversation_id, {**user_message, "status": "answered", "created_at": committed_at})
        _insert_message(conn, conversation_id, {"id": message_id, "role": "assistant", "content": answer,
                                                "status": status, "created_at": committed_at})
        for cid in valid_ids:
            item = mapping[cid]
            text_hash = item.get("text_sha256") or hashlib.sha256(item["text"].encode("utf-8")).hexdigest()
            conn.execute(
                "INSERT INTO citations (id, message_id, chunk_id, document_id, page, heading_path, snippet, text_hash)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (db.new_id(), message_id, item["chunk_id"], item["document_id"],
                 item.get("page"), item.get("heading_path"), rag.snippet(item["text"]), text_hash),
            )
        citations = _citation_payload(conn, message_id)
    return {
        "message_id": message_id,
        "status": status,
        "answer": answer,
        "citations": citations,
        "usage": {
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
        },
        "retrieved": len(items),
    }


# ---------- 19-23 导图 ----------

def _enrich_mindmap_sources(payload: dict) -> dict:
    """给导图节点补只读溯源字段：第一个来源 chunk 的原文片段/页码/章节（不修改库）。"""
    nodes = payload.get("nodes") if isinstance(payload, dict) else None
    if not isinstance(nodes, list):
        return payload
    first_ids: list[str] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        chunk_ids = node.get("source_chunk_ids") or []
        if not isinstance(chunk_ids, list) or not chunk_ids:
            continue
        chunk_id = chunk_ids[0]
        if chunk_id not in first_ids:
            first_ids.append(chunk_id)
    if not first_ids:
        return payload
    placeholders = ",".join("?" for _ in first_ids)
    rows = db.q(
        "SELECT c.id, c.text, c.page, c.heading_path, d.filename FROM chunk_sources c "
        f"LEFT JOIN documents d ON d.id = c.document_id WHERE c.id IN ({placeholders})",
        tuple(first_ids),
    )
    by_id = {row["id"]: row for row in rows}
    for node in nodes:
        if not isinstance(node, dict):
            continue
        chunk_ids = node.get("source_chunk_ids") or []
        if not isinstance(chunk_ids, list) or not chunk_ids:
            continue
        row = by_id.get(chunk_ids[0])
        if row:
            node["source_snippet"] = rag.snippet(row["text"], 120)
            node["source_filename"] = row["filename"] or ""
            node["source_page"] = row["page"]
            heading = row["heading_path"]
            node["source_heading_path"] = heading
    return payload


@app.post("/api/mindmaps")
def create_mindmap(payload: dict | None = Body(default=None), include_sources: bool = True):
    data = _body(payload)
    zone_id = data.get("zone_id")
    document_ids = data.get("document_ids")
    title = data.get("title")
    mode = data.get("mode")
    if not isinstance(zone_id, str) or not db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)):
        raise llm.AppError("zone_not_found", "知识区不存在。")
    if not isinstance(document_ids, list) or not document_ids:
        raise llm.AppError("invalid_request", "请选择至少一份资料。")
    if not isinstance(title, str) or not title.strip():
        raise llm.AppError("invalid_request", "导图标题不能为空。")
    if mode not in {"structure", "concept"}:
        raise llm.AppError("invalid_request", "导图模式只能是 structure 或 concept。")
    result = mindmap.generate(zone_id, [str(x) for x in document_ids], title.strip()[:80], mode)
    return _enrich_mindmap_sources(result) if include_sources else result


@app.get("/api/mindmaps")
def list_mindmaps(zone_id: str = ""):
    return mindmap.list_maps(zone_id)


@app.get("/api/mindmaps/{mindmap_id}")
def get_mindmap(mindmap_id: str, include_sources: bool = True):
    result = mindmap.get_map(mindmap_id)
    return _enrich_mindmap_sources(result) if include_sources else result


@app.put("/api/mindmaps/{mindmap_id}")
def save_mindmap(mindmap_id: str, payload: dict | None = Body(default=None)):
    data = _body(payload)
    nodes = data.get("nodes")
    if not isinstance(nodes, list):
        raise llm.AppError("invalid_request", "nodes 必须是数组。")
    theme = data.get("theme")
    if theme is not None and not isinstance(theme, str):
        raise llm.AppError("invalid_request", "theme 必须是字符串。")
    layout = data.get("layout")
    if layout is not None and not isinstance(layout, dict):
        raise llm.AppError("invalid_request", "layout 必须是对象。")
    return mindmap.save_nodes(mindmap_id, nodes, theme=theme, layout=layout)


@app.post("/api/mindmaps/{mindmap_id}/regenerate")
def regenerate_mindmap(mindmap_id: str, include_sources: bool = True):
    result = mindmap.regenerate(mindmap_id)
    return _enrich_mindmap_sources(result) if include_sources else result


@app.post("/api/mindmaps/export/pdf")
def export_mindmap_pdf(file: UploadFile = File(...)):
    """把前端渲染的导图 PNG（2x）包装成单页 PDF；纯本地转换，不调用模型。"""
    content = file.file.read()
    if not content:
        raise llm.AppError("invalid_request", "缺少导图图片数据。")
    if len(content) > 12 * 1024 * 1024:
        raise llm.AppError("invalid_request", "导图图片超过 12MB，无法导出 PDF。")
    if content[:8] != b"\x89PNG\r\n\x1a\n":
        raise llm.AppError("invalid_request", "仅支持 PNG 图片导出 PDF。")
    try:
        from PIL import Image
        output = io.BytesIO()
        with Image.open(io.BytesIO(content)) as source:
            image = source.convert("RGBA")
            page = Image.new("RGB", image.size, "white")
            page.paste(image, mask=image.getchannel("A"))
            page.save(output, format="PDF", resolution=144)
        pdf = output.getvalue()
    except Exception as exc:  # noqa: BLE001
        raise llm.AppError("internal_error", f"PDF 导出失败：{exc.__class__.__name__}")
    if config.CLOUD and len(pdf) > config.CLOUD_REQUEST_BYTES:
        raise llm.AppError("document_too_large", "生成的导图 PDF 超过在线下载上限。")
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="mindmap.pdf"'},
    )


# ---------- 学术笔记 ----------

@app.get("/api/notes")
def list_notes():
    return notes.list_notes()


@app.post("/api/notes")
def create_note(payload: dict | None = Body(default=None)):
    return notes.save_note(_body(payload))


@app.post("/api/notes/draft")
def draft_note(payload: dict | None = Body(default=None)):
    return notes.draft_note(_body(payload))


@app.post("/api/notes/summarize")
def summarize_note(payload: dict | None = Body(default=None)):
    """课堂录音转写 → 回忆摘要；不写入知识库，也不自动保存笔记。"""
    return notes.summarize_transcript(_body(payload))


@app.get("/api/notes/{note_id}")
def get_note(note_id: str):
    return notes.get_note(note_id)


@app.put("/api/notes/{note_id}")
def update_note(note_id: str, payload: dict | None = Body(default=None)):
    return notes.save_note(_body(payload), note_id)


@app.delete("/api/notes/{note_id}")
def delete_note(note_id: str):
    notes.delete_note(note_id)
    return Response(status_code=204)


# ---------- 24-26 出题 ----------

@app.post("/api/quizzes")
def create_quiz(payload: dict | None = Body(default=None)):
    data = _body(payload)
    zone_id = data.get("zone_id")
    mindmap_id = data.get("mindmap_id")
    if not isinstance(zone_id, str) or not db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)):
        raise llm.AppError("zone_not_found", "知识区不存在。")
    return quiz.generate(zone_id, str(mindmap_id) if mindmap_id else None, data.get("question_counts"))


@app.get("/api/quizzes/{quiz_id}")
def get_quiz(quiz_id: str):
    return quiz.get_quiz(quiz_id)


@app.post("/api/quizzes/{quiz_id}/export")
def export_quiz(quiz_id: str):
    result = quiz.export_student(quiz_id)
    if config.CLOUD:
        path = Path(result["docx"])
        cloud_files.put(f"exports/{path.name}", path.read_bytes())
    return {"docx": _url(result.get("docx")), "pdf": _url(result.get("pdf"))}


# ---------- 27-29 论文 ----------

@app.get("/api/papers/profiles")
def list_paper_profiles():
    return paper.list_profiles()


@app.post("/api/papers")
async def upload_paper(file: UploadFile = File(...)):
    ext = _ext(file.filename or "")
    if ext != ".docx":
        raise llm.AppError("document_unsupported", "论文只支持 .docx 文件。")
    content = await file.read()
    if config.CLOUD and len(content) > config.CLOUD_PAPER_BYTES:
        raise llm.AppError("document_too_large", "在线论文上传上限为 3.9MB。")
    if len(content) > config.PAPER_MAX_BYTES:
        raise llm.AppError("document_too_large", "论文文件超过 20MB 上限。")
    sha = hashlib.sha256(content).hexdigest()
    saved = config.upload_dir() / f"paper-{db.new_id()}.docx"
    saved.write_bytes(content)
    if config.CLOUD:
        cloud_files.put(f"uploads/{saved.name}", content)
    try:
        job = paper.create_job(file.filename or "论文.docx", str(saved), sha)
    except Exception:
        if config.CLOUD:
            cloud_files.remove(f"uploads/{saved.name}")
        raise
    return {"paper_id": job["paper_id"], "filename": job["filename"], "sha256": job["sha256"]}


@app.post("/api/papers/{paper_id}/check")
def check_paper(paper_id: str, payload: dict | None = Body(default=None)):
    data = _body(payload)
    profile_mode = data.get("profile_mode") or "builtin"
    profile_id = data.get("profile_id")
    profile_json = data.get("profile_json")
    if profile_mode not in {"builtin", "upload"}:
        raise llm.AppError("invalid_request", "profile_mode 只能是 builtin 或 upload。")
    if profile_id is not None and not isinstance(profile_id, str):
        raise llm.AppError("invalid_request", "profile_id 必须是字符串。")
    if profile_mode == "upload" and not isinstance(profile_json, dict):
        raise llm.AppError("invalid_request", "上传模板时 profile_json 必须是对象。")
    return paper.check(
        paper_id,
        profile_mode,
        profile_json if isinstance(profile_json, dict) else None,
        profile_id=profile_id,
    )


@app.post("/api/papers/{paper_id}/execute")
def execute_paper(paper_id: str):
    result = paper.execute(paper_id)
    return {
        "status": result["status"],
        "corrected_docx": _url(result.get("corrected_docx")),
        "corrected_pdf": _url(result.get("corrected_pdf")),
        "report_pdf": _url(result.get("report_pdf")),
        "checks": result.get("checks") or [],
    }


# ---------- 30-31 用量与清空 ----------

@app.get("/api/usage")
def usage(limit: int = 50):
    limit = max(1, min(int(limit or 50), 100))
    return [dict(r) for r in db.q("SELECT * FROM usage_logs ORDER BY created_at DESC LIMIT ?", (limit,))]


@app.post("/api/data/clear")
def clear_data(payload: dict | None = Body(default=None)):
    if _body(payload).get("confirm") != "CLEAR":
        raise llm.AppError("invalid_request", "请输入 CLEAR 确认清空。")
    with db.connect() as conn:
        owner_predicate = " WHERE owner_id = current_setting('zhixu.owner_id')::uuid" if config.CLOUD else ""
        if config.CLOUD:
            documents = conn.execute("SELECT id, ext FROM documents ORDER BY id FOR UPDATE").fetchall()
            if public_demo.active.get():
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_setting('zhixu.owner_id'), 0))")
                conn.execute("DELETE FROM demo_files" + owner_predicate)
            else:
                # Storage deletions can be retried if a call fails. Keep database rows until all calls succeed.
                for row in documents:
                    cloud_files.remove(f"uploads/{row['id']}{row['ext']}")
                for row in conn.execute("SELECT original_path, corrected_docx FROM paper_jobs").fetchall():
                    cloud_files.remove(f"uploads/{Path(row['original_path']).name}")
                    if row["corrected_docx"]:
                        cloud_files.remove(f"exports/{Path(row['corrected_docx']).name}")
                for row in conn.execute("SELECT id FROM quizzes").fetchall():
                    cloud_files.remove(f"exports/{row['id']}_student.docx")
            conn.execute("SELECT id FROM conversations ORDER BY id FOR UPDATE").fetchall()
        for table in ("citations", "messages", "conversations", "mindmap_nodes", "mindmaps",
                      "quiz_questions", "quizzes", "scholar_notes", "chunks_fts", "chunks", "chunk_source_snapshots",
                      "documents", "knowledge_nodes", "zones", "paper_jobs", "usage_logs"):
            conn.execute(f"DELETE FROM {table}" + owner_predicate)
    for directory in (config.upload_dir(), config.export_dir(), config.tmp_dir()):
        if directory.exists():
            for item in directory.iterdir():
                if item.is_dir():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    try:
                        item.unlink()
                    except OSError:
                        pass
    return {"ok": True}


# ---------- 32 静态页面与导出文件 ----------

@app.get("/")
def index():
    return _frontend_page("index.html")


@app.get("/workspace-assets/{filename}", include_in_schema=False)
def workspace_asset(filename: str):
    if filename not in _WORKSPACE_ASSETS:
        return Response(status_code=404)
    return FileResponse(config.WEB_DIR / filename, media_type=_WORKSPACE_ASSETS[filename])


def _frontend_page(filename: str):
    page = config.WEB_DIR / filename
    if not page.exists():
        return JSONResponse(
            {"error": {"code": "internal_error", "message": f"前端页面尚未生成（web/{filename}）。"}},
            status_code=500,
        )
    return FileResponse(page, media_type="text/html; charset=utf-8")


@app.get("/exports/{name}")
def export_file(name: str):
    safe = Path(name).name
    if safe != name or safe in ("", ".", "..") or ":" in safe:
        raise llm.AppError("invalid_request", "非法文件名。")
    target = config.export_dir() / safe
    if config.CLOUD and public_demo.active.get():
        try:
            target.write_bytes(cloud_files.read(f"exports/{safe}"))
        except FileNotFoundError as exc:
            raise llm.AppError("export_not_ready", "导出文件不存在或尚未生成。") from exc
    elif config.CLOUD:
        try:
            return RedirectResponse(cloud_files.signed_download(f"exports/{safe}", safe))
        except FileNotFoundError as exc:
            raise llm.AppError("export_not_ready", "导出文件不存在或尚未生成。") from exc
    if not target.is_file() or target.is_symlink():
        raise llm.AppError("export_not_ready", "导出文件不存在或尚未生成。")
    return FileResponse(target)

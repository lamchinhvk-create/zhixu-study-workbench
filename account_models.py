"""Hosted model settings are read in the current verified account's database transaction."""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
from urllib.parse import urlsplit

import cloud_db
import config
import db
from llm import AppError, ModelNotConfigured

SETTING = "account_model_v1"
MODEL_PROVIDER_PRESETS = (
    ("OpenAI", "https://api.openai.com/v1"),
    ("Claude（Anthropic）", "https://api.anthropic.com/v1"),
    ("通义千问（北京）", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
    ("通义千问（新加坡）", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
    ("DeepSeek", "https://api.deepseek.com"),
)
PROVIDERS = {urlsplit(url).netloc for _, url in MODEL_PROVIDER_PRESETS} | {
    "api.siliconflow.cn", "api.moonshot.cn", "open.bigmodel.cn", "ark.cn-beijing.volces.com",
}
# Accept ordinary DNS names and ASCII path segments used by OpenAI-compatible APIs.
_ENDPOINT = re.compile(r"https://([a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,})(?::443)?(/[a-z0-9._~/-]*)?", re.I | re.ASCII)


def _endpoint(value: str) -> str:
    match = _ENDPOINT.fullmatch(value)
    if match and len(value) <= 512:
        host, path = match.group(1).lower(), (match.group(2) or "").rstrip("/")
        allowed = PROVIDERS.union(h.strip().lower() for h in os.getenv("ZHIXU_LLM_ALLOWED_HOSTS", "").split(","))
        if (host in allowed and not host.endswith((".local", ".localhost", ".internal", ".home.arpa"))
                and not any(p in (".", "..") for p in path.split("/")) and "//" not in path):
            return "https://" + host + path
    raise AppError("invalid_request", "请使用受支持的 HTTPS 模型服务地址；自定义域名需由部署管理员添加。")


def _unavailable():
    return AppError("account_keys_unavailable", "个人 API Key 暂时无法加解密，请联系管理员检查部署配置。")


def _cipher():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    encoded = os.getenv("ZHIXU_ACCOUNT_KEYS_SECRET", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}=?", encoded):
        raise _unavailable()
    return AESGCM(base64.urlsafe_b64decode(encoded.rstrip("=") + "="))


def _aad(owner: str, endpoint: str) -> bytes:
    return f"zhixu:{SETTING}:{owner}:{endpoint}".encode("utf-8")


def _read(owner: str) -> dict:
    row = db.q1("SELECT value FROM settings WHERE owner_id=? AND key=?", (owner, SETTING))
    return json.loads(row["value"]) if row else {}


def metadata() -> dict:
    stored = _read(cloud_db.current_account())
    configured = bool(stored.get("encrypted_key"))
    return {"base_url": stored.get("base_url", ""), "model": stored.get("model", ""),
            "api_key_configured": configured, "api_key_masked": "****" if configured else "",
            "model_providers": [{"name": name, "base_url": url} for name, url in MODEL_PROVIDER_PRESETS]}


def save(data: dict) -> None:
    owner = cloud_db.current_account()
    clear = data.get("clear_api_key", False)
    key = data.get("api_key", "")
    if (not isinstance(clear, bool) or not isinstance(key, str)
            or (key.strip() and (clear or not re.fullmatch(r"[!-~]{1,4096}", key.strip())))):
        raise AppError("invalid_request", "请输入有效的 API Key，或单独选择清除。")
    key = key.strip()
    change_model = not clear or "base_url" in data or "model" in data
    if change_model:
        endpoint, model = data.get("base_url"), data.get("model")
        if not isinstance(endpoint, str) or not isinstance(model, str):
            raise AppError("invalid_request", "请填写模型服务地址和模型名称。")
        endpoint, model = _endpoint(endpoint.strip()), model.strip()
        if not (0 < len(model) <= 200 and model.isprintable()):
            raise AppError("invalid_request", "模型名称需为 1–200 个可见字符。")

    with db.connect() as conn:
        # The upsert locks the owner's row even when two workers make the first save together.
        row = conn.execute(
            "INSERT INTO settings (owner_id,key,value) VALUES (?,?,'{}') "
            "ON CONFLICT (owner_id,key) DO UPDATE SET key=excluded.key RETURNING value",
            (owner, SETTING),
        ).fetchone()
        stored = json.loads(row["value"])
        if change_model:
            if stored.get("encrypted_key") and endpoint != stored.get("base_url") and not (key or clear):
                raise AppError("invalid_request", "更换模型服务地址时，请重新输入 API Key 或先清除原密钥。")
            stored.update(base_url=endpoint, model=model)
        if clear:
            stored.pop("encrypted_key", None)
        if key:
            nonce = os.urandom(12)
            ciphertext = _cipher().encrypt(nonce, key.encode(), _aad(owner, endpoint))
            stored["encrypted_key"] = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
        conn.execute("UPDATE settings SET value=? WHERE owner_id=? AND key=?",
                     (json.dumps(stored, ensure_ascii=False), owner, SETTING))


def model_config(*, personal_only: bool) -> dict:
    from cryptography.exceptions import InvalidTag

    owner = cloud_db.current_account()
    stored = _read(owner)
    if not stored and not personal_only:
        defaults = {k: v.strip() for k, v in config.load_config().items()}
        if all(defaults.get(k) for k in ("base_url", "api_key", "model")):
            defaults["base_url"] = _endpoint(defaults["base_url"])
            return defaults
    if not all(stored.get(k) for k in ("base_url", "model", "encrypted_key")):
        raise ModelNotConfigured("model_not_configured", "请在设置中填写个人模型服务地址、模型名和 API Key。")
    endpoint = _endpoint(stored["base_url"])
    try:
        blob = base64.b64decode(stored["encrypted_key"], altchars=b"-_", validate=True)
        key = _cipher().decrypt(blob[:12], blob[12:], _aad(owner, endpoint)).decode()
    except (ValueError, binascii.Error, InvalidTag):
        raise _unavailable() from None
    return {"base_url": endpoint, "model": stored["model"], "api_key": key}

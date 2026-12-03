"""Exercise the hosted account settings routes without contacting external services."""
import base64
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

import app
import auth
import cloud_db
import config
import db
import llm

ALICE = "10000000-0000-4000-8000-000000000001"
BOB = "10000000-0000-4000-8000-000000000002"
ENDPOINT = "https://api.deepseek.com/v1"
OTHER = "https://api.openai.com/v1"
SECRET = "synthetic-personal-secret"
DETAILS = {"base_url": ENDPOINT, "model": "model-one"}


class AccountModelSettings(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(config, "CLOUD", True))
        self.enterContext(patch.dict(os.environ, {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "ZHIXU_DATABASE_URL": "unused",
            "ZHIXU_ACCOUNT_KEYS_SECRET": base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
            "ZHIXU_LLM_BASE_URL": OTHER, "ZHIXU_LLM_MODEL": "shared", "ZHIXU_LLM_API_KEY": "shared-key",
        }, clear=True))
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "settings.db"

        class AccountSettingsConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                # Business tables in this settings-only fake are empty. Native PostgreSQL tests exercise owner scope.
                sql = sql.removesuffix(" FOR UPDATE").removesuffix(
                    " WHERE owner_id = current_setting('zhixu.owner_id')::uuid"
                )
                return super().execute(sql, parameters)

        @contextmanager
        def connect():
            with closing(sqlite3.connect(path, factory=AccountSettingsConnection)) as conn, conn:
                conn.row_factory = sqlite3.Row
                yield conn

        self.enterContext(patch.object(db, "connect", connect))
        with connect() as conn:
            db._init_schema(conn)
            conn.executescript("DROP TABLE settings; CREATE TABLE settings "
                               "(owner_id TEXT, key TEXT, value TEXT, PRIMARY KEY (owner_id,key));")
        self.client = self.enterContext(TestClient(app.app, base_url="https://testserver"))
        users = {uid: auth.User(uid, "user@example.test", False, uid) for uid in (ALICE, BOB)}
        self.enterContext(patch.object(app.app.state.auth, "user_for", AsyncMock(side_effect=users.get)))
        self.login(ALICE)

    def login(self, uid):
        self.client.cookies.set(auth.COOKIE, uid)

    def save(self, **fields):
        return self.client.put("/api/settings", json=fields)


    def test_official_provider_presets_use_the_existing_account_model_flow(self):
        expected = {
            "https://api.openai.com/v1",
            "https://api.anthropic.com/v1",
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
            "https://api.deepseek.com",
        }
        presets = self.client.get("/api/settings").json()["model_providers"]
        self.assertEqual({preset["base_url"] for preset in presets}, expected)
        self.assertTrue(all(preset["name"] for preset in presets))

        client = httpx.Client
        for endpoint in expected:
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.save(base_url=endpoint, model="provider-model", api_key=SECRET).status_code, 200)
                meta = self.client.get("/api/settings").json()
                self.assertEqual(meta["base_url"], endpoint)
                self.assertNotIn(SECRET, json.dumps(meta))

                def provider(request):
                    self.assertEqual(str(request.url), endpoint + "/chat/completions")
                    self.assertEqual(request.headers["authorization"], "Bearer " + SECRET)
                    self.assertEqual(json.loads(request.content)["model"], "provider-model")
                    return httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]})

                with patch.object(httpx, "Client", side_effect=lambda **kw: client(
                        transport=httpx.MockTransport(provider), **kw)):
                    self.assertTrue(self.client.post("/api/settings/test").json()["ok"])

    def test_personal_config_stays_with_its_owner_and_endpoint(self):
        self.assertEqual(self.save(**DETAILS, api_key=SECRET).status_code, 200)
        meta = self.client.get("/api/settings").json()
        self.assertTrue(meta["api_key_configured"])
        self.assertNotIn(SECRET, json.dumps(meta))
        raw = db.q1("SELECT value FROM settings WHERE owner_id=?", (ALICE,))["value"]
        self.assertNotIn(SECRET, raw)
        self.assertEqual(self.save(**{**DETAILS, "model": "updated"}, api_key="").status_code, 200)
        self.assertEqual(self.save(base_url=OTHER, model="new").status_code, 400)
        with cloud_db.use_account(ALICE):
            self.assertEqual(llm.get_model_config(), {**DETAILS, "model": "updated", "api_key": SECRET})
        self.login(BOB)
        meta = self.client.get("/api/settings").json()
        self.assertEqual((meta["api_key_configured"], meta["model"], meta["base_url"]), (False, "", ""))
        self.assertEqual(self.client.post("/api/settings/test").status_code, 400)
        with cloud_db.use_account(BOB):
            self.assertEqual(llm.get_model_config()["model"], "shared")
        self.assertEqual(self.save(base_url=OTHER, model="bob", api_key="bob-key").status_code, 200)
        with cloud_db.use_account(BOB):
            self.assertEqual(llm.get_model_config()["api_key"], "bob-key")
        self.login(ALICE)
        self.assertEqual(self.client.post("/api/data/clear", json={"confirm": "CLEAR"}).status_code, 200)
        self.assertTrue(self.client.get("/api/settings").json()["api_key_configured"])
        self.assertEqual(self.save(clear_api_key=True).status_code, 200)
        with cloud_db.use_account(ALICE), self.assertRaises(llm.ModelNotConfigured):
            llm.get_model_config()

    def test_aad_blocks_copied_and_tampered_ciphertext(self):
        self.assertEqual(self.save(**DETAILS, api_key=SECRET).status_code, 200)
        db.x("INSERT INTO settings SELECT ?,key,value FROM settings WHERE owner_id=?", (BOB, ALICE))
        with cloud_db.use_account(BOB), self.assertRaises(llm.AppError) as error:
            llm.get_model_config()
        self.assertEqual(error.exception.code, "account_keys_unavailable")
        with patch.dict(os.environ, {"ZHIXU_ACCOUNT_KEYS_SECRET": "invalid"}):
            self.assertEqual(self.save(**DETAILS, api_key="replacement").status_code, 503)
        with cloud_db.use_account(ALICE):
            self.assertEqual(llm.get_model_config()["api_key"], SECRET)

    def test_invalid_endpoints_and_secret_inputs_have_safe_errors(self):
        invalid = ["http://api.deepseek.com", "https://user@api.deepseek.com", ENDPOINT+"?x",
                   ENDPOINT+"#", "https://api.deepseek.com:8443", "https://api.deepseek.com.invalid",
                   "https://127.0.0.1/v1", "https://api.deepseek.com\\@untrusted.example"]
        for endpoint in invalid:
            with self.subTest(endpoint=endpoint):
                res = self.save(base_url=endpoint, model="hello", api_key=SECRET)
                self.assertEqual(res.status_code, 400)
                self.assertNotIn(SECRET, res.text)
        res = self.client.put("/api/settings", json=[SECRET])
        self.assertEqual(res.status_code, 400)
        self.assertNotIn(SECRET, res.text)
        with patch.dict(os.environ, {"ZHIXU_LLM_ALLOWED_HOSTS": "models.example.com,*.example.net,127.0.0.1"}):
            self.assertEqual(self.save(base_url="https://models.example.com:443/v1", model="m", api_key=SECRET).status_code, 200)
            for dest in ["127.0.0.1", "foo.example.net", "alias.models.example.com"]:
                self.assertEqual(self.save(base_url="https://"+dest, model="m", api_key=SECRET).status_code, 400)

    def test_stale_tab_cannot_read_or_write_new_cookie_owner(self):
        headers = {"X-Zhixu-Account-ID": BOB}
        response = self.client.put("/api/settings", json={**DETAILS, "api_key": SECRET}, headers=headers)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "auth_session_changed")
        self.assertEqual(self.client.get("/api/zones", headers=headers).status_code, 401)
        self.assertEqual(db.q("SELECT * FROM settings"), [])
        self.client.cookies.clear()
        self.assertEqual(self.client.get("/api/settings", headers=headers).status_code, 401)

    def test_model_requests_use_personal_headers_without_echo_or_redirect(self):
        self.assertEqual(self.save(**DETAILS, api_key=SECRET).status_code, 200)
        seen = []
        status = 403

        def provider(request):
            seen.append(request.url.host)
            self.assertEqual(request.headers["authorization"], "Bearer " + SECRET)
            self.assertEqual(json.loads(request.content)["model"], DETAILS["model"])
            return httpx.Response(status, headers={"Location": "https://untrusted.example"},
                                  json={"error": "invalid key " + SECRET})

        client = httpx.Client
        with patch.object(httpx, "Client", side_effect=lambda **kw: client(transport=httpx.MockTransport(provider), **kw)):
            for status in (403, 307):
                res = self.client.post("/api/settings/test")
                self.assertEqual(res.status_code, 200)
                self.assertFalse(res.json()["ok"])
                self.assertNotIn(SECRET, res.text)
                with cloud_db.use_account(ALICE), self.assertRaises(llm.ModelRequestFailed) as error:
                    llm._post([], max_tokens=5, temperature=0, timeout=1)
                self.assertNotIn(SECRET, str(error.exception))
        self.assertEqual(seen, ["api.deepseek.com"]*4)

    def test_success_status_requires_a_compatible_response(self):
        self.assertEqual(self.save(**DETAILS, api_key=SECRET).status_code, 200)
        client = httpx.Client
        response = httpx.Response(200, text="unexpected provider page " + SECRET)
        with patch.object(httpx, "Client", side_effect=lambda **kw: client(
                transport=httpx.MockTransport(lambda req: response), **kw)):
            result = self.client.post("/api/settings/test").json()
            self.assertFalse(result["ok"])
            self.assertNotIn(SECRET, json.dumps(result))
            with cloud_db.use_account(ALICE), self.assertRaises(llm.ModelOutputInvalid) as error:
                llm._post([], max_tokens=5, temperature=0, timeout=1)
            self.assertNotIn(SECRET, str(error.exception))

    def test_racing_preserve_and_replace_keeps_new_key(self):
        self.assertEqual(self.save(**DETAILS, api_key=SECRET).status_code, 200)
        with ThreadPoolExecutor(max_workers=2) as workers:
            writes = [workers.submit(self.save, **DETAILS, api_key=key) for key in ("", "replacement")]
            self.assertEqual([job.result().status_code for job in writes], [200, 200])
        with cloud_db.use_account(ALICE):
            self.assertEqual(llm.get_model_config()["api_key"], "replacement")


if __name__ == "__main__":
    unittest.main()

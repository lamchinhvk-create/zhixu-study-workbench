"""Verify cloud sign-in against a simulated Supabase Auth API."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth
import config


USER_ID = "10000000-0000-4000-8000-000000000003"
EMAIL = "invitee@example.test"
ACCESS_TOKEN = "example.token.signature"


class CloudAuth(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(config, "CLOUD", True))
        self.enterContext(patch.dict(os.environ, {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
            "ZHIXU_AUTH_USER_IDS": "",
            "ZHIXU_MAIN_USER_ID": "",
        }))
        self.profile = {
            "id": USER_ID, "email": EMAIL, "is_anonymous": False,
            "email_confirmed_at": "2026-11-20T12:00:00Z",
            "app_metadata": {"zhixu_invited": True},
        }
        self.expired = False
        self.logout_status = 204
        real_client = httpx.AsyncClient
        self.enterContext(patch.object(
            httpx, "AsyncClient", side_effect=lambda **kwargs: real_client(
                transport=httpx.MockTransport(self.provider), **kwargs,
            ),
        ))

    def provider(self, request):
        self.assertEqual(request.url.host, "example.supabase.co")
        self.assertEqual(request.headers["apikey"], "sb_publishable_test")
        if request.url.path == "/auth/v1/logout":
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.params["scope"], "local")
            self.assertEqual(request.headers["authorization"], f"Bearer {ACCESS_TOKEN}")
            if self.expired:
                return httpx.Response(403, json={"error_code": "session_not_found"})
            if self.logout_status == 204:
                self.expired = True
            return httpx.Response(self.logout_status)
        if request.method == "POST":
            self.assertEqual(request.url.path, "/auth/v1/token")
            self.assertEqual(request.url.params["grant_type"], "password")
            self.assertEqual(json.loads(request.content), {"email": EMAIL, "password": "password"})
            return httpx.Response(200, json={
                "user": self.profile, "access_token": ACCESS_TOKEN, "expires_in": 900,
            })
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.url.path, "/auth/v1/user")
        self.assertEqual(request.headers["authorization"], f"Bearer {ACCESS_TOKEN}")
        if self.expired:
            return httpx.Response(401, json={"error_code": "bad_jwt"})
        return httpx.Response(200, json=self.profile)

    async def test_cross_instance_session_and_revoked_invite(self):
        login = auth.Auth()
        self.assertEqual(login.status(), {
            "mode": "supabase", "configured": True, "authenticated": False, "cloud": True,
        })
        token, user = await login.sign_in(EMAIL, "password", None)
        self.assertEqual(token, ACCESS_TOKEN)
        self.assertEqual(user.access_token, ACCESS_TOKEN)
        self.assertEqual(user.session_seconds, 900)
        self.assertNotIn(ACCESS_TOKEN, repr(user))
        self.assertNotIn(ACCESS_TOKEN, json.dumps(login.status(user)))
        self.assertFalse(login.sessions)
        self.assertFalse(user.is_primary)

        with patch.dict(os.environ, {"ZHIXU_MAIN_USER_ID": USER_ID}):
            other_instance = auth.Auth()
        current_user = await other_instance.user_for(token)
        self.assertEqual(current_user.access_token, ACCESS_TOKEN)
        self.assertTrue(current_user.is_primary)
        self.assertIsNone(await other_instance.user_for("bad\ntoken"))

        self.profile["app_metadata"] = {}
        self.assertIsNone(await other_instance.user_for(token))
        self.profile["app_metadata"] = {"zhixu_invited": True}
        self.expired = True
        self.assertIsNone(await other_instance.user_for(token))

    async def test_rejects_unconfirmed_anonymous_and_self_invited_users(self):
        login = auth.Auth()
        for fields in (
            {"email_confirmed_at": None},
            {"is_anonymous": True},
            {"app_metadata": {"zhixu_invited": "true"}},
            {"app_metadata": {}, "user_metadata": {"zhixu_invited": True}},
        ):
            with self.subTest(fields=fields), patch.dict(self.profile, fields):
                with self.assertRaises(auth.AuthError) as error:
                    await login.sign_in(EMAIL, "password", None)
                self.assertEqual(error.exception.code, "account_forbidden")
                self.assertIsNone(await login.user_for(ACCESS_TOKEN))

    def test_https_cookie_flow(self):
        from fastapi.testclient import TestClient

        from app import app

        with TestClient(app, base_url="https://testserver") as client:
            self.assertFalse(client.get("/api/auth/session").json()["authenticated"])
            response = client.post("/api/auth/login", json={"email": EMAIL, "password": "password"})
            self.assertEqual(response.status_code, 200)
            cookie = response.headers["set-cookie"].lower()
            for attribute in ("httponly", "secure", "samesite=strict", "max-age=900"):
                self.assertIn(attribute, cookie)
            self.assertNotIn(ACCESS_TOKEN, response.text)

            app.state.auth = auth.Auth()
            self.assertEqual(client.get("/api/auth/session").json(), response.json())
            self.assertEqual(client.post("/api/auth/logout").status_code, 200)
            self.assertNotIn(auth.COOKIE, client.cookies)
            self.assertFalse(client.get("/api/auth/session").json()["authenticated"])

            client.cookies.set(auth.COOKIE, ACCESS_TOKEN)
            self.assertFalse(client.get("/api/auth/session").json()["authenticated"])
            self.assertEqual(client.get("/api/zones").status_code, 401)

    def test_logout_reports_provider_failure_and_can_be_retried(self):
        from fastapi.testclient import TestClient

        from app import app

        with TestClient(app, base_url="https://testserver") as client:
            self.assertEqual(client.post("/api/auth/login", json={"email": EMAIL, "password": "password"})
                             .status_code, 200)
            self.logout_status = 503
            failure = client.post("/api/auth/logout")
            self.assertEqual(failure.status_code, 503)
            self.assertEqual(failure.json()["error"]["code"], "auth_unavailable")
            self.assertTrue(client.get("/api/auth/session").json()["authenticated"])

            self.logout_status = 204
            self.assertEqual(client.post("/api/auth/logout").status_code, 200)
            self.assertNotIn(auth.COOKIE, client.cookies)

    def test_logout_clears_an_already_expired_cookie(self):
        from fastapi.testclient import TestClient

        from app import app

        with TestClient(app, base_url="https://testserver") as client:
            self.assertEqual(client.post("/api/auth/login", json={"email": EMAIL, "password": "password"})
                             .status_code, 200)
            self.expired = True
            self.assertEqual(client.post("/api/auth/logout").status_code, 200)
            self.assertNotIn(auth.COOKIE, client.cookies)


if __name__ == "__main__":
    unittest.main()

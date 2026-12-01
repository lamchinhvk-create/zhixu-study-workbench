"""Run with python -m unittest scripts.test_cloud_files."""
from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx

import cloud_files


FIRST = "10000000-0000-4000-8000-000000000001"
SECOND = "10000000-0000-4000-8000-000000000002"
ORIGIN = "https://example.supabase.co"
STORAGE = "/storage/v1/object"
BUCKET = "zhixu-files"


class CloudFiles(unittest.TestCase):
    def setUp(self):
        self.calls: list[httpx.Request] = []
        self.objects: dict[str, bytes] = {}
        self.override = None
        self.enterContext(patch.dict(os.environ, {
            "SUPABASE_URL": ORIGIN,
            "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
        }))
        real_client = httpx.Client
        self.enterContext(patch.object(httpx, "Client", side_effect=lambda **kwargs: real_client(
            transport=httpx.MockTransport(self.provider), **kwargs,
        )))

    def provider(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.override is not None:
            return self.override(request)
        path = request.url.path.removeprefix(STORAGE)
        if request.method == "DELETE":
            self.assertEqual(path, f"/{BUCKET}")
            for key in json.loads(request.content)["prefixes"]:
                self.objects.pop(key, None)
            return httpx.Response(200, json=[])
        if path.startswith("/authenticated/"):
            key = path.removeprefix(f"/authenticated/{BUCKET}/")
            if key in self.objects:
                return httpx.Response(200, content=self.objects[key])
            return httpx.Response(400, json={"statusCode": "404", "error": "not_found",
                                             "message": "Object not found"})
        if path.startswith("/sign/"):
            self.assertEqual(json.loads(request.content), {"expiresIn": 60})
            return httpx.Response(200, json={"signedURL": f"/object{path}?token=download.jwt"})
        if path.startswith("/upload/sign/"):
            self.assertNotEqual(request.headers.get("x-upsert"), "true")
            return httpx.Response(200, json={"url": f"/object{path}?token=upload.jwt"})
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.headers["x-upsert"], "true")
        self.assertEqual(request.headers["content-type"], "application/octet-stream")
        self.objects[path.removeprefix(f"/{BUCKET}/")] = request.content
        return httpx.Response(200, json={"Key": path})

    def test_storage_requests_are_scoped_and_removal_is_idempotent(self):
        key = "documents/lecture notes.txt"
        self.assertFalse(cloud_files.active())
        with cloud_files.use_account(FIRST, "first.jwt"):
            self.assertTrue(cloud_files.active())
            cloud_files.put(key, b"first user's content")
            with cloud_files.use_account(SECOND, "second.jwt"):
                cloud_files.put(key, b"second user's content")
                self.assertEqual(cloud_files.read(key), b"second user's content")
            self.assertEqual(cloud_files.read(key), b"first user's content")
            cloud_files.remove(key)
            cloud_files.remove(key)
            with self.assertRaises(FileNotFoundError):
                cloud_files.read(key)
        self.assertFalse(cloud_files.active())
        self.assertEqual(self.objects, {f"{SECOND}/{key}": b"second user's content"})
        self.assertEqual([call.headers["authorization"] for call in self.calls], [
            "Bearer first.jwt", "Bearer second.jwt", "Bearer second.jwt", "Bearer first.jwt",
            "Bearer first.jwt", "Bearer first.jwt", "Bearer first.jwt",
        ])
        self.assertTrue(all(call.headers["apikey"] == "sb_publishable_test" for call in self.calls))
        self.assertTrue(self.calls[0].url.raw_path.endswith(b"/documents/lecture%20notes.txt"))

    def test_signed_urls_limit_browser_access_to_one_operation_and_path(self):
        key = "staging/one file.pdf"
        with cloud_files.use_account(FIRST, "user.jwt"):
            upload = cloud_files.signed_upload(key)
            download = cloud_files.signed_download(key, "课程讲义.pdf")
        relative = f"/{BUCKET}/{FIRST}/staging/one%20file.pdf"
        self.assertEqual(upload, {
            "url": f"{ORIGIN}{STORAGE}/upload/sign{relative}?token=upload.jwt",
            "method": "PUT",
            "headers": {"content-type": "application/octet-stream"},
        })
        path, query = download.split("?", 1)
        self.assertEqual(path, f"{ORIGIN}{STORAGE}/sign{relative}")
        self.assertEqual(parse_qs(query), {"token": ["download.jwt"], "download": ["课程讲义.pdf"]})

    def test_invalid_keys_and_missing_scope_fail_before_network(self):
        with self.assertRaises(cloud_files.StorageError):
            cloud_files.read("documents/one.pdf")
        with cloud_files.use_account(FIRST, "user.jwt"):
            for key in ("../a", "docs/../a", "/a", "docs\\a", "a//b", "a%2fb", "a?b", "a\n"):
                with self.subTest(key=key), self.assertRaises(cloud_files.StorageError) as raised:
                    cloud_files.read(key)
                self.assertEqual(raised.exception.status, 400)
            with patch.object(cloud_files, "MAX_FILE_BYTES", 2):
                with self.assertRaises(cloud_files.StorageError) as raised:
                    cloud_files.put("docs/one.pdf", b"too large")
                self.assertEqual(raised.exception.status, 413)
            with patch.dict(os.environ, {"SUPABASE_PUBLISHABLE_KEY": "sb_secret_do_not_send"}):
                with self.assertRaises(cloud_files.StorageError) as raised:
                    cloud_files.read("docs/one.pdf")
                self.assertEqual(raised.exception.status, 503)
        self.assertEqual(self.calls, [])

    def test_provider_errors_keep_auth_and_configuration_failures_distinct(self):
        key = "documents/one.pdf"
        with cloud_files.use_account(FIRST, "user.jwt"):
            for provider_status, code, expected_status in (
                (401, "InvalidJWT", 401), (403, "AccessDenied", 403), (404, "NoSuchBucket", 503),
                (429, "SlowDown", 429), (500, "InternalError", 503),
            ):
                with self.subTest(code=code):
                    self.override = lambda request: httpx.Response(
                        provider_status, json={"code": code, "message": "private provider detail"},
                    )
                    with self.assertRaises(cloud_files.StorageError) as raised:
                        cloud_files.read(key)
                    self.assertEqual(raised.exception.status, expected_status)
                    self.assertNotIn("private provider detail", str(raised.exception))
            self.override = lambda request: httpx.Response(404, json={"code": "NoSuchKey"})
            cloud_files.remove(key)
            self.override = lambda request: httpx.Response(
                200, json={"url": "https://outside.example/file?token=ignored"},
            )
            with self.assertRaises(cloud_files.StorageError):
                cloud_files.signed_upload(key)
            self.override = lambda request: httpx.Response(200, content=b"large")
            with patch.object(cloud_files, "MAX_FILE_BYTES", 2):
                with self.assertRaises(cloud_files.StorageError) as raised:
                    cloud_files.read(key)
                self.assertEqual(raised.exception.status, 413)


if __name__ == "__main__":
    unittest.main()

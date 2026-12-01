import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
import config
import db
import public_demo
import quiz
import rag


class PublicDemoTests(unittest.TestCase):
    def test_seed_supports_citations_outline_and_practice(self):
        with (TemporaryDirectory(ignore_cleanup_errors=True) as work,
              patch.object(config, "CLOUD", False), config.use_store(Path(work))):
            db.init_db()
            db.x("CREATE TABLE demo_files (path TEXT PRIMARY KEY, content BLOB NOT NULL)")
            public_demo.seed()
            zone = db.q1("SELECT id FROM zones")["id"]
            conversation = db.q1("SELECT id FROM conversations")["id"]
            outline = db.q1("SELECT id FROM documents WHERE ext = '.md'")["id"]
            token = public_demo.active.set(True)
            try:
                question = "梯度下降 学习率"
                items = rag.retrieve(zone, question)
                answer = app._answer_chat(conversation, zone, question, [], items)
                self.assertTrue(answer["citations"])
                self.assertEqual(len(quiz.generate(zone, None)["questions"]), 6)
                result = app.create_mindmap({"zone_id": zone, "document_ids": [outline],
                                             "title": "梯度下降", "mode": "structure"})
                self.assertGreaterEqual(len(result["nodes"]), 3)
            finally:
                public_demo.active.reset(token)

    def test_guest_bootstrap_keeps_account_routes_separate(self):
        env = {"ZHIXU_DEMO_SECRET": "test-signing-key".ljust(32, "!"), "ZHIXU_DATABASE_URL": "test"}
        with (patch.object(config, "CLOUD", True), patch.dict("os.environ", env, clear=True),
              patch("public_demo.seed"), TestClient(app.app, base_url="https://testserver") as client):
            self.assertEqual(client.get("/demo").status_code, 200)
            self.assertEqual(client.get("/demo/api/health").status_code, 401)
            session = client.get("/demo/api/auth/session")
            self.assertEqual(session.json()["mode"], "public_demo")
            self.assertIn("Path=/demo", session.headers["set-cookie"])
            self.assertEqual(client.get("/demo/api/auth/session").json()["user"], session.json()["user"])
            self.assertEqual(client.get("/api/auth/session").json()["mode"], "supabase")

    def test_cloud_demo_keeps_existing_page_when_account_workbench_changes(self):
        env = {"ZHIXU_DEMO_SECRET": "test-signing-key".ljust(32, "!"), "ZHIXU_DATABASE_URL": "test"}
        with (TemporaryDirectory(ignore_cleanup_errors=True) as work,
              patch.object(config, "WEB_DIR", Path(work)), patch.object(config, "CLOUD", True),
              patch.dict("os.environ", env, clear=True),
              TestClient(app.app, base_url="https://testserver") as client):
            (Path(work) / "index.html").write_text("new account workbench", encoding="utf-8")
            (Path(work) / "demo.html").write_text("existing visitor demo", encoding="utf-8")
            self.assertEqual(client.get("/").text, "new account workbench")
            self.assertEqual(client.get("/demo").text, "existing visitor demo")
            self.assertEqual(client.get("/demo/").text, "existing visitor demo")

    def test_external_link_opens_demo_without_allowing_cross_site_api_requests(self):
        env = {"ZHIXU_DEMO_SECRET": "test-signing-key".ljust(32, "!"), "ZHIXU_DATABASE_URL": "test"}
        navigation = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        with (patch.object(config, "CLOUD", True), patch.dict("os.environ", env, clear=True),
              TestClient(app.app, base_url="https://testserver") as client):
            for path in ("/demo", "/demo/"):
                with self.subTest(path=path):
                    response = client.get(path, headers=navigation)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("text/html", response.headers["content-type"])
            self.assertEqual(client.get("/demo/api/auth/session", headers=navigation).status_code, 403)
            self.assertEqual(client.get("/demo", headers={**navigation, "Sec-Fetch-Dest": "iframe"}).status_code, 403)
            self.assertEqual(client.get("/demo", headers={**navigation, "Origin": "https://other.example"}).status_code, 403)
            self.assertEqual(client.post("/demo", headers=navigation).status_code, 403)

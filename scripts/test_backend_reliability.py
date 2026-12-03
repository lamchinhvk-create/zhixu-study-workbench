import asyncio
import hashlib
import json
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

import app
import cloud_db
import cloud_files
import config
import db
import llm
import public_demo
import rag


class ChatCommitTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True))
        self.enterContext(patch.object(config, "CLOUD", False))
        for key in ("DB_PATH", "UPLOAD_DIR", "EXPORT_DIR", "TMP_DIR", "CONFIG_PATH"):
            self.enterContext(patch.object(config, key, Path(work) / getattr(config, key).name))
        self.enterContext(config.use_store(Path(work)))
        db.init_db()
        self.zone = app.create_zone({"name": "课程"})["id"]
        self.conversation = app.create_conversation({"zone_id": self.zone})["id"]
        self.payload = {"conversation_id": self.conversation, "question": "保留成功对话"}

    def test_model_errors_leave_previous_history_intact_for_both_routes(self):
        with patch.object(llm, "chat_json", return_value=(
                {"answer": "通用回答", "status": "general_knowledge", "citations": []}, {})):
            app.chat(self.payload)
        before = app.list_messages(self.conversation)
        self.assertEqual([row["role"] for row in before], ["user", "assistant"])

        client = TestClient(app.app)
        with patch.object(llm, "chat_json", side_effect=llm.AppError("model_unreachable", "暂时不可用")):
            for stream in (False, True):
                with self.subTest(stream=stream):
                    response = client.post(f"/api/chat?stream={str(stream).lower()}",
                                           json={**self.payload, "question": "失败问题"})
                    if stream:
                        retrieved, failure = [json.loads(line) for line in response.text.splitlines()]
                        self.assertEqual(retrieved["message"]["status"], "pending")
                        self.assertEqual(failure["type"], "error")
                    else:
                        self.assertNotEqual(response.status_code, 200)
                    stored = app.list_messages(self.conversation)
                    self.assertEqual(stored[:2], before)
                    self.assertEqual((stored[-1]["role"], stored[-1]["content"], stored[-1]["status"]),
                                     ("user", "失败问题", "error"))
                    if stream:
                        self.assertEqual(stored[-1]["id"], retrieved["message"]["id"])
                    self.assertEqual([msg["content"] for msg in app._recent_chat_history(self.conversation)],
                                     [self.payload["question"], "本次未找到课件依据，以下为通用讲解。 通用回答"])

    def test_successful_stream_commits_the_retrieved_message_and_answer(self):
        with patch.object(llm, "chat_json", return_value=(
                {"answer": "通用回答", "status": "general_knowledge", "citations": []}, {})):
            response = TestClient(app.app).post("/api/chat?stream=true", json=self.payload)
        retrieved, answer = [json.loads(line) for line in response.text.splitlines()]
        stored = app.list_messages(self.conversation)
        self.assertEqual(stored[0]["id"], retrieved["message"]["id"])
        self.assertEqual(stored[0]["status"], "answered")
        self.assertEqual(stored[1]["id"], answer["result"]["message_id"])

    def test_overlapping_turns_are_displayed_in_committed_pairs(self):
        async def finish(stream):
            return [json.loads(line) async for line in stream.body_iterator]

        with patch.object(llm, "chat_json", return_value=(
                {"answer": "通用回答", "status": "general_knowledge", "citations": []}, {})):
            with patch.object(db, "now", return_value="2000-01-01T00:00:00+00:00"):
                slower = app.chat({**self.payload, "question": "较早提交"}, stream=True)
            app.chat({**self.payload, "question": "先完成"})
            asyncio.run(finish(slower))
        stored = app.list_messages(self.conversation)
        self.assertEqual([(row["role"], row["content"] if row["role"] == "user" else "") for row in stored],
                         [("user", "先完成"), ("assistant", ""), ("user", "较早提交"), ("assistant", "")])

    def test_legacy_unanswered_question_is_excluded_from_context(self):
        for role, content, status in (
            ("user", "成功问题", "answered"),
            ("assistant", "成功回答", "answered"),
            ("user", "旧版失败", "answered"),
            ("user", "证据不足的问题", "answered"),
            ("assistant", "证据不足", "insufficient_evidence"),
        ):
            db.x("INSERT INTO messages (id, conversation_id, role, content, status, created_at)"
                 " VALUES (?, ?, ?, ?, ?, ?)",
                 (db.new_id(), self.conversation, role, content, status, db.now()))
        self.assertEqual([msg["content"] for msg in app._recent_chat_history(self.conversation)],
                         ["成功问题", "成功回答"])

    def test_assistant_and_all_citations_commit_only_with_the_user_message(self):
        document = db.new_id()
        db.x("INSERT INTO documents (id, zone_id, filename, ext, size, sha256, status, created_at)"
             " VALUES (?, ?, 'course.md', '.md', 100, 'checksum', 'ready', ?)",
             (document, self.zone, db.now()))
        document_row = dict(db.q1("SELECT * FROM documents WHERE id = ?", (document,)))
        rag._index_parsed_document(document_row, {"sections": [
            {"heading_path": "梯度下降", "page": None, "text": "梯度下降沿损失函数梯度的反方向更新参数。"},
        ]})
        response = {"answer": "来自课程 [e1]", "status": "answered", "citations": ["e1", "e1"]}
        with db.connect() as conn:
            conn.execute("CREATE TRIGGER citation_failure BEFORE INSERT ON citations"
                         " WHEN EXISTS (SELECT 1 FROM citations)"
                         " BEGIN SELECT RAISE(ABORT, 'second citation failed'); END")
        with patch.object(llm, "chat_json", return_value=(response, {})):
            with self.assertRaisesRegex(Exception, "second citation failed"):
                app.chat({**self.payload, "question": "梯度下降"})
            stored = app.list_messages(self.conversation)
            self.assertEqual([(row["role"], row["status"]) for row in stored], [("user", "error")])
            self.assertEqual(db.q("SELECT id FROM citations"), [])
            self.assertEqual(db.q1("SELECT title FROM conversations WHERE id = ?", (self.conversation,))["title"],
                             "新会话")
            db.x("DROP TRIGGER citation_failure")
            answer = app.chat({**self.payload, "question": "梯度下降"})
        self.assertEqual(len(answer["citations"]), 2)
        self.assertEqual([(row["role"], row["status"]) for row in app.list_messages(self.conversation)],
                         [("user", "error"), ("user", "answered"), ("assistant", "answered")])


@unittest.skipUnless(os.environ.get("ZHIXU_TEST_DATABASE_URL"), "requires a disposable PostgreSQL schema")
class CloudReliabilityTests(unittest.TestCase):
    content = b"Gradient descent moves opposite the derivative and reduces a loss."

    def setUp(self):
        work = self.enterContext(TemporaryDirectory(ignore_cleanup_errors=True))
        self.enterContext(patch.object(config, "CLOUD", True))
        self.enterContext(patch.dict(os.environ, {"ZHIXU_DATABASE_URL": os.environ["ZHIXU_TEST_DATABASE_URL"]}))
        self.work = Path(work)
        self.enterContext(config.use_store(self.work))
        config.ensure_dirs()
        self.owner = str(uuid4())

    def parsing_document(self):
        zone = app.create_zone({"name": "Calculus"})["id"]
        document = db.new_id()
        db.x("INSERT INTO documents (id, zone_id, filename, ext, size, sha256, status, created_at)"
             " VALUES (?, ?, 'course.txt', '.txt', ?, ?, 'parsing', ?)",
             (document, zone, len(self.content), hashlib.sha256(self.content).hexdigest(), db.now()))
        return document

    def test_complete_upload_resumes_committed_parsing_and_accepts_retry(self):
        with cloud_db.use_account(self.owner), patch.object(cloud_files, "read", return_value=self.content) as read:
            document = self.parsing_document()
            self.assertEqual(app.complete_document_upload(document)["status"], "ready")
            first = db.q1("SELECT id FROM chunks WHERE document_id = ?", (document,))["id"]
            self.assertEqual(app.complete_document_upload(document)["status"], "ready")
            self.assertEqual(db.q1("SELECT id FROM chunks WHERE document_id = ?", (document,))["id"], first)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(app.reindex_document(document)["status"], "ready")
            self.assertTrue(db.q("SELECT id FROM chunks WHERE document_id = ?", (document,)))
            self.assertEqual(read.call_count, 2)

    def test_concurrent_finalizers_materialize_and_index_once(self):
        with cloud_db.use_account(self.owner):
            document = self.parsing_document()
        started, release = Event(), Event()

        def download(_):
            started.set()
            if not release.wait(10):
                raise AssertionError("test did not release the file download")
            return self.content

        def complete():
            with (TemporaryDirectory(dir=self.work) as request_work,
                  config.use_store(Path(request_work)), cloud_db.use_account(self.owner)):
                config.ensure_dirs()
                return app.complete_document_upload(document)["status"]

        with patch.object(cloud_files, "read", side_effect=download) as read, ThreadPoolExecutor(2) as workers:
            first = workers.submit(complete)
            try:
                self.assertTrue(started.wait(5), "first completion did not resume parsing")
                second = workers.submit(complete)
            finally:
                release.set()
            self.assertEqual((first.result(10), second.result(10)), ("ready", "ready"))
            self.assertEqual(read.call_count, 1)

    def test_cloud_clear_removes_current_owners_search_index_and_guest_files(self):
        other = str(uuid4())
        for owner in (self.owner, other):
            with cloud_db.use_account(owner):
                public_demo.seed()
                self.assertTrue(db.q("SELECT chunk_id FROM chunks_fts"))
        token = public_demo.active.set(True)
        try:
            with cloud_db.use_account(self.owner):
                app.clear_data({"confirm": "CLEAR"})
                self.assertEqual(db.q("SELECT chunk_id FROM chunks_fts"), [])
                self.assertEqual(db.q("SELECT path FROM demo_files"), [])
            with cloud_db.use_account(other):
                self.assertTrue(db.q("SELECT chunk_id FROM chunks_fts"))
                self.assertEqual(len(db.q("SELECT path FROM demo_files")), 2)
        finally:
            public_demo.active.reset(token)

    @unittest.skipUnless(os.environ.get("ZHIXU_TEST_DATABASE_ADMIN_URL"), "requires a disposable PostgreSQL administrator")
    def test_demo_cleanup_respects_the_signed_expiry_and_registered_owners(self):
        import psycopg

        with (psycopg.connect(os.environ["ZHIXU_TEST_DATABASE_ADMIN_URL"], autocommit=True) as admin,
              patch.dict(os.environ, {"ZHIXU_DEMO_SECRET": "test-signing-key".ljust(32, "!")})):
            client = TestClient(app.app, base_url="https://testserver")
            session = client.get("/demo/api/auth/session")
            self.assertEqual(session.status_code, 200)
            guest = session.json()["user"]["id"]
            expiry = int(client.cookies[public_demo.COOKIE].split(".")[1])
            saved = admin.execute("SELECT EXTRACT(epoch FROM expires_at) FROM zhixu.demo_sessions WHERE owner_id = %s",
                                  (guest,)).fetchone()[0]
            self.assertEqual(int(saved), expiry)
            self.assertGreater(expiry, time.time() + 3 * 60 * 60)
            for role in ("zhixu_app", "anon", "authenticated"):
                self.assertFalse(admin.execute(
                    "SELECT has_function_privilege(%s, 'zhixu.purge_expired_demo_sessions()', 'EXECUTE')",
                    (role,),
                ).fetchone()[0])

            with cloud_db.use_account(self.owner):
                public_demo.seed()
            admin.execute("INSERT INTO auth.users (id) VALUES (%s)", (self.owner,))
            admin.execute("INSERT INTO zhixu.demo_sessions (owner_id, expires_at) VALUES (%s, now() - interval '1 day')",
                          (self.owner,))
            admin.execute("UPDATE zhixu.demo_sessions SET expires_at = now() - interval '1 day' WHERE owner_id = %s",
                          (guest,))
            with cloud_db.use_account(guest, demo_expires_at=expiry), db.connect() as active_guest:
                active_guest.execute("SELECT 1")
                admin.execute("SELECT zhixu.purge_expired_demo_sessions()")
                self.assertTrue(active_guest.execute("SELECT path FROM demo_files").fetchall())
            admin.execute("SELECT zhixu.purge_expired_demo_sessions()")
            legacy_guest = str(uuid4())
            with cloud_db.use_account(legacy_guest):
                public_demo.seed()
            admin.execute("SELECT zhixu.purge_expired_demo_sessions()")
            legacy_lifetime = admin.execute(
                "SELECT EXTRACT(epoch FROM (expires_at - now())) FROM zhixu.demo_sessions WHERE owner_id = %s",
                (legacy_guest,),
            ).fetchone()[0]
            self.assertGreater(legacy_lifetime, 3 * 60 * 60)
            with (cloud_db.use_account(guest, demo_expires_at=int(time.time()) - 1),
                  self.assertRaises(cloud_db.DemoSessionExpired)):
                db.q("SELECT path FROM demo_files")
            with cloud_db.use_account(guest):
                for table in ("demo_files", "zones", "documents", "chunks", "chunks_fts", "conversations",
                              "messages", "citations", "scholar_notes"):
                    self.assertEqual(db.q(f"SELECT 1 FROM {table}"), [])
            with cloud_db.use_account(self.owner):
                self.assertEqual(len(db.q("SELECT path FROM demo_files")), 2)
                self.assertTrue(db.q("SELECT chunk_id FROM chunks_fts"))

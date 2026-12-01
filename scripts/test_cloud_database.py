import os
import unittest
from unittest.mock import patch
from uuid import uuid4

import cloud_db
import config
import db
import notes
import rag


class CloudDatabaseTests(unittest.TestCase):
    def test_database_rejects_request_without_account(self):
        with self.assertRaisesRegex(RuntimeError, "account"):
            with cloud_db.connect():
                self.fail("An unscoped database connection must never succeed")

    def test_database_rejects_an_invalid_account_identifier(self):
        with self.assertRaises(ValueError):
            with cloud_db.use_account("invalid"):
                self.fail("An invalid account must not reach PostgreSQL")


@unittest.skipUnless(os.environ.get("ZHIXU_TEST_DATABASE_URL"), "requires a seeded PostgreSQL schema")
class CloudDatabaseIntegration(unittest.TestCase):
    def test_data_and_search_are_isolated_between_accounts(self):
        alice, bob = str(uuid4()), str(uuid4())
        zone_id = db.new_id()
        doc_id = db.new_id()
        title = "微积分" + zone_id[:8]
        question = "梯度下降"
        with (patch.object(config, "CLOUD", True),
              patch.dict(os.environ, {"ZHIXU_DATABASE_URL": os.environ["ZHIXU_TEST_DATABASE_URL"]})):
            with cloud_db.use_account(alice):
                self.addCleanup(self.clear_test_rows, alice, bob)
                db.x("INSERT INTO zones (id, name, created_at) VALUES (?, ?, ?)", (zone_id, title, db.now()))
                db.x(
                    "INSERT INTO documents (id, zone_id, filename, ext, size, sha256, status, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (doc_id, zone_id, "course.pdf", ".pdf", 10, "test-checksum", "parsing", db.now()),
                )
                parsed = {"page_count": 5, "sections": [
                    {"heading_path": "优化算法", "page": 4, "text": "梯度下降使用梯度的反方向更新变量。"},
                ]}
                rag._index_parsed_document(dict(db.q1("SELECT * FROM documents WHERE id = ?", (doc_id,))), parsed)
                note = notes.save_note({"title": "补充说明", "body": "内容", "style": "paper", "zone_id": zone_id})
                hit = rag.retrieve(zone_id, question)
                self.assertEqual([(row["document_id"], row["page"]) for row in hit], [(doc_id, 4)])
                self.assertEqual(notes.get_note(note["id"])["body"], "内容")
            with cloud_db.use_account(bob):
                self.assertIsNone(db.q1("SELECT id FROM zones WHERE id = ?", (zone_id,)))
                self.assertEqual(db.x("UPDATE documents SET status = 'failed' WHERE id = ?", (doc_id,)), 0)
                self.assertEqual(rag.retrieve(zone_id, question), [])
                self.assertEqual(notes.list_notes(), [])
                db.x("INSERT INTO zones (id, name, created_at) VALUES (?, ?, ?)", (db.new_id(), title, db.now()))

    def clear_test_rows(self, *accounts):
        with (patch.object(config, "CLOUD", True),
              patch.dict(os.environ, {"ZHIXU_DATABASE_URL": os.environ["ZHIXU_TEST_DATABASE_URL"]})):
            for account in accounts:
                with cloud_db.use_account(account), db.connect() as conn:
                    for table in ("chunks_fts", "chunks", "scholar_notes", "documents", "zones"):
                        conn.execute(f"DELETE FROM {table}")


if __name__ == "__main__":
    unittest.main()

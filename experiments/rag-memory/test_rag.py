import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from store import answer, connect, forget_preference, index_knowledge, list_preferences, prune_preferences, retrieve, save_preference
from session_memory import chat, clear_session, session_status

FIXTURE = Path(__file__).with_name("knowledge.json")


class RagTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "rag.sqlite3"

    def test_query_returns_versioned_knowledge_or_abstains(self):
        with connect(self.path) as db:
            index_knowledge(db, FIXTURE)
            result = answer(db, "健身房每小时多少名额")
            self.assertEqual(result["sources"][0]["id"], "gym.1")
            self.assertIn("[K1]", result["answer"])
            self.assertEqual(result["sources"][0]["revision"], "phase03-draft@74653a9")
            self.assertEqual(answer(db, "量子纠缠的数学推导")["status"], "insufficient_evidence")

    def test_memory_is_explicit_isolated_persistent_and_deletable(self):
        with connect(self.path) as db:
            save_preference(db, "alice", "zone", "b")
            save_preference(db, "alice", "zone", "a")
            save_preference(db, "bob", "zone", "c")
            with self.assertRaises(ValueError):
                save_preference(db, "alice", "income", "22500")
            with self.assertRaises(ValueError):
                save_preference(db, "alice", "layout", "任意聊天正文")
        with connect(self.path) as db:
            index_knowledge(db, FIXTURE)
            self.assertEqual(answer(db, "停车资格", owner="alice")["preferences"][0]["value"], "A")
            self.assertEqual(answer(db, "停车资格", owner="bob")["preferences"][0]["value"], "C")
            self.assertEqual(answer(db, "停车资格")["preferences"], [])
            self.assertEqual(forget_preference(db, "alice", "zone"), 1)
        with connect(self.path) as db:
            self.assertEqual(list_preferences(db, "alice"), [])
            self.assertEqual(list_preferences(db, "bob")[0]["value"], "C")

    def test_reindex_removes_stale_fts_results_without_deleting_memory(self):
        with connect(self.path) as db:
            save_preference(db, "alice", "bedrooms", "2")
            index_knowledge(db, FIXTURE)
            reduced = Path(self.temp.name) / "reduced.json"
            source = json.loads(FIXTURE.read_text(encoding="utf-8"))
            reduced.write_text(json.dumps([source[0]], ensure_ascii=False), encoding="utf-8")
            index_knowledge(db, reduced)
            self.assertEqual(retrieve(db, "健身房游泳池"), [])
            self.assertEqual(list_preferences(db, "alice")[0]["value"], "2")

    def test_followup_resumes_after_restart_and_isolated_by_account_and_session(self):
        with connect(self.path) as db:
            index_knowledge(db, FIXTURE)
            result = chat(db, "改约冲突时会保留原预约吗", owner="alice", session_id="book")
            self.assertEqual(result["sources"][0]["id"], "reschedule.1")
        with connect(self.path) as db:
            result = chat(db, "那如果失败呢", owner="alice", session_id="book")
            self.assertEqual(result["continued_from"], "reschedule.1")
            self.assertEqual(result["sources"][0]["id"], "reschedule.1")
            self.assertEqual(chat(db, "那如果失败呢", owner="bob", session_id="book")["status"], "clarification_needed")
            self.assertEqual(chat(db, "那如果失败呢", owner="alice", session_id="new")["status"], "clarification_needed")
            stored = db.execute("SELECT context FROM session_memory").fetchone()["context"]
            self.assertNotIn("那如果失败呢", stored)
            self.assertNotIn("改约冲突时会保留原预约吗", stored)

    def test_short_session_expiry_summary_and_manual_clear(self):
        with connect(self.path) as db:
            index_knowledge(db, FIXTURE)
            chat(db, "健身房每小时多少人", owner="alice", session_id="book")
            for _ in range(5):
                chat(db, "改约冲突时会保留原预约吗", owner="alice", session_id="book")
            state = session_status(db, "alice", "book")
            self.assertEqual(len(state["recent"]), 4)
            self.assertIn("gym.1", {item["id"] for item in state["summary"]})
            db.execute("UPDATE session_memory SET expires_at = 0 WHERE owner = 'alice'")
            self.assertEqual(session_status(db, "alice", "book")["recent"], [])
            self.assertEqual(chat(db, "那如果失败呢", owner="alice", session_id="book")["status"], "clarification_needed")
            self.assertEqual(clear_session(db, "bob", "book"), 0)
            self.assertEqual(clear_session(db, "alice", "book"), 1)

    def test_long_preferences_migrate_load_selectively_update_and_expire(self):
        with closing(sqlite3.connect(self.path)) as old_db, old_db:
            old_db.execute(
                """CREATE TABLE preferences (
                   owner TEXT, key TEXT, value TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                   PRIMARY KEY(owner, key))"""
            )
            old_db.execute("INSERT INTO preferences(owner, key, value) VALUES ('alice', 'zone', 'B')")
        with connect(self.path) as db:
            index_knowledge(db, FIXTURE)
            self.assertEqual(list_preferences(db, "alice")[0]["version"], 1)
            save_preference(db, "alice", "zone", "B")
            self.assertEqual(list_preferences(db, "alice")[0]["version"], 1)
            save_preference(db, "alice", "zone", "C", ttl_days=7)
            self.assertEqual(list_preferences(db, "alice")[0]["version"], 2)
            self.assertEqual(chat(db, "普通停车资格", owner="alice", session_id="parking")["preferences"], [])
            result = chat(db, "记得我的分区偏好吗", owner="alice", session_id="fresh")
            self.assertEqual(result["preferences"][0]["value"], "C")
            db.execute("UPDATE preferences SET expires_at = 0 WHERE owner = 'alice'")
            self.assertEqual(chat(db, "记得我的分区偏好吗", owner="alice", session_id="fresh")["status"],
                             "no_preferences")
            self.assertEqual(prune_preferences(db, "bob"), 0)
            self.assertEqual(prune_preferences(db, "alice"), 1)


if __name__ == "__main__":
    unittest.main()

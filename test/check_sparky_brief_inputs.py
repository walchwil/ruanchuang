"""Real SQL/API/files: classroom inputs recover remotely and preserve current reflections."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Learning_DB-master"), str(ROOT)]
from skill import sparklink_brief_generator as generator


class ClassroomInputsCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tempfile.TemporaryDirectory(prefix="classroom-inputs-", dir=ROOT / "data/test")
        os.environ["DATABASE_URL"] = "sqlite:///" + (Path(cls.files.name) / "db.sqlite").as_posix()
        from main import app
        from trusted_client import TestClient
        from database import engine, SessionLocal, UserInformation
        cls.engine = engine
        cls.context = TestClient(app)
        cls.client = cls.context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=i, email=f"input-{i}@test") for i in (1, 2)])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def setUp(self):
        from database import SessionLocal, DailyBriefRequest, DailyBrief, KnowledgeCardSnapshot
        with SessionLocal() as db:
            for model in (DailyBriefRequest, DailyBrief, KnowledgeCardSnapshot): db.query(model).delete()
            db.commit()
        self.root = Path(self.files.name) / self._testMethodName
        self.root.mkdir()
        client = self.client
        class Connection:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def get(self, url, **kwargs): return client.get("/api/v1" + url.split("/api/v1", 1)[1], **kwargs)
        self.connection = Connection()
        self.enterContext(patch.object(generator, "requests_session_for_url", return_value=self.connection))
        self.enterContext(patch.dict(os.environ, {"LEARNING_DB_DISABLE": "0"}))

    def seed(self, identity="request", owner=1, created="2026-10-01T00:00:00Z", linked=True):
        body = {"user_id": owner, "created_at": created, "posterior_insight": "summary",
            "key_concepts": "old class body", "source_handouts": "课件甲、课件乙", "origin": "PDF"}
        if linked: body["client_request_id"] = identity
        response = self.client.post("/api/v1/daily-briefs", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        if linked:
            response_card = self.client.post("/api/v1/knowledge-cards", json={"user_id": owner,
                "id": identity + "_card", "created_at": created,
                "raw_json": {"data": {"key_concepts": "latest reflection", "posterior_insight": "latest summary"}}})
            self.assertEqual(response_card.status_code, 200, response_card.text)
        return response.json()

    def load(self):
        return generator._load_all_briefs_by_date(target_date="2026-10-01", daily_briefs_dir=str(self.root), user_id=1)

    def save_local(self, suffix, body):
        (self.root / f"brief_2026-10-01_user1_{suffix}.json").write_text(json.dumps(body), encoding="utf-8")

    def test_remote_only_generator_uses_current_linked_card_and_original_sources(self):
        row = self.seed()
        self.seed("foreign", owner=2)
        received = []
        real = generator._build_prompt_payload
        def capture(**kwargs):
            result = real(**kwargs)
            received.append(result)
            return result
        with patch.object(generator, "_owned_remote_screenshots", return_value=([{"extracted": {"concept": "math"}}], ["photo:1"])), \
                patch.object(generator, "_build_prompt_payload", capture):
            result = generator.process_sparklink_brief(date_a="2026-09-30", date_b="2026-10-01", user_id=1,
                use_mock=True, force_regen=True, save_to_file=False, analysis_dir=str(self.root), daily_briefs_dir=str(self.root))
        self.assertEqual(result["inputs"]["brief_paths"], [f"daily-brief:{row['id']}"])
        self.assertEqual(received[0]["in_class_daily_briefs"][0]["key_concepts"], "latest reflection")
        self.assertEqual(result["briefing"]["source_handouts"], ["课件甲", "课件乙"])
        self.assertEqual(result["briefing"]["handout_count"], 2)

    def test_proven_local_duplicates_are_replaced_but_unconfirmed_and_owned_legacy_survive(self):
        row = self.seed()
        self.save_local("duplicate", {"user_id": 1, "_pdf_request_id": "request", "daily_brief_id": row["id"], "key_concepts": "stale file"})
        self.save_local("pending", {"user_id": 1, "_pdf_request_id": "pending", "key_concepts": "unconfirmed original"})
        self.save_local("legacy", {"user_id": 1, "key_concepts": "owned legacy"})
        self.save_local("unknown", {"key_concepts": "unknown legacy"})
        self.save_local("foreign", {"user_id": 2, "key_concepts": "foreign"})
        briefs, paths = self.load()
        self.assertCountEqual([brief["key_concepts"] for brief in briefs], ["latest reflection", "unconfirmed original", "owned legacy"])
        self.assertEqual(len(paths), 3)
        self.assertEqual(len(list(self.root.glob("*.json"))), 5)
        self.save_local("contradictory", {"user_id": 1, "_pdf_request_id": "request", "daily_brief_id": row["id"] + 100, "key_concepts": "original"})
        with self.assertRaises(ValueError): self.load()

    def test_complete_keyset_paging_and_archive_day_boundaries(self):
        from database import SessionLocal, DailyBrief
        from datetime import datetime
        with SessionLocal() as db:
            db.add_all([DailyBrief(user_id=1, created_at=datetime(2026, 10, 1, 23, 59, 59), key_concepts=f"lesson-{i}") for i in range(105)])
            db.add_all([DailyBrief(user_id=1, created_at=datetime(2026, 9, 30, 23, 59, 59), key_concepts="before"),
                DailyBrief(user_id=1, created_at=datetime(2026, 10, 2), key_concepts="after")])
            db.commit()
        briefs, paths = self.load()
        self.assertEqual(len(briefs), 105)
        self.assertEqual(len(set(paths)), 105)
        self.assertFalse(any(brief["key_concepts"] in ("before", "after") for brief in briefs))

    def test_legacy_database_indexes_are_rebuilt_once_and_date_query_uses_them(self):
        from database import engine, ensure_schema_compatibility
        from sqlalchemy import text, inspect
        with engine.begin() as conn:
            conn.execute(text("DROP INDEX idx_daily_briefs_user_created_id"))
            conn.execute(text("DROP INDEX idx_daily_brief_requests_user_brief"))
        ensure_schema_compatibility()
        ensure_schema_compatibility()
        self.assertIn("idx_daily_brief_requests_user_brief", {index["name"] for index in inspect(engine).get_indexes("daily_brief_requests")})
        with engine.connect() as conn:
            plan = conn.execute(text("EXPLAIN QUERY PLAN SELECT id FROM daily_briefs WHERE user_id=1 AND created_at >= '2026-10-01' AND created_at < '2026-10-02' AND id > 0 ORDER BY id LIMIT 100")).all()
        self.assertIn("idx_daily_briefs_user_created_id", str(plan))

    def test_outage_and_deleted_acknowledged_rows_never_use_stale_subset(self):
        row = self.seed()
        self.save_local("old", {"user_id": 1, "daily_brief_id": row["id"], "key_concepts": "old"})
        with patch.object(self.connection, "get", side_effect=OSError("offline")):
            with self.assertRaises(OSError): self.load()
        self.assertEqual(self.client.delete(f"/api/v1/daily-briefs/{row['id']}", params={"user_id": 1}).status_code, 200)
        with self.assertRaises(ValueError): self.load()
        self.assertTrue(list(self.root.glob("*.json")))
        with patch.dict(os.environ, {"LEARNING_DB_DISABLE": "1"}), patch.object(self.connection, "get", side_effect=AssertionError("disabled")):
            self.assertEqual(self.load()[0][0]["key_concepts"], "old")

    def test_missing_wrong_owner_or_invalid_linked_card_is_rejected(self):
        from database import SessionLocal, KnowledgeCardSnapshot
        self.seed()
        for raw, owner in (({"key_concepts": ""}, 1), ({"key_concepts": "foreign"}, 2)):
            with SessionLocal() as db:
                db.query(KnowledgeCardSnapshot).filter_by(id="request_card").update({"raw_json": raw, "user_id": owner})
                db.commit()
            with self.assertRaises(Exception): self.load()
        with SessionLocal() as db:
            db.query(KnowledgeCardSnapshot).delete()
            db.commit()
        self.assertEqual(self.client.get("/api/v1/daily-briefs/learning-inputs", params={"user_id": 1, "target_date": "2026-10-01"}).status_code, 503)

    def test_wrong_protocol_cursor_and_account_cannot_acknowledge_empty_or_partial_inputs(self):
        row = self.seed(linked=False)
        url = "/api/v1/daily-briefs/learning-inputs"
        valid = self.client.get(url, params={"user_id": 1, "target_date": "2026-10-01"}).json()[0]
        for bad in ({**valid, "user_id": 2}, {**valid, "version": 0}, {**valid, "daily_brief_id": 0}):
            with patch.object(self.connection, "get") as get:
                get.return_value.json.return_value = [bad]
                with self.assertRaises(ValueError): self.load()
        from fastapi.testclient import TestClient
        from main import app
        from utils import create_access_token
        token = create_access_token({"sub": "input-1@test", "user_id": 1})
        with TestClient(app, headers={"Authorization": "Bearer " + token}) as client:
            self.assertEqual(client.get(url, params={"user_id": 2, "target_date": "2026-10-01"}).status_code, 403)
            self.assertEqual(client.get(url, params={"user_id": 1, "target_date": "2026-10-01"}).status_code, 200)


if __name__ == "__main__": unittest.main()

"""Real SQL briefs/cards, bounded metadata pages and selected-body recommendation recovery."""
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "test"), str(ROOT / "Learning_DB-master"), str(ROOT)]
import check_sparky_brief_inputs as fixture
from check_recommendations import attach_recommendations
from fastapi import FastAPI
from fastapi.testclient import TestClient
from DB.auth import secure_routes
from run.services import brief_inputs
from run.services import sparky_history


class SqlRecommendationCheck(unittest.TestCase):
    setUpClass = fixture.ClassroomInputsCheck.__dict__["setUpClass"]
    tearDownClass = fixture.ClassroomInputsCheck.__dict__["tearDownClass"]
    seed = fixture.ClassroomInputsCheck.seed

    def setUp(self):
        fixture.ClassroomInputsCheck.setUp(self)
        self.enterContext(patch.object(brief_inputs, "requests_session_for_url", return_value=self.connection))
        self.enterContext(patch.object(sparky_history, "requests_session_for_url", return_value=self.connection))
        app = FastAPI()
        self.namespace = attach_recommendations(app, self.root)
        secure_routes(app, gateway=True)
        self.gateway = self.enterContext(TestClient(app))
        from utils import create_access_token
        self.headers = {"Authorization": "Bearer " + create_access_token({"sub": "input-1@test", "user_id": 1})}

    def local(self, name, **body):
        directory = self.root / "data/daily_briefs"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"brief_{name}_user1.json"
        path.write_text(json.dumps({"user_id": 1, "key_concepts": "stale local body", **body}), encoding="utf-8")
        return path

    def recommend(self, limit=1): return self.gateway.get(f"/recommend?limit={limit}", headers=self.headers)

    def test_empty_gateway_directory_recovers_current_linked_card_and_questions(self):
        row = self.seed()
        self.seed(identity="foreign", owner=2)
        from database import SessionLocal, KnowledgeCardSnapshot
        with SessionLocal() as db:
            db.query(KnowledgeCardSnapshot).filter_by(id="request_card").update({"raw_json": {
                "data": {"key_concepts": "latest class reflection", "posterior_insight": "latest insight",
                    "prompt_questions": ["原始问题\n保持边界", "second question"]}}})
            db.commit()
        result = self.recommend()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["key_concepts"], "latest class reflection")
        self.assertEqual(result.json()["prompt_questions"], ["原始问题\n保持边界", "second question"])
        self.assertFalse((self.root / "data").exists())
        self.assertEqual(self.gateway.get("/recommend?user_id=2", headers=self.headers).status_code, 403)
        self.assertEqual(self.client.get("/api/v1/daily-briefs/learning-inputs", params={"user_id": 1}).json()[0]["daily_brief_id"], row["id"])

    def test_proven_duplicates_keep_file_mtime_but_sql_body_and_unproven_same_text_is_distinct(self):
        row = self.seed()
        path = self.local("proven", daily_brief_id=row["id"], _pdf_request_id="request")
        os.utime(path, (1000, 1000))
        self.local("unproven", key_concepts="latest reflection")
        history, total, candidates = self.namespace["_build_user_history_from_daily_briefs"](user_id=1)
        self.assertEqual(total, 2)
        matched = next(item for item in candidates if item["remote"] is not None)
        self.assertEqual(matched["viewed_at"], 1000)
        result = self.recommend(2)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual([item["key_concepts"] for item in result.json()], ["latest reflection", "latest reflection"])
        self.assertIn("stale local body", path.read_text())

    def test_missing_conflicting_and_deleted_receipts_preserve_files_and_fail_retryably(self):
        row = self.seed()
        path = self.local("acknowledged", daily_brief_id=row["id"], _pdf_request_id="wrong-request")
        self.assertEqual(self.recommend().status_code, 503)
        path.write_text(json.dumps({"user_id": 1, "_pdf_request_id": "request", "key_concepts": "old"}))
        self.assertEqual(self.client.delete(f"/api/v1/daily-briefs/{row['id']}", params={"user_id": 1}).status_code, 200)
        self.assertEqual(self.recommend().status_code, 503)
        self.assertTrue(path.is_file())
        with patch.object(self.connection, "get", side_effect=OSError("offline")):
            self.assertEqual(self.recommend().status_code, 503)

    def test_metadata_pages_do_not_read_long_bodies_and_selection_reads_only_one(self):
        from database import SessionLocal, DailyBrief, DailyBriefRequest, KnowledgeCardSnapshot
        from sqlalchemy import event
        with SessionLocal() as db:
            rows = [DailyBrief(user_id=1, created_at=datetime(2026, 10, 1), key_concepts="正文" * 2000,
                prompt_question="first\nsecond") for _ in range(205)]
            db.add_all(rows)
            db.flush()
            db.add(DailyBriefRequest(user_id=1, client_request_id="long-metadata", daily_brief_id=rows[0].id, input_sha256="a" * 64))
            db.add(KnowledgeCardSnapshot(id="long-metadata_card", user_id=1, created_at=datetime(2026, 10, 1),
                raw_json={"key_concepts": "长卡片" * 50000}))
            db.commit()
        statements = []
        event.listen(self.engine, "before_cursor_execute", capture := lambda conn, cursor, sql, params, ctx, many: statements.append(sql))
        try:
            history, total, candidates = self.namespace["_build_user_history_from_daily_briefs"](user_id=1)
            self.assertEqual(total, 205)
            self.assertTrue(all("daily_briefs.key_concepts" not in sql.split("FROM")[0] and "raw_json" not in sql.split("FROM")[0] for sql in statements))
            self.assertEqual(sum("FROM daily_briefs" in sql for sql in statements), 3)
            statements.clear()
            result = self.namespace["_recommendation_payload"](candidates[0], 1)
            self.assertEqual(result["prompt_questions"], ["first", "second"])
            self.assertEqual(sum("daily_briefs.key_concepts" in sql.split("FROM")[0] for sql in statements), 1)
        finally: event.remove(self.engine, "before_cursor_execute", capture)

    def test_selected_row_deleted_or_linked_card_unavailable_cannot_return_stale_subset(self):
        row = self.seed()
        candidates = self.namespace["_build_user_history_from_daily_briefs"](user_id=1)[2]
        self.client.delete(f"/api/v1/daily-briefs/{row['id']}", params={"user_id": 1})
        self.assertRaises(ValueError, self.namespace["_recommendation_payload"], candidates[0], 1)
        self.seed(identity="unavailable")
        from database import SessionLocal, KnowledgeCardSnapshot
        with SessionLocal() as db:
            db.query(KnowledgeCardSnapshot).delete()
            db.commit()
        self.assertEqual(self.recommend().status_code, 503)

    def test_legacy_null_time_remains_unseen_and_invalid_protocol_is_not_empty_success(self):
        from database import SessionLocal, DailyBrief
        with SessionLocal() as db:
            db.add(DailyBrief(user_id=1, key_concepts="owned legacy", created_at=None))
            db.commit()
        history, total, candidates = self.namespace["_build_user_history_from_daily_briefs"](user_id=1)
        self.assertEqual(history, [])
        self.assertEqual(total, 1)
        self.assertEqual(self.recommend().json()["key_concepts"], "owned legacy")
        with patch.object(self.connection, "get") as get:
            get.return_value.json.return_value = [{"version": 1, "user_id": True, "daily_brief_id": 1}]
            self.assertEqual(self.recommend().status_code, 503)
            get.return_value.json.return_value = [{"version": 1, "user_id": 1, "daily_brief_id": 1,
                "client_request_id": None, "card_id": None, "target_date": None, "archive_created_at": None}]
            self.assertEqual(self.recommend().status_code, 503)


if __name__ == "__main__": unittest.main()

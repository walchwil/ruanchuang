"""Exact card reflections with actual SQLite/API transactions and durable server files."""
from concurrent.futures import ThreadPoolExecutor
import json
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timedelta

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Learning_DB-master"), str(ROOT)]
from run.services.card_reflections import complete_card_reflection, replay_card_reflections
from fastapi import HTTPException


class CardReflectionCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tempfile.TemporaryDirectory(prefix="card-reflections-", dir=ROOT / "data/test")
        os.environ["DATABASE_URL"] = "sqlite:///" + (Path(cls.files.name) / "cards.db").as_posix()
        from trusted_client import TestClient
        from main import app
        from database import SessionLocal, UserInformation, engine
        cls.engine = engine
        cls.context = TestClient(app)
        cls.client = cls.context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=i, email=f"reflection-{i}@test") for i in (1, 2)])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def setUp(self):
        self.root = Path(self.files.name) / self._testMethodName
        self.root.mkdir()
        self.calls = []
        client = self.client
        class Connection:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def get(self, url, **kwargs): return client.get("/api/v1" + url.split("/api/v1", 1)[1], **kwargs)
            def post(self, url, **kwargs): return client.post("/api/v1" + url.split("/api/v1", 1)[1], **kwargs)
        self.connection = Connection()
        self.enterContext(patch("run.services.card_reflections.requests_session_for_url", return_value=self.connection))

    def seed(self, identity="selected", owner=1, concepts="selected lesson"):
        identity = self._testMethodName[-22:] + identity
        source = {"data": {"key_concepts": concepts, "posterior_insight": "summary", "created_at": "2026-10-01T00:00:00Z"}, "meta": {"title": "original metadata"}}
        result = self.client.post("/api/v1/knowledge-cards", json={"id": identity, "user_id": owner,
            "created_at": "2026-10-01T00:00:00Z", "raw_json": source})
        self.assertEqual(result.status_code, 200, result.text)
        request_id = hashlib.sha256(self._testMethodName.encode()).hexdigest()[:32]
        return result.json(), {"user_id": owner, "card_id": identity, "client_request_id": request_id,
            "original_json": source, "user_reflect": "my confusion", "target_date": "2026-10-01"}

    def generate(self, original, reflection):
        self.calls.append((original, reflection))
        return {"key_concepts": original["key_concepts"] + " + understood", "posterior_insight": "reflected"}

    def run_reflection(self, payload, questions=lambda **kwargs: ["next question"]):
        return complete_card_reflection(payload, self.root, self.generate, questions)

    def test_same_day_cards_are_exactly_scoped_and_metadata_survives_without_archives(self):
        card, payload = self.seed()
        other, _ = self.seed("other", concepts="other lesson")
        result = self.run_reflection(payload)
        self.assertEqual(result["key_concepts"], "selected lesson + understood")
        self.assertEqual(result["reflection_receipt"]["card"]["raw_json"]["meta"], {"title": "original metadata"})
        self.assertEqual(self.client.get(f"/api/v1/knowledge-cards/{other['id']}", params={"user_id": 1}).json()["raw_json"], other["raw_json"])
        replay = self.run_reflection(payload)
        self.assertEqual(replay, result)
        self.assertEqual(len(self.calls), 1)
        with self.assertRaises(HTTPException): self.run_reflection({**payload, "user_reflect": "changed request"})

    def test_result_commit_lost_response_and_later_edit_never_regenerates_or_overwrites(self):
        card, payload = self.seed()
        original_post = self.connection.post
        def lost(url, **kwargs):
            result = original_post(url, **kwargs)
            self.assertEqual(result.status_code, 200, result.text)
            raise OSError("lost SQL commit response")
        with patch.object(self.connection, "post", lost):
            with self.assertRaises(OSError): self.run_reflection(payload)
        edited = {**card, "raw_json": {"key_concepts": "newer device edit"}}
        self.client.post("/api/v1/knowledge-cards", json=edited)
        result = self.run_reflection(payload)
        self.assertTrue(result["reflection_receipt"]["superseded"])
        self.assertEqual(result["key_concepts"], "newer device edit")
        self.assertEqual(len(self.calls), 1)

    def test_model_checkpoint_survives_question_failure_and_restart(self):
        _, payload = self.seed()
        with self.assertRaises(OSError):
            self.run_reflection(payload, lambda **kw: (_ for _ in ()).throw(OSError("questions unavailable")))
        result = self.run_reflection(payload)
        self.assertEqual(result["key_concepts"], "selected lesson + understood")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["review_stage"], 1)

    def test_existing_review_intervals_types_and_optional_date_are_preserved(self):
        from skill.review_schedule import advance_review
        today = datetime.now().date()
        for old, stage, days in ((0, 1, 2), ("2", 3, 7), ("invalid", 1, 2), (20, 21, 120)):
            body = {"review_stage": old, "next_review_date": "old"}
            advance_review(body)
            self.assertEqual(body["review_stage"], stage)
            self.assertEqual(body["next_review_date"], str(today + timedelta(days=days)))
        body = {}
        advance_review(body)
        self.assertEqual(body, {"review_stage": 1})

    def test_actual_gateway_keeps_receipt_and_rejects_partial_protocol(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from run.api.briefs import router
        app = FastAPI()
        app.include_router(router)
        _, payload = self.seed()
        with TestClient(app) as client, patch("run.api.briefs.project_root", str(self.root)), \
                patch("skill.daily_briefing_generator._update_briefing_via_llm", self.generate), \
                patch("skill.daily_briefing_generator.generate_prompt_questions", lambda **kwargs: ["next question"]), \
                patch("run.api.briefs.update_daily_briefing", side_effect=AssertionError("legacy fallback")):
            result = client.post("/update_daily_briefing", json=payload)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["reflection_receipt"]["card_id"], payload["card_id"])
            result = client.post("/update_daily_briefing", json={"user_id": 1, "user_reflect": "draft", "card_id": payload["card_id"]})
            self.assertEqual(result.status_code, 422, result.text)

    def test_account_mismatch_and_stale_source_cannot_generate(self):
        card, payload = self.seed()
        with self.assertRaises(HTTPException): self.run_reflection({**payload, "user_id": 2})
        with self.assertRaises(HTTPException): self.run_reflection({**payload, "original_json": {"key_concepts": "stale"}})
        self.assertEqual(self.calls, [])
        self.assertEqual(self.client.get(f"/api/v1/knowledge-cards/{card['id']}", params={"user_id": 1}).json()["raw_json"], card["raw_json"])

    def test_edit_during_model_and_deletion_keep_original_without_resurrection(self):
        card, payload = self.seed()
        def editing(original, reflection):
            self.client.post("/api/v1/knowledge-cards", json={**card, "raw_json": {"key_concepts": "concurrent edit"}})
            return self.generate(original, reflection)
        with self.assertRaises(HTTPException) as raised:
            complete_card_reflection(payload, self.root, editing, lambda **kwargs: [])
        self.assertEqual(raised.exception.status_code, 409)
        self.assertTrue(list((self.root / "data/card_reflections").glob("*/result.json")))
        from database import SessionLocal, KnowledgeCardSnapshot
        with SessionLocal() as db:
            db.query(KnowledgeCardSnapshot).filter_by(id=card["id"]).delete()
            db.commit()
        with self.assertRaises(HTTPException): self.run_reflection(payload)
        self.assertEqual(self.client.get(f"/api/v1/knowledge-cards/{card['id']}", params={"user_id": 1}).status_code, 404)

    def test_parallel_retries_generate_once_and_failed_accepted_jobs_recover(self):
        _, payload = self.seed()
        with patch("run.services.card_reflections.requests_session_for_url", side_effect=OSError("offline")):
            with self.assertRaises(OSError): self.run_reflection(payload)
        self.assertTrue(list((self.root / "data/card_reflections").glob("*/request.json")))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.run_reflection(payload), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(len(self.calls), 1)
        replay_card_reflections(self.root, self.generate, lambda **kwargs: [])
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__": unittest.main()

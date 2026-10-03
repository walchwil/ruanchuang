"""Reviewed historical imports against the actual Learning API, without model calls."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Learning_DB-master"), str(ROOT)]
from DB.object_archive import file_digest
from run.services.legacy_archives import import_reviewed_archive


class ReviewedArchivesCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tempfile.TemporaryDirectory(prefix="reviewed-archives-", dir=ROOT / "data/test")
        os.environ["DATABASE_URL"] = "sqlite:///" + (Path(cls.files.name) / "history.db").as_posix()
        from trusted_client import TestClient
        from main import app
        from database import SessionLocal, UserInformation, engine
        cls.engine = engine
        cls.context = TestClient(app)
        cls.client = cls.context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=i, email=f"original-{i}@test") for i in (1, 2)])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def setUp(self):
        self.root = Path(self.files.name) / self._testMethodName
        self.root.mkdir()
        client = self.client
        class Connection:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def get(self, url, **kwargs): return client.get("/api/v1" + url.split("/api/v1", 1)[1], **kwargs)
            def post(self, url, **kwargs): return client.post("/api/v1" + url.split("/api/v1", 1)[1], **kwargs)
        stack = self.enterContext(ExitStack())
        for module in ("legacy_archives", "photo_history", "elite_history"):
            stack.enter_context(patch(f"run.services.{module}.requests_session_for_url", return_value=Connection()))
        import run.services.elite_presentation as media
        stack.enter_context(patch.object(media, "project_root", str(self.root)))
        stack.enter_context(patch.object(media, "ELITE_IDEAS_IMAGE_DIR", str(self.root / "data/elite_ideas/images")))

    def source(self, relative, body):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(body), encoding="utf-8")
        return {"sha256": file_digest(path), "user_id": 1, "account_email": "original-1@test"}

    def test_reject_missing_changed_contradictory_and_recycled_account_proof(self):
        relative = "data/processed_notes/unknown_card.json"
        proof = self.source(relative, {"user_id": 1, "title": "old"})
        for invalid in ({}, {**proof, "sha256": "changed"}, {**proof, "user_id": 2},
            {**proof, "account_email": "new-owner@test"}):
            with self.assertRaises(ValueError): import_reviewed_archive(self.root, relative, invalid)
        self.assertEqual(list((self.root / "data/legacy_receipts").glob("*.json")), [])
        self.assertTrue((self.root / relative).is_file())

    def test_cards_are_idempotent_and_same_source_cannot_be_reassigned(self):
        relative = "data/processed_notes/unknown_card.json"
        proof = self.source(relative, {"title": "original content"})
        self.assertTrue(import_reviewed_archive(self.root, relative, proof))
        self.assertTrue(import_reviewed_archive(self.root, relative, proof))
        with self.assertRaises(ValueError):
            import_reviewed_archive(self.root, relative, {**proof, "user_id": 2, "account_email": "original-2@test"})
        cards = self.client.get("/api/v1/knowledge-cards", params={"user_id": 1}).json()
        self.assertEqual(len(cards), 1)
        detail = self.client.get(f"/api/v1/knowledge-cards/{cards[0]['id']}", params={"user_id": 1}).json()
        self.assertEqual(detail["raw_json"], {"title": "original content"})

    def test_existing_brief_edits_are_preserved_and_deleted_ids_not_resurrected(self):
        body = {"user_id": 1, "key_concepts": "user edit"}
        result = self.client.post("/api/v1/daily-briefs", json=body)
        self.assertEqual(result.status_code, 200, result.text)
        identity = result.json()["id"]
        relative = "data/daily_briefs/existing.json"
        proof = self.source(relative, {"daily_brief_id": identity, "key_concepts": "stale original"})
        self.assertTrue(import_reviewed_archive(self.root, relative, proof))
        self.assertEqual(self.client.get(f"/api/v1/daily-briefs/{identity}").json()["key_concepts"], "user edit")
        self.client.delete(f"/api/v1/daily-briefs/{identity}")
        relative = "data/daily_briefs/deleted.json"
        proof = self.source(relative, {"daily_brief_id": identity, "key_concepts": "stale original"})
        with self.assertRaises(Exception): import_reviewed_archive(self.root, relative, proof)
        self.assertEqual(self.client.get(f"/api/v1/daily-briefs/{identity}").status_code, 404)

    def test_unpersisted_brief_and_photo_preserve_content_and_original(self):
        from skill.briefing_storage import build_daily_brief_create_payload
        mapped = build_daily_brief_create_payload({"posterior_insight": " " + "x" * 110 + " "})
        self.assertEqual(mapped["posterior_insight"], "x" * 99 + "…")
        relative = "data/daily_briefs/unpersisted.json"
        proof = self.source(relative, {"key_concepts": "completed legacy answer", "created_at": "2026-09-01T00:00:00Z"})
        self.assertTrue(import_reviewed_archive(self.root, relative, proof))
        self.assertTrue(import_reviewed_archive(self.root, relative, proof))
        original = self.root / "data/data_screenshot/original.png"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"\x89PNG\r\n\x1a\noriginal-photo")
        relative = "data/data_screenshot/analysis/old.json"
        proof = self.source(relative, {"image_path": str(original), "analyzer_result": {"knowledge": "already analyzed"}})
        self.assertTrue(import_reviewed_archive(self.root, relative, proof))
        photos = self.client.get("/api/v1/photos", params={"user_id": 1}).json()
        self.assertEqual(len(photos), 1)
        self.assertEqual(self.client.get(f"/api/v1/photos/{photos[0]['id']}/analysis", params={"user_id": 1}).json()["analysis"], {"knowledge": "already analyzed"})
        self.assertEqual(self.client.get(f"/api/v1/photos/{photos[0]['id']}/image", params={"user_id": 1}).content, original.read_bytes())

    def test_elite_preserves_media_and_never_uses_generation(self):
        image = self.root / "data/elite_ideas/images/old.png"
        image.parent.mkdir(parents=True)
        image.write_bytes(b"\x89PNG\r\n\x1a\nlegacy-elite-image")
        relative = "data/elite_ideas/old_elite_ideas_db.json"
        proof = self.source(relative, {"elite_idea_cards": [{"card_index": 0, "meta_idea_name": "old wisdom"}],
            "elite_idea_cases": [{"card_index": 0, "case_title": "old case", "image_path": str(image)}]})
        self.assertTrue(import_reviewed_archive(self.root, relative, proof))
        self.assertTrue(import_reviewed_archive(self.root, relative, proof))
        ideas = self.client.get("/api/v1/elite-ideas", params={"user_id": 1}).json()
        self.assertEqual(len(ideas), 1)
        self.assertEqual(ideas[0]["title"], "old wisdom")
        detail = self.client.get(f"/api/v1/elite-ideas/{ideas[0]['id']}", params={"user_id": 1}).json()
        self.assertEqual(self.client.get(detail["instances"][0]["image_url"]).content, image.read_bytes())


if __name__ == "__main__": unittest.main()

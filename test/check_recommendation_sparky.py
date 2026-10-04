"""Actual owned SparkyLink SQL recommendations and explicit presentation receipts."""
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "test"), str(ROOT / "Learning_DB-master"), str(ROOT)]
import check_recommendation_sql as sql_fixture
from run.services import sparky_history


class SparkyRecommendationCheck(unittest.TestCase):
    setUpClass = sql_fixture.SqlRecommendationCheck.__dict__["setUpClass"]
    tearDownClass = sql_fixture.SqlRecommendationCheck.__dict__["tearDownClass"]
    local = sql_fixture.SqlRecommendationCheck.local
    recommend = sql_fixture.SqlRecommendationCheck.recommend

    def setUp(self):
        sql_fixture.SqlRecommendationCheck.setUp(self)
        from database import SessionLocal, SparkyLinkSnapshot
        with SessionLocal() as db:
            db.query(SparkyLinkSnapshot).delete()
            db.commit()
        self.connection.post = lambda url, **kwargs: self.client.post("/api/v1" + url.split("/api/v1", 1)[1], **kwargs)
        self.enterContext(patch.object(sparky_history, "requests_session_for_url", return_value=self.connection))

    def seed_link(self, identity="link", owner=1):
        response = self.client.post("/api/v1/sparky-links", json={"id": identity, "user_id": owner,
            "date_a": "2026-09-30", "date_b": "2026-10-01", "created_at": "2026-10-01T00:00:00Z",
            "insight": "link insight", "concepts": "link body"})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def generate_link(self, identity="generated"):
        request = {"user_id": 1, "client_request_id": identity, "date_a": "2026-09-30",
            "date_b": "2026-10-01", "save_to_file": True, "force_regen": True, "mock": True}
        def generator(**kwargs):
            body = {"user_id": 1, "posterior_insight": "link insight", "key_concepts": "link body"}
            directory = self.root / "data/daily_briefs"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / "sparklink_brief_2026-09-30_2026-10-01_user1.json"
            path.write_text(json.dumps(body), encoding="utf-8")
            os.utime(path, (1000, 1000))
            return {"briefing": body, "archived_at": str(path)}
        payload, archive = sparky_history.generate_owned_link(request, self.root, generator)
        self.assertTrue(sparky_history.persist_link_archive(archive))
        return payload, archive, self.root / "data/daily_briefs/sparklink_brief_2026-09-30_2026-10-01_user1.json"

    def test_sql_only_recommendation_preserves_shape_and_account_scope(self):
        self.seed_link()
        self.seed_link("foreign", 2)
        response = self.recommend()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["key_concepts"], "link body")
        self.assertEqual(response.json()["posterior_insight"], "link insight")
        self.assertEqual(response.json()["prompt_questions"], [])
        self.assertNotIn("updated_at", response.json())
        self.assertFalse((self.root / "data").exists())
        self.assertEqual(self.gateway.get("/recommend?user_id=2", headers=self.headers).status_code, 403)

    def test_generated_receipt_merges_only_its_original_and_survives_retry(self):
        payload, archive, path = self.generate_link()
        self.seed_link("independent")
        self.local("unproven", key_concepts="link body")
        history, total, candidates = self.namespace["_build_user_history_from_daily_briefs"](user_id=1)
        self.assertEqual(total, 3)
        matched = next(item for item in candidates if item["path"] == str(path))
        self.assertEqual(matched["viewed_at"], 1000)
        self.assertEqual(sparky_history.link_presentation_receipt(path, 1), payload["id"])
        Path(str(path) + ".recommendation").unlink()
        request = json.loads(Path(archive).read_text())["request"]
        sparky_history.generate_owned_link(request, self.root, lambda **kwargs: self.fail("retry regenerated"))
        self.assertEqual(sparky_history.link_presentation_receipt(path, 1), payload["id"])
        result = self.recommend(3)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(len(result.json()), 3)
        self.assertTrue(path.is_file())

    def test_metadata_keyset_pages_exclude_long_bodies_and_selection_reads_one(self):
        from database import SessionLocal, SparkyLinkSnapshot
        from sqlalchemy import event
        with SessionLocal() as db:
            db.add_all([SparkyLinkSnapshot(id=f"link-{i:04d}", user_id=1, date_a=datetime(2026, 9, 30).date(),
                date_b=datetime(2026, 10, 1).date(), created_at=datetime(2026, 10, 1),
                insight="长摘要" * 10000, concepts="长正文" * 10000) for i in range(205)])
            db.commit()
        statements = []
        capture = lambda conn, cursor, sql, params, ctx, many: statements.append(sql)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            _, total, candidates = self.namespace["_build_user_history_from_daily_briefs"](user_id=1)
            self.assertEqual(total, 205)
            selected = [sql for sql in statements if "FROM sparky_link_snapshots" in sql]
            self.assertEqual(len(selected), 3)
            self.assertTrue(all(".concepts" not in sql.split("FROM")[0] and ".insight" not in sql.split("FROM")[0] for sql in selected))
            statements.clear()
            body = self.namespace["_recommendation_payload"](candidates[0], 1)
            self.assertEqual(body["key_concepts"], "长正文" * 10000)
            self.assertEqual(sum("FROM sparky_link_snapshots" in sql for sql in statements), 1)
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)

    def test_deleted_selection_and_unavailable_or_invalid_metadata_fail_retryably(self):
        row = self.seed_link()
        candidates = self.namespace["_build_user_history_from_daily_briefs"](user_id=1)[2]
        from database import SessionLocal, SparkyLinkSnapshot
        with SessionLocal() as db:
            db.query(SparkyLinkSnapshot).delete()
            db.commit()
        self.assertRaises(Exception, self.namespace["_recommendation_payload"], candidates[0], 1)
        real = self.connection.get
        def failure(url, **kwargs):
            if "/sparky-links" in url: raise OSError("link history unavailable")
            return real(url, **kwargs)
        with patch.object(self.connection, "get", side_effect=failure):
            self.assertEqual(self.recommend().status_code, 503)
        for bad in ({**row, "user_id": True}, {**row, "id": "../escape"}, {**row, "created_at": None}):
            with patch.object(self.connection, "get") as get:
                get.return_value.json.side_effect = [[], [bad]]
                self.assertEqual(self.recommend().status_code, 503)
        metadata = [{key: value for key, value in {**row, "id": f"link-{i:03d}"}.items()
            if key not in ("insight", "concepts")} for i in reversed(range(100))]
        with patch.object(self.connection, "get") as get:
            get.return_value.json.side_effect = [[], metadata, metadata]
            self.assertEqual(self.recommend().status_code, 503)
        _, _, path = self.generate_link()
        with SessionLocal() as db:
            db.query(SparkyLinkSnapshot).delete()
            db.commit()
        self.assertEqual(self.recommend().status_code, 503)
        self.assertTrue(path.is_file())

    def test_changed_presentation_does_not_bind_by_text_or_dates_and_bad_receipt_is_retained(self):
        _, _, path = self.generate_link()
        receipt = Path(str(path) + ".recommendation")
        original = receipt.read_bytes()
        path.write_text(json.dumps({"user_id": 1, "key_concepts": "changed original"}))
        self.assertIsNone(sparky_history.link_presentation_receipt(path, 1))
        self.assertEqual(self.namespace["_build_user_history_from_daily_briefs"](user_id=1)[1], 2)
        self.assertEqual(receipt.read_bytes(), original)
        receipt.write_text("{broken")
        self.assertEqual(self.recommend().status_code, 503)
        self.assertTrue(path.is_file())
        self.assertTrue(receipt.is_file())

    def test_receipt_write_failure_keeps_accepted_result_and_retry_does_not_regenerate(self):
        atomic = sparky_history._atomic_write_json
        def failed_receipt(path, body):
            if str(path).endswith(".recommendation"): raise OSError("receipt disk failure")
            return atomic(path, body)
        with patch.object(sparky_history, "_atomic_write_json", side_effect=failed_receipt):
            with self.assertRaises(OSError): self.generate_link()
        archive = self.root / "data/sparky_history/user1_generated.json"
        self.assertTrue(archive.is_file())
        request = json.loads(archive.read_text())["request"]
        payload, _ = sparky_history.generate_owned_link(request, self.root, lambda **kwargs: self.fail("retry regenerated"))
        self.assertTrue(sparky_history.persist_link_archive(archive))
        self.assertEqual(self.recommend().json()["key_concepts"], payload["concepts"])
        with patch.object(Path, "read_bytes", side_effect=OSError("optional copy unavailable")):
            # This failure occurs before a presentation binding can be proved.
            second, accepted, _ = self.generate_link("copy-unavailable")
        self.assertEqual(json.loads(Path(accepted).read_text())["payload"], second)
        self.assertNotIn("presentation", json.loads(Path(accepted).read_text()))


if __name__ == "__main__": unittest.main()

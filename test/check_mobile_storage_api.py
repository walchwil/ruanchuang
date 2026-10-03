"""Run with the project venv: python test/check_mobile_storage_api.py.

Uses only a temporary SQLite database under D:/oppo_edu_app/data/test;
never connects to the configured development or production database.
"""

import os
from pathlib import Path
import sys
import tempfile
import unittest


class MobileStorageApiCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        project_root = Path(__file__).resolve().parents[1]
        test_root = project_root / "data" / "test"
        test_root.mkdir(parents=True, exist_ok=True)
        cls.directory = tempfile.TemporaryDirectory(prefix="mobile-storage-", dir=test_root)
        os.environ["DATABASE_URL"] = "sqlite:///" + (Path(cls.directory.name) / "check.db").as_posix()
        sys.path.insert(0, str(project_root))
        sys.path.insert(0, str(project_root / "Learning_DB-master"))
        from fastapi.testclient import TestClient
        from main import app
        from database import engine, SessionLocal, UserInformation

        cls.engine = engine
        cls.client_context = TestClient(app)
        cls.client = cls.client_context.__enter__()
        with SessionLocal() as db:
            db.add_all([
                UserInformation(id=1, email="one@example.com", name="one"),
                UserInformation(id=2, email="two@example.com", name="two"),
            ])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.directory.cleanup()

    def test_source_document_receipts_long_metadata_edits_races_and_deletion(self):
        from database import SessionLocal, SourceDocument, SourceDocumentRequest, ensure_schema_compatibility
        from sqlalchemy.orm import Session
        from sqlalchemy.schema import CreateTable
        from sqlalchemy.dialects import mysql
        from unittest.mock import patch
        payload = {"user_id": 1, "client_request_id": "source-idempotent", "file_name": "课堂中的专业资料😀" * 30 + ".pdf",
            "file_path": "content://provider/document/" + "学习资料/😀" * 1200,
            "upload_date": "2026-09-01", "processed_status": "Pending"}
        first = self.client.post("/api/v1/source-documents", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["file_path"], payload["file_path"])
        self.assertEqual(first.json()["request_version"], 1)
        identity = first.json()["id"]
        self.assertEqual(self.client.post("/api/v1/source-documents", json=payload).json(), first.json())
        self.assertEqual(self.client.put(f"/api/v1/source-documents/{identity}", params={"user_id": 2}, json={"processed_status": "Done"}).status_code, 404)
        edited = self.client.put(f"/api/v1/source-documents/{identity}", params={"user_id": 1},
            json={"processed_status": "Done", "file_name": "later name", "file_path": "later path"})
        self.assertEqual(edited.status_code, 200, edited.text)
        replay = self.client.post("/api/v1/source-documents", json={**payload, "upload_date": "2026-10-03"})
        self.assertEqual(replay.json(), edited.json())
        self.assertEqual(self.client.post("/api/v1/source-documents", json={**payload, "file_name": "different input"}).status_code, 409)
        self.assertEqual(self.client.post("/api/v1/source-documents", json={**payload, "user_id": None}).status_code, 422)
        self.assertEqual(self.client.post("/api/v1/source-documents", json={**payload, "user_id": 99}).status_code, 404)
        other = self.client.post("/api/v1/source-documents", json={**payload, "user_id": 2})
        self.assertEqual(other.status_code, 200, other.text)
        self.assertNotEqual(other.json()["id"], identity)
        self.assertEqual(self.client.get(f"/api/v1/source-documents/{identity}", params={"user_id": 2}).status_code, 404)
        self.assertTrue(all(row["user_id"] == 2 for row in self.client.get("/api/v1/source-documents", params={"user_id": 2}).json()))
        original_get = Session.get
        missed = False
        def stale_get(session, entity, key, *args, **kwargs):
            nonlocal missed
            if entity is SourceDocumentRequest and not missed:
                missed = True
                return None
            return original_get(session, entity, key, *args, **kwargs)
        from routers import SourceDocumentCreate, create_source_document
        with SessionLocal() as db, patch.object(Session, "get", stale_get):
            self.assertEqual(create_source_document(SourceDocumentCreate(**payload), db).id, identity)
        with SessionLocal() as db:
            self.assertEqual(db.query(SourceDocumentRequest).filter_by(user_id=1, client_request_id=payload["client_request_id"]).count(), 1)
            self.assertEqual(db.query(SourceDocument).filter_by(id=identity).count(), 1)
        ensure_schema_compatibility()
        ensure_schema_compatibility()
        self.assertIn("LONGTEXT", str(CreateTable(SourceDocument.__table__).compile(dialect=mysql.dialect())))
        self.assertIn("utf8mb4_bin", str(CreateTable(SourceDocumentRequest.__table__).compile(dialect=mysql.dialect())))
        self.assertEqual(self.client.delete(f"/api/v1/source-documents/{identity}", params={"user_id": 2}).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/v1/source-documents/{identity}", params={"user_id": 1}).status_code, 200)
        self.assertEqual(self.client.post("/api/v1/source-documents", json=payload).status_code, 410)
        legacy = self.client.post("/api/v1/source-documents", json={"file_name": "unknown", "file_path": "old uri", "upload_date": "2026-09-01", "processed_status": "Pending"})
        self.assertEqual(legacy.status_code, 200, legacy.text)
        self.assertIsNone(legacy.json()["user_id"])
        self.assertEqual(self.client.get(f"/api/v1/source-documents/{legacy.json()['id']}", params={"user_id": 1}).status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/source-documents/{legacy.json()['id']}").status_code, 200)

    def test_daily_brief_receipt_preserves_edits_conflicts_races_and_deletion(self):
        from database import SessionLocal, DailyBrief, DailyBriefRequest
        from routers import DailyBriefCreate, create_daily_brief
        from sqlalchemy.orm import Session
        from unittest.mock import patch
        payload = {"user_id": 1, "client_request_id": "brief-idempotent", "posterior_insight": "generated",
            "key_concepts": "original", "created_at": "2026-09-01T08:00:00Z", "origin": "PDF"}
        first = self.client.post("/api/v1/daily-briefs", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["request_version"], 1)
        identity = first.json()["id"]
        edited = self.client.put(f"/api/v1/daily-briefs/{identity}", params={"user_id": 1},
            json={"User_reflect": "later reflection", "review_stage": 2})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(self.client.post("/api/v1/daily-briefs", json=payload).json(), edited.json())
        self.assertEqual(self.client.post("/api/v1/daily-briefs", json={**payload, "key_concepts": "changed"}).status_code, 409)
        self.assertEqual(self.client.post("/api/v1/daily-briefs", json={**payload, "user_id": None}).status_code, 422)
        self.assertEqual(self.client.post("/api/v1/daily-briefs", json={**payload, "user_id": 99}).status_code, 404)
        other = self.client.post("/api/v1/daily-briefs", json={**payload, "user_id": 2})
        self.assertEqual(other.status_code, 200, other.text)
        self.assertNotEqual(other.json()["id"], identity)
        self.assertEqual(self.client.get(f"/api/v1/daily-briefs/{identity}", params={"user_id": 2}).status_code, 404)
        self.assertEqual(self.client.put(f"/api/v1/daily-briefs/{identity}", params={"user_id": 1}, json={"user_id": 2}).status_code, 409)
        original_get = Session.get
        missed = False
        def stale_get(session, entity, key, *args, **kwargs):
            nonlocal missed
            if entity is DailyBriefRequest and not missed:
                missed = True
                return None
            return original_get(session, entity, key, *args, **kwargs)
        with SessionLocal() as db, patch.object(Session, "get", stale_get):
            self.assertEqual(create_daily_brief(DailyBriefCreate(**payload), db).id, identity)
        with SessionLocal() as db:
            self.assertEqual(db.query(DailyBriefRequest).filter_by(user_id=1, client_request_id=payload["client_request_id"]).count(), 1)
            self.assertEqual(db.query(DailyBrief).filter_by(user_id=1, posterior_insight="generated").count(), 1)
        self.assertEqual(self.client.delete(f"/api/v1/daily-briefs/{identity}", params={"user_id": 2}).status_code, 404)
        self.assertEqual(self.client.delete(f"/api/v1/daily-briefs/{identity}", params={"user_id": 1}).status_code, 200)
        self.assertEqual(self.client.post("/api/v1/daily-briefs", json=payload).status_code, 410)

    def test_card_creation_receipt_returns_current_body_and_concurrent_winner(self):
        from database import SessionLocal, KnowledgeCardSnapshot
        from knowledge_card_api import CardPayload, create_card_once
        from sqlalchemy.orm import Session
        from unittest.mock import patch
        payload = {"id": "creation-receipt_card", "user_id": 1, "created_at": "2026-09-01T08:00:00Z",
            "raw_json": {"key_concepts": "original"}, "pdf_display_name": "original.pdf"}
        def cleanup():
            with SessionLocal() as db:
                db.query(KnowledgeCardSnapshot).filter_by(id=payload["id"]).delete()
                db.commit()
        self.addCleanup(cleanup)
        first = self.client.post("/api/v1/knowledge-cards/create", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["request_version"], 1)
        revised = {**payload, "created_at": "2026-10-03T09:00:00Z", "raw_json": {"User_reflect": "later reflection"}}
        edited = self.client.post("/api/v1/knowledge-cards", json=revised)
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()["created_at"], first.json()["created_at"])
        replay = self.client.post("/api/v1/knowledge-cards/create", json=payload)
        self.assertEqual(replay.json()["raw_json"], revised["raw_json"])
        self.assertEqual(replay.json()["server_revision"], edited.json()["server_revision"])
        self.assertEqual(self.client.post("/api/v1/knowledge-cards/create", json={**payload, "user_id": 2}).status_code, 409)
        self.assertEqual(self.client.post("/api/v1/knowledge-cards/create", json={**payload, "user_id": 99}).status_code, 404)
        original_get = Session.get
        missed = False
        def stale_get(session, entity, key, *args, **kwargs):
            nonlocal missed
            if entity is KnowledgeCardSnapshot and not missed:
                missed = True
                return None
            return original_get(session, entity, key, *args, **kwargs)
        with SessionLocal() as db, patch.object(Session, "get", stale_get):
            self.assertEqual(create_card_once(CardPayload(**payload), db).raw_json, revised["raw_json"])
        with SessionLocal() as db:
            self.assertEqual(db.query(KnowledgeCardSnapshot).filter_by(id=payload["id"]).count(), 1)

    def test_late_tree_source_link_preserves_edits_known_links_and_account_scope(self):
        import hashlib
        work_id = "late-source-work"
        key = hashlib.sha256(work_id.encode()).hexdigest()
        generated = {"title": "generated", "content": "old", "children": []}
        body = {"user_id": 1, "client_request_id": key, "map_json": generated, "created_at": "2026-09-01T08:00:00Z"}
        initial = self.client.post("/api/v1/knowledge-maps", json=body)
        self.assertEqual(initial.status_code, 200, initial.text)
        identity = initial.json()["id"]
        revised = {"title": "user edited", "content": "keep this", "children": []}
        edited = self.client.put(f"/api/v1/knowledge-maps/{identity}", json={"map_json": revised})
        self.assertEqual(edited.status_code, 200, edited.text)
        source_body = {"user_id": 1, "client_request_id": work_id, "file_name": "真实课堂讲义😀.pdf", "file_path": "content://original", "upload_date": "2026-09-01", "processed_status": "Pending"}
        source = self.client.post("/api/v1/source-documents", json=source_body).json()["id"]
        other = self.client.post("/api/v1/source-documents", json={**source_body, "user_id": 2}).json()["id"]
        rejected = self.client.post("/api/v1/knowledge-maps", json={**body, "source_doc_id": other})
        self.assertEqual(rejected.status_code, 404, rejected.text)
        linked = self.client.post("/api/v1/knowledge-maps", json={**body, "source_doc_id": source})
        self.assertEqual(linked.status_code, 200, linked.text)
        self.assertEqual(linked.json()["id"], identity)
        self.assertEqual(linked.json()["map_json"], revised)
        self.assertEqual(linked.json()["source_doc_id"], source)
        self.assertEqual(linked.json()["created_at"], initial.json()["created_at"])
        self.assertEqual(linked.json()["server_revision"], edited.json()["server_revision"])
        self.assertEqual(linked.json()["request_version"], 1)
        second = self.client.post("/api/v1/source-documents", json={**source_body, "client_request_id": "second-known-link"}).json()["id"]
        self.assertEqual(self.client.post("/api/v1/knowledge-maps", json={**body, "source_doc_id": second}).json()["source_doc_id"], source)
        self.assertEqual(self.client.post("/api/v1/knowledge-maps", json={**body, "client_request_id": "new-wrong-source", "source_doc_id": other}).status_code, 404)
        summaries = self.client.get("/api/v1/knowledge-maps/summary", params={"user_id": 1}).json()
        summary = next(row for row in summaries if row["id"] == identity)
        self.assertEqual(summary["file_name"], source_body["file_name"])
        self.assertEqual(summary["title"], revised["title"])

    def test_exact_card_identity_and_summary_pagination(self):
        for index in range(3):
            payload = {
                "id": f"card-{index}", "user_id": 1,
                "created_at": "2026-10-02T09:00:00Z",
                "raw_json": {"key_concepts": f"lesson-{index}", "user_reflect": "reflection"},
            }
            for _ in range(2):  # retries must not append duplicate cards
                response = self.client.post("/api/v1/knowledge-cards", json=payload)
                self.assertEqual(response.status_code, 200, response.text)
        response = self.client.get("/api/v1/knowledge-cards", params={"user_id": 1, "limit": 2})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()), 2)
        self.assertNotIn("raw_json", response.json()[0])
        second = self.client.get("/api/v1/knowledge-cards", params={"user_id": 1, "skip": 2, "limit": 2})
        self.assertEqual(len(second.json()), 1)
        for index in range(3):
            detail = self.client.get(f"/api/v1/knowledge-cards/card-{index}", params={"user_id": 1})
            self.assertEqual(detail.json()["raw_json"]["key_concepts"], f"lesson-{index}")
        self.assertEqual(self.client.get("/api/v1/knowledge-cards/card-0", params={"user_id": 2}).status_code, 404)
        payload["user_id"] = 2
        self.assertEqual(self.client.post("/api/v1/knowledge-cards", json=payload).status_code, 409)

    def test_sparky_history_retry_cursor_isolation_and_large_body(self):
        from datetime import datetime
        from sqlalchemy import event
        from database import engine, SessionLocal, SparkyLinkSnapshot
        payload = {"id": "sparky-receipt", "user_id": 1, "date_a": "2026-09-01", "date_b": "2026-09-02",
            "created_at": "2026-09-03T23:30:00+08:00", "insight": "saved", "concepts": "概念" * 40_000}
        first = self.client.post("/api/v1/sparky-links", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["created_at"], "2026-09-03T15:30:00")
        # A delivery retry with a later device timestamp does not change creation order or duplicate the result.
        retry = self.client.post("/api/v1/sparky-links", json={**payload, "created_at": "2026-10-03T00:00:00Z"})
        self.assertEqual(retry.json()["created_at"], first.json()["created_at"])
        self.assertEqual(self.client.post("/api/v1/sparky-links", json={**payload, "user_id": 2}).status_code, 409)
        self.assertEqual(self.client.post("/api/v1/sparky-links", json={**payload, "insight": "overwrite"}).status_code, 409)
        self.assertEqual(self.client.get("/api/v1/sparky-links/sparky-receipt", params={"user_id": 2}).status_code, 404)
        self.assertEqual(self.client.get("/api/v1/sparky-links/sparky-receipt", params={"user_id": 1}).json()["concepts"], payload["concepts"])
        self.assertEqual(self.client.post("/api/v1/sparky-links", json={**payload, "id": "../outside"}).status_code, 422)
        self.assertEqual(self.client.post("/api/v1/sparky-links", json={**payload, "id": "empty", "insight": "", "concepts": ""}).status_code, 422)
        with SessionLocal() as db:
            db.add_all([SparkyLinkSnapshot(id=f"sparky-page-{i:03}", user_id=2, date_a=datetime(2026, 9, 1).date(),
                date_b=datetime(2026, 9, 2).date(), created_at=datetime(2026, 9, 3), insight="summary", concepts="body") for i in range(205)])
            db.commit()
        statements = []
        def capture(connection, cursor, statement, parameters, context, executemany):
            if "FROM sparky_link_snapshots" in statement:
                statements.append(statement)
        event.listen(engine, "before_cursor_execute", capture)
        try:
            rows = []
            params = {"user_id": 2, "limit": 100, "date_a": "2026-09-01", "date_b": "2026-09-02"}
            while True:
                response = self.client.get("/api/v1/sparky-links", params=params)
                self.assertEqual(response.status_code, 200, response.text)
                page = response.json()
                rows.extend(page)
                if len(page) < 100: break
                params.update(before_created_at=page[-1]["created_at"], before_id=page[-1]["id"])
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        self.assertEqual([r["id"] for r in rows], [f"sparky-page-{i:03}" for i in reversed(range(205))])
        self.assertTrue(all("sparky_link_snapshots.insight" not in sql.split("FROM")[0] and
            "sparky_link_snapshots.concepts" not in sql.split("FROM")[0] for sql in statements))
        self.assertEqual(self.client.get("/api/v1/sparky-links", params={"user_id": 2, "before_id": "sparky-page-100"}).status_code, 422)
        self.assertEqual(self.client.get("/api/v1/sparky-links", params={"user_id": 2, "date_a": "2026-09-02"}).json(), [])
        # Exercise the actual duplicate-commit rollback path with a stale initial lookup.
        from sqlalchemy.orm import Session
        from sparky_link_api import LinkPayload, save_link
        from unittest.mock import patch
        original_get = Session.get
        missed = False
        def stale_get(session, entity, identity, *args, **kwargs):
            nonlocal missed
            if entity is SparkyLinkSnapshot and not missed:
                missed = True
                return None
            return original_get(session, entity, identity, *args, **kwargs)
        with SessionLocal() as db, patch.object(Session, "get", stale_get):
            self.assertEqual(save_link(LinkPayload(**payload), db).id, payload["id"])
        with SessionLocal() as db:
            self.assertEqual(db.query(SparkyLinkSnapshot).filter_by(id=payload["id"]).count(), 1)

    def test_card_cursor_calendar_revision_and_additive_upgrade(self):
        from datetime import datetime
        from sqlalchemy import event, inspect, text
        from database import engine, SessionLocal, KnowledgeCardSnapshot, ensure_schema_compatibility
        with SessionLocal() as db:
            db.add_all([KnowledgeCardSnapshot(id=f"paged-card-{i:03}", user_id=2,
                created_at=datetime(2026, 9, 1, 15, 30), raw_json={"lesson": i}, server_revision="initial") for i in range(205)])
            db.commit()
        statements = []
        def capture(connection, cursor, statement, parameters, context, executemany):
            if "FROM knowledge_card_snapshots" in statement:
                statements.append(statement)
        try:
            params = {"user_id": 2, "limit": 100, "order": "asc", "start_at": "2026-09-01T00:00:00Z", "end_at": "2026-09-02T00:00:00Z"}
            event.listen(engine, "before_cursor_execute", capture)
            try:
                rows = []
                while True:
                    response = self.client.get("/api/v1/knowledge-cards", params=params)
                    self.assertEqual(response.status_code, 200, response.text)
                    page = response.json()
                    rows.extend(page)
                    if len(page) < 100: break
                    params.update(cursor_created_at=page[-1]["created_at"], cursor_id=page[-1]["id"])
                dates = self.client.get("/api/v1/knowledge-cards/calendar/dates", params={"user_id": 2, "start_date": "2026-09-01", "end_date": "2026-10-01"})
                self.assertEqual(dates.json(), ["2026-09-01"])
            finally:
                event.remove(engine, "before_cursor_execute", capture)
            self.assertEqual([r["id"] for r in rows], [f"paged-card-{i:03}" for i in range(205)])
            self.assertTrue(statements)
            self.assertTrue(all("knowledge_card_snapshots.raw_json" not in sql.split("FROM")[0] for sql in statements))
            self.assertEqual(self.client.get("/api/v1/knowledge-cards", params={**params, "cursor_created_at": None}).status_code, 422)
            self.assertEqual(self.client.get("/api/v1/knowledge-cards", params={**params, "skip": 1}).status_code, 422)
            self.assertEqual(self.client.get("/api/v1/knowledge-cards/calendar/dates", params={"user_id": 1, "start_date": "2026-09-01", "end_date": "2026-10-01"}).json(), [])
            self.assertEqual(self.client.get("/api/v1/knowledge-cards/calendar/dates", params={"user_id": 2, "start_date": "2025-09-01", "end_date": "2026-10-01"}).status_code, 422)
            payload = {"id": "paged-card-000", "user_id": 2, "created_at": "2026-10-02T23:00:00+08:00", "raw_json": {"lesson": "edited"}}
            first = self.client.post("/api/v1/knowledge-cards", json=payload).json()
            self.assertEqual(first["created_at"], "2026-09-01T15:30:00")
            retried = self.client.post("/api/v1/knowledge-cards", json=payload).json()
            self.assertEqual(first["server_revision"], retried["server_revision"])
            edited = self.client.post("/api/v1/knowledge-cards", json={**payload, "raw_json": {"lesson": "edited-again"}}).json()
            self.assertNotEqual(edited["server_revision"], first["server_revision"])
            with engine.begin() as connection:
                connection.execute(text("DROP INDEX idx_card_snapshots_user_created_id"))
                connection.execute(text("ALTER TABLE knowledge_card_snapshots DROP COLUMN server_revision"))
            ensure_schema_compatibility()
            ensure_schema_compatibility()
            self.assertIn("server_revision", {c["name"] for c in inspect(engine).get_columns("knowledge_card_snapshots")})
            self.assertTrue(any(i["column_names"] == ["user_id", "created_at", "id"] for i in inspect(engine).get_indexes("knowledge_card_snapshots")))
        finally:
            with SessionLocal() as db:
                db.query(KnowledgeCardSnapshot).filter(KnowledgeCardSnapshot.id.like("paged-card-%")).delete(synchronize_session=False)
                db.commit()

    def test_meeting_idempotency_summary_detail_and_delete(self):
        payload = {
            "id": "meeting-1", "user_id": 1, "summary": "summary",
            "raw_text": "transcript", "minutes_markdown": "# Full minutes",
        }
        for _ in range(2):
            response = self.client.post("/api/v1/meeting-memos", json=payload)
            self.assertEqual(response.status_code, 200, response.text)
        summaries = self.client.get("/api/v1/meeting-memos", params={"user_id": 1}).json()
        self.assertEqual(len(summaries), 1)
        self.assertNotIn("raw_text", summaries[0])
        detail = self.client.get("/api/v1/meeting-memos/meeting-1", params={"user_id": 1}).json()
        self.assertEqual(detail["minutes_markdown"], "# Full minutes")
        self.assertEqual(self.client.get("/api/v1/meeting-memos/meeting-1", params={"user_id": 2}).status_code, 404)
        wrong_owner = self.client.delete("/api/v1/meeting-memos/meeting-1", params={"user_id": 2})
        self.assertFalse(wrong_owner.json()["deleted"])
        self.assertEqual(self.client.get("/api/v1/meeting-memos/meeting-1", params={"user_id": 1}).status_code, 200)
        deleted = self.client.delete("/api/v1/meeting-memos/meeting-1", params={"user_id": 1})
        self.assertTrue(deleted.json()["deleted"])
        self.assertEqual(self.client.get("/api/v1/meeting-memos/meeting-1", params={"user_id": 1}).status_code, 404)
        # A lost acknowledgement is safe to retry after restart.
        retried = self.client.delete("/api/v1/meeting-memos/meeting-1", params={"user_id": 1})
        self.assertEqual(retried.status_code, 200)
        self.assertFalse(retried.json()["deleted"])

    def test_meeting_cursor_date_filter_and_additive_index_upgrade(self):
        from sqlalchemy import event, inspect, text
        from database import engine, SessionLocal, MeetingMemo, ensure_schema_compatibility
        statements = []
        def capture(connection, cursor, statement, parameters, context, executemany):
            if "FROM meeting_memos" in statement and statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)
        try:
            for index in range(6):
                response = self.client.post("/api/v1/meeting-memos", json={
                    "id": f"cursor-check-{index}", "user_id": 2,
                    "created_at": "2026-09-01T23:30:00+08:00", "summary": "50% lesson",
                    "minutes_markdown": "# Complete transcript",
                })
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["created_at"], "2026-09-01T15:30:00")
            params = {"user_id": 2, "limit": 3, "start_at": "2026-09-01T00:00:00+08:00", "end_at": "2026-09-02T00:00:00+08:00"}
            event.listen(engine, "before_cursor_execute", capture)
            try:
                first = self.client.get("/api/v1/meeting-memos", params=params).json()
            finally:
                event.remove(engine, "before_cursor_execute", capture)
            self.assertEqual([row["id"] for row in first], [f"cursor-check-{index}" for index in (5, 4, 3)])
            self.assertNotIn("minutes_markdown", first[0])
            self.assertTrue(statements)
            self.assertTrue(all("meeting_memos.minutes_markdown" not in sql.split("FROM")[0] and
                "meeting_memos.raw_text" not in sql.split("FROM")[0] for sql in statements))
            # Head insertion and deletion between pages must not move the cursor past unseen rows.
            self.client.post("/api/v1/meeting-memos", json={"id": "cursor-check-new", "user_id": 2,
                "created_at": "2026-09-01T23:31:00+08:00", "summary": "500 lesson", "minutes_markdown": "new"})
            self.client.delete("/api/v1/meeting-memos/cursor-check-2", params={"user_id": 2})
            next_params = {**params, "before_created_at": first[-1]["created_at"], "before_id": first[-1]["id"]}
            second = self.client.get("/api/v1/meeting-memos", params=next_params).json()
            self.assertEqual([row["id"] for row in second], ["cursor-check-1", "cursor-check-0"])
            self.assertEqual(len({row["id"] for row in first + second}), 5)
            self.assertEqual(self.client.get("/api/v1/meeting-memos", params={**params, "before_id": "cursor-check-3"}).status_code, 422)
            self.assertEqual(self.client.get("/api/v1/meeting-memos", params={**next_params, "skip": 1}).status_code, 422)
            self.assertEqual(len(self.client.get("/api/v1/meeting-memos", params={**params, "limit": 100, "keyword": "%"}).json()), 5)
            self.assertEqual(self.client.get("/api/v1/meeting-memos", params={**params, "start_at": "2026-09-02T00:00:00+08:00"}).json(), [])
            self.assertEqual(self.client.get("/api/v1/meeting-memos/cursor-check-0", params={"user_id": 1}).status_code, 404)
            # create_all does not repair an existing table's index; the startup migration must do so.
            with engine.begin() as connection:
                connection.execute(text("DROP INDEX idx_meeting_memos_user_created_id"))
            ensure_schema_compatibility()
            ensure_schema_compatibility()
            self.assertTrue(any(index["column_names"] == ["user_id", "created_at", "id"] for index in inspect(engine).get_indexes("meeting_memos")))
        finally:
            with SessionLocal() as db:
                db.query(MeetingMemo).filter(MeetingMemo.id.like("cursor-check-%")).delete(synchronize_session=False)
                db.commit()

    def test_tree_legacy_backfill_cannot_overwrite_concurrent_edit(self):
        from database import SessionLocal, KnowledgeMap
        from routers import _backfill_map_summary
        from sqlalchemy import inspect
        for with_body in (False, True):
            response = self.client.post("/api/v1/knowledge-maps", json={
                "user_id": 1, "map_json": {"title": "legacy", "children": []}})
            self.assertEqual(response.status_code, 200, response.text)
            identity = response.json()["id"]
            with SessionLocal() as db:
                db.query(KnowledgeMap).filter_by(id=identity).update({KnowledgeMap.summary_ready: False})
                db.commit()
            with SessionLocal() as stale:
                item = stale.get(KnowledgeMap, identity)
                self.assertEqual(item.map_json["title"], "legacy")
                # Pause the reader after loading the old body; a second transaction edits it.
                edited = self.client.put(f"/api/v1/knowledge-maps/{identity}", json={
                    "map_json": {"title": "edited", "children": [{"title": "child"}]}})
                self.assertEqual(edited.status_code, 200, edited.text)
                _backfill_map_summary(item, stale, with_body=with_body)
                self.assertEqual((item.title, item.node_count, item.server_revision),
                    ("edited", 2, edited.json()["server_revision"]))
                if with_body: self.assertEqual(item.map_json, edited.json()["map_json"])
                else: self.assertIn("map_json", inspect(item).unloaded)
                stale.commit()
            restored = self.client.get(f"/api/v1/knowledge-maps/{identity}").json()
            self.assertEqual(restored["map_json"], edited.json()["map_json"])
            self.assertEqual(restored["server_revision"], edited.json()["server_revision"])

    def test_tree_summary_schema_upgrade_is_additive_and_repeatable(self):
        import database
        from sqlalchemy import create_engine, text
        from unittest.mock import patch
        engine = create_engine("sqlite:///" + (Path(self.directory.name) / "old-tree-schema.db").as_posix())
        try:
            with engine.begin() as connection:
                connection.execute(text("CREATE TABLE knowledge_maps (id INTEGER PRIMARY KEY, user_id INTEGER, source_doc_id INTEGER, map_json JSON, created_at DATETIME)"))
                connection.execute(text("INSERT INTO knowledge_maps (id,user_id,map_json) VALUES (1,NULL,:body)"), {"body": '{"title":"retained"}'})
            database.Base.metadata.create_all(bind=engine)
            with patch.object(database, "engine", engine):
                database.ensure_schema_compatibility()
                database.ensure_schema_compatibility()
            with engine.connect() as connection:
                row = connection.execute(text("SELECT user_id,map_json,node_count,summary_ready,server_revision FROM knowledge_maps WHERE id=1")).one()
                self.assertEqual(tuple(row), (None, '{"title":"retained"}', 0, 0, None))
                self.assertIn("idx_maps_user_created_id", {row[1] for row in connection.execute(text("PRAGMA index_list(knowledge_maps)"))})
        finally: engine.dispose()

    def test_tree_history_cursor_null_dates_projection_and_revision(self):
        from database import SessionLocal, UserInformation, KnowledgeMap
        from sqlalchemy import event
        with SessionLocal() as db:
            db.add(UserInformation(id=3, email="tree-history@test", name="tree"))
            db.commit()
        created = []
        for index in range(205):
            response = self.client.post("/api/v1/knowledge-maps", json={"user_id": 3, "client_request_id": f"page-{index}",
                "created_at": "2026-09-01T23:30:00+08:00", "map_json": {"title": f"tree-{index}", "summary": "summary", "padding": "x" * 2048, "children": [{"title": "topic"}]}})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["created_at"], "2026-09-01T15:30:00")
            created.append(response.json()["id"])
        with SessionLocal() as db:
            db.query(KnowledgeMap).filter(KnowledgeMap.id.in_(created[:5])).update({KnowledgeMap.created_at: None}, synchronize_session=False)
            db.query(KnowledgeMap).filter_by(id=created[150]).update({KnowledgeMap.summary_ready: False, KnowledgeMap.title: "old projection"})
            db.commit()
        first = self.client.get("/api/v1/knowledge-maps/summary", params={"user_id": 3, "limit": 100}).json()
        self.assertEqual(next(p for p in first if p["id"] == created[150])["title"], "tree-150")
        statements = []
        def capture(conn, cursor, statement, params, context, many): statements.append(statement)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            result, params = [], {"user_id": 3, "limit": 100}
            while True:
                response = self.client.get("/api/v1/knowledge-maps/summary", params=params)
                self.assertEqual(response.status_code, 200, response.text)
                page = response.json()
                result.extend(page)
                if len(page) < 100: break
                params["before_id"] = page[-1]["id"]
                if page[-1]["created_at"] is not None: params["before_created_at"] = page[-1]["created_at"]
                else: params.pop("before_created_at", None)
        finally: event.remove(self.engine, "before_cursor_execute", capture)
        self.assertEqual([p["id"] for p in result], list(reversed(created[5:])) + list(reversed(created[:5])))
        self.assertTrue(all(p["node_count"] == 2 and p["server_revision"] for p in result))
        self.assertEqual(len(statements), 3)
        self.assertTrue(all("knowledge_maps.map_json" not in sql.split("FROM")[0] for sql in statements))
        null_page = self.client.get("/api/v1/knowledge-maps/summary", params={"user_id": 3, "before_id": created[4], "limit": 2}).json()
        self.assertEqual([p["id"] for p in null_page], [created[3], created[2]])
        self.assertEqual(self.client.get("/api/v1/knowledge-maps/summary", params={"user_id": 3, "before_created_at": "2026-09-01T00:00:00Z"}).status_code, 422)
        target = created[-1]
        revision = result[0]["server_revision"]
        changed = self.client.put(f"/api/v1/knowledge-maps/{target}", json={"map_json": {"title": "updated", "children": []}})
        self.assertNotEqual(changed.json()["server_revision"], revision)
        summary = self.client.get("/api/v1/knowledge-maps/summary", params={"user_id": 3, "limit": 1}).json()[0]
        self.assertEqual((summary["title"], summary["node_count"]), ("updated", 1))
        self.assertEqual(self.client.get(f"/api/v1/knowledge-maps/{target}", params={"user_id": 2}).status_code, 404)

    def test_tree_creation_receipts_survive_retry_and_are_account_scoped(self):
        from database import engine, SessionLocal, KnowledgeMap, KnowledgeMapRequest
        from routers import create_knowledge_map, KnowledgeMapCreate
        from sqlalchemy.orm import Session
        from unittest.mock import patch

        with SessionLocal() as db:
            existing_trees = db.query(KnowledgeMap).filter_by(user_id=1).count()

        payload = {
            "user_id": 1, "client_request_id": "tree-upload-1",
            "map_json": {"title": "lesson", "children": [{"title": "topic"}]},
            "created_at": "2026-10-03T09:00:00Z",
        }
        first = self.client.post("/api/v1/knowledge-maps", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        tree_id = first.json()["id"]
        lookup = "/api/v1/knowledge-map-requests/tree-upload-1"
        self.assertEqual(self.client.get(lookup, params={"user_id": 1}).json()["id"], tree_id)
        self.assertEqual(self.client.get(lookup, params={"user_id": 2}).status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/knowledge-maps/{tree_id}", params={"user_id": 2}).status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/knowledge-maps/{tree_id}", params={"user_id": 1}).status_code, 200)
        # A new database session simulates retry after process/repository recreation.
        retried = self.client.post("/api/v1/knowledge-maps", json=payload)
        self.assertEqual(retried.json()["id"], tree_id)
        original_get = Session.get
        missed_receipt = False

        def stale_initial_read(session, entity, identity, *args, **kwargs):
            nonlocal missed_receipt
            if entity is KnowledgeMapRequest and not missed_receipt:
                missed_receipt = True
                return None
            return original_get(session, entity, identity, *args, **kwargs)

        # Force a stale first lookup to exercise the real primary-key collision/rollback path.
        with SessionLocal() as db, patch.object(Session, "get", stale_initial_read):
            self.assertEqual(create_knowledge_map(KnowledgeMapCreate(**payload), db).id, tree_id)
        with SessionLocal() as db:
            self.assertEqual(db.query(KnowledgeMap).filter_by(user_id=1).count(), existing_trees + 1)
        # Receiving the same key never overwrites subsequent server-side edits.
        self.client.put(f"/api/v1/knowledge-maps/{tree_id}", json={"map_json": {"title": "edited"}})
        self.assertEqual(self.client.post("/api/v1/knowledge-maps", json=payload).json()["map_json"]["title"], "edited")
        other = self.client.post("/api/v1/knowledge-maps", json={**payload, "user_id": 2})
        self.assertNotEqual(other.json()["id"], tree_id)
        self.assertEqual(self.client.delete(f"/api/v1/knowledge-maps/{tree_id}").status_code, 200)
        self.assertEqual(self.client.post("/api/v1/knowledge-maps", json=payload).status_code, 410)
        self.assertEqual(self.client.get(lookup, params={"user_id": 1}).status_code, 410)
        with SessionLocal() as db:
            self.assertEqual(db.query(KnowledgeMap).filter_by(user_id=1).count(), existing_trees)
        # The optional field preserves old-client compatibility.
        legacy = {"user_id": 1, "map_json": {"title": "legacy client"}}
        self.assertEqual(self.client.post("/api/v1/knowledge-maps", json=legacy).status_code, 200)
        self.assertEqual(self.client.post("/api/v1/knowledge-maps", json={**payload, "user_id": None}).status_code, 422)
        self.assertEqual(self.client.post("/api/v1/knowledge-maps", json={**payload, "client_request_id": "../bad"}).status_code, 422)

    def test_elite_receipt_hash_is_derived_from_persisted_image(self):
        import base64
        import hashlib
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0ikAAAAASUVORK5CYII=")
        payload = {"id": "elite-receipt-check", "user_id": 1, "created_at": "2026-09-01T09:00:00Z",
            "category": "c", "title": "t", "description": "d", "instances": [{"title": "case", "description": "text",
                "image_url": "/api/v1/elite-ideas/elite-receipt-check/images/0?user_id=1", "image_sha256": hashlib.sha256(png).hexdigest()}]}
        missing = self.client.post("/api/v1/elite-ideas", json=payload)
        self.assertEqual(missing.status_code, 200, missing.text)
        self.assertNotIn("image_sha256", missing.json()["instances"][0])
        self.assertEqual(self.client.get(payload["instances"][0]["image_url"]).status_code, 404)
        # Old versions accepted arbitrary instance keys. An old client claim is not a receipt either.
        from database import SessionLocal, EliteIdeaSnapshot
        with SessionLocal() as db:
            old = db.get(EliteIdeaSnapshot, payload["id"])
            old.instances = [{**old.instances[0], "image_sha256": hashlib.sha256(png).hexdigest()}]
            db.commit()
        restored = self.client.get("/api/v1/elite-ideas/elite-receipt-check", params={"user_id": 1})
        self.assertNotIn("image_sha256", restored.json()["instances"][0])
        payload["instances"][0]["image_data_url"] = "data:image/png;base64," + base64.b64encode(png).decode()
        payload["instances"][0]["image_sha256"] = "forged-client-hash"
        received = self.client.post("/api/v1/elite-ideas", json=payload)
        self.assertEqual(received.status_code, 200, received.text)
        self.assertEqual(received.json()["instances"][0]["image_sha256"], hashlib.sha256(png).hexdigest())
        self.assertEqual(self.client.get(received.json()["instances"][0]["image_url"]).content, png)

    def test_elite_cursor_complete_day_stable_boundaries_and_summary_sql(self):
        from datetime import datetime, timedelta
        from database import SessionLocal, UserInformation, EliteIdeaSnapshot, ensure_schema_compatibility
        from sqlalchemy import event, inspect, text
        from sqlalchemy.schema import CreateTable
        from sqlalchemy.dialects import mysql
        instant = datetime(2026, 9, 1, 9)
        identities = [f"cursor-{i:04}" for i in range(205)] + ["Cursor-Z", "cursor-a"]
        with SessionLocal() as db:
            db.add(UserInformation(id=4, email="elite-cursor@test", name="elite"))
            db.flush()
            db.add_all([EliteIdeaSnapshot(id=identity, user_id=4, created_at=instant,
                category="c", title=identity, description="d", instances=[{"padding": "x" * 16384}]) for identity in identities])
            db.add(EliteIdeaSnapshot(id="cursor-outside", user_id=4, created_at=instant + timedelta(days=1), category="c", title="t", description="d", instances=[]))
            db.add(EliteIdeaSnapshot(id="cursor-other", user_id=2, created_at=instant, category="c", title="t", description="d", instances=[]))
            db.commit()
        statements = []
        def capture(conn, cursor, statement, params, context, many): statements.append(statement)
        def read(params):
            event.listen(self.engine, "before_cursor_execute", capture)
            try: response = self.client.get("/api/v1/elite-ideas", params=params)
            finally: event.remove(self.engine, "before_cursor_execute", capture)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()
        params = {"user_id": 4, "limit": 100, "start_at": "2026-09-01T00:00:00+08:00", "end_at": "2026-09-02T00:00:00+08:00"}
        first = read(params)
        self.assertTrue(all(item["history_version"] == 1 and "instances" not in item for item in first))
        # A newer insertion and deletion from the already-read page must not shift the remaining cursor.
        with SessionLocal() as db:
            db.add(EliteIdeaSnapshot(id="cursor-inserted", user_id=4, created_at=instant + timedelta(minutes=1), category="c", title="t", description="d", instances=[]))
            db.query(EliteIdeaSnapshot).filter_by(id=first[0]["id"]).delete()
            db.commit()
        result, page = list(first), first
        while len(page) == 100:
            params.update(cursor_created_at=page[-1]["created_at"], cursor_id=page[-1]["id"])
            page = read(params)
            result.extend(page)
        self.assertEqual([item["id"] for item in result], sorted(identities, reverse=True))
        self.assertEqual(len(statements), 3)
        self.assertTrue(all("elite_idea_snapshots.instances" not in sql.split("FROM")[0] for sql in statements))
        for invalid in ({"cursor_id": "cursor-0001"}, {"cursor_created_at": "2026-09-01T09:00:00Z"},
            {"cursor_id": "cursor-0001", "cursor_created_at": "2026-09-01T09:00:00Z", "skip": 1},
            {"start_at": "2026-09-02T00:00:00Z", "end_at": "2026-09-01T00:00:00Z"}):
            self.assertEqual(self.client.get("/api/v1/elite-ideas", params={"user_id": 4, **invalid}).status_code, 422)
        # Verify additive index repair on an existing table, not only create_all for fresh installs.
        with self.engine.begin() as connection: connection.execute(text("DROP INDEX idx_elite_snapshots_user_created_id"))
        ensure_schema_compatibility()
        ensure_schema_compatibility()
        self.assertIn(["user_id", "created_at", "id"], [index["column_names"] for index in inspect(self.engine).get_indexes("elite_idea_snapshots")])
        with self.engine.connect() as connection:
            plan = connection.execute(text("EXPLAIN QUERY PLAN SELECT id FROM elite_idea_snapshots WHERE user_id=4 AND created_at>='2026-09-01' AND created_at<'2026-09-02' ORDER BY created_at DESC,id DESC LIMIT 100")).fetchall()
            self.assertTrue(any("idx_elite_snapshots_user_created_id" in row[-1] for row in plan))
        ddl = str(CreateTable(EliteIdeaSnapshot.__table__).compile(dialect=mysql.dialect()))
        self.assertIn("utf8mb4_bin", ddl)

    def test_elite_history_pagination_images_and_late_image_completion(self):
        import base64
        from database import SessionLocal, EliteIdeaSnapshot, EliteIdeaImageAsset
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0ikAAAAASUVORK5CYII=")
        embedded = "data:image/png;base64," + base64.b64encode(png).decode()
        payload = {
            "id": "elite-media", "user_id": 1, "created_at": "2026-09-01T23:30:00+08:00",
            "category": "physics", "title": "momentum", "description": "idea",
            "instances": [{"title": "case", "description": "example", "local_image_path": "private-phone-path"}],
        }
        first = self.client.post("/api/v1/elite-ideas", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertNotIn("local_image_path", first.json()["instances"][0])
        payload["instances"][0]["image_data_url"] = embedded
        completed = self.client.post("/api/v1/elite-ideas", json=payload)
        self.assertEqual(completed.status_code, 200, completed.text)
        image_url = completed.json()["instances"][0]["image_url"]
        import hashlib
        self.assertEqual(completed.json()["instances"][0]["image_sha256"], hashlib.sha256(png).hexdigest())
        self.assertEqual(self.client.get(image_url).content, png)
        self.assertEqual(self.client.get(image_url.replace("user_id=1", "user_id=2")).status_code, 404)
        self.assertNotEqual(first.json()["updated_at"], completed.json()["updated_at"])
        for index in range(2):
            response = self.client.post("/api/v1/elite-ideas", json={**payload, "id": f"elite-repeat-{index}"})
            self.assertEqual(response.status_code, 200, response.text)
        summaries = self.client.get("/api/v1/elite-ideas", params={
            "user_id": 1, "limit": 2, "start_at": "2026-09-01T00:00:00+08:00", "end_at": "2026-09-02T00:00:00+08:00",
        }).json()
        self.assertEqual(len(summaries), 2)
        self.assertNotIn("instances", summaries[0])
        self.assertEqual(len(self.client.get("/api/v1/elite-ideas", params={"user_id": 1, "skip": 2}).json()), 1)
        self.assertEqual(self.client.get("/api/v1/elite-ideas/elite-media", params={"user_id": 2}).status_code, 404)
        self.assertEqual(self.client.post("/api/v1/elite-ideas", json={**payload, "user_id": 2}).status_code, 409)
        retry = self.client.post("/api/v1/elite-ideas", json={**payload, "title": "stale override"})
        self.assertEqual(retry.json()["title"], "momentum")
        with SessionLocal() as db:
            self.assertEqual(db.query(EliteIdeaImageAsset).count(), 1)
            self.assertEqual(db.query(EliteIdeaSnapshot).filter_by(user_id=1).count(), 3)
        invalid = {**payload, "id": "elite-invalid", "instances": [{"image_data_url": "data:image/png;base64,bm90IGFuIGltYWdl"}]}
        self.assertEqual(self.client.post("/api/v1/elite-ideas", json=invalid).status_code, 422)
        self.assertEqual(self.client.get("/api/v1/elite-ideas/elite-invalid", params={"user_id": 1}).status_code, 404)

    def test_owned_server_outbox_retries_lost_ack_and_restores_without_source_images(self):
        import base64
        from contextlib import nullcontext
        import json
        from urllib.parse import urlsplit
        from unittest.mock import patch
        from run.services.elite_history import persist_owned_file, scope_payload
        from database import SessionLocal, EliteIdeaSnapshot

        directory = Path(self.directory.name) / "owned-outbox"
        directory.mkdir()
        path = directory / "user1_source_elite_ideas_db.json"
        payload = {
            "elite_idea_cards": [{"card_index": 0, "origin_concept": "science", "meta_idea_name": "idea", "meta_explanation": "explanation", "create_at": "2026-09-01 09:00:00"}],
            "elite_idea_cases": [{"card_index": 0, "case_title": "instance", "case_content": "body", "image_path": "original.png"}],
        }
        path.write_text(json.dumps(payload), encoding="utf-8")
        embedded = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a0ikAAAAASUVORK5CYII="
        lose_ack = True
        client = self.client
        class SessionAdapter:
            def post(self, url, **kwargs):
                nonlocal lose_ack
                response = client.post(urlsplit(url).path, **kwargs)
                if lose_ack:
                    lose_ack = False
                    raise OSError("response lost after commit")
                return response
        with patch("run.services.elite_history.requests_session_for_url", lambda url: nullcontext(SessionAdapter())):
            with self.assertRaises(RuntimeError):
                persist_owned_file(path, 1, lambda value: "", lambda value: "")
            self.assertFalse((directory / "owned_history_receipts.json").exists())
            with self.assertRaises(OSError):
                persist_owned_file(path, 1, lambda value: embedded, lambda value: "")
            self.assertTrue(path.exists())
            self.assertTrue(persist_owned_file(path, 1, lambda value: embedded, lambda value: ""))
            self.assertTrue((directory / "owned_history_receipts.json").exists())
        snapshot_id = scope_payload(payload, 1, path.name, path.stat().st_mtime)["elite_idea_cards"][0]["snapshot_id"]
        path.unlink()  # Only this isolated fixture, proving source-file independence.
        with SessionLocal() as db:
            self.assertEqual(db.query(EliteIdeaSnapshot).filter_by(id=snapshot_id).count(), 1)
        detail = self.client.get(f"/api/v1/elite-ideas/{snapshot_id}", params={"user_id": 1})
        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["instances"][0]["description"], "body")
        image = self.client.get(detail.json()["instances"][0]["image_url"])
        self.assertEqual(image.content, base64.b64decode(embedded.split(",")[1]))


if __name__ == "__main__":
    unittest.main()

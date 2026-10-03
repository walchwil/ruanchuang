"""Actual owned photo routes, durable retry archives and Sparky input isolation.

Temporary SQLite/files stay on D. Model inference is substituted, not contacted.
"""
import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Optional
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from trusted_client import TestClient
from run.services.photo_history import generate_owned_photo, try_persist_photo_archive, replay_photo_archives
from run.services.screenshot_service import process_screenshot
import asyncio

IMAGE = b"\x89PNG\r\n\x1a\noriginal-photo"


class PhotoStorageCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        cls.temporary = tempfile.TemporaryDirectory(prefix="photo-storage-", dir=test_root)
        cls.root = Path(cls.temporary.name)
        os.environ["DATABASE_URL"] = "sqlite:///" + (cls.root / "db.sqlite").as_posix()
        sys.path.insert(0, str(ROOT / "Learning_DB-master"))
        from main import app
        from database import engine, SessionLocal, UserInformation
        cls.engine = engine
        cls.context = TestClient(app)
        cls.backend = cls.context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=1, email="one@photo", name="one"), UserInformation(id=2, email="two@photo", name="two")])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.temporary.cleanup()

    def upload(self, identity, owner=1, analysis=None, body=IMAGE, **overrides):
        data = {"id": identity, "user_id": owner, "created_at": "2026-09-01T16:00:00.456Z", "file_name": "lesson.png", **overrides}
        if analysis is not None: data["analysis_json"] = json.dumps(analysis)
        return self.backend.post("/api/v1/photos", data=data, files={"file": ("lesson.png", body, "image/png")})

    def test_original_receipt_utc_owner_retry_and_imported_analysis(self):
        first = self.upload("original")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["analyzed"])
        self.assertEqual(self.upload("original").json(), first.json())
        self.assertEqual(self.upload("original", owner=2).status_code, 409)
        self.assertEqual(self.upload("original", body=IMAGE + b"changed").status_code, 409)
        self.assertEqual(self.upload("original", file_name="changed.png").status_code, 409)
        self.assertEqual(self.upload("../escape").status_code, 422)
        self.assertEqual(self.upload("bad-encoding", body=b"not-an-image").status_code, 422)
        self.assertEqual(self.upload("missing-user", owner=20).status_code, 404)
        self.assertEqual(self.backend.get(first.json()["image_url"]).content, IMAGE)
        self.assertEqual(self.backend.get("/api/v1/photos/original/image", params={"user_id": 2}).status_code, 404)
        self.assertEqual(self.backend.get("/api/v1/photos/original/analysis", params={"user_id": 1}).status_code, 404)
        complete = self.upload("original", analysis={"data": {"knowledge": "original"}})
        self.assertTrue(complete.json()["analyzed"])
        self.assertEqual(self.upload("original", analysis={"data": {"knowledge": "original"}}).json(), complete.json())
        self.assertEqual(self.upload("original", analysis={"data": {"knowledge": "different"}}).status_code, 409)
        from sqlalchemy import event
        analysis_reads = []
        def capture(conn, cursor, statement, params, context, many): analysis_reads.append(statement)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            self.assertEqual(self.backend.get("/api/v1/photos/original/analysis", params={"user_id": 1}).json()["analysis"]["data"]["knowledge"], "original")
        finally: event.remove(self.engine, "before_cursor_execute", capture)
        self.assertTrue(all("photo_snapshots.body" not in sql.split("FROM")[0] for sql in analysis_reads))
        dates = self.backend.get("/api/v1/photos/calendar/dates", params={"user_id": 1, "start_date": "2026-09-01", "end_date": "2026-10-01"})
        self.assertEqual(dates.json(), ["2026-09-01"])
        self.assertEqual(self.backend.get("/api/v1/photos/calendar/dates", params={"user_id": 1, "start_date": "2026-09-01", "end_date": "2027-10-01"}).status_code, 422)
        # Milliseconds must survive real MySQL DDL as well as SQLite.
        from database import PhotoSnapshot
        from sqlalchemy.schema import CreateTable
        from sqlalchemy.dialects import mysql
        self.assertIn("DATETIME(3)", str(CreateTable(PhotoSnapshot.__table__).compile(dialect=mysql.dialect())))

    def test_all_history_pages_do_not_select_large_columns_and_insert_race_receipt(self):
        from database import PhotoSnapshot, SessionLocal
        from sqlalchemy import event
        with SessionLocal() as db:
            for index in range(205):
                db.add(PhotoSnapshot(id=f"page-{index:03}", user_id=2, created_at=datetime(2026, 9, 3), file_name="p.png",
                    mime_type="image/png", sha256="s", byte_size=len(IMAGE), body=IMAGE, analysis_json='{"data":"large"}'))
            db.commit()
        statements = []
        def capture(conn, cursor, statement, params, context, many): statements.append(statement)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            result, params = [], {"user_id": 2, "target_date": "2026-09-03", "limit": 100}
            while True:
                response = self.backend.get("/api/v1/photos", params=params)
                self.assertEqual(response.status_code, 200, response.text)
                page = response.json()
                result.extend(p["id"] for p in page)
                if len(page) < 100: break
                params.update(before_created_at=page[-1]["created_at"], before_id=page[-1]["id"])
        finally: event.remove(self.engine, "before_cursor_execute", capture)
        self.assertEqual(result, [f"page-{i:03}" for i in reversed(range(205))])
        self.assertEqual(len(statements), 3)
        self.assertTrue(all("photo_snapshots.body" not in s.split("FROM")[0] for s in statements))
        self.assertTrue(all("photo_snapshots.analysis_json AS" not in s.split("FROM")[0] for s in statements))
        self.assertEqual(self.backend.get("/api/v1/photos", params={"user_id": 2, "before_id": "page-100"}).status_code, 422)
        # Force the real primary-key race handler: first lookup misses a committed immutable row.
        from sqlalchemy.orm import Session
        self.upload("race", analysis={"data": "stable"})
        original_get, missed = Session.get, False
        def stale_get(session, entity, identity, *args, **kwargs):
            nonlocal missed
            if entity is PhotoSnapshot and identity == "race" and not missed:
                missed = True
                return None
            return original_get(session, entity, identity, *args, **kwargs)
        with patch.object(Session, "get", stale_get):
            response = self.upload("race", analysis={"data": "stable"})
            self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(missed)

    def test_actual_generation_route_replays_without_second_analysis_and_recovers_db_original(self):
        calls, unavailable = [], True
        def analyzer(body):
            self.assertEqual(body, IMAGE)
            calls.append(body)
            return {"data": {"knowledge": "owned"}}
        backend = self.backend
        class Session:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, url, data, files, timeout):
                if unavailable: raise OSError("offline")
                return backend.post("/api/v1/photos", data=data, files=files)
        app = FastAPI()
        namespace = {"app": app, "UploadFile": UploadFile, "File": File, "Form": Form, "Optional": Optional,
            "HTTPException": HTTPException, "asyncio": asyncio,
            "generate_owned_photo": generate_owned_photo, "try_persist_photo_archive": try_persist_photo_archive,
            "process_screenshot": process_screenshot, "extract_all_info_from_screenshot_bytes": analyzer,
            "_try_persist_user_screenshot_to_learning_db": None, "project_root": self.root}
        parsed = __import__("gateway_route_source").parse_gateway(ROOT)
        namespace.setdefault("router", namespace["app"])
        exec(compile(ast.Module(body=[n for n in parsed.body if getattr(n, "name", None) == "extract_screenshot_info"], type_ignores=[]), "run/server.py", "exec"), namespace)
        data = {"user_id": 1, "client_request_id": "route-photo", "created_at": "2026-09-01T16:00:00.456Z"}
        with patch("run.services.photo_history.requests_session_for_url", return_value=Session()), TestClient(app) as client:
            first = client.post("/extract_screenshot_info", data=data, files={"file": ("lesson.png", IMAGE)})
            self.assertEqual(first.status_code, 200, first.text)
            self.assertIsNone(first.json()["photo_receipt"])
            original = Path(first.json()["image_path"])
            self.assertEqual(original.read_bytes(), IMAGE)
            unavailable = False
            replay_photo_archives(self.root)
            again = client.post("/extract_screenshot_info", data=data, files={"file": ("lesson.png", IMAGE)})
            self.assertEqual(again.status_code, 200, again.text)
            self.assertTrue(again.json()["photo_receipt"]["analyzed"])
            self.assertEqual(len(calls), 1)
            self.assertEqual(client.post("/extract_screenshot_info", data=data, files={"file": ("lesson.png", IMAGE + b"changed")}).status_code, 409)
            original.unlink()
            self.assertEqual(backend.get(again.json()["photo_receipt"]["image_url"]).content, IMAGE)

    def test_concurrent_generation_and_result_envelope_failure_reuse_analysis(self):
        calls = []
        def analyzer(body): calls.append(body); return {"data": "one analysis", "user_id": 999}
        args = dict(filename="../../lesson.png", user_id=1, identity="concurrent", created_at="2026-09-02T00:00:00Z", analyzer=analyzer, project_root=self.root)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(generate_owned_photo, IMAGE, **args) for _ in range(2)]
            self.assertEqual(futures[0].result(), futures[1].result())
        self.assertEqual(len(calls), 1)
        archive = self.root / "data/photo_history/user1_concurrent.json"
        stored = json.loads(archive.read_text(encoding="utf-8"))
        self.assertTrue(Path(stored["result"]["image_path"]).is_relative_to(self.root))
        analyzed = json.loads(Path(stored["result"]["analysis_archived_at"]).read_text(encoding="utf-8"))
        self.assertEqual(analyzed["user_id"], 1)  # Model output cannot override archive ownership.
        from run.services.elite_ideas_persistence import _atomic_write_json
        def fail_envelope(path, payload):
            if str(path).endswith("user1_envelope-fail.json"): raise OSError("disk full")
            _atomic_write_json(path, payload)
        with patch("run.services.photo_history._atomic_write_json", side_effect=fail_envelope):
            with self.assertRaises(OSError): generate_owned_photo(IMAGE, **{**args, "identity": "envelope-fail"})
        before = len(calls)
        generate_owned_photo(IMAGE, **{**args, "identity": "envelope-fail"})
        self.assertEqual(len(calls), before)

    def test_sparky_inputs_are_owned_and_legacy_cross_account_cache_is_not_reused(self):
        import skill.sparklink_brief_generator as spark
        directory = self.root / "scoped"
        analysis_dir, briefs_dir = directory / "analysis", directory / "briefs"
        analysis_dir.mkdir(parents=True)
        briefs_dir.mkdir()
        for name, owner in (("one", 1), ("two", 2), ("unknown", None)):
            (analysis_dir / f"{name}_full_info.json").write_text(json.dumps({"user_id": owner, "screenshot_datetime": "2026-09-01 01:00:00", "data": name}), encoding="utf-8")
            (briefs_dir / f"brief_2026-09-02_user{name}.json").write_text(json.dumps({"user_id": owner, "key_concepts": name}), encoding="utf-8")
        backend = self.backend
        class Session:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def get(self, url, params, timeout): return backend.get("/api/v1" + url.split("/api/v1")[-1], params=params)
        paths = spark._resolve_screenshot_files_for_date(target_date="2026-09-01", analysis_dir=str(analysis_dir), user_id=1)
        self.assertEqual([Path(p).name for p in paths], ["one_full_info.json"])
        with patch("skill.sparklink_brief_generator.requests_session_for_url", return_value=Session()):
            briefs, _ = spark._load_all_briefs_by_date(target_date="2026-09-02", daily_briefs_dir=str(briefs_dir), user_id=1)
        self.assertEqual([b["key_concepts"] for b in briefs], ["one"])
        cached = briefs_dir / "sparklink_brief_2026-09-01_2026-09-02_user1.json"
        cached.write_text(json.dumps({key: "old mixed result" for key in spark.EXPECTED_BRIEF_KEYS}), encoding="utf-8")
        with patch.dict(os.environ, {"LEARNING_DB_DISABLE": "1"}):
            result = spark.process_sparklink_brief(date_a="2026-09-01", date_b="2026-09-02", user_id=1, use_mock=True,
                analysis_dir=str(analysis_dir), daily_briefs_dir=str(briefs_dir))
            self.assertEqual(result["stage"], "generated")
            self.assertTrue(Path(str(cached) + ".scope").exists())
            self.assertEqual(spark.process_sparklink_brief(date_a="2026-09-01", date_b="2026-09-02", user_id=1, use_mock=True,
                analysis_dir=str(analysis_dir), daily_briefs_dir=str(briefs_dir))["stage"], "cache_hit")
        with patch("skill.sparklink_brief_generator.requests_session_for_url", return_value=Session()):
            recovered, _ = spark._owned_remote_screenshots("2026-09-01", 1, set())
        self.assertTrue(recovered)
        self.assertTrue(all(p["meta"]["photo_id"].startswith("user1_") for p in recovered))


if __name__ == "__main__": unittest.main()

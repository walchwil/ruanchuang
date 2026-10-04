"""Completed PDF outbox -> real Learning_DB history, without a surviving phone.

Uses real routes/SQLite/files on D; tree generation and HTTP transport are substitutes.
"""

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Optional
import unittest
from unittest.mock import patch
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
from trusted_client import TestClient
from pydantic import BaseModel
from run.services.pdf_jobs import PdfJobStore, PdfJobConflict
from run.services.pdf_derivatives import PdfDerivativeStore
from run.services.pdf_history import deliver_pdf_tree, try_deliver_pdf_tree, replay_pdf_history


class PdfHistoryCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="pdf-history-db-", dir=ROOT / "data/test")
        cls.root = Path(cls.temporary.name)
        os.environ["DATABASE_URL"] = "sqlite:///" + (cls.root / "history.sqlite").as_posix()
        sys.path.insert(0, str(ROOT / "Learning_DB-master"))
        from main import app
        from database import engine, SessionLocal, UserInformation
        cls.engine = engine
        cls.backend_context = TestClient(app)
        cls.backend = cls.backend_context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=1, email="pdf-one", name="one"), UserInformation(id=2, email="pdf-two", name="two")])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.backend_context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.temporary.cleanup()

    def setUp(self):
        self.files = tempfile.TemporaryDirectory(prefix="case-", dir=self.root)
        self.addCleanup(self.files.cleanup)
        self.directory = Path(self.files.name)
        self.store = PdfJobStore(self.directory / "jobs")
        self.calls = 0
        self.offline = False
        self.lose_map_response = False
        self.strip_source_protocol = False
        self.transport_posts = []
        current = self
        class Session:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, url, *, json, timeout):
                current.transport_posts.append((urlparse(url).path, json))
                if current.offline: raise OSError("history unavailable")
                response = current.backend.post(urlparse(url).path, json=json)
                if url.endswith("/knowledge-maps") and current.lose_map_response:
                    current.lose_map_response = False
                    response.raise_for_status()
                    raise OSError("history committed but response lost")
                if url.endswith("/source-documents") and current.strip_source_protocol and response.status_code == 200:
                    import httpx
                    body = response.json()
                    body.pop("request_version", None)
                    return httpx.Response(200, json=body, request=httpx.Request("POST", url))
                return response
            def get(self, url, *, params, timeout):
                if current.offline: raise OSError("history unavailable")
                return current.backend.get(urlparse(url).path, params=params)
        self.addCleanup(patch.stopall)
        patch("run.services.pdf_history.api_base_url", return_value="http://history.test/api/v1").start()
        patch("run.services.pdf_history.requests_session_for_url", side_effect=lambda url: Session()).start()
        patch.dict(os.environ, {"LEARNING_DB_DISABLE": "0"}).start()

    def generator(self, content, *, filename):
        self.calls += 1
        return {"tree": {"id": "root", "title": "生成的知识树", "content": content.decode(), "children": []}}

    def metadata(self, name="原始课堂😀.pdf"):
        return {"file_name": name, "file_path": "content://original/document/" + "课堂😀" * 100,
            "upload_date": "2026-09-01"}

    def job(self, identity, owner=1, metadata=True):
        job = self.store.submit(io.BytesIO(b"pdf"), "upload.pdf", owner, identity,
            source_metadata=self.metadata() if metadata else None)
        self.store.run(job, self.generator)
        return job

    def record(self, identity, owner=1):
        from database import SessionLocal, KnowledgeMapRequest, KnowledgeMap
        with SessionLocal() as db:
            receipt = db.get(KnowledgeMapRequest, (owner, hashlib.sha256(identity.encode()).hexdigest()))
            self.assertIsNotNone(receipt)
            tree = db.get(KnowledgeMap, receipt.knowledge_map_id)
            self.assertIsNotNone(tree)
            return tree.id, tree.source_doc_id

    def server_app(self, startup=False):
        app = FastAPI()
        namespace = dict(pending_meeting_transcriptions=lambda *args: [], app=app, Optional=Optional, BaseModel=BaseModel, asyncio=asyncio,
            BackgroundTasks=BackgroundTasks, UploadFile=UploadFile, File=File, Form=Form, Query=Query,
            HTTPException=HTTPException, JSONResponse=JSONResponse, PDF_JOBS=self.store,
            PdfJobConflict=PdfJobConflict, process_bytes_to_knowledge_tree=self.generator,
            PDF_DERIVATIVES=PdfDerivativeStore(self.directory / "derivatives"),
            _build_daily_brief_create_payload=lambda body: body, handout_to_markdown=lambda body: "",
            try_deliver_pdf_tree=try_deliver_pdf_tree, replay_pdf_history=replay_pdf_history,
            project_root=str(self.directory), ELITE_IDEAS_DIR=str(self.directory), pending_elite_generations=lambda *args: [],
            replay_owned_files=lambda *args: None, replay_link_archives=lambda *args: None,
            replay_legacy_archives=lambda *args: None,
            replay_card_reflections=lambda *args: None, _update_briefing_via_llm=None, generate_prompt_questions=None,
            replay_photo_archives=lambda *args: None, _elite_ideas_image_data_url=lambda *args: "",
            _elite_ideas_image_url=lambda *args: "")
        names = {"JobCreateResp", "JobStatusResp", "create_pdf_job", "get_pdf_job", "get_pdf_job_result", "_run_knowledge_tree_job"}
        if startup: names |= {"_start_elite_history_replay", "_stop_elite_history_replay"}
        source = __import__("gateway_route_source").parse_gateway(ROOT)
        selected = ast.Module(body=[node for node in source.body if getattr(node, "name", None) in names], type_ignores=[])
        from run.api import gateway_schemas
        namespace.update({name: getattr(gateway_schemas, name) for name in names if hasattr(gateway_schemas, name)})
        namespace.setdefault("router", namespace["app"])
        exec(compile(selected, str(ROOT / "run/server.py"), "exec"), namespace)
        return app

    def test_actual_pdf_route_delivers_history_without_phone_and_phone_retry_uses_same_rows(self):
        identity = "server-before-phone"
        metadata = self.metadata("超过旧接口限制的中文课堂文件名😀" * 10 + ".pdf")
        with TestClient(self.server_app()) as client:
            response = client.post("/v1/pdf/jobs", data={"user_id": 1, "request_id": identity,
                "source_file_name": metadata["file_name"], "source_file_path": metadata["file_path"], "source_upload_date": metadata["upload_date"]},
                files={"file": ("upload.pdf", b"pdf", "application/pdf")})
            self.assertEqual(response.status_code, 200, response.text)
            job = response.json()["jobId"]
        tree_id, source_id = self.record(identity)
        history = self.backend.get("/api/v1/knowledge-maps/summary", params={"user_id": 1}).json()
        restored = next(row for row in history if row["id"] == tree_id)
        self.assertEqual(restored["file_name"], metadata["file_name"])
        self.assertEqual(restored["source_doc_id"], source_id)
        self.assertEqual(self.backend.get(f"/api/v1/knowledge-maps/{tree_id}", params={"user_id": 1}).json()["map_json"], self.store.result(job, 1))
        self.assertEqual(self.backend.get(f"/api/v1/knowledge-maps/{tree_id}", params={"user_id": 2}).status_code, 404)
        source = self.backend.post("/api/v1/source-documents", json={**metadata, "user_id": 1, "client_request_id": identity, "processed_status": "Pending"})
        self.assertEqual(source.json()["id"], source_id)
        phone = self.backend.post("/api/v1/knowledge-maps", json={"user_id": 1, "source_doc_id": source_id,
            "client_request_id": hashlib.sha256(identity.encode()).hexdigest(), "map_json": self.store.result(job, 1), "created_at": "2026-10-03T08:00:00Z"})
        self.assertEqual(phone.json()["id"], tree_id)
        self.assertTrue((self.store._path(job) / "history_receipt.json").is_file())
        self.assertEqual(self.calls, 1)
        other_job = self.job(identity, owner=2)
        self.assertTrue(deliver_pdf_tree(self.store, other_job))
        self.assertNotEqual(self.record(identity, 2)[0], tree_id)

    def test_offline_then_lost_history_response_replays_after_restart_without_overwriting_user_edits(self):
        identity = "lost-history-response"
        job = self.job(identity)
        path = self.store._path(job)
        original = (path / "result.json").read_bytes()
        self.offline = True
        self.assertFalse(try_deliver_pdf_tree(self.store, job))
        self.assertFalse((path / "history_receipt.json").exists())
        self.offline = False
        self.lose_map_response = True
        self.assertFalse(try_deliver_pdf_tree(self.store, job))
        tree_id, source_id = self.record(identity)
        revised = {"title": "用户后续编辑", "content": "保留新内容", "children": []}
        self.backend.put(f"/api/v1/knowledge-maps/{tree_id}", json={"map_json": revised})
        self.backend.put(f"/api/v1/source-documents/{source_id}", params={"user_id": 1}, json={"processed_status": "Done", "file_name": "edited document"})
        restored = PdfJobStore(self.store.directory)
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(lambda _: deliver_pdf_tree(restored, job), range(2)))
        self.assertEqual(outcomes, [True, True])
        self.assertEqual(self.record(identity), (tree_id, source_id))
        actual = self.backend.get(f"/api/v1/knowledge-maps/{tree_id}", params={"user_id": 1}).json()
        self.assertEqual(actual["map_json"], revised)
        source = self.backend.get(f"/api/v1/source-documents/{source_id}", params={"user_id": 1}).json()
        self.assertEqual(source["processed_status"], "Done")
        self.assertEqual(source["file_name"], "edited document")
        self.assertEqual((path / "result.json").read_bytes(), original)
        self.assertEqual((path / "input.pdf").read_bytes(), b"pdf")
        self.assertEqual(self.calls, 1)

    def test_deleted_source_and_tree_receipts_prevent_late_replay_resurrection(self):
        identity = "delete-history-tree"
        job = self.job(identity)
        self.assertTrue(deliver_pdf_tree(self.store, job))
        tree_id, source_id = self.record(identity)
        (self.store._path(job) / "history_receipt.json").unlink()  # Simulate acknowledgement lost locally.
        self.assertEqual(self.backend.delete(f"/api/v1/knowledge-maps/{tree_id}").status_code, 200)
        self.assertTrue(deliver_pdf_tree(self.store, job))
        deleted = self.store._path(job) / "history_deleted.json"
        self.assertEqual(json.loads(deleted.read_text())["reason"], "tree_deleted")
        self.assertTrue(deliver_pdf_tree(PdfJobStore(self.store.directory), job))
        self.assertEqual(self.backend.get(f"/api/v1/knowledge-maps/{tree_id}", params={"user_id": 1}).status_code, 404)
        second_identity = "delete-history-source"
        second = self.job(second_identity)
        source = self.backend.post("/api/v1/source-documents", json={**self.metadata(), "user_id": 1, "client_request_id": second_identity, "processed_status": "Pending"}).json()["id"]
        self.assertEqual(self.backend.delete(f"/api/v1/source-documents/{source}", params={"user_id": 1}).status_code, 200)
        self.assertTrue(deliver_pdf_tree(self.store, second))
        self.assertEqual(json.loads((self.store._path(second) / "history_deleted.json").read_text())["reason"], "source_deleted")
        self.assertTrue((self.store._path(second) / "result.json").is_file())

    def test_old_scoped_metadata_free_result_can_gain_source_evidence_without_replacing_edits(self):
        identity = "metadata-backfill"
        job = self.job(identity, metadata=False)
        self.assertTrue(deliver_pdf_tree(self.store, job))
        tree_id, source_id = self.record(identity)
        self.assertIsNone(source_id)
        revised = {"title": "later edit", "content": "keep", "children": []}
        self.backend.put(f"/api/v1/knowledge-maps/{tree_id}", json={"map_json": revised})
        metadata = self.metadata()
        self.assertEqual(self.store.submit(io.BytesIO(b"pdf"), "upload.pdf", 1, identity, source_metadata=metadata), job)
        self.assertTrue(deliver_pdf_tree(self.store, job))
        self.assertEqual(self.record(identity)[0], tree_id)
        self.assertIsNotNone(self.record(identity)[1])
        self.assertEqual(self.backend.get(f"/api/v1/knowledge-maps/{tree_id}", params={"user_id": 1}).json()["map_json"], revised)
        self.store.submit(io.BytesIO(b"pdf"), "upload.pdf", 1, identity, source_metadata={**metadata, "upload_date": "2026-10-03"})
        self.assertEqual(self.store._request(job, internal=True)[1]["source_metadata"]["upload_date"], "2026-09-01")
        with self.assertRaises(PdfJobConflict):
            self.store.submit(io.BytesIO(b"pdf"), "upload.pdf", 1, identity, source_metadata={**metadata, "file_path": "different source"})
        legacy = self.store.submit(io.BytesIO(b"unknown"), "old.pdf")
        self.store.run(legacy, self.generator)
        self.assertFalse(deliver_pdf_tree(self.store, legacy))
        self.assertIsNone(self.store._request(legacy, internal=True)[1]["user_id"])
        self.assertFalse((self.store._path(legacy) / "history_receipt.json").exists())

    def test_startup_replays_committed_tree_and_protocol_missing_receipt_keeps_original(self):
        identity = "startup-history"
        job = self.job(identity)
        self.strip_source_protocol = True
        self.assertFalse(try_deliver_pdf_tree(self.store, job))
        self.assertFalse((self.store._path(job) / "history_receipt.json").exists())
        self.strip_source_protocol = False
        self.store = PdfJobStore(self.store.directory)
        with TestClient(self.server_app(startup=True)):
            import time
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not (self.store._path(job) / "history_receipt.json").exists():
                time.sleep(0.02)
            self.assertTrue((self.store._path(job) / "history_receipt.json").is_file())
        self.assertIsNotNone(self.record(identity)[0])
        self.assertEqual(self.calls, 1)

    def test_replay_rotates_past_malformed_result_and_damaged_ack_without_erasing_originals(self):
        jobs = [self.job(f"fair-history-{index}", metadata=False) for index in range(13)]
        ordered = sorted(jobs)
        broken = self.store._path(ordered[0]) / "result.json"
        broken.write_text("{malformed", encoding="utf-8")
        damaged = self.store._path(ordered[1]) / "history_receipt.json"
        damaged.write_text("{interrupted receipt", encoding="utf-8")
        replay_pdf_history(self.store)
        replay_pdf_history(self.store)
        self.assertTrue((self.store._path(ordered[-1]) / "history_receipt.json").is_file())
        self.assertEqual(broken.read_text(), "{malformed")
        self.assertEqual(damaged.read_text(), "{interrupted receipt")
        self.assertEqual((broken.parent / "input.pdf").read_bytes(), b"pdf")
        self.assertEqual((damaged.parent / "input.pdf").read_bytes(), b"pdf")
        metadata_job = self.job("damaged-source-receipt")
        self.assertTrue(deliver_pdf_tree(self.store, metadata_job))
        receipt_path = self.store._path(metadata_job) / "history_receipt.json"
        original_receipt = json.loads(receipt_path.read_text())
        for wrong_hash in ("malformed", "0" * 64):
            receipt_path.write_text(json.dumps({**original_receipt, "source_metadata_sha256": wrong_hash}), encoding="utf-8")
            damaged_bytes = receipt_path.read_bytes()
            posts = len(self.transport_posts)
            self.assertFalse(try_deliver_pdf_tree(self.store, metadata_job))
            self.assertEqual(receipt_path.read_bytes(), damaged_bytes)
            self.assertEqual(len(self.transport_posts), posts)
            self.assertEqual((receipt_path.parent / "input.pdf").read_bytes(), b"pdf")


if __name__ == "__main__":
    unittest.main(verbosity=2)

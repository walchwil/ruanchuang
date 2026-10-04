"""Actual audio route and durable files; only remote ASR is replaced."""
import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
from types import SimpleNamespace
from typing import Optional
import unittest
from unittest.mock import patch
from urllib.parse import urlparse
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.testclient import TestClient
from jose import jwt
from DB.auth import secure_routes
from run.services import meeting_transcriptions as storage


def attach_meeting_routes(app, directory, transcribe):
    uploads = directory / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    names = {"meeting_transcribe", "_transcribe_temporary"}
    source = ast.parse((ROOT / "run/api/activities.py").read_text(encoding="utf-8"))
    selected = [node for node in source.body if getattr(node, "name", None) in names]
    if {node.name for node in selected} != names: raise RuntimeError("Actual audio route inventory changed")
    namespace = dict(router=app, asyncio=asyncio, UploadFile=UploadFile, File=File, Form=Form, HTTPException=HTTPException,
        Optional=Optional, project_root=str(directory), UPLOAD_DIR=str(uploads), os=os, uuid=uuid, shutil=shutil,
        transcribe_owned_audio=storage.transcribe_owned_audio, transcribe_audio_file=transcribe)
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(ROOT / "run/api/activities.py"), "exec"), namespace)
    return namespace


def attach_meeting_recovery(app, directory, transcribe, asyncio_api=asyncio):
    from run.services.pdf_jobs import PdfJobStore
    from run.services.pdf_derivatives import PdfDerivativeStore
    from gateway_route_source import parse_gateway
    def noop(*args, **kwargs): pass
    namespace = dict(app=app, asyncio=asyncio_api, project_root=str(directory),
        PDF_JOBS=PdfJobStore(directory / "unused-trees"), PDF_DERIVATIVES=PdfDerivativeStore(directory / "unused-pdf"),
        ELITE_IDEAS_DIR=str(directory / "unused-elite"), pending_elite_generations=lambda _: [],
        pending_meeting_transcriptions=storage.pending_meeting_transcriptions,
        resume_meeting_transcription=storage.resume_meeting_transcription, transcribe_audio_file=transcribe,
        replay_owned_files=noop, replay_link_archives=noop, replay_photo_archives=noop, replay_legacy_archives=noop,
        replay_card_reflections=noop, replay_pdf_history=noop, _elite_ideas_image_data_url=noop, _elite_ideas_image_url=noop,
        _update_briefing_via_llm=noop, generate_prompt_questions=noop, _build_daily_brief_create_payload=noop,
        handout_to_markdown=noop)
    names = {"_start_elite_history_replay", "_stop_elite_history_replay"}
    selected = [node for node in parse_gateway(ROOT).body if getattr(node, "name", None) in names]
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(ROOT / "run/server.py"), "exec"), namespace)
    return namespace


class MeetingTranscriptionCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.database_files = tempfile.TemporaryDirectory(prefix="meeting-sql-", dir=ROOT / "data/test")
        os.environ["DATABASE_URL"] = "sqlite:///" + (Path(cls.database_files.name) / "check.sqlite").as_posix()
        sys.path.insert(0, str(ROOT / "Learning_DB-master"))
        from trusted_client import TestClient as ServiceClient
        from main import app
        from database import engine, SessionLocal, UserInformation
        cls.engine = engine
        cls.backend_context = ServiceClient(app)
        cls.backend = cls.backend_context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=1, email="meeting-1@test"), UserInformation(id=2, email="meeting-2@test")])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.backend_context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.database_files.cleanup()

    def setUp(self):
        from database import SessionLocal, MeetingMemo, MeetingMemoTombstone
        with SessionLocal() as db:
            db.query(MeetingMemo).delete()
            db.query(MeetingMemoTombstone).delete()
            db.commit()
        self.sql_offline, self.lose_sql_receipt = False, False
        current = self
        class Session:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, url, *, json, timeout):
                if current.sql_offline: raise OSError("isolated SQL outage")
                response = current.backend.post(urlparse(url).path, json=json)
                if current.lose_sql_receipt and response.status_code == 200:
                    current.lose_sql_receipt = False
                    raise OSError("SQL committed but receipt lost")
                return response
        self.enterContext(patch.object(storage, "api_base_url", return_value="http://meeting.test/api/v1"))
        self.enterContext(patch.object(storage, "requests_session_for_url", side_effect=lambda _: Session()))
        self.temporary = tempfile.TemporaryDirectory(prefix="meeting-check-", dir=ROOT / "data/test")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.calls = []
        def transcribe(path):
            self.calls.append(Path(path).read_bytes())
            return {"status": "success", "minutes": "## 会议主题\n完整纪要", "processing_time": 1.5}
        self.app = FastAPI()
        self.namespace = attach_meeting_routes(self.app, self.root, transcribe)
        self.enterContext(patch.dict(os.environ, {"JWT_SECRET_KEY": "isolated-meeting-check-signing-key"}))
        secure_routes(self.app, gateway=True)
        self.client = self.enterContext(TestClient(self.app))

    def post(self, owner=1, identity="meeting", body=b"durable audio", legacy=False, duration=0, course=""):
        token = jwt.encode({"sub": f"meeting-{owner}@test", "user_id": owner, "exp": 4102444800},
            os.environ["JWT_SECRET_KEY"], algorithm="HS256")
        return self.client.post("/meeting_transcribe", headers={"Authorization": "Bearer " + token},
            data={} if legacy else {"user_id": owner, "client_request_id": identity, "duration": duration, "course_name": course},
            files={"file": ("original.wav", body)})

    def archive(self, owner=1, identity="meeting"):
        return self.root / f"data/meeting_transcriptions/user{owner}_{identity}/accepted.json"

    def test_lost_response_and_fresh_namespace_reuse_committed_result(self):
        first = self.post()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["audio_sha256"], hashlib.sha256(b"durable audio").hexdigest())
        self.namespace["transcribe_audio_file"] = lambda _: self.fail("committed result regenerated")
        self.assertEqual(self.post().json(), first.json())
        app = FastAPI()
        attach_meeting_routes(app, self.root, lambda _: self.fail("fresh route regenerated"))
        secure_routes(app, gateway=True)
        with TestClient(app) as client:
            previous, self.client = self.client, client
            try: self.assertEqual(self.post().json(), first.json())
            finally: self.client = previous
        self.assertEqual(len(self.calls), 1)

    def test_concurrent_same_request_and_unrelated_request_do_not_block_event_loop(self):
        started, release = threading.Event(), threading.Event()
        original = self.namespace["transcribe_audio_file"]
        def blocked(path):
            if "_meeting" in path:
                started.set()
                if not release.wait(10): raise RuntimeError("test gate timed out")
            return original(path)
        self.namespace["transcribe_audio_file"] = blocked
        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(self.post)
            try:
                self.assertTrue(started.wait(5))
                repeated = pool.submit(self.post)
                unrelated = pool.submit(self.post, 1, "other")
                self.assertEqual(unrelated.result(5).status_code, 200)
                release.set()
                self.assertEqual(first.result(5).json(), repeated.result(5).json())
            finally: release.set()
        self.assertEqual(len(self.calls), 2)

    def test_input_reuse_and_account_scope_preserve_originals(self):
        self.assertEqual(self.post().status_code, 200)
        with patch.object(storage, "require_space", side_effect=OSError("reserve exhausted")):
            self.assertEqual(self.post().status_code, 200)  # Existing result needs no second audio copy.
            self.assertEqual(self.post(identity="no-space").status_code, 503)
        self.assertFalse(self.archive(identity="no-space").exists())
        with patch.object(storage, "require_space", side_effect=HTTPException(507, "storage reserve")):
            self.assertEqual(self.post(identity="no-reserve").status_code, 507)
        self.assertEqual(self.post(body=b"different audio").status_code, 409)
        self.assertEqual((self.archive().parent / "original.wav").read_bytes(), b"durable audio")
        self.assertEqual(self.post(2, body=b"other account audio").status_code, 503)  # Global SQL memo IDs cannot cross owners.
        other = self.post(2, identity="other-account", body=b"other account audio")
        self.assertEqual(other.status_code, 200)
        self.assertEqual(other.json()["user_id"], 2)
        self.assertEqual(self.client.post("/meeting_transcribe", files={"file": ("a.wav", b"audio")}).status_code, 401)
        token = jwt.encode({"sub": "one", "user_id": 1, "exp": 4102444800}, os.environ["JWT_SECRET_KEY"], algorithm="HS256")
        attack = self.client.post("/meeting_transcribe", headers={"Authorization": "Bearer " + token},
            data={"user_id": 2, "client_request_id": "attack"}, files={"file": ("a.wav", b"audio")})
        self.assertEqual(attack.status_code, 403)

    def test_incomplete_response_and_corrupt_input_or_result_are_not_success(self):
        self.namespace["transcribe_audio_file"] = lambda _: {"status": "success", "minutes": ""}
        self.assertEqual(self.post().status_code, 503)
        audio = self.archive().parent / "original.wav"
        audio.write_bytes(b"corrupt")
        self.assertEqual(self.post().status_code, 503)
        self.assertEqual(audio.read_bytes(), b"corrupt")
        self.namespace["transcribe_audio_file"] = lambda _: {"status": "success", "minutes": "good"}
        self.assertEqual(self.post(identity="complete").status_code, 200)
        archive = self.archive(identity="complete")
        body = json.loads(archive.read_text(encoding="utf-8"))
        body["result"]["minutes"] = "uncommitted change"
        archive.write_text(json.dumps(body))
        self.assertEqual(self.post(identity="complete").status_code, 503)
        self.assertIn("uncommitted change", archive.read_text(encoding="utf-8"))

    def test_failed_acceptance_retains_unconfirmed_original_and_failed_result_retains_request(self):
        atomic = storage._atomic_write_json
        with patch.object(storage, "_atomic_write_json", side_effect=OSError("disk full")):
            self.assertEqual(self.post().status_code, 503)
        self.assertFalse(self.archive().exists())
        self.assertEqual(self.post(body=b"changed before retry").status_code, 409)
        self.assertEqual(self.post().status_code, 200)
        def fail_result(path, body):
            if "result" in body: raise OSError("result write failed")
            return atomic(path, body)
        with patch.object(storage, "_atomic_write_json", side_effect=fail_result):
            self.assertEqual(self.post(identity="failed-result").status_code, 503)
        self.assertNotIn("result", json.loads(self.archive(identity="failed-result").read_text(encoding="utf-8")))
        self.assertEqual(self.post(identity="failed-result").status_code, 200)
        self.assertFalse(list(self.root.rglob("*.pending")))

    def test_legacy_response_and_temporary_cleanup_remain_compatible(self):
        result = self.post(legacy=True)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(set(result.json()), {"status", "minutes", "processing_time"})
        self.assertEqual(list((self.root / "uploads").iterdir()), [])
        self.assertEqual(self.post(identity="../escape").status_code, 422)
        self.assertEqual(self.post(body=b"").status_code, 409)

    def test_sql_outage_restart_without_phone_and_lost_receipt_preserve_later_edits(self):
        self.sql_offline = True
        self.assertEqual(self.post().status_code, 503)
        self.assertIn("result", json.loads(self.archive().read_text(encoding="utf-8")))
        self.assertEqual(storage.pending_meeting_transcriptions(self.root), [str(self.archive())])
        self.sql_offline, self.lose_sql_receipt = False, True
        with self.assertRaises(OSError): storage.resume_meeting_transcription(self.archive(), lambda _: self.fail("ASR repeated"))
        current = self.backend.get("/api/v1/meeting-memos/meeting", params={"user_id": 1}).json()
        edited = self.backend.post("/api/v1/meeting-memos", json={**current, "topic": "later edit", "minutes_markdown": "edited body"})
        self.assertEqual(edited.status_code, 200, edited.text)
        storage.resume_meeting_transcription(self.archive(), lambda _: self.fail("ASR repeated"))
        self.assertEqual(self.backend.get("/api/v1/meeting-memos/meeting", params={"user_id": 1}).json(), edited.json())
        self.assertEqual(storage.pending_meeting_transcriptions(self.root), [])
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(len(self.calls), 1)

    def test_delete_before_generation_and_after_sql_commit_prevents_all_recreations(self):
        payload = {"id": "meeting", "user_id": 1, "minutes_markdown": "old"}
        deleted = self.backend.delete("/api/v1/meeting-memos/meeting", params={"user_id": 1})
        self.assertEqual(deleted.status_code, 200, deleted.text)
        response = self.post()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "deleted")
        for url in ("/api/v1/meeting-memos", "/api/v1/meeting-memos/initial"):
            receipt = self.backend.post(url, json=payload)
            self.assertEqual(receipt.status_code, 410, receipt.text)
            self.assertEqual(receipt.json()["detail"], {"id": "meeting", "user_id": 1, "deleted": True})
        self.assertEqual(self.backend.get("/api/v1/meeting-memos/meeting", params={"user_id": 1}).status_code, 404)
        self.assertEqual(self.post(2).json()["status"], "success")
        self.assertEqual(self.backend.delete("/api/v1/meeting-memos/meeting", params={"user_id": 2}).status_code, 200)
        self.assertEqual(self.post(2).json()["status"], "deleted")

    def test_accepted_input_without_result_resumes_and_corrupt_evidence_does_not_block_other_jobs(self):
        self.namespace["transcribe_audio_file"] = lambda _: (_ for _ in ()).throw(OSError("ASR unavailable"))
        self.assertEqual(self.post().status_code, 503)
        self.assertNotIn("result", json.loads(self.archive().read_text(encoding="utf-8")))
        self.namespace["transcribe_audio_file"] = lambda _: {"status": "success", "minutes": "## 会议主题\n恢复"}
        storage.resume_meeting_transcription(self.archive(), self.namespace["transcribe_audio_file"])
        self.assertEqual(self.backend.get("/api/v1/meeting-memos/meeting", params={"user_id": 1}).json()["topic"], "恢复")
        self.sql_offline = True
        self.assertEqual(self.post(identity="other").status_code, 503)
        self.archive().write_text("corrupt evidence", encoding="utf-8")
        self.assertEqual(storage.pending_meeting_transcriptions(self.root), [str(self.archive(identity="other"))])
        self.sql_offline = False
        storage.resume_meeting_transcription(self.archive(identity="other"), lambda _: self.fail("ASR repeated"))
        self.assertEqual(self.archive().read_text(encoding="utf-8"), "corrupt evidence")

    def test_parallel_initial_publication_delete_and_upsert_use_transaction_lock(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            payload = {"id": "race", "user_id": 1, "minutes_markdown": "body"}
            calls = [pool.submit(self.backend.post, "/api/v1/meeting-memos/initial", json=payload),
                pool.submit(self.backend.delete, "/api/v1/meeting-memos/race", params={"user_id": 1}),
                pool.submit(self.backend.post, "/api/v1/meeting-memos", json=payload)]
            self.assertTrue(all(call.result(10).status_code in {200, 410} for call in calls))
        self.assertEqual(self.backend.get("/api/v1/meeting-memos/race", params={"user_id": 1}).status_code, 404)
        self.assertEqual(self.backend.post("/api/v1/meeting-memos/initial", json=payload).status_code, 410)

    def test_actual_startup_rotates_past_failed_jobs_and_completes_accepted_inputs_without_phone(self):
        original = self.namespace["transcribe_audio_file"]
        self.namespace["transcribe_audio_file"] = lambda _: (_ for _ in ()).throw(OSError("ASR offline"))
        for identity in ("a-failing", "b-failing", "c-recover", "d-recover"):
            self.assertEqual(self.post(identity=identity).status_code, 503)
        def transcribe(path):
            if "failing" in path: raise OSError("ASR remains unavailable")
            return original(path)
        app = FastAPI()
        async def quick_sleep(seconds): await asyncio.sleep(.02)
        accelerated = SimpleNamespace(create_task=asyncio.create_task, to_thread=asyncio.to_thread,
            gather=asyncio.gather, sleep=quick_sleep, CancelledError=asyncio.CancelledError)
        attach_meeting_recovery(app, self.root, transcribe, accelerated)
        with TestClient(app):
            import time
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                history = self.backend.get("/api/v1/meeting-memos", params={"user_id": 1}).json()
                if {item["id"] for item in history} == {"c-recover", "d-recover"}: break
                time.sleep(.02)
            else: self.fail("Actual startup recovery starved valid accepted meeting inputs")
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(self.archive(identity="a-failing").exists())
        self.assertTrue(self.archive(identity="b-failing").exists())

    def test_parser_matches_shared_android_golden_cases(self):
        cases = json.loads((ROOT / "help_stu_agent/app/src/test/resources/meeting_minutes_golden.json").read_text(encoding="utf-8"))
        for case in cases:
            self.assertEqual(storage.parse_meeting_minutes(case["raw"]), case["expected"])

    def test_acceptance_preserves_metadata_and_invalid_sql_ack_never_completes(self):
        import httpx
        self.sql_offline = True
        self.assertEqual(self.post(duration=45, course="课堂😀").status_code, 503)
        self.sql_offline = False
        class WrongAck:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, url, **kwargs):
                return httpx.Response(200, json={"id": "meeting", "user_id": True}, request=httpx.Request("POST", url))
        with patch.object(storage, "requests_session_for_url", side_effect=lambda _: WrongAck()):
            self.assertEqual(self.post().status_code, 503)
        self.assertNotIn("delivery", json.loads(self.archive().read_text(encoding="utf-8")))
        storage.resume_meeting_transcription(self.archive(), lambda _: self.fail("ASR repeated"))
        memo = self.backend.get("/api/v1/meeting-memos/meeting", params={"user_id": 1}).json()
        self.assertEqual(memo["duration"], 45)
        self.assertEqual(memo["course_name"], "课堂😀")
        self.assertEqual(memo["audio_file_name"], "original.wav")
        self.assertEqual(memo["audio_file_size"], len(b"durable audio"))
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__": unittest.main()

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
from typing import Optional
import unittest
from unittest.mock import patch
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


class MeetingTranscriptionCheck(unittest.TestCase):
    def setUp(self):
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

    def post(self, owner=1, identity="meeting", body=b"durable audio", legacy=False):
        token = jwt.encode({"sub": f"meeting-{owner}@test", "user_id": owner, "exp": 4102444800},
            os.environ["JWT_SECRET_KEY"], algorithm="HS256")
        return self.client.post("/meeting_transcribe", headers={"Authorization": "Bearer " + token},
            data={} if legacy else {"user_id": owner, "client_request_id": identity}, files={"file": ("original.wav", body)})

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
        other = self.post(2, body=b"other account audio")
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
        body = json.loads(archive.read_text())
        body["result"]["minutes"] = "uncommitted change"
        archive.write_text(json.dumps(body))
        self.assertEqual(self.post(identity="complete").status_code, 503)
        self.assertIn("uncommitted change", archive.read_text())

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
        self.assertNotIn("result", json.loads(self.archive(identity="failed-result").read_text()))
        self.assertEqual(self.post(identity="failed-result").status_code, 200)
        self.assertFalse(list(self.root.rglob("*.pending")))

    def test_legacy_response_and_temporary_cleanup_remain_compatible(self):
        result = self.post(legacy=True)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(set(result.json()), {"status", "minutes", "processing_time"})
        self.assertEqual(list((self.root / "uploads").iterdir()), [])
        self.assertEqual(self.post(identity="../escape").status_code, 422)
        self.assertEqual(self.post(body=b"").status_code, 409)


if __name__ == "__main__": unittest.main()

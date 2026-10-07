"""Real persistent files/routes and native process locks; cloud tree generation is a substitute."""

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse
from trusted_client import TestClient
from pydantic import BaseModel
from run.services.pdf_jobs import PdfJobConflict, PdfJobStore
from run.services.pdf_derivatives import PdfDerivativeStore
from run.services.pdf_workflows import PdfWorkflowStore


class PdfJobsCheck(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="pdf-jobs-", dir=ROOT / "data/test")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.store = PdfJobStore(self.directory / "jobs")
        self.calls = []

    def generator(self, content, *, filename):
        self.calls.append((content, filename))
        return {"tree": {"id": "root", "title": "原有知识树", "content": "same", "children": []}}

    def routes(self, startup=False):
        app = FastAPI()
        namespace = dict(pending_meeting_transcriptions=lambda *args: [], app=app, Optional=Optional, BaseModel=BaseModel, asyncio=asyncio,
            BackgroundTasks=BackgroundTasks, UploadFile=UploadFile, File=File, Form=Form, Query=Query,
            HTTPException=HTTPException, JSONResponse=JSONResponse, PDF_JOBS=self.store,
            PDF_WORKFLOWS=PdfWorkflowStore(self.store),
            PdfJobConflict=PdfJobConflict, process_bytes_to_knowledge_tree=self.generator,
            PDF_DERIVATIVES=PdfDerivativeStore(self.directory / "derivatives"),
            _build_daily_brief_create_payload=lambda body: body, handout_to_markdown=lambda body: "",
            project_root=str(self.directory), ELITE_IDEAS_DIR=str(self.directory),
            replay_owned_files=lambda *args: None, replay_link_archives=lambda *args: None,
            replay_photo_archives=lambda *args: None, replay_legacy_archives=lambda *args: None,
            replay_card_reflections=lambda *args: None, _update_briefing_via_llm=lambda *args: None,
            pending_elite_generations=lambda *args: [],
            generate_prompt_questions=lambda *args: None, _elite_ideas_image_data_url=lambda *args: "",
            _elite_ideas_image_url=lambda *args: "", try_deliver_pdf_tree=lambda *args: False, replay_pdf_history=lambda *args: None)
        names = {"JobCreateResp", "JobStatusResp", "create_pdf_job", "get_pdf_job", "get_pdf_job_result", "_run_knowledge_tree_job"}
        if startup:
            names |= {"_start_elite_history_replay", "_stop_elite_history_replay"}
        source = __import__("gateway_route_source").parse_gateway(ROOT)
        selected = ast.Module(body=[node for node in source.body if getattr(node, "name", None) in names], type_ignores=[])
        from run.api import gateway_schemas
        namespace.update({name: getattr(gateway_schemas, name) for name in names if hasattr(gateway_schemas, name)})
        namespace.setdefault("router", namespace["app"])
        exec(compile(selected, str(ROOT / "run/server.py"), "exec"), namespace)
        return app

    def test_actual_routes_preserve_payloads_account_scope_and_same_request_after_restart(self):
        with TestClient(self.routes()) as client:
            def post(user=7, data=b"pdf", identity="same"):
                return client.post("/v1/pdf/jobs", data={"user_id": user, "request_id": identity},
                    files={"file": ("upload.pdf", data, "application/pdf")})
            first = post()
            self.assertEqual(first.status_code, 200, first.text)
            job = first.json()["jobId"]
            self.assertEqual(post().json()["jobId"], job)
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(post(data=b"changed").status_code, 409)
            other = post(user=8).json()["jobId"]
            self.assertNotEqual(other, job)
            self.assertEqual(client.get(f"/v1/pdf/jobs/{job}").status_code, 404)
            self.assertEqual(client.get(f"/v1/pdf/jobs/{job}", params={"user_id": 8}).status_code, 404)
            self.assertEqual(client.get(f"/v1/pdf/jobs/{job}/result", params={"user_id": 8}).status_code, 404)
            self.assertEqual(client.get(f"/v1/pdf/jobs/{job}", params={"user_id": 7}).json(),
                {"jobId": job, "status": "done", "progress": 1.0, "error": None})
            expected = client.get(f"/v1/pdf/jobs/{job}/result", params={"user_id": 7}).json()
            self.assertEqual(expected["title"], "原有知识树")
            legacy = client.post("/v1/pdf/jobs", files={"file": ("old.pdf", b"legacy", "application/pdf")}).json()["jobId"]
            self.assertEqual(client.get(f"/v1/pdf/jobs/{legacy}").status_code, 200)
            self.assertIsNone(json.loads((self.store._path(legacy) / "request.json").read_text())["user_id"])
            self.assertEqual(post(data=b"").status_code, 400)
            self.assertEqual(client.post("/v1/pdf/jobs", data={"user_id": 7}, files={"file": ("u.pdf", b"pdf", "application/pdf")}).status_code, 422)
        self.store = PdfJobStore(self.directory / "jobs")  # No previous process memory.
        with TestClient(self.routes()) as client:
            self.assertEqual(client.get(f"/v1/pdf/jobs/{job}/result", params={"user_id": 7}).json(), expected)
            self.assertEqual(len(self.calls), 3)

    def test_streaming_submission_and_interrupted_request_commit_preserve_original(self):
        data = b"pdf" * (1024 * 1024)
        class BoundedInput(io.BytesIO):
            def read(self, size=-1):
                assert 0 < size <= 64 * 1024
                return super().read(size)
        from run.services.pdf_jobs import _atomic_write_json
        def interrupted(path, value):
            if Path(path).name == "request.json":
                raise OSError("request commit interrupted")
            _atomic_write_json(path, value)
        with patch("run.services.pdf_jobs._atomic_write_json", side_effect=interrupted):
            with self.assertRaises(OSError):
                self.store.submit(BoundedInput(data), "large.pdf", 7, "large")
        self.assertEqual(self.store.pending_ids(), [])
        original = next((self.directory / "jobs").glob("*/input.pdf"))
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(), hashlib.sha256(data).hexdigest())
        with self.assertRaises(PdfJobConflict):
            self.store.submit(io.BytesIO(b"other"), "large.pdf", 7, "large")
        job = self.store.submit(BoundedInput(data), "large.pdf", 7, "large")
        self.assertEqual(self.store.pending_ids(), [job])
        self.assertFalse(list(original.parent.glob("upload-*.pending")))

    def test_actual_startup_recovers_queued_and_inflight_jobs_without_a_phone_resubmission(self):
        queued = self.store.submit(io.BytesIO(b"one"), "one.pdf", 7, "one")
        inflight = self.store.submit(io.BytesIO(b"two"), "two.pdf", 8, "two")
        self.store._state(self.store._path(inflight), status="llm", progress=0.3)
        self.store = PdfJobStore(self.directory / "jobs")
        with TestClient(self.routes(startup=True)) as client:
            import time
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if all(self.store.status(job, user)["status"] == "done" for job, user in [(queued, 7), (inflight, 8)]):
                    break
                time.sleep(0.02)
            self.assertEqual(len(self.calls), 2)
            self.assertEqual(client.get(f"/v1/pdf/jobs/{queued}/result", params={"user_id": 7}).status_code, 200)
            self.assertEqual(self.store.status(inflight, 8)["status"], "done")
        self.assertEqual(self.store.pending_ids(), [])

    @unittest.skipUnless(os.name == "nt", "Windows replacement sharing behavior")
    def test_status_retries_transient_windows_sharing_error_but_reports_damaged_or_denied_files(self):
        job = self.store.submit(io.BytesIO(b"pdf"), "u.pdf", 7, "sharing")
        self.store.run(job, self.generator)
        result_path = self.store._path(job) / "result.json"
        read = Path.read_text
        attempts = []
        def transient(path, *args, **kwargs):
            if path == result_path:
                attempts.append(path)
                if len(attempts) == 1: raise PermissionError("atomic replacement in progress")
            return read(path, *args, **kwargs)
        with patch.object(Path, "read_text", transient):
            self.assertEqual(self.store.status(job, 7)["status"], "done")
        self.assertEqual(len(attempts), 2)
        def denied(path, *args, **kwargs):
            if path == result_path: raise PermissionError("persistent denial")
            return read(path, *args, **kwargs)
        with patch.object(Path, "read_text", denied), self.assertRaises(PermissionError):
            self.store.status(job, 7)
        result_path.write_text('{"broken":', encoding="utf-8")
        with self.assertRaises(ValueError): self.store.status(job, 7)

    def test_result_commit_before_state_commit_restores_without_repeating_the_model(self):
        job = self.store.submit(io.BytesIO(b"pdf"), "u.pdf", 7, "receipt")
        from run.services.pdf_jobs import _atomic_write_json
        def failed_state(path, value):
            if Path(path).name == "state.json" and value.get("status") == "done":
                raise OSError("state acknowledgement interrupted")
            _atomic_write_json(path, value)
        with patch("run.services.pdf_jobs._atomic_write_json", side_effect=failed_state):
            with self.assertRaises(OSError):
                self.store.run(job, self.generator)
        restored = PdfJobStore(self.directory / "jobs")
        self.assertEqual(restored.status(job, 7)["status"], "done")
        expected = restored.result(job, 7)
        restored.run(job, lambda *args, **kwargs: self.fail("Completed tree was generated twice"))
        self.assertEqual(restored.result(job, 7), expected)
        self.assertEqual(len(self.calls), 1)

    def test_duplicate_post_returns_while_generation_is_running_and_threads_generate_once(self):
        job = self.store.submit(io.BytesIO(b"pdf"), "u.pdf", 7, "concurrent")
        entered, release = threading.Event(), threading.Event()
        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test release timeout")
            return self.generator(*args, **kwargs)
        with ThreadPoolExecutor(max_workers=3) as executor:
            running = executor.submit(self.store.run, job, blocked)
            self.assertTrue(entered.wait(3))
            try:
                duplicate = executor.submit(self.store.submit, io.BytesIO(b"pdf"), "u.pdf", 7, "concurrent")
                self.assertEqual(duplicate.result(timeout=3), job)
                self.assertFalse(running.done())
                second = executor.submit(PdfJobStore(self.directory / "jobs").run, job, self.generator)
            finally:
                release.set()
            running.result(timeout=3)
            second.result(timeout=3)
        self.assertEqual(len(self.calls), 1)

    def test_failed_generation_retries_same_job_and_malformed_originals_are_never_claimed(self):
        job = self.store.submit(io.BytesIO(b"pdf"), "u.pdf", 7, "retry")
        def offline(*args, **kwargs):
            raise OSError("cloud unavailable")
        with self.assertRaises(OSError):
            self.store.run(job, offline)
        self.assertEqual(self.store.status(job, 7)["status"], "error")
        self.assertEqual(self.store.pending_ids(), [])
        self.assertEqual(self.store.submit(io.BytesIO(b"pdf"), "u.pdf", 7, "retry"), job)
        self.store.run(job, self.generator)
        path = self.store._path(job)
        result = path / "result.json"
        result.write_text('{"tree":"broken"}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.run(job, self.generator)
        self.assertEqual(result.read_text(), '{"tree":"broken"}')
        self.assertEqual((path / "input.pdf").read_bytes(), b"pdf")
        self.assertEqual(len(self.calls), 1)
        request_path = path / "request.json"
        corrupted = json.loads(request_path.read_text())
        corrupted["user_id"] = 8
        request_path.write_text(json.dumps(corrupted))
        with self.assertRaises(ValueError):
            self.store.status(job, 8)
        self.assertEqual(self.store.pending_ids(), [])
        self.assertEqual(json.loads(request_path.read_text())["user_id"], 8)  # No auto-repair/guess.

    def test_two_real_processes_share_native_lock_and_one_completed_tree(self):
        job = self.store.submit(io.BytesIO(b"pdf"), "u.pdf", 7, "processes")
        script = """
import sys, time
from pathlib import Path
from run.services.pdf_jobs import PdfJobStore
def generator(content, *, filename):
    with Path(sys.argv[3]).open('a') as output: output.write('generated\\n')
    time.sleep(0.2)
    return {'tree': {'id':'root', 'title':'same'}}
PdfJobStore(sys.argv[1]).run(sys.argv[2], generator)
"""
        log = self.directory / "model-calls.txt"
        arguments = [sys.executable, "-c", script, str(self.directory / "jobs"), job, str(log)]
        processes = [subprocess.Popen(arguments, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0) for _ in range(2)]
        try:
            for process in processes:
                output, errors = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, errors.decode(errors="replace"))
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        self.assertEqual(log.read_text().splitlines(), ["generated"])
        self.assertEqual(PdfJobStore(self.directory / "jobs").result(job, 7)["id"], "root")


if __name__ == "__main__":
    unittest.main(verbosity=2)

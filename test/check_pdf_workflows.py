"""Real durable files, actual HTTP/JWT routes and bounded dispatch; substitute cloud interpretation."""
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import FastAPI
from fastapi.testclient import TestClient
from run.services.pdf_jobs import PdfJobStore, PdfJobConflict
from run.services.pdf_workflows import PdfWorkflowStore, PdfWorkflowDispatcher
from run.services.elite_ideas_persistence import _atomic_write_json
from run.api import pdf_workflows as routes


class PdfWorkflowCheck(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pdf-workflows-", dir=ROOT / "data/test")
        self.addCleanup(self.temp.cleanup)
        self.inputs = PdfJobStore(Path(self.temp.name) / "jobs")
        self.store = PdfWorkflowStore(self.inputs)
        self.calls = []
        self.metadata = dict(file_name="lesson.pdf", file_path="content://original", upload_date="2026-10-07")

    def submit(self, identity="one", owner=7, body=b"original pdf"):
        return self.store.submit(io.BytesIO(body), "upload.pdf", owner, identity, self.metadata)

    def runner(self, job, stage, request):
        self.calls.append((job, stage))
        return {"stage": stage, "owner": request["user_id"]}

    def wait(self, condition, dispatcher=None):
        deadline = time.monotonic() + 6
        while not condition():
            if dispatcher: dispatcher.tick()
            if time.monotonic() >= deadline: self.fail("Timed out waiting for stage evidence")
            time.sleep(.01)

    def test_independent_results_publish_while_tree_remains_blocked_and_admission_is_bounded(self):
        job = self.submit()
        blocked = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        guard = threading.Lock()
        running = 0
        peak = 0
        def runner(job, stage, request):
            nonlocal running, peak
            with guard:
                running += 1
                peak = max(peak, running)
            try:
                if stage == "tree":
                    blocked.set()
                    if not release.wait(6): raise TimeoutError("tree test blocked")
                return self.runner(job, stage, request)
            finally:
                with guard: running -= 1
        dispatcher = PdfWorkflowDispatcher(self.store, runner)
        try:
            dispatcher.tick()
            self.assertTrue(blocked.wait(2))
            self.wait(lambda: self.store.result(job, 7, "elite") is not None and self.store.result(job, 7, "brief") is not None, dispatcher)
            self.assertIsNone(self.store.result(job, 7, "tree"))
            self.assertEqual(self.store.status(job, 7)["progress"], .75)
            self.assertLessEqual(peak, 2)
            self.assertLessEqual(len(dispatcher.active), 2)
            release.set()
            self.wait(lambda: self.store.status(job, 7)["status"] == "done", dispatcher)
        finally:
            release.set()
            dispatcher.pool.shutdown(wait=True)

    def test_failure_retries_only_its_stage_after_restart_and_never_blocks_siblings(self):
        job = self.submit()
        self.store.run(job, "handout", self.runner)
        def failure(*args): raise ConnectionError("cloud unavailable")
        with self.assertRaises(ConnectionError): self.store.run(job, "elite", failure)
        self.store.run(job, "brief", self.runner)
        self.store.run(job, "tree", self.runner)
        restarted = PdfWorkflowStore(PdfJobStore(self.inputs.directory))
        self.assertEqual(restarted.status(job, 7)["stages"]["elite"]["status"], "retry")
        self.assertTrue(restarted.result(job, 7, "brief"))
        self.assertNotIn((job, "elite"), restarted.ready())
        file = self.inputs._path(job) / "workflow-elite.json"
        state = json.loads(file.read_text())
        _atomic_write_json(str(file), {**state, "retry_at": 0})
        for stage in ("tree", "handout", "brief", "elite"):
            restarted.run(job, stage, self.runner)
        self.assertEqual([stage for _, stage in self.calls], ["handout", "brief", "tree", "elite"])
        self.assertEqual(restarted.status(job, 7)["status"], "done")

    def test_damaged_stage_retains_evidence_and_other_ready_branches_still_advance(self):
        job = self.submit()
        damaged = self.inputs._path(job) / "workflow-tree.json"
        damaged.write_text("{broken", encoding="utf-8")
        self.store.run(job, "handout", self.runner)
        self.store.run(job, "elite", self.runner)
        self.assertEqual(self.store.status(job, 7)["stages"]["tree"]["status"], "unavailable")
        self.assertIn((job, "brief"), self.store.ready())
        self.assertNotIn((job, "tree"), self.store.ready())
        self.assertEqual(damaged.read_text(), "{broken")

    def test_same_request_ownership_conflict_dependency_and_interrupted_receipt(self):
        job = self.submit()
        self.assertEqual(job, self.submit())
        with self.assertRaises(PdfJobConflict): self.submit(body=b"changed")
        with self.assertRaises(FileNotFoundError): self.store.status(job, 8)
        self.store.run(job, "elite", self.runner)
        self.assertFalse(self.calls)
        self.assertEqual(self.store.ready(), [(job, "tree"), (job, "handout")])
        path = self.inputs._path(job)
        self.inputs.run(job, lambda *args, **kwargs: {"tree": {"title": "committed"}})
        def runner(job, stage, request):
            return self.inputs.result(job, request["user_id"])
        self.store.run(job, "tree", runner)
        self.assertEqual(self.store.result(job, 7, "tree"), {"title": "committed"})
        self.assertTrue(self.store.managed("tree", job))
        request = self.inputs._request(job, 7)[1]
        elite = f"user7_one_{request['sha256'][:16]}_elite_generation.json"
        self.assertTrue(self.store.managed("elite", elite))
        self.assertFalse(self.store.managed("meeting", "unrelated"))
        self.assertTrue((path / "input.pdf").exists())

    def test_actual_http_routes_return_prompt_acceptance_and_enforce_jwt_account_scope(self):
        app = FastAPI()
        app.include_router(routes.router)
        from DB.auth import secure_routes, signing_key
        from jose import jwt
        env = dict(JWT_SECRET_KEY="workflow-test-only-signing-key-2026", ENVIRONMENT="test")
        blocked, release = threading.Event(), threading.Event()
        def runner(job, stage, request):
            if stage == "tree":
                blocked.set()
                if not release.wait(6): raise TimeoutError("tree test blocked")
            return self.runner(job, stage, request)
        def token(owner):
            return jwt.encode(dict(sub=f"user{owner}", user_id=owner, exp=int(time.time()) + 60), signing_key(), algorithm="HS256")
        with patch.dict(os.environ, env), patch.object(routes, "PDF_WORKFLOWS", self.store), patch.object(routes, "_run_pdf_workflow_stage", runner):
            secure_routes(app, gateway=True)
            try:
                with TestClient(app) as client:
                    headers = {"Authorization": "Bearer " + token(7)}
                    data = {"user_id": 7, "request_id": "http", "source_file_name": "lesson.pdf",
                            "source_file_path": "content://original", "source_upload_date": "2026-10-07"}
                    started = time.monotonic()
                    response = client.post("/v1/pdf/workflows", data=data, files={"file": ("upload.pdf", b"pdf", "application/pdf")}, headers=headers)
                    self.assertEqual(response.status_code, 202, response.text)
                    self.assertLess(time.monotonic() - started, 2)
                    job = response.json()["jobId"]
                    self.assertTrue(blocked.wait(2))
                    self.assertEqual(client.post("/v1/pdf/workflows", data=data, files={"file": ("upload.pdf", b"pdf", "application/pdf")}, headers=headers).json()["jobId"], job)
                    self.wait(lambda: self.store.result(job, 7, "handout") is not None)
                    completed = client.get(f"/v1/pdf/workflows/{job}/results/handout", headers=headers)
                    self.assertEqual(completed.status_code, 200, completed.text)
                    self.assertEqual(client.get(f"/v1/pdf/workflows/{job}/results/tree", headers=headers).status_code, 409)
                    foreign = {"Authorization": "Bearer " + token(8)}
                    self.assertEqual(client.get(f"/v1/pdf/workflows/{job}", headers=foreign).status_code, 404)
                    self.assertEqual(client.get(f"/v1/pdf/workflows/{job}?user_id=7", headers=foreign).status_code, 403)
                    self.assertEqual(client.get(f"/v1/pdf/workflows/{job}/results/handout", headers=foreign).status_code, 404)
                    self.assertEqual(client.get(f"/v1/pdf/workflows/{job}").status_code, 401)
                    release.set()
                    self.wait(lambda: self.store.status(job, 7)["status"] == "done")
            finally:
                release.set()
                if hasattr(routes, "_dispatcher"): routes._dispatcher.pool.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()

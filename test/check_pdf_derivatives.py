"""Real derivative routes/files/history DB; model and HTTP transport use substitutes.

All temporary files stay on D. No cloud model or configured database is contacted.
"""
import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import List, Optional
import unittest
from unittest.mock import patch
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, Response, UploadFile
from trusted_client import TestClient
from pydantic import BaseModel
from run.services.pdf_derivatives import PdfDerivativeStore
from run.services.pdf_jobs import PdfJobConflict, PdfJobStore
from run.services.pdf_workflows import PdfWorkflowStore
from skill.briefing_storage import load_latest_handout, to_minimal_daily_brief_response


def daily_payload(full):
    return {key: full[key] for key in ("user_id", "created_at", "posterior_insight", "key_concepts", "origin")}


def child_generate(directory, job):
    def generator(path, **kwargs):
        with open(Path(directory) / "calls.txt", "a", encoding="utf-8") as output:
            output.write("generated\n")
        time.sleep(0.25)
        kwargs["commit_result"]({"sections": [], "created_at": "2026-09-01T08:00:00Z"})
    PdfDerivativeStore(directory).run_handout(job, generator)


class PdfDerivativeCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="pdf-derivatives-", dir=ROOT / "data/test")
        cls.root = Path(cls.temporary.name)
        os.environ["DATABASE_URL"] = "sqlite:///" + (cls.root / "history.sqlite").as_posix()
        sys.path.insert(0, str(ROOT / "Learning_DB-master"))
        from main import app
        from database import engine, SessionLocal, UserInformation
        cls.engine = engine
        cls.backend_context = TestClient(app)
        cls.backend = cls.backend_context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=1, email="derivative-one", name="one"), UserInformation(id=2, email="derivative-two", name="two")])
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
        self.store = PdfDerivativeStore(self.directory)
        self.handout_calls = 0
        self.brief_calls = 0
        self.offline = False
        self.lose_card_response = False
        self.lose_daily_response = False
        self.strip_protocol = False
        current = self
        class Session:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, url, *, json, timeout):
                if current.offline: raise OSError("history offline")
                response = current.backend.post(urlparse(url).path, json=json)
                if (url.endswith("/create") and current.lose_card_response) or (url.endswith("/daily-briefs") and current.lose_daily_response):
                    current.lose_card_response = current.lose_daily_response = False
                    response.raise_for_status()
                    raise OSError("committed but response lost")
                if current.strip_protocol and response.status_code == 200:
                    import httpx
                    body = response.json()
                    body.pop("request_version", None)
                    return httpx.Response(200, json=body, request=httpx.Request("POST", url))
                return response
        self.addCleanup(patch.stopall)
        patch("run.services.pdf_derivatives.api_base_url", return_value="http://history.test/api/v1").start()
        patch("run.services.pdf_derivatives.requests_session_for_url", side_effect=lambda url: Session()).start()
        patch.dict(os.environ, {"LEARNING_DB_DISABLE": "0"}).start()

    def handout(self, path, *, filename, archive_directory, commit_result):
        self.handout_calls += 1
        self.assertEqual(Path(path).read_bytes(), b"pdf")
        commit_result({"meta": {"title": "existing product"}, "sections": [], "created_at": "2026-09-01T08:00:00Z"})
        return {"archived_at": str(Path(archive_directory) / "private.json")}

    def brief(self, **kwargs):
        self.brief_calls += 1
        return {"user_id": kwargs["user_id"], "posterior_insight": "existing idea", "key_concepts": "existing lesson",
            "created_at": "2026-09-01T08:00:00Z", "prompt_questions": ["why"], "origin": "PDF"}

    def loader(self, **kwargs):
        return load_latest_handout(handout_dir=str(self.store.handouts), **kwargs)

    def make_brief(self, identity, owner=1):
        job = self.store.submit_handout(io.BytesIO(b"pdf"), "upload.pdf", owner, identity,
            {"file_name": "原课堂😀.pdf", "file_path": "content://original/" + "资料" * 100, "upload_date": "2026-09-01"})
        name = self.store.run_handout(job, self.handout)
        self.assertEqual(self.store.submit_brief(owner, identity, name, self.loader), job)
        response = self.store.run_brief(job, self.brief, to_minimal_daily_brief_response)
        return job, name, response

    def routes(self, startup=False):
        app = FastAPI()
        namespace = dict(pending_meeting_transcriptions=lambda *args: [], app=app, Optional=Optional, List=List, BaseModel=BaseModel, asyncio=asyncio,
            BackgroundTasks=BackgroundTasks, UploadFile=UploadFile, File=File, Form=Form, Query=Query,
            HTTPException=HTTPException, Response=Response, PDF_DERIVATIVES=self.store,
            PdfJobConflict=PdfJobConflict, process_pdf_to_handout=self.handout,
            handout_to_markdown=lambda body: "# handout", load_latest_handout_from_storage=self.loader,
            process_handout_to_daily_brief_for_db=self.brief, to_minimal_daily_brief_response=to_minimal_daily_brief_response,
            _build_daily_brief_create_payload=daily_payload, time=time, os=os,
            project_root=str(self.directory), ELITE_IDEAS_DIR=str(self.directory), pending_elite_generations=lambda *args: [],
            PDF_JOBS=PdfJobStore(self.directory / "trees"),
            PDF_WORKFLOWS=PdfWorkflowStore(PdfJobStore(self.directory / "trees")),
            replay_owned_files=lambda *args: None, replay_link_archives=lambda *args: None,
            replay_legacy_archives=lambda *args: None,
            replay_card_reflections=lambda *args: None, _update_briefing_via_llm=None, generate_prompt_questions=None,
            replay_photo_archives=lambda *args: None, _elite_ideas_image_data_url=lambda *args: "",
            _elite_ideas_image_url=lambda *args: "", replay_pdf_history=lambda *args: None)
        names = {"DailyBriefMinimalResponse", "generate_handout", "upload_pdf_generate_daily_brief", "_run_handout_job", "_run_pdf_brief_job"}
        if startup: names |= {"_start_elite_history_replay", "_stop_elite_history_replay"}
        source = __import__("gateway_route_source").parse_gateway(ROOT)
        from run.api import gateway_schemas
        namespace.update({name: getattr(gateway_schemas, name) for name in names if hasattr(gateway_schemas, name)})
        namespace.setdefault("router", namespace["app"])
        exec(compile(ast.Module(body=[n for n in source.body if getattr(n, "name", None) in names], type_ignores=[]), str(ROOT / "run/server.py"), "exec"), namespace)
        return app

    def test_actual_routes_lost_responses_restart_conflicts_and_history(self):
        with TestClient(self.routes()) as client:
            def upload(user=1, data=b"pdf"):
                return client.post("/generate_handout", data={"user_id": user, "request_id": "route-history"},
                    files={"file": ("upload.pdf", data, "application/pdf")})
            first = upload()
            self.assertEqual(first.status_code, 204, first.text)
            self.assertEqual(first.headers["X-PDF-Request-Version"], "1")
            name = first.headers["X-Handout-Filename"]
            self.assertEqual(upload().headers["X-Handout-Filename"], name)
            self.assertEqual(upload(data=b"changed").status_code, 409)
            other = upload(2)
            self.assertEqual(other.status_code, 204, other.text)
            self.assertNotEqual(other.headers["X-Handout-Filename"], name)
            body = {"user_id": 1, "request_id": "route-history", "handout_filename": name}
            first_brief = client.post("/upload_pdf_generate_daily_brief", data=body)
            self.assertEqual(first_brief.status_code, 200, first_brief.text)
            self.assertEqual(first_brief.headers["X-PDF-Request-Version"], "1")
            self.assertEqual(client.post("/upload_pdf_generate_daily_brief", data={**body, "user_id": 2}).status_code, 422)
            self.assertEqual(client.post("/upload_pdf_generate_daily_brief", data={**body, "handout_filename": "user1_other_handout.json"}).status_code, 409)
        self.store = PdfDerivativeStore(self.directory)
        with TestClient(self.routes()) as client:
            self.assertEqual(client.post("/upload_pdf_generate_daily_brief", data=body).json(), first_brief.json())
        self.assertEqual((self.handout_calls, self.brief_calls), (2, 1))
        restored = self.backend.get("/api/v1/knowledge-cards/route-history_card", params={"user_id": 1})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["raw_json"], first_brief.json())

    def test_domain_generator_commits_before_archive_failure_and_reuses_result(self):
        # Execute the current domain function without importing its live model client.
        namespace = dict(time=time, os=os, json=json, datetime=datetime, timezone=timezone,
            extract_text_with_structure=lambda *args, **kwargs: "pdf text",
            generate_handout_json=lambda *args, **kwargs: '{"sections":[]}',
            save_handout_local=lambda *args, **kwargs: (_ for _ in ()).throw(OSError("archive unavailable")))
        source = ast.parse((ROOT / "skill/lecture_handout_generator.py").read_text(encoding="utf-8"))
        exec(compile(ast.Module(body=[n for n in source.body if getattr(n, "name", None) == "process_pdf_to_handout"], type_ignores=[]), "domain.py", "exec"), namespace)
        job = self.store.submit_handout(io.BytesIO(b"pdf"), "upload.pdf", 1, "archive-failure")
        with self.assertRaises(OSError): self.store.run_handout(job, namespace["process_pdf_to_handout"])
        path, _ = self.store.inputs._request(job, internal=True)
        self.assertTrue((path / "handout_result.json").exists())
        self.store = PdfDerivativeStore(self.directory)
        name = self.store.run_handout(job, lambda *a, **kw: self.fail("committed model must not run twice"))
        self.assertTrue((self.store.handouts / name).is_file())

    def test_snapshot_missing_export_reuses_input_changed_input_rejects_and_bad_evidence_retained(self):
        job, name, original = self.make_brief("snapshot-input")
        export = self.store.handouts / name
        accepted = export.read_bytes()
        export.unlink()
        self.assertEqual(self.store.submit_brief(1, "snapshot-input", name, self.loader), job)
        self.assertEqual(self.store.run_brief(job, self.brief, to_minimal_daily_brief_response), original)
        export.write_text('{"changed":true}', encoding="utf-8")
        with self.assertRaises(PdfJobConflict): self.store.submit_brief(1, "snapshot-input", name, self.loader)
        export.write_bytes(accepted)
        path, _ = self.store._brief_request(job)
        result = path / "result.json"
        result.write_text('{"damaged":true}', encoding="utf-8")
        with self.assertRaises(ValueError): self.store.run_brief(job, self.brief, to_minimal_daily_brief_response)
        self.assertEqual(result.read_text(), '{"damaged":true}')
        self.assertEqual(self.brief_calls, 1)

    def test_offline_lost_history_ack_and_later_reflection_preserved(self):
        identity = "lost-card-ack"
        job, _, _ = self.make_brief(identity)
        self.offline = True
        self.assertFalse(self.store.try_deliver_brief(job, daily_payload))
        self.offline = False
        self.lose_card_response = True
        self.assertFalse(self.store.try_deliver_brief(job, daily_payload))
        card = self.backend.get(f"/api/v1/knowledge-cards/{identity}_card", params={"user_id": 1}).json()
        self.assertEqual(card["pdf_display_name"], "原课堂😀.pdf")
        edited = self.backend.post("/api/v1/knowledge-cards", json={**card, "raw_json": {"User_reflect": "later edit"}})
        self.assertEqual(edited.status_code, 200, edited.text)
        from database import SessionLocal, DailyBriefRequest
        with SessionLocal() as db:
            daily_id = db.get(DailyBriefRequest, (1, identity)).daily_brief_id
        record = self.backend.get(f"/api/v1/daily-briefs/{daily_id}").json()
        self.backend.put(f"/api/v1/daily-briefs/{record['id']}", json={"User_reflect": "later daily edit"})
        restored = PdfDerivativeStore(self.directory)
        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertEqual(list(executor.map(lambda _: restored.deliver_brief(job, daily_payload), range(2))), [True, True])
        self.assertEqual(self.backend.get(f"/api/v1/knowledge-cards/{identity}_card", params={"user_id": 1}).json()["raw_json"], {"User_reflect": "later edit"})
        self.assertEqual(self.backend.get(f"/api/v1/daily-briefs/{record['id']}").json()["User_reflect"], "later daily edit")
        self.assertEqual(len(list(restored._brief_path(job).glob("history_receipt.json"))), 1)
        exported = Path(restored.export_brief(job))
        full = json.loads(exported.read_text(encoding="utf-8"))
        self.assertEqual(full["daily_brief_id"], record["id"])
        full["User_reflect"] = "later file edit"
        exported.write_text(json.dumps(full), encoding="utf-8")
        restored.replay(daily_payload)
        self.assertEqual(json.loads(exported.read_text(encoding="utf-8"))["User_reflect"], "later file edit")

    def test_daily_deletion_after_lost_ack_blocks_resurrection(self):
        job, _, _ = self.make_brief("deleted-daily")
        self.lose_daily_response = True
        self.assertFalse(self.store.try_deliver_brief(job, daily_payload))
        from database import SessionLocal, DailyBriefRequest
        with SessionLocal() as db:
            daily = db.get(DailyBriefRequest, (1, "deleted-daily")).daily_brief_id
        self.assertEqual(self.backend.delete(f"/api/v1/daily-briefs/{daily}", params={"user_id": 1}).status_code, 200)
        self.assertTrue(self.store.deliver_brief(job, daily_payload))
        self.assertTrue((self.store._brief_path(job) / "history_deleted.json").exists())
        self.assertEqual(self.backend.get("/api/v1/knowledge-cards/deleted-daily_card", params={"user_id": 1}).status_code, 404)

    def test_wrong_protocol_or_damaged_metadata_keeps_pending_records(self):
        job, _, _ = self.make_brief("protocol-check")
        self.strip_protocol = True
        self.assertFalse(self.store.try_deliver_brief(job, daily_payload))
        path = self.store._brief_path(job)
        self.assertFalse((path / "history_receipt.json").exists())
        intent = json.loads((path / "request.json").read_text(encoding="utf-8"))
        intent["source_metadata"]["file_name"] = "tampered"
        (path / "request.json").write_text(json.dumps(intent), encoding="utf-8")
        with self.assertRaises(ValueError): self.store.run_brief(job, self.brief, to_minimal_daily_brief_response)
        self.assertTrue((path / "result.json").exists())

    def test_startup_recovers_accepted_handout_and_brief_without_phone(self):
        job = self.store.submit_handout(io.BytesIO(b"pdf"), "upload.pdf", 1, "startup-handout")
        with TestClient(self.routes(startup=True)):
            deadline = time.monotonic() + 5
            while not list(self.store.handouts.glob("*_handout.json")) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(list(self.store.handouts.glob("*_handout.json")))
        name = self.store.handout_name(self.store.inputs._request(job, internal=True)[1])
        self.store.submit_brief(1, "startup-handout", name, self.loader)
        with TestClient(self.routes(startup=True)):
            deadline = time.monotonic() + 5
            while not (self.store._brief_path(job) / "history_receipt.json").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue((self.store._brief_path(job) / "history_receipt.json").exists())
        self.assertEqual((self.handout_calls, self.brief_calls), (1, 1))

    def test_rotation_past_bad_receipts_and_two_process_generation_lock(self):
        for index in range(13):
            path = self.store._brief_path(f"{index:064x}")
            path.mkdir(parents=True)
            (path / "result.json").write_text("{}", encoding="utf-8")
        visited = set()
        with patch.object(self.store, "export_brief", side_effect=lambda job: visited.add(job)):
            self.store.replay(daily_payload)
            self.store.replay(daily_payload)
        self.assertEqual(len(visited), 13)
        job = self.store.submit_handout(io.BytesIO(b"pdf"), "upload.pdf", 1, "process-lock")
        children = [subprocess.Popen([sys.executable, __file__, "--child", str(self.directory), job], stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        for child in children:
            try:
                output, errors = child.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate()
                raise
            self.assertEqual(child.returncode, 0, errors.decode(errors="replace"))
        self.assertEqual((self.directory / "calls.txt").read_text().splitlines(), ["generated"])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child_generate(sys.argv[2], sys.argv[3])
    else:
        unittest.main()

"""Actual SparkyLink route + durable service with a temporary Learning_DB API.

Only generation is substituted. All files/databases are created under D:/oppo_edu_app/data/test.
This does not start the full model service or contact a cloud model.
"""

import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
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
from fastapi import BackgroundTasks, FastAPI, HTTPException
from trusted_client import TestClient
from pydantic import BaseModel, Field
from run.services.sparky_history import generate_owned_link, try_persist_link_archive, replay_link_archives, _active


class SparkyGenerationHistoryCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = ROOT / "data/test"
        directory.mkdir(parents=True, exist_ok=True)
        cls.temporary = tempfile.TemporaryDirectory(prefix="sparky-generation-", dir=directory)
        cls.root = Path(cls.temporary.name)
        os.environ["DATABASE_URL"] = "sqlite:///" + (cls.root / "db.sqlite").as_posix()
        sys.path.insert(0, str(ROOT / "Learning_DB-master"))
        from main import app
        from database import engine, SessionLocal, UserInformation
        cls.engine = engine
        cls.backend_context = TestClient(app)
        cls.backend = cls.backend_context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=1, email="one@test", name="one"), UserInformation(id=2, email="two@test", name="two")])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.backend_context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.temporary.cleanup()

    def test_route_retry_lost_delivery_restart_and_account_history(self):
        calls = []
        def generator(**kwargs):
            calls.append(kwargs)
            return {"briefing": {"posterior_insight": "insight", "key_concepts": "complete result"}}
        unavailable = True
        backend = self.backend
        class Session:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, url, json, timeout):
                if unavailable: raise OSError("Learning_DB unavailable")
                return backend.post("/api/v1/sparky-links", json=json)
        app = FastAPI()
        namespace = {"app": app, "Optional": Optional, "BaseModel": BaseModel, "Field": Field,
            "BackgroundTasks": BackgroundTasks, "HTTPException": HTTPException, "asyncio": asyncio,
            "generate_owned_link": generate_owned_link, "try_persist_link_archive": try_persist_link_archive,
            "process_sparklink_brief": generator, "project_root": str(self.root)}
        source = __import__("gateway_route_source").parse_gateway(ROOT)
        names = {"SparkLinkBriefRequest", "api_generate_sparklink_brief"}
        extracted = ast.Module(body=[n for n in source.body if getattr(n, "name", None) in names], type_ignores=[])
        from run.api import gateway_schemas
        namespace.update({name: getattr(gateway_schemas, name) for name in names if hasattr(gateway_schemas, name)})
        namespace.setdefault("router", namespace["app"])
        exec(compile(extracted, str(ROOT / "run/server.py"), "exec"), namespace)
        request = {"date_a": "2026-09-01", "date_b": "2026-09-02", "user_id": 1,
            "client_request_id": "owned-job", "force_regen": True, "save_to_file": False, "mock": True}
        with patch("run.services.sparky_history.requests_session_for_url", return_value=Session()), TestClient(app) as client:
            first = client.post("/generate_sparklink_brief", json=request)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()["id"], "owned-job")
            path = self.root / "data/sparky_history/user1_owned-job.json"
            self.assertTrue(path.exists())  # Durable even when save_to_file=False and backend delivery fails.
            self.assertFalse(path.with_suffix(".receipt").exists())
            self.assertEqual(client.post("/generate_sparklink_brief", json=request).json(), first.json())
            self.assertEqual(len(calls), 1)
            # The worker can replay after losing all in-memory request state.
            unavailable = False
            replay_link_archives(self.root)
            self.assertTrue(path.with_suffix(".receipt").exists())
            remote = backend.get("/api/v1/sparky-links/owned-job", params={"user_id": 1})
            self.assertEqual(remote.status_code, 200, remote.text)
            self.assertEqual(remote.json()["concepts"], "complete result")
            self.assertEqual(backend.get("/api/v1/sparky-links/owned-job", params={"user_id": 2}).status_code, 404)
            self.assertEqual(client.post("/generate_sparklink_brief", json={**request, "date_b": "2026-09-03"}).status_code, 409)
            self.assertEqual(client.post("/generate_sparklink_brief", json={**request, "client_request_id": "../escape"}).status_code, 422)
            # Legacy callers retain the original two-field response and generation options.
            legacy = {k: v for k, v in request.items() if k != "client_request_id"}
            result = client.post("/generate_sparklink_brief", json=legacy)
            self.assertEqual(result.json(), {"posterior_insight": "insight", "key_concepts": "complete result"})
        self.assertFalse(_active)

    def test_concurrent_retry_uses_one_complete_archive_and_failed_atomic_write_returns_no_receipt(self):
        import threading
        started = threading.Event()
        release = threading.Event()
        calls = []
        request = {"date_a": "2026-09-01", "date_b": "2026-09-02", "user_id": 2,
            "client_request_id": "concurrent-job", "force_regen": True, "save_to_file": False, "mock": True}
        def generator(**kwargs):
            calls.append(kwargs)
            started.set()
            self.assertTrue(release.wait(5))
            return {"briefing": {"posterior_insight": "same", "key_concepts": "stable"}}
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(generate_owned_link, request, self.root, generator)
            self.assertTrue(started.wait(5))
            second = pool.submit(generate_owned_link, request, self.root, generator)
            release.set()
            self.assertEqual(first.result(5), second.result(5))
        self.assertEqual(len(calls), 1)
        self.assertFalse(_active)
        failed_request = {**request, "client_request_id": "failed-archive"}
        with patch("run.services.sparky_history._atomic_write_json", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                generate_owned_link(failed_request, self.root, generator)
        self.assertFalse((self.root / "data/sparky_history/user2_failed-archive.json").exists())
        self.assertFalse(_active)

    def test_native_lock_deduplicates_two_worker_processes(self):
        import subprocess
        import time
        root = self.root / "two-processes"
        root.mkdir()
        script = r"""
import json, sys, time
from pathlib import Path
from run.services.sparky_history import generate_owned_link
root = Path(sys.argv[1])
(root / (sys.argv[2] + '.ready')).write_text('ready')
request = {'date_a':'2026-09-01','date_b':'2026-09-02','user_id':2,'client_request_id':'process-job',
    'force_regen':True,'save_to_file':False,'mock':True}
def generator(**kwargs):
    with (root / 'calls.log').open('a') as stream: stream.write('generated\n')
    deadline = time.monotonic() + 10
    while not (root / 'release').exists():
        if time.monotonic() > deadline: raise RuntimeError('test release timed out')
        time.sleep(.02)
    return {'briefing':{'posterior_insight':'one result','key_concepts':'same body'}}
print(json.dumps(generate_owned_link(request, root, generator)[0], sort_keys=True))
"""
        processes = []
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            first = subprocess.Popen([sys.executable, "-c", script, str(root), "first"], cwd=ROOT,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, creationflags=flags)
            processes.append(first)
            deadline = time.monotonic() + 8
            while not (root / "calls.log").exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue((root / "calls.log").exists())
            second = subprocess.Popen([sys.executable, "-c", script, str(root), "second"], cwd=ROOT,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, creationflags=flags)
            processes.append(second)
            while not (root / "second.ready").exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue((root / "second.ready").exists())
            time.sleep(.3)
            self.assertEqual((root / "calls.log").read_text().splitlines(), ["generated"])
            (root / "release").write_text("release")
            output = []
            for process in processes:
                stdout, stderr = process.communicate(timeout=8)
                self.assertEqual(process.returncode, 0, stderr)
                output.append(json.loads(stdout))
            self.assertEqual(output[0], output[1])
            self.assertEqual((root / "calls.log").read_text().splitlines(), ["generated"])
        finally:
            (root / "release").write_text("release")
            for process in processes:
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()

"""Four durable PDF stages: tree || handout -> (elite || brief).

This is deliberately a fixed dependency graph, not an Agent framework. Model
functions and their existing idempotent archives remain the execution boundary.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import re
import threading
import time

from run.services.elite_ideas_persistence import _atomic_write_json, _hash_json_obj
from run.services.pdf_jobs import _read_job_json
from run.services.sparky_history import _archive_lock, _generation_lock

STAGES = ("tree", "handout", "brief", "elite")


class PdfWorkflowStore:
    def __init__(self, inputs):
        self.inputs = inputs

    @staticmethod
    def _identity(request):
        return {key: request[key] for key in ("job_id", "user_id", "request_id", "sha256")}

    def submit(self, stream, filename, owner, request_id, metadata):
        if type(owner) is not int or owner <= 0 or not isinstance(request_id, str) or len(request_id) > 59:
            raise ValueError("Workflow requires an account and request ID of at most 59 characters")
        job = self.inputs.submit(stream, filename, owner, request_id, source_metadata=metadata)
        path, request = self.inputs._request(job, owner)
        marker = path / "workflow.json"
        with _generation_lock(str(marker)), _archive_lock(marker):
            if not marker.exists():
                _atomic_write_json(str(marker), {"version": 1, **self._identity(request)})
            self._request(job, owner)
        return job

    def _request(self, job, owner=None, *, internal=False):
        path, request = self.inputs._request(job, owner, internal=internal)
        marker = _read_job_json(path / "workflow.json")
        if marker.get("version") != 1 or request["user_id"] is None or any(
                marker.get(key) != value for key, value in self._identity(request).items()):
            raise ValueError("Invalid PDF workflow identity; retained for repair")
        return path, request

    def _stage(self, path, request, stage):
        if stage not in STAGES:
            raise FileNotFoundError("stage not found")
        file = path / f"workflow-{stage}.json"
        if not file.exists():
            return {"status": "queued", "attempts": 0, "retry_at": 0, "error": None}
        state = _read_job_json(file)
        if state.get("version") != 1 or state.get("stage") != stage or any(
                state.get(key) != value for key, value in self._identity(request).items()):
            raise ValueError("Invalid PDF stage identity; retained")
        if state.get("status") not in {"running", "retry", "done"} or type(state.get("attempts")) is not int or state["attempts"] < 1:
            raise ValueError("Invalid PDF stage state; retained")
        if not isinstance(state.get("retry_at"), (float, int)):
            raise ValueError("Invalid PDF stage retry time; retained")
        if state["status"] == "done" and (not isinstance(state.get("result"), dict) or
                state.get("result_sha256") != _hash_json_obj(state["result"])):
            raise ValueError("Damaged PDF stage result; retained")
        return state

    def status(self, job, owner):
        path, request = self._request(job, owner)
        stages = {}
        for stage in STAGES:
            try:
                state = self._stage(path, request, stage)
                stages[stage] = {key: state[key] for key in ("status", "attempts", "retry_at", "error")}
            except (OSError, ValueError, KeyError, TypeError):
                # Damaged evidence in one stage must not hide other committed results.
                stages[stage] = {"status": "unavailable", "attempts": 0, "retry_at": 0, "error": "Stage evidence unavailable; retained for repair"}
        count = sum(state["status"] == "done" for state in stages.values())
        return {"version": 1, "jobId": job, "userId": owner, "requestId": request["request_id"],
                "pdfSha256": request["sha256"], "status": "done" if count == len(STAGES) else "processing",
                "progress": count / len(STAGES), "stages": stages}

    def result(self, job, owner, stage):
        path, request = self._request(job, owner)
        state = self._stage(path, request, stage)
        return state["result"] if state["status"] == "done" else None

    def managed(self, kind, identity):
        if kind == "elite":
            match = re.fullmatch(r"user([1-9]\d*)_(.+)_([a-f0-9]{16})_elite_generation\.json", identity)
            if not match:
                return False
            identity = hashlib.sha256(f"{match[1]}|{match[2]}".encode()).hexdigest()
        if kind not in STAGES:
            return False
        return (self.inputs._path(identity) / "workflow.json").exists()

    def ready(self):
        # ponytail: scan accepted workflow markers; move admission to SQL when volume warrants it.
        ready = []
        for marker in sorted(self.inputs.directory.glob("*/workflow.json"), key=lambda p: p.stat().st_mtime):
            try:
                path, request = self._request(marker.parent.name, internal=True)
                for stage in STAGES:
                    try:
                        state = self._stage(path, request, stage)
                        if state["status"] == "done" or state["retry_at"] > time.time():
                            continue
                        if stage in {"brief", "elite"} and self._stage(path, request, "handout")["status"] != "done":
                            continue
                        ready.append((request["job_id"], stage))
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
            except (OSError, ValueError, KeyError, TypeError):
                continue
        # Keep a document's independent roots adjacent; the dispatch cursor rotates
        # across documents and branches instead of admitting every long tree first.
        return ready

    def run(self, job, stage, runner):
        path, request = self._request(job, internal=True)
        file = path / f"workflow-{stage}.json"
        with _generation_lock(str(file)), _archive_lock(file):
            previous = self._stage(path, request, stage)
            if previous["status"] == "done" or previous["retry_at"] > time.time():
                return
            if stage in {"brief", "elite"} and self._stage(path, request, "handout")["status"] != "done":
                return
            state = {"version": 1, **self._identity(request), "stage": stage, "status": "running",
                     "attempts": previous["attempts"] + 1, "retry_at": 0, "error": None,
                     "started_at": time.time()}
            _atomic_write_json(str(file), state)
            try:
                result = runner(job, stage, request)
                if not isinstance(result, dict):
                    raise ValueError("Invalid PDF stage output")
                state.update(status="done", result=result, result_sha256=_hash_json_obj(result), finished_at=time.time())
                _atomic_write_json(str(file), state)
            except Exception as error:
                # Only this stage backs off. Native generator receipts prevent repeating committed work.
                state.update(status="retry", error=type(error).__name__,
                             retry_at=time.time() + min(60, 5 * 2 ** min(state["attempts"] - 1, 4)))
                _atomic_write_json(str(file), state)
                raise


class PdfWorkflowDispatcher:
    """At most two admitted stage calls, with no unbounded executor backlog."""
    def __init__(self, store, runner, workers=2):
        self.store, self.runner = store, runner
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pdf-stage")
        self.workers = workers
        self.active = {}
        self.cursor = 0
        self.lock = threading.Lock()

    def tick(self):
        with self.lock:
            for key, future in list(self.active.items()):
                if future.done():
                    try:
                        future.result()
                    except Exception as error:
                        print("[pdf_workflow] retained stage", key, type(error).__name__)
                    del self.active[key]
            slots = self.workers - len(self.active)
            if not slots:
                return
            pending = self.store.ready()
            if not pending:
                return
            offset = self.cursor % len(pending)
            for key in pending[offset:] + pending[:offset]:
                if key not in self.active:
                    self.active[key] = self.pool.submit(self.store.run, *key, self.runner)
                    self.cursor += 1
                    slots -= 1
                    if not slots:
                        break

    def close(self):
        # Running sync model calls cannot be cancelled by asyncio. Keep their native locks
        # and commit rights until they actually finish; restart reuses the same receipts.
        self.pool.shutdown(wait=False, cancel_futures=True)

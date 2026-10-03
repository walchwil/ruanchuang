"""Durable PDF inputs and tree jobs, scoped by the original submitting account."""

from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.sparky_history import _archive_lock, _generation_lock
from run.services.storage_capacity import require_space


class PdfJobConflict(ValueError):
    pass


def _read_job_json(path):
    # Windows may briefly deny opening a destination while an atomic replacement completes.
    for attempt in range(3):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except PermissionError:
            if os.name != "nt" or attempt == 2:
                raise
            time.sleep(.01)


class PdfJobStore:
    def __init__(self, directory):
        self.directory = Path(directory)

    def _path(self, job_id):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id or ""):
            raise FileNotFoundError("job not found")
        return self.directory / job_id

    def _request(self, job_id, user_id=None, *, internal=False):
        path = self._path(job_id)
        request = _read_job_json(path / "request.json")
        if request["job_id"] != job_id or not re.fullmatch(r"[a-f0-9]{64}", request["sha256"]):
            raise ValueError("Invalid PDF job request")
        owner, identity = request["user_id"], request["request_id"]
        if owner is not None and (type(owner) is not int or owner <= 0 or
                not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity or "") or
                job_id != hashlib.sha256(f"{owner}|{identity}".encode()).hexdigest()):
            raise ValueError("Invalid PDF job ownership")
        if owner is None and identity is not None:
            raise ValueError("Legacy PDF request cannot infer an owner")
        if type(request["byte_size"]) is not int or request["byte_size"] <= 0 or not isinstance(request["filename"], str):
            raise ValueError("Invalid PDF input metadata")
        metadata = request.get("source_metadata")
        if metadata is not None:
            if owner is None or not isinstance(metadata, dict) or not all(isinstance(metadata.get(key), str) for key in ("file_name", "file_path", "upload_date")):
                raise ValueError("Invalid PDF source metadata")
            if date.fromisoformat(metadata["upload_date"]).isoformat() != metadata["upload_date"]:
                raise ValueError("Invalid PDF source date")
        if not internal and request["user_id"] is not None and request["user_id"] != user_id:
            raise FileNotFoundError("job not found")
        return path, request

    def submit(self, stream, filename, user_id=None, request_id=None, *, source_metadata=None):
        if (user_id is None) != (request_id is None):
            raise ValueError("user_id and request_id must be supplied together")
        if user_id is not None and (type(user_id) is not int or user_id <= 0 or
                not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id or "")):
            raise ValueError("Invalid PDF account/request identity")
        if source_metadata is not None:
            if user_id is None or not isinstance(source_metadata, dict) or not all(isinstance(source_metadata.get(key), str) for key in ("file_name", "file_path", "upload_date")):
                raise ValueError("Source metadata requires a scoped PDF request")
            if date.fromisoformat(source_metadata["upload_date"]).isoformat() != source_metadata["upload_date"]:
                raise ValueError("Invalid PDF source date")
        filename = filename or "upload.pdf"
        job_id = hashlib.sha256(f"{user_id}|{request_id}".encode()).hexdigest() if user_id is not None else str(uuid.uuid4())
        path = self._path(job_id)
        require_space(path)
        path.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix="upload-", suffix=".pending", dir=path)
        try:
            digest, byte_size = hashlib.sha256(), 0
            with os.fdopen(handle, "wb") as output:
                while chunk := stream.read(64 * 1024):
                    if byte_size % (4 * 1024 * 1024) == 0:
                        require_space(path, len(chunk))
                    output.write(chunk)
                    digest.update(chunk)
                    byte_size += len(chunk)
                output.flush()
                os.fsync(output.fileno())
            if not byte_size:
                raise ValueError("Empty PDF")
            request = {"job_id": job_id, "user_id": user_id, "request_id": request_id,
                "filename": filename, "sha256": digest.hexdigest(), "byte_size": byte_size}
            # Submit locks are independent of the long model call, so duplicate POSTs return promptly.
            intent = path / "request.json"
            with _generation_lock(str(intent)), _archive_lock(intent):
                previous = None
                if intent.exists():
                    _, previous = self._request(job_id, internal=True)
                    if any(previous.get(key) != value for key, value in request.items()):
                        raise PdfJobConflict("PDF request identity reused for different input")
                    old_metadata = previous.get("source_metadata")
                    if source_metadata is not None and old_metadata is not None and any(
                            old_metadata[key] != source_metadata[key] for key in ("file_name", "file_path")):
                        raise PdfJobConflict("PDF source metadata reused for different input")
                original = path / "input.pdf"
                if original.exists():
                    if original.stat().st_size != byte_size or self._hash(original) != request["sha256"]:
                        raise PdfJobConflict("Existing PDF original differs; retained for repair")
                else:
                    os.replace(temporary, original)
                if not intent.exists():
                    # request.json is the commit marker: startup never runs a half-submitted input.
                    self._state(path, status="queued", progress=0.0)
                    request["created_at"] = datetime.now(timezone.utc).isoformat()
                    if source_metadata is not None:
                        request["source_metadata"] = source_metadata
                    _atomic_write_json(str(intent), request)
                elif source_metadata is not None and previous.get("source_metadata") is None:
                    # Older accepted requests can gain source evidence only after the exact PDF matches.
                    _atomic_write_json(str(intent), {**previous, "source_metadata": source_metadata})
            return job_id
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _hash(path):
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while chunk := source.read(64 * 1024):
                digest.update(chunk)
        return digest.hexdigest()

    @staticmethod
    def _state(path, *, status, progress, error=None):
        _atomic_write_json(str(path / "state.json"), {"status": status, "progress": progress, "error": error})

    @staticmethod
    def _result(path, request):
        result = _read_job_json(path / "result.json")
        if result.get("job_id") != request["job_id"] or result.get("sha256") != request["sha256"] or not isinstance(result.get("tree"), dict):
            raise ValueError("Invalid persisted PDF result; retained for repair")
        return result["tree"]

    def status(self, job_id, user_id=None):
        path, request = self._request(job_id, user_id)
        if (path / "result.json").exists():
            self._result(path, request)  # A result commit survives interruption before the state commit.
            return {"status": "done", "progress": 1.0, "error": None}
        return _read_job_json(path / "state.json")

    def result(self, job_id, user_id=None):
        path, request = self._request(job_id, user_id)
        if not (path / "result.json").exists():
            return None
        return self._result(path, request)

    def run(self, job_id, generator):
        path, request = self._request(job_id, internal=True)
        execution = path / "execution.json"
        # Native shared-volume locks and optional MySQL admission protect the same stable job identity.
        with _generation_lock(str(execution)), _archive_lock(execution):
            if (path / "result.json").exists():
                self._result(path, request)
                self._state(path, status="done", progress=1.0)
                return
            try:
                original = path / "input.pdf"
                if original.stat().st_size != request["byte_size"] or self._hash(original) != request["sha256"]:
                    raise ValueError("PDF original changed; retained for repair")
                self._state(path, status="extracting", progress=0.05)
                self._state(path, status="llm", progress=0.30)
                # The existing generator still accepts full bytes; upload staging is streaming.
                generated = generator(original.read_bytes(), filename=request["filename"])
                tree = generated["tree"]
                if not isinstance(tree, dict):
                    raise ValueError("Invalid knowledge tree result")
                _atomic_write_json(str(path / "result.json"), {"job_id": job_id, "sha256": request["sha256"], "tree": tree})
                self._state(path, status="done", progress=1.0)
            except Exception as error:
                self._state(path, status="error", progress=1.0, error=str(error))
                raise

    def pending_ids(self, limit=2):
        # Only accepted requests may run. Malformed/failed originals remain intact for explicit retry/repair.
        pending = []
        for intent in sorted(self.directory.glob("*/request.json")):
            try:
                job_id = intent.parent.name
                _, request = self._request(job_id, internal=True)
                status = self.status(job_id, request["user_id"])
                if status["status"] in {"queued", "extracting", "llm"}:
                    pending.append(job_id)
                    if len(pending) >= limit:
                        break
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return pending

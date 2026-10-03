"""Durable, account-owned handout/brief inputs, generation receipts and history delivery."""

from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from run.services.elite_history import owned_filename
from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.pdf_jobs import PdfJobStore, PdfJobConflict
from run.services.sparky_history import _archive_lock, _generation_lock
from skill.briefing_storage import atomic_write_text


def _hash(body):
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _read(path):
    body = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(body, dict):
        raise ValueError("Malformed PDF derivative record; retained")
    return body


class PdfDerivativeStore:
    def __init__(self, data_directory):
        self.directory = Path(data_directory) / "pdf_derivatives"
        self.inputs = PdfJobStore(self.directory / "handouts")
        self.handouts = Path(data_directory) / "handouts"
        self.briefs = Path(data_directory) / "daily_briefs"
        self._cursors = {}

    @staticmethod
    def _identity(request):
        return {key: request[key] for key in ("job_id", "user_id", "request_id")}

    def submit_handout(self, stream, filename, owner, request_id, metadata=None):
        if owner is None or request_id is None:
            raise ValueError("A durable handout requires its original account and request")
        return self.inputs.submit(stream, filename, owner, request_id, source_metadata=metadata)

    def _handout_result(self, path, request):
        result = _read(path / "handout_result.json")
        if result.get("version") != 1 or any(result.get(key) != value for key, value in self._identity(request).items()) or result.get("pdf_sha256") != request["sha256"]:
            raise ValueError("Invalid handout generation receipt; retained")
        if not isinstance(result.get("body"), dict) or result.get("body_sha256") != _hash(result["body"]):
            raise ValueError("Damaged handout body; retained")
        return result

    def handout_name(self, request):
        return f"user{request['user_id']}_{request['request_id']}_{request['sha256'][:16]}_handout.json"

    def export_handout(self, job_id, markdown=None):
        path, request = self.inputs._request(job_id, internal=True)
        result = self._handout_result(path, request)
        destination = self.handouts / self.handout_name(request)
        if destination.exists():
            if _hash(_read(destination)) != result["body_sha256"]:
                raise PdfJobConflict("Existing handout differs; retained without overwriting")
        else:
            _atomic_write_json(str(destination), result["body"])
        if markdown is not None and "sections" in result["body"]:
            # Preserve the generator's optional Markdown artifact; it is recoverable from committed JSON.
            try:
                md_path = destination.with_suffix(".md")
                if not md_path.exists():
                    atomic_write_text(str(md_path), markdown(result["body"]))
            except Exception as error:
                print("[pdf_derivatives] Markdown deferred", job_id, type(error).__name__)
        self.inputs._state(path, status="done", progress=1.0)
        return destination.name

    def run_handout(self, job_id, generator, markdown=None):
        path, request = self.inputs._request(job_id, internal=True)
        execution = path / "handout_execution.json"
        with _generation_lock(str(execution)), _archive_lock(execution):
            if not (path / "handout_result.json").exists():
                try:
                    original = path / "input.pdf"
                    if original.stat().st_size != request["byte_size"] or self.inputs._hash(original) != request["sha256"]:
                        raise ValueError("PDF original differs; retained")
                    self.inputs._state(path, status="llm", progress=0.3)
                    def commit(body):
                        if not isinstance(body, dict):
                            raise ValueError("Handout must be a JSON object")
                        if (path / "handout_result.json").exists():
                            if self._handout_result(path, request)["body_sha256"] != _hash(body):
                                raise PdfJobConflict("Handout generator changed a committed result")
                            return
                        _atomic_write_json(str(path / "handout_result.json"), {"version": 1, **self._identity(request),
                            "pdf_sha256": request["sha256"], "body": body, "body_sha256": _hash(body)})
                    # The domain generator commits before its optional file/Markdown postprocessing.
                    generator(str(original), filename=f"user{request['user_id']}_{request['request_id']}.pdf",
                        archive_directory=str(path), commit_result=commit)
                    if not (path / "handout_result.json").exists():
                        raise ValueError("Handout generator did not commit its result")
                except Exception as error:
                    self.inputs._state(path, status="error", progress=1.0, error=str(error))
                    raise
            return self.export_handout(job_id, markdown)

    def _brief_path(self, job_id):
        if not re.fullmatch(r"[a-f0-9]{64}", job_id or ""):
            raise ValueError("Invalid brief job ID")
        return self.directory / "briefs" / job_id

    def _brief_request(self, job_id):
        path = self._brief_path(job_id)
        request = _read(path / "request.json")
        owner, identity = request["user_id"], request["request_id"]
        if request.get("version") != 1 or type(owner) is not int or owner <= 0 or not re.fullmatch(r"[A-Za-z0-9_-]{1,59}", identity or ""):
            raise ValueError("Invalid brief ownership; retained")
        if request["job_id"] != job_id or job_id != hashlib.sha256(f"{owner}|{identity}".encode()).hexdigest():
            raise ValueError("Brief identity does not match account; retained")
        owned_filename(request["handout_filename"], owner, "_handout.json")
        if not isinstance(request.get("handout"), dict) or request.get("handout_sha256") != _hash(request["handout"]):
            raise ValueError("Damaged brief input; retained")
        metadata = request.get("source_metadata")
        if request.get("source_metadata_sha256") != _hash(metadata):
            raise ValueError("Damaged brief source metadata; retained")
        if metadata is not None:
            if not isinstance(metadata, dict) or not all(isinstance(metadata.get(key), str) for key in ("file_name", "file_path", "upload_date")):
                raise ValueError("Invalid brief source metadata; retained")
            if date.fromisoformat(metadata["upload_date"]).isoformat() != metadata["upload_date"]:
                raise ValueError("Invalid brief source date; retained")
        return path, request

    def submit_brief(self, owner, request_id, handout_filename, loader):
        if type(owner) is not int or owner <= 0 or not re.fullmatch(r"[A-Za-z0-9_-]{1,59}", request_id or ""):
            raise ValueError("Invalid brief account/request")
        owned_filename(handout_filename, owner, "_handout.json")
        job_id = hashlib.sha256(f"{owner}|{request_id}".encode()).hexdigest()
        path = self._brief_path(job_id)
        intent = path / "request.json"
        with _generation_lock(str(intent)), _archive_lock(intent):
            previous = self._brief_request(job_id)[1] if intent.exists() else None
            if previous is not None and previous["handout_filename"] != handout_filename:
                raise PdfJobConflict("Brief request reused for another handout")
            try:
                handout = loader(source_file=None, handout_filename=handout_filename)
            except FileNotFoundError:
                if previous is None:
                    raise
                handout = previous["handout"]  # Accepted input survives deletion of a processing export.
            if not isinstance(handout, dict):
                raise ValueError("Invalid handout JSON")
            digest = _hash(handout)
            if previous is not None:
                if previous["handout_sha256"] != digest:
                    raise PdfJobConflict("Brief request input changed; original retained")
                return job_id
            metadata = None
            try:
                handout_path, source = self.inputs._request(job_id, internal=True)
            except FileNotFoundError:
                source = None  # Older owned handouts can be snapshotted without invented source metadata.
            if source is not None:
                result = self._handout_result(handout_path, source)
                if self.handout_name(source) != handout_filename or result["body_sha256"] != digest:
                    raise PdfJobConflict("Brief source differs from its accepted handout")
                metadata = source.get("source_metadata")
            self.inputs._state(path, status="queued", progress=0.0)
            _atomic_write_json(str(intent), {"version": 1, "job_id": job_id, "user_id": owner, "request_id": request_id,
                "handout_filename": handout_filename, "handout": handout, "handout_sha256": digest,
                "source_metadata": metadata, "source_metadata_sha256": _hash(metadata),
                "created_at": datetime.now(timezone.utc).isoformat()})
            return job_id

    def _brief_result(self, path, request):
        result = _read(path / "result.json")
        if result.get("version") != 1 or any(result.get(key) != value for key, value in self._identity(request).items()) or result.get("handout_sha256") != request["handout_sha256"]:
            raise ValueError("Invalid brief receipt; retained")
        full, response = result.get("full_payload"), result.get("response")
        if not isinstance(full, dict) or full.get("user_id") != request["user_id"] or not isinstance(response, dict) or result.get("body_sha256") != _hash([full, response]):
            raise ValueError("Damaged brief output; retained")
        created = datetime.fromisoformat(full["created_at"])
        if created.tzinfo is None:
            raise ValueError("Brief creation time has no timezone")
        return result

    def export_brief(self, job_id):
        path, request = self._brief_request(job_id)
        result = self._brief_result(path, request)
        day = datetime.fromisoformat(result["full_payload"]["created_at"]).strftime("%Y-%m-%d")
        destination = self.briefs / f"brief_{day}_user{request['user_id']}_{job_id}.json"
        if destination.exists():
            # The review API can edit this presentation file. Replays preserve those later edits.
            current = _read(destination)
            if current.get("_pdf_request_id") != request["request_id"] or current.get("user_id") != request["user_id"] or current.get("_pdf_handout_sha256") != request["handout_sha256"]:
                raise ValueError("Brief export ownership differs; retained")
        else:
            _atomic_write_json(str(destination), {**result["full_payload"], "_pdf_request_id": request["request_id"],
                "_pdf_handout_sha256": request["handout_sha256"]})
        receipt_path = path / "history_receipt.json"
        if receipt_path.exists():
            receipt = self._history_receipt(receipt_path, request, result)
            current = _read(destination)
            if current.get("daily_brief_id") is None:
                _atomic_write_json(str(destination), {**current, "daily_brief_id": receipt["daily_brief_id"]})
            elif current["daily_brief_id"] != receipt["daily_brief_id"]:
                raise ValueError("Brief export history ID differs; retained")
        self.inputs._state(path, status="done", progress=1.0)
        return str(destination)

    def run_brief(self, job_id, generator, minimal):
        path, request = self._brief_request(job_id)
        execution = path / "brief_execution.json"
        with _generation_lock(str(execution)), _archive_lock(execution):
            if not (path / "result.json").exists():
                try:
                    self.inputs._state(path, status="llm", progress=0.3)
                    full = generator(handout=request["handout"], user_id=request["user_id"], origin="PDF", prompt_questions_count=3)
                    if not isinstance(full, dict) or full.get("user_id") != request["user_id"]:
                        raise ValueError("Brief generator omitted the original account")
                    response = minimal(payload=full)
                    _atomic_write_json(str(path / "result.json"), {"version": 1, **self._identity(request),
                        "handout_sha256": request["handout_sha256"], "full_payload": full, "response": response,
                        "body_sha256": _hash([full, response])})
                except Exception as error:
                    self.inputs._state(path, status="error", progress=1.0, error=str(error))
                    raise
            result = self._brief_result(path, request)
            self.export_brief(job_id)
            return result["response"]

    def pending_briefs(self, limit=2):
        pending = []
        for path in sorted((self.directory / "briefs").glob("*/request.json")):
            try:
                self._brief_request(path.parent.name)
                if _read(path.parent / "state.json")["status"] in {"queued", "llm"}:
                    pending.append(path.parent.name)
                    if len(pending) >= limit:
                        break
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return pending

    def _window(self, kind, paths, limit):
        if not paths:
            return []
        # ponytail: rotate durable files; move to a DB outbox if directory scans become costly.
        start = self._cursors.get(kind, 0) % len(paths)
        selected = [paths[(start + offset) % len(paths)] for offset in range(min(limit, len(paths)))]
        self._cursors[kind] = (start + len(selected)) % len(paths)
        return selected

    def _history_identity(self, request, result):
        return {**self._identity(request), "body_sha256": result["body_sha256"],
            "source_metadata_sha256": request["source_metadata_sha256"]}

    def _history_receipt(self, path, request, result, *, deleted=False):
        receipt = _read(path)
        if receipt.get("version") != 1 or any(receipt.get(key) != value for key, value in self._history_identity(request, result).items()):
            raise ValueError("Damaged brief history receipt; retained")
        if deleted:
            if receipt.get("reason") != "daily_brief_deleted":
                raise ValueError("Invalid brief deletion receipt")
        elif type(receipt.get("daily_brief_id")) is not int or receipt["daily_brief_id"] <= 0 or receipt.get("card_id") != f"{request['request_id']}_card":
            raise ValueError("Brief history IDs do not match")
        return receipt

    def deliver_brief(self, job_id, build_daily):
        if os.getenv("LEARNING_DB_DISABLE") == "1":
            return False
        path, request = self._brief_request(job_id)
        result = self._brief_result(path, request)
        identity = self._history_identity(request, result)
        receipt_path = path / "history_receipt.json"
        deleted = path / "history_deleted.json"
        with _generation_lock(str(receipt_path)), _archive_lock(receipt_path):
            for acknowledged in (deleted, receipt_path):
                if acknowledged.exists():
                    self._history_receipt(acknowledged, request, result, deleted=acknowledged == deleted)
                    if acknowledged == receipt_path:
                        self.export_brief(job_id)
                    return True
            base = api_base_url()
            with requests_session_for_url(base) as session:
                daily = build_daily(result["full_payload"])
                if daily.get("user_id") != request["user_id"]:
                    raise ValueError("Daily brief converter changed ownership")
                response = session.post(f"{base}/daily-briefs", json={**daily, "client_request_id": request["request_id"]}, timeout=15)
                if response.status_code == 410:
                    _atomic_write_json(str(deleted), {"version": 1, **identity, "reason": "daily_brief_deleted"})
                    return True
                response.raise_for_status()
                brief = response.json()
                if brief.get("request_version") != 1 or brief.get("user_id") != request["user_id"] or type(brief.get("id")) is not int or brief["id"] <= 0:
                    raise ValueError("Daily brief history did not acknowledge this protocol/account")
                metadata = request.get("source_metadata") or {}
                card_id = f"{request['request_id']}_card"
                response = session.post(f"{base}/knowledge-cards/create", json={"id": card_id, "user_id": request["user_id"],
                    "created_at": result["full_payload"]["created_at"], "pdf_display_name": metadata.get("file_name"),
                    "pdf_uri": metadata.get("file_path"), "raw_json": result["response"]}, timeout=15)
                response.raise_for_status()
                card = response.json()
                if card.get("request_version") != 1 or card.get("user_id") != request["user_id"] or card.get("id") != card_id or not isinstance(card.get("raw_json"), dict):
                    raise ValueError("Card history did not acknowledge this protocol/account")
            _atomic_write_json(str(receipt_path), {"version": 1, **identity, "daily_brief_id": brief["id"], "card_id": card_id})
            self.export_brief(job_id)
            return True

    def try_deliver_brief(self, job_id, build_daily):
        try:
            return self.deliver_brief(job_id, build_daily)
        except Exception as error:
            print("[pdf_derivatives] retained pending brief", job_id, type(error).__name__)
            return False

    def replay(self, build_daily, markdown=None, limit=10):
        for path in self._window("handouts", sorted(self.inputs.directory.glob("*/handout_result.json")), limit):
            try:
                execution = path.parent / "handout_execution.json"
                with _generation_lock(str(execution)), _archive_lock(execution):
                    self.export_handout(path.parent.name, markdown)
            except Exception as error:
                print("[pdf_derivatives] retained handout", path.parent.name, type(error).__name__)
        for path in self._window("briefs", sorted((self.directory / "briefs").glob("*/result.json")), limit):
            try:
                self.export_brief(path.parent.name)
                self.try_deliver_brief(path.parent.name, build_daily)
            except Exception as error:
                print("[pdf_derivatives] retained brief", path.parent.name, type(error).__name__)

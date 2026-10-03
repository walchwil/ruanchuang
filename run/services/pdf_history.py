"""Deliver durable PDF trees to the same account history/idempotency key used by Android."""

import hashlib
import json
import os
import re

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.sparky_history import _archive_lock, _generation_lock


def _metadata_hash(metadata):
    return hashlib.sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest() if metadata is not None else None


def _identity(request):
    return {"job_id": request["job_id"], "user_id": request["user_id"], "pdf_sha256": request["sha256"],
        "client_request_id": hashlib.sha256(request["request_id"].encode()).hexdigest()}


def _read_receipt(path, identity):
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if receipt.get("version") != 1 or any(receipt.get(key) != value for key, value in identity.items()):
        raise ValueError("Invalid PDF history receipt; retained for repair")
    return receipt


def deliver_pdf_tree(store, job_id):
    if os.getenv("LEARNING_DB_DISABLE") == "1":
        return False
    path, request = store._request(job_id, internal=True)
    if request["user_id"] is None:
        return False  # Old unscoped jobs are not assigned to an arbitrary account.
    if not (path / "result.json").exists():
        return False
    tree = store._result(path, request)
    identity = _identity(request)
    metadata = request.get("source_metadata")
    metadata_hash = _metadata_hash(metadata)
    receipt_path = path / "history_receipt.json"
    deleted_path = path / "history_deleted.json"
    with _generation_lock(str(receipt_path)), _archive_lock(receipt_path):
        if deleted_path.exists():
            deleted = _read_receipt(deleted_path, identity)
            if deleted.get("reason") not in {"source_deleted", "tree_deleted"}:
                raise ValueError("Invalid PDF deletion receipt")
            return True
        if receipt_path.exists():
            receipt = _read_receipt(receipt_path, identity)
            if type(receipt.get("tree_id")) is not int or receipt["tree_id"] <= 0:
                raise ValueError("Invalid PDF tree receipt")
            source_id = receipt.get("source_doc_id")
            if source_id is not None and (type(source_id) is not int or source_id <= 0):
                raise ValueError("Invalid PDF source receipt")
            recorded_hash = receipt.get("source_metadata_sha256")
            if recorded_hash is not None and (not isinstance(recorded_hash, str) or
                    not re.fullmatch(r"[a-f0-9]{64}", recorded_hash) or source_id is None or recorded_hash != metadata_hash):
                raise ValueError("PDF source receipt does not match its durable metadata; retained for repair")
            if recorded_hash == metadata_hash:
                return True
        base = api_base_url()
        with requests_session_for_url(base) as session:
            source_id = None
            if metadata is not None:
                response = session.post(f"{base}/source-documents", json={**metadata,
                    "user_id": request["user_id"], "processed_status": "Pending", "client_request_id": request["request_id"]}, timeout=15)
                if response.status_code == 410:
                    _atomic_write_json(str(deleted_path), {"version": 1, **identity, "reason": "source_deleted"})
                    return True
                response.raise_for_status()
                source = response.json()
                if source.get("request_version") != 1 or source.get("user_id") != request["user_id"] or type(source.get("id")) is not int or source["id"] <= 0:
                    raise ValueError("Source history did not acknowledge this account/idempotency protocol")
                source_id = source["id"]
            response = session.post(f"{base}/knowledge-maps", json={"user_id": request["user_id"],
                "client_request_id": identity["client_request_id"], "source_doc_id": source_id,
                "created_at": request["created_at"], "map_json": tree}, timeout=15)
            if response.status_code == 410:
                _atomic_write_json(str(deleted_path), {"version": 1, **identity, "reason": "tree_deleted"})
                return True
            response.raise_for_status()
            acknowledged = response.json()
            if acknowledged.get("request_version") != 1 or acknowledged.get("user_id") != request["user_id"] or type(acknowledged.get("id")) is not int or acknowledged["id"] <= 0:
                raise ValueError("Tree history did not acknowledge this account/idempotency protocol")
            known_source = acknowledged.get("source_doc_id")
            if known_source is not None and (type(known_source) is not int or known_source <= 0):
                raise ValueError("Tree history returned an invalid source ID")
            if source_id is not None and known_source != source_id:
                raise ValueError("PDF tree already has a different source association; retained")
            if source_id is None and known_source is not None:
                # A phone may have delivered a known source first. Validate it without replacing its link.
                response = session.get(f"{base}/source-documents/{known_source}", params={"user_id": request["user_id"]}, timeout=15)
                response.raise_for_status()
                source = response.json()
                if source.get("user_id") != request["user_id"] or source.get("id") != known_source:
                    raise ValueError("PDF source receipt belongs to a different account")
                source_id = known_source
            # An idempotency receipt may return later user edits. Never replace those with the generated tree.
            if not isinstance(acknowledged.get("map_json"), dict):
                raise ValueError("PDF history omitted its durable tree")
        _atomic_write_json(str(receipt_path), {"version": 1, **identity, "tree_id": acknowledged["id"],
            "source_doc_id": source_id, "source_metadata_sha256": metadata_hash})
        return True


def try_deliver_pdf_tree(store, job_id):
    try:
        return deliver_pdf_tree(store, job_id)
    except Exception as error:
        print("[pdf_history] retained pending result", job_id, type(error).__name__)
        return False


def replay_pdf_history(store, limit=10):
    paths = sorted(store.directory.glob("*/result.json"))
    if not paths:
        return
    # ponytail: rotate existing durable files; use a DB outbox when scans become costly.
    start = getattr(store, "_history_cursor", 0) % len(paths)
    window = [paths[(start + offset) % len(paths)] for offset in range(min(limit, len(paths)))]
    store._history_cursor = (start + len(window)) % len(paths)
    for path in window:
        try_deliver_pdf_tree(store, path.parent.name)

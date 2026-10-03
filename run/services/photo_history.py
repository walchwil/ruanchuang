"""Durable screenshot requests/results with original-image delivery receipts."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.screenshot_service import process_screenshot
from run.services.sparky_history import _generation_lock, _archive_lock

_replay_cursor = 0


def generate_owned_photo(image_bytes, *, filename, user_id, identity, created_at, analyzer, project_root):
    if not isinstance(user_id, int) or user_id <= 0 or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity or ""):
        raise ValueError("Invalid photo identity")
    when = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    if when.tzinfo is None: raise ValueError("Photo timestamp requires a timezone")
    when = when.astimezone(timezone.utc)
    if not image_bytes: raise ValueError("Empty photo")
    if not filename or len(filename) > 255: raise ValueError("Invalid photo filename")
    key = f"user{user_id}_{identity}"
    path = Path(project_root) / "data/photo_history" / f"{key}.json"
    request = {"id": identity, "user_id": user_id, "created_at": when.isoformat(),
        "file_name": filename, "sha256": hashlib.sha256(image_bytes).hexdigest(), "byte_size": len(image_bytes)}
    with _generation_lock(str(path)), _archive_lock(path):
        intent = path.with_suffix(".request")
        if intent.exists() and json.loads(intent.read_text(encoding="utf-8")) != request:
            raise ValueError("Photo identity reused for different inputs")
        if path.exists():
            archive = json.loads(path.read_text(encoding="utf-8"))
            if archive["request"] != request: raise ValueError("Photo identity reused for different inputs")
            return archive["result"], str(path)
        from run.services.storage_capacity import require_space
        require_space(path.parent, len(image_bytes))
        _atomic_write_json(str(intent), request)
        analyzed_path = Path(project_root) / "data/data_screenshot/analysis" / f"{key}_full_info.json"
        if analyzed_path.exists():
            analyzed = json.loads(analyzed_path.read_text(encoding="utf-8"))
            original = Path(analyzed["image_path"])
            if analyzed.get("photo_id") != key or analyzed.get("user_id") != user_id or hashlib.sha256(original.read_bytes()).hexdigest() != request["sha256"]:
                raise ValueError("Photo archive input changed")
            result = {**analyzed["analyzer_result"], "image_path": str(original), "analysis_archived_at": str(analyzed_path),
                "screenshot_timestamp": when.timestamp(), "screenshot_datetime": analyzed["screenshot_datetime"]}
        else:
            result = process_screenshot(image_bytes, filename=filename, user_id=user_id, analyzer=analyzer,
                archive_suffix="full_info", project_root=project_root, archive_id=key, created_at=when)
        _atomic_write_json(str(path), {"request": request, "result": result})
        return result, str(path)


def persist_photo_archive(path):
    if os.getenv("LEARNING_DB_DISABLE") == "1": return None
    path = Path(path)
    if not re.fullmatch(r"user[1-9]\d*_[A-Za-z0-9_-]{1,64}\.json", path.name): return None
    archive = json.loads(path.read_text(encoding="utf-8"))
    request, result = archive["request"], archive["result"]
    if path.name != f"user{request['user_id']}_{request['id']}.json": raise ValueError("Photo archive identity mismatch")
    receipt_file = path.with_suffix(".receipt")
    if receipt_file.exists():
        receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        validate_receipt(request, receipt)
        return receipt
    original = Path(result["image_path"])
    if hashlib.sha256(original.read_bytes()).hexdigest() != request["sha256"]: raise ValueError("Photo original changed")
    analysis = {k: v for k, v in result.items() if k not in {"image_path", "analysis_archived_at", "screenshot_timestamp", "screenshot_datetime"}}
    url = f"{api_base_url()}/photos"
    with requests_session_for_url(url) as session, original.open("rb") as source:
        response = session.post(url, data={"id": request["id"], "user_id": request["user_id"],
            "created_at": request["created_at"], "file_name": request["file_name"],
            "analysis_json": json.dumps(analysis, ensure_ascii=False)},
            files={"file": (request["file_name"], source, "application/octet-stream")}, timeout=30)
        response.raise_for_status()
        receipt = response.json()
        validate_receipt(request, receipt)
    _atomic_write_json(str(receipt_file), receipt)
    return receipt


def validate_receipt(request, receipt):
    if any(receipt.get(field) != request[field] for field in ("id", "user_id", "sha256", "byte_size", "file_name")) or not receipt.get("analyzed"):
        raise RuntimeError("Photo receipt mismatch")
    received_time = datetime.fromisoformat(receipt["created_at"].replace("Z", "+00:00"))
    if received_time.replace(tzinfo=received_time.tzinfo or timezone.utc).astimezone(timezone.utc) != datetime.fromisoformat(request["created_at"]):
        raise RuntimeError("Photo receipt timestamp mismatch")


def try_persist_photo_archive(path):
    try: return persist_photo_archive(path)
    except Exception as error:
        print("[photo_history] retained pending archive", Path(path).name, type(error).__name__)
        return None


def replay_photo_archives(project_root):
    global _replay_cursor
    paths = sorted((Path(project_root) / "data/photo_history").glob("user*.json"))
    if not paths: return
    # ponytail: reuse the rotating file outbox; use a DB outbox when directory scanning becomes costly.
    start = _replay_cursor % len(paths)
    for offset in range(min(10, len(paths))):
        try_persist_photo_archive(paths[(start + offset) % len(paths)])
    _replay_cursor = start + min(10, len(paths))

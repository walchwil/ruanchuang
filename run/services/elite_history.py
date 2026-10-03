"""Account-owned generated Elite files form a durable server outbox until history acknowledges them."""

import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url

_lock = threading.Lock()
_replay_cursor = 0


def owned_filename(filename, user_id, suffix):
    if not isinstance(filename, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.json", filename):
        raise ValueError("Invalid document filename")
    if not filename.startswith(f"user{user_id}_") or not filename.endswith(suffix):
        raise ValueError("Document belongs to another account")
    return filename


def utc_timestamp(value, fallback):
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace(" ", "T").replace("Z", "+00:00"))
        # Legacy generation used the server's local wall-clock time, not a naive UTC timestamp.
        return parsed.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError):
        return datetime.fromtimestamp(fallback, timezone.utc).isoformat()


def scope_payload(payload, user_id, source_key, file_mtime):
    result = copy.deepcopy(payload)
    result["user_id"] = user_id
    result["source_key"] = source_key
    result["created_at"] = utc_timestamp(result.get("created_at"), file_mtime)
    cards = [card for card in result.get("elite_idea_cards", []) if isinstance(card, dict)]
    cards.sort(key=lambda card: int(card["card_index"]) if str(card.get("card_index", "")).isdigit() else 10**9)
    result["elite_idea_cards"] = cards[:2]
    for index, card in enumerate(result.get("elite_idea_cards", [])):
        if not isinstance(card, dict):
            continue
        card["created_at"] = utc_timestamp(card.get("created_at") or card.get("create_at"), file_mtime)
        category = str(card.get("origin_concept", "WISDOM"))
        title = str(card.get("meta_idea_name", card.get("title", "Unknown Title")))
        description = str(card.get("meta_explanation", card.get("description", "")))
        identity = f"{user_id}|{source_key}|{index}|{category}|{title}|{description}"
        card["snapshot_id"] = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return result


def snapshots_from_payload(payload, image_data_url, image_url):
    def card_index(item):
        try:
            return int(item.get("card_index", -1))
        except (ValueError, TypeError):
            return -1
    snapshots = []
    for card in payload.get("elite_idea_cards", []):
        if not isinstance(card, dict):
            continue
        instances = []
        cases = [case for case in payload.get("elite_idea_cases", [])
                 if isinstance(case, dict) and (card_index(card) == -1 or card_index(case) == card_index(card))]
        for case in cases[:2]:
            embedded = case.get("image_data_url") or image_data_url(case.get("image_path"))
            if not embedded:
                # Do not acknowledge an incomplete file. A later scan retries after image generation finishes.
                raise RuntimeError("Elite image is not ready")
            instances.append({
                "title": case.get("case_title", case.get("title", "")),
                "description": case.get("case_content", case.get("description", "")),
                "image_data_url": embedded,
                "image_url": case.get("image_url") or image_url(case.get("image_path")),
                "search_and_generate": case.get("search_and_generate") or {},
            })
        snapshots.append({
            "id": card["snapshot_id"], "user_id": payload["user_id"],
            "created_at": card["created_at"], "category": card.get("origin_concept", "WISDOM"),
            "title": card.get("meta_idea_name", card.get("title", "Unknown Title")),
            "description": card.get("meta_explanation", card.get("description", "")),
            "instances": instances,
        })
    return snapshots


def persist_owned_file(path, user_id, image_data_url, image_url):
    if os.getenv("LEARNING_DB_DISABLE") == "1":
        return False
    path = Path(path)
    owned_filename(path.name, user_id, "_elite_ideas_db.json")
    with _lock:
        index_path = path.parent / "owned_history_receipts.json"
        try:
            receipts = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            receipts = {}
        signature = f"{path.stat().st_mtime_ns}:{path.stat().st_size}"
        if receipts.get(path.name) == signature:
            return True
        raw = json.loads(path.read_text(encoding="utf-8"))
        scoped = scope_payload(raw, user_id, path.name, path.stat().st_mtime)
        snapshots = snapshots_from_payload(scoped, image_data_url, image_url)
        if not snapshots:
            return False
        url = f"{api_base_url()}/elite-ideas"
        with requests_session_for_url(url) as session:
            for snapshot in snapshots:
                response = session.post(url, json=snapshot, timeout=30)
                response.raise_for_status()
                acknowledged = response.json()
                if acknowledged.get("id") != snapshot["id"] or acknowledged.get("user_id") != user_id:
                    raise RuntimeError("Elite history acknowledgement mismatch")
        # The archive remains the outbox until all cards (and media) have durable server receipts.
        receipts[path.name] = signature
        _atomic_write_json(str(index_path), receipts)
        return True


def replay_owned_files(directory, image_data_url, image_url):
    global _replay_cursor
    directory = Path(directory)
    if not directory.is_dir() or os.getenv("LEARNING_DB_DISABLE") == "1":
        return
    paths = sorted(directory.glob("user*_elite_ideas_db.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not paths:
        return
    # ponytail: rotate a ten-file window; replace file scanning with a DB outbox if archive volume grows.
    start = _replay_cursor % len(paths)
    window = [paths[(start + offset) % len(paths)] for offset in range(min(10, len(paths)))]
    _replay_cursor = (start + len(window)) % len(paths)
    for path in window:
        match = re.match(r"user(\d+)_", path.name)
        if match is None:
            continue
        try:
            if persist_owned_file(path, int(match[1]), image_data_url, image_url):
                continue
        except Exception:
            # Keep the archive and retry; do not block recovery of other owned documents.
            pass

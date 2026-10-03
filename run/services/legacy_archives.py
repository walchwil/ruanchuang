"""Import reviewed legacy generations; ownership is never taken from a login session.

The private manifest binds an exact file hash to an existing account's id/email.
Unknown records remain intact until that evidence is supplied.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

from DB.object_archive import file_digest
from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.sparky_history import _archive_lock, _generation_lock

_cursor = 0


def import_reviewed_archive(root, relative, proof):
    root = Path(root).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root / "data") or path.is_symlink() or not path.is_file():
        raise ValueError("Legacy source escapes the data directory")
    digest = file_digest(path)
    owner = proof.get("user_id")
    if proof.get("sha256") != digest or type(owner) is not int or owner <= 0 or not isinstance(proof.get("account_email"), str) or not proof["account_email"]:
        raise ValueError("Reviewed file hash and account identity are required")
    source = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(source, dict): raise ValueError("Unsupported legacy record")
    if source.get("user_id") is not None and source["user_id"] != owner:
        raise ValueError("Reviewed account contradicts the source owner")
    identity = "legacy_" + hashlib.sha256(f"{relative}|{owner}|{digest}".encode()).hexdigest()[:48]
    source_identity = hashlib.sha256(f"{relative}|{digest}".encode()).hexdigest()
    receipt = root / "data/legacy_receipts" / (source_identity + ".json")
    with _generation_lock(str(receipt)), _archive_lock(receipt):
        if receipt.exists():
            if json.loads(receipt.read_text(encoding="utf-8"))["proof"] != proof: raise ValueError("Legacy proof changed")
            return True
        base = api_base_url()
        with requests_session_for_url(base) as connection:
            response = connection.get(f"{base}/users/{owner}", timeout=(0.3, 3))
            response.raise_for_status()
            account = response.json()
            if account.get("id") != owner or account.get("email") != proof["account_email"]:
                raise ValueError("Original account identity is not present in this database")
            created = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
            if relative.startswith("data/daily_briefs/"):
                existing_id = source.get("daily_brief_id")
                if type(existing_id) is int and existing_id > 0:
                    existing = connection.get(f"{base}/daily-briefs/{existing_id}", params={"user_id": owner}, timeout=(0.3, 3))
                    existing.raise_for_status()  # Missing old IDs may have been deliberately deleted.
                    if existing.json().get("user_id") != owner: raise ValueError("Legacy brief owner mismatch")
                else:
                    from skill.briefing_storage import build_daily_brief_create_payload
                    body = build_daily_brief_create_payload({**source, "user_id": owner, "created_at": source.get("created_at") or created})
                    body["client_request_id"] = identity
                    response = connection.post(f"{base}/daily-briefs", json=body, timeout=(0.3, 10))
                    response.raise_for_status()
                    if response.json().get("user_id") != owner or type(response.json().get("id")) is not int:
                        raise ValueError("Legacy brief acknowledgement mismatch")
            elif path.name.endswith("_card.json") and relative.startswith("data/processed_notes/"):
                body = {"id": identity, "user_id": owner, "created_at": source.get("created_at") or created,
                    "raw_json": source, "pdf_display_name": source.get("file_name") or path.name.removesuffix("_card.json")}
                response = connection.post(f"{base}/knowledge-cards", json=body, timeout=(0.3, 10))
                response.raise_for_status()
                if response.json().get("id") != identity or response.json().get("user_id") != owner or response.json().get("raw_json") != source:
                    raise ValueError("Legacy card acknowledgement mismatch")
            elif path.name.endswith("_elite_ideas_db.json") and relative.startswith("data/elite_ideas/"):
                from run.services.elite_history import persist_owned_file
                from run.services.elite_presentation import _elite_ideas_image_data_url, _elite_ideas_image_url
                owned = root / "data/elite_ideas" / f"user{owner}_{identity}_elite_ideas_db.json"
                _atomic_write_json(str(owned), {**source, "user_id": owner, "created_at": source.get("created_at") or created})
                if not persist_owned_file(owned, owner, _elite_ideas_image_data_url, _elite_ideas_image_url):
                    raise RuntimeError("Legacy elite history not acknowledged")
            elif relative.startswith("data/data_screenshot/analysis/"):
                from run.services.photo_history import persist_photo_archive
                original = Path(source.get("image_path") or "")
                original = (original if original.is_absolute() else root / original).resolve()
                if not original.is_relative_to(root / "data") or not original.is_file():
                    raise ValueError("Legacy photo original unavailable; source retained")
                when = datetime.fromtimestamp(source.get("screenshot_timestamp") or path.stat().st_mtime, timezone.utc).isoformat()
                request = {"id": identity, "user_id": owner, "created_at": when,
                    "file_name": original.name, "sha256": file_digest(original), "byte_size": original.stat().st_size}
                result = source.get("analyzer_result") or {key: value for key, value in source.items() if key not in
                    {"image_path", "user_id", "source_file", "saved_at", "screenshot_timestamp", "screenshot_datetime"}}
                archive = root / "data/photo_history" / f"user{owner}_{identity}.json"
                _atomic_write_json(str(archive), {"request": request, "result": {**result, "image_path": str(original)}})
                if not persist_photo_archive(archive): raise RuntimeError("Legacy photo history not acknowledged")
            else:
                raise ValueError("Unsupported legacy archive type; source retained")
        _atomic_write_json(str(receipt), {"version": 1, "source": relative, "proof": proof, "identity": identity})
    return True


def replay_legacy_archives(root, limit=10):
    global _cursor
    manifest = Path(os.getenv("LEGACY_ARCHIVE_OWNER_MANIFEST") or Path(root) / "data/legacy_ownership.json")
    if not manifest.exists(): return 0
    entries = sorted(json.loads(manifest.read_text(encoding="utf-8")).items())
    if not entries: return 0
    completed = 0
    for offset in range(min(limit, len(entries))):
        relative, proof = entries[(_cursor + offset) % len(entries)]
        try: completed += bool(import_reviewed_archive(root, relative, proof))
        except Exception as error: print("[legacy_history] source retained", relative, type(error).__name__)
    _cursor = (_cursor + min(limit, len(entries))) % len(entries)
    return completed

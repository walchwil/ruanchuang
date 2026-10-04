"""Owned audio acceptance and committed transcription results survive lost responses."""
import hashlib
import json
from pathlib import Path
import re
import tempfile
import os
from contextlib import nullcontext

from run.services.elite_ideas_persistence import _atomic_write_json, _hash_json_obj
from run.services.sparky_history import _archive_lock, _generation_lock
from run.services.storage_capacity import require_space


def transcribe_owned_audio(stream, filename, user_id, request_id, project_root, transcribe):
    if type(user_id) is not int or user_id <= 0 or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", request_id or ""):
        raise ValueError("Invalid audio acceptance identity")
    directory = Path(project_root) / "data/meeting_transcriptions" / f"user{user_id}_{request_id}"
    metadata = directory / "accepted.json"
    with _generation_lock(str(metadata)), _archive_lock(metadata):
        directory.mkdir(parents=True, exist_ok=True)
        suffix = Path((filename or "audio").replace("\\", "/")).suffix
        suffix = suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,10}", suffix) else ".audio"
        audio = directory / ("original" + suffix)
        digest = hashlib.sha256()
        size = 0
        temporary = None
        try:
            existing = metadata.exists()
            if not existing: require_space(directory)
            with (nullcontext(None) if existing else tempfile.NamedTemporaryFile(dir=directory, suffix=".pending", delete=False)) as output:
                if output is not None: temporary = Path(output.name)
                while body := stream.read(64 * 1024):
                    digest.update(body)
                    size += len(body)
                    if output is not None:
                        require_space(directory, len(body))
                        output.write(body)
                if output is not None:
                    output.flush()
                    os.fsync(output.fileno())
            if not size: raise ValueError("Audio input is empty")
            identity = {"version": 1, "user_id": user_id, "id": request_id,
                "audio_sha256": digest.hexdigest(), "byte_size": size, "audio": audio.name}
            if existing:
                accepted = json.loads(metadata.read_text(encoding="utf-8"))
                if _hash_json_obj(accepted.get("identity")) != _hash_json_obj(identity):
                    raise ValueError("Audio request reused for a different input; original retained")
            else:
                originals = list(directory.glob("original.*"))
                if originals:
                    if originals != [audio]: raise ValueError("Unconfirmed audio original differs; retained")
                    with audio.open("rb") as source:
                        if hashlib.file_digest(source, "sha256").hexdigest() != identity["audio_sha256"]:
                            raise ValueError("Unconfirmed audio original differs; retained")
                else:
                    os.replace(temporary, audio)
                    temporary = None
                accepted = {"identity": identity}
                _atomic_write_json(str(metadata), accepted)
            if "result" in accepted:
                result = accepted["result"]
                if accepted.get("result_sha256") != _hash_json_obj(result) or not _valid_result(result):
                    raise RuntimeError("Committed audio result needs repair; original retained")
            else:
                with audio.open("rb") as source:
                    if hashlib.file_digest(source, "sha256").hexdigest() != identity["audio_sha256"]:
                        raise RuntimeError("Accepted audio changed; original retained")
                result = transcribe(str(audio))
                if not _valid_result(result): raise RuntimeError("Transcription response incomplete; input retained")
                accepted.update(result=result, result_sha256=_hash_json_obj(result))
                _atomic_write_json(str(metadata), accepted)
            return {**result, "id": request_id, "user_id": user_id, "audio_sha256": identity["audio_sha256"]}
        finally:
            if temporary is not None: temporary.unlink(missing_ok=True)


def _valid_result(result):
    return isinstance(result, dict) and result.get("status") == "success" and \
        isinstance(result.get("minutes"), str) and bool(result["minutes"].strip())

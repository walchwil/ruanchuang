"""Owned audio acceptance and committed transcription results survive lost responses."""
import hashlib
import json
from pathlib import Path
import re
import tempfile
import os
from contextlib import nullcontext
from datetime import datetime, timezone

from run.services.elite_ideas_persistence import _atomic_write_json, _hash_json_obj
from run.services.sparky_history import _archive_lock, _generation_lock
from run.services.storage_capacity import require_space
from run.services.learning_db import api_base_url, requests_session_for_url


def transcribe_owned_audio(stream, filename, user_id, request_id, project_root, transcribe, duration=0, course_name=""):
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
                info = {"audio_file_name": Path((filename or audio.name).replace("\\", "/")).name[:255],
                    "duration": duration, "course_name": course_name,
                    "created_at": datetime.now(timezone.utc).isoformat()}
                accepted = {"identity": identity, "info": info, "info_sha256": _hash_json_obj(info)}
                _atomic_write_json(str(metadata), accepted)
            return _complete_accepted(metadata, accepted, transcribe)
        finally:
            if temporary is not None: temporary.unlink(missing_ok=True)


def _valid_result(result):
    return isinstance(result, dict) and result.get("status") == "success" and \
        isinstance(result.get("minutes"), str) and bool(result["minutes"].strip())


def _validate_accepted(metadata, accepted):
    if not isinstance(accepted, dict) or not isinstance(accepted.get("identity"), dict):
        raise ValueError("Invalid meeting acceptance record")
    identity = accepted["identity"]
    owner, memo_id = identity["user_id"], identity["id"]
    if type(owner) is not int or owner <= 0 or not isinstance(memo_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", memo_id):
        raise ValueError("Invalid accepted meeting owner or ID")
    if metadata.parent.name != f"user{owner}_{memo_id}" or type(identity.get("version")) is not int or identity["version"] != 1 or \
        type(identity.get("byte_size")) is not int or identity["byte_size"] <= 0 or \
        not re.fullmatch(r"[0-9a-f]{64}", identity.get("audio_sha256", "")) or \
        not re.fullmatch(r"original\.[A-Za-z0-9]{1,10}", identity.get("audio", "")):
        raise ValueError("Invalid accepted meeting input")
    if "info" in accepted:
        info = accepted["info"]
        if not isinstance(info, dict) or accepted.get("info_sha256") != _hash_json_obj(info) or type(info.get("duration")) is not int or \
            info["duration"] < 0 or not isinstance(info.get("course_name"), str) or len(info["course_name"]) > 255 or \
            not isinstance(info.get("audio_file_name"), str) or len(info["audio_file_name"]) > 255:
            raise ValueError("Accepted meeting metadata changed")
        datetime.fromisoformat(info["created_at"])
    return identity


def _complete_accepted(metadata, accepted, transcribe):
    identity = _validate_accepted(metadata, accepted)
    if "result" in accepted:
        result = accepted["result"]
        if accepted.get("result_sha256") != _hash_json_obj(result) or not _valid_result(result):
            raise RuntimeError("Committed audio result needs repair; original retained")
    else:
        audio = metadata.parent / identity["audio"]
        with audio.open("rb") as source:
            if audio.stat().st_size != identity["byte_size"] or hashlib.file_digest(source, "sha256").hexdigest() != identity["audio_sha256"]:
                raise RuntimeError("Accepted audio changed; original retained")
        result = transcribe(str(audio))
        if not _valid_result(result): raise RuntimeError("Transcription response incomplete; input retained")
        accepted.update(result=result, result_sha256=_hash_json_obj(result))
        _atomic_write_json(str(metadata), accepted)
    # Upgrade only archives with explicit validated ownership; no legacy account inference.
    if "info" not in accepted:
        info = {"audio_file_name": identity["audio"], "duration": 0, "course_name": "",
            "created_at": datetime.fromtimestamp(metadata.stat().st_mtime, timezone.utc).isoformat()}
        accepted.update(info=info, info_sha256=_hash_json_obj(info))
        _atomic_write_json(str(metadata), accepted)
    deleted = _publish_memo(accepted)
    accepted["delivery"] = {"identity_sha256": _hash_json_obj(identity),
        "result_sha256": accepted["result_sha256"], "deleted": deleted}
    _atomic_write_json(str(metadata), accepted)
    return {**result, "status": "deleted" if deleted else "success", "id": identity["id"],
        "user_id": identity["user_id"], "audio_sha256": identity["audio_sha256"]}


def _publish_memo(accepted):
    identity, info = accepted["identity"], accepted["info"]
    parsed = parse_meeting_minutes(accepted["result"]["minutes"])
    payload = {"id": identity["id"], "user_id": identity["user_id"], **info,
        "audio_file_size": identity["byte_size"], "raw_text": parsed["rawText"],
        "minutes_markdown": accepted["result"]["minutes"], "summary": parsed["summary"], "topic": parsed["topic"][:255],
        "points_json": json.dumps(parsed["points"], ensure_ascii=False),
        "todos_json": json.dumps(parsed["todos"], ensure_ascii=False)}
    url = api_base_url() + "/meeting-memos/initial"
    with requests_session_for_url(url) as session:
        response = session.post(url, json=payload, timeout=(0.5, 5))
    if response.status_code == 410:
        receipt = response.json().get("detail")
        if _hash_json_obj(receipt) != _hash_json_obj({"id": identity["id"], "user_id": identity["user_id"], "deleted": True}):
            raise RuntimeError("Meeting deletion acknowledgement differs")
        return True
    response.raise_for_status()
    receipt = response.json()
    if type(receipt.get("user_id")) is not int or receipt["user_id"] != identity["user_id"] or receipt.get("id") != identity["id"]:
        raise RuntimeError("Meeting SQL acknowledgement differs")
    return False


def pending_meeting_transcriptions(project_root):
    # ponytail: scan compact acceptance records; add an indexed outbox when measured backlog warrants it.
    pending = []
    for metadata in sorted((Path(project_root) / "data/meeting_transcriptions").glob("*/accepted.json")):
        try:
            accepted = json.loads(metadata.read_text(encoding="utf-8"))
            identity = _validate_accepted(metadata, accepted)
            delivery = accepted.get("delivery", {})
            if not isinstance(delivery, dict): raise ValueError("Invalid meeting delivery receipt")
            if "result" in accepted and _valid_result(accepted["result"]) and \
                accepted.get("result_sha256") == _hash_json_obj(accepted["result"]) and \
                delivery.get("identity_sha256") == _hash_json_obj(identity) and \
                delivery.get("result_sha256") == accepted["result_sha256"] and type(delivery.get("deleted")) is bool:
                continue
            pending.append(str(metadata))
        except (OSError, ValueError, KeyError, TypeError):
            # Corrupt evidence remains available for repair, without blocking unrelated inputs.
            continue
    return pending


def resume_meeting_transcription(metadata, transcribe):
    metadata = Path(metadata)
    with _generation_lock(str(metadata)), _archive_lock(metadata):
        return _complete_accepted(metadata, json.loads(metadata.read_text(encoding="utf-8")), transcribe)


def parse_meeting_minutes(raw):
    """The existing Kotlin Markdown grammar, also used for server history/search fields."""
    topic, mode, block = "", None, ""
    points, conclusions, todos = [], [], []
    def clean(line):
        line = line.replace("**", "").replace("__", "")
        line = re.sub(r"^\s*[-*]\s+", "", line, flags=re.ASCII)
        return re.sub(r"^\s*\d+\.\s*", "", line, flags=re.ASCII).strip()
    for line in re.split(r"\r\n|\r|\n", raw.strip()):
        line = line.strip()
        if not line: continue
        heading = next((value for prefix, value in (("## 会议主题", "topic"), ("## 核心观点", "points"),
            ("## 达成的结论", "conclusions"), ("## 待办事项", "todos")) if line.startswith(prefix)), None)
        if heading:
            if block.strip(): points.append(block.strip())
            block, mode = "", heading
            continue
        if line.startswith(("# ", "---", "*纪要整理人", "*整理日期")): continue
        cleaned = clean(line)
        if not cleaned: continue
        if mode == "topic" and not topic: topic = cleaned
        elif mode == "points":
            if re.fullmatch(r"\s*\d+\.\s+[^\r\n\u0085\u2028\u2029]*", line, flags=re.ASCII):
                if block.strip(): points.append(block.strip())
                block = cleaned
            elif re.fullmatch(r"\s*[*-]\s+[^\r\n\u0085\u2028\u2029]*", line, flags=re.ASCII): block += ("\n" if block else "") + "• " + cleaned
            elif not line.startswith(("**【", "【")): block += ("\n" if block else "") + cleaned
        elif mode == "conclusions": conclusions.append(cleaned)
        elif mode == "todos": todos.append(cleaned)
    if block.strip(): points.append(block.strip())
    summary = (f"本次会议主题为“{topic}”。" if topic else "") + \
        ("会议围绕" + "；".join(points[:3]) + "等核心内容展开。" if points else "") + \
        ("并形成了后续待办安排。" if todos else "")
    return {"topic": topic, "summary": summary.strip(), "points": list(dict.fromkeys(points)),
        "conclusions": list(dict.fromkeys(conclusions)), "todos": list(dict.fromkeys(todos)), "rawText": raw.strip()}

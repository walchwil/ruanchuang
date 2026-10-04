"""Actual audio route/receipts with only the remote ASR response substituted."""
import hashlib
from pathlib import Path
from check_meeting_transcriptions import attach_meeting_routes, attach_meeting_recovery
from run.services.elite_ideas_persistence import _atomic_write_json
from run.services import meeting_transcriptions


def attach_native_meeting_routes(app, directory, audit, audit_lock):
    with audit_lock:
        audit["meeting_starts"] = audit.get("meeting_starts", 0) + 1
        audit.setdefault("meeting_calls", [])
        audit.setdefault("meeting_requests", 0)
        audit.setdefault("lost_meeting_receipts", 0)
        _atomic_write_json(str(directory / "audit.json"), audit)

    def transcribe(path):
        raw = Path(path).read_bytes()
        if len(raw) < 32 or raw[4:8] != b"ftyp": raise ValueError("Fixture expected finalized real Android MP4 audio")
        with audit_lock:
            audit["meeting_calls"].append(hashlib.sha256(raw).hexdigest())
            _atomic_write_json(str(directory / "audit.json"), audit)
        return {"status": "success", "minutes": "# 会议纪要\n## 会议主题\nNative classroom meeting\n"
            "## 核心观点\n1. Native saved concept\n- Native supporting detail\n"
            "## 达成的结论\n- Native saved conclusion\n## 待办事项\n- Native saved action", "processing_time": 0.01}

    data = directory / "meeting-data"
    attach_meeting_routes(app, data, transcribe)
    # Lose SQL connectivity after the gateway result commit, until an actual gateway restart.
    if audit["meeting_starts"] == 1:
        def offline_session(url):
            raise OSError("Disposable fixture SQL publication outage")
        meeting_transcriptions.requests_session_for_url = offline_session

    attach_meeting_recovery(app, data, transcribe)

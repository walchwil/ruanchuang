"""Durable generation receipts; owned archives retry delivery to Learning_DB."""

from contextlib import contextmanager
from datetime import date, datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url

_guard = threading.Lock()
_active = {}
_replay_cursor = 0


@contextmanager
def _generation_lock(key):
    # Entries exist only while a request is active; unrelated jobs do not share a generation lock.
    with _guard:
        entry = _active.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with _guard:
            entry[1] -= 1
            if entry[1] == 0:
                del _active[key]


@contextmanager
def _archive_lock(path):
    from run.services.job_coordination import coordinate_job
    with coordinate_job(path), _native_archive_lock(path):
        yield


@contextmanager
def _native_archive_lock(path):
    """Native advisory lock also survives worker restarts without stale lock ownership."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep the lock inode: deleting it would allow a new worker to bypass an existing waiter's lock.
    with path.with_suffix(".lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            if handle.seek(0, os.SEEK_END) == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def generate_owned_link(request, project_root, generator):
    owner = int(request["user_id"])
    identity = request["client_request_id"]
    if owner <= 0 or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity or ""):
        raise ValueError("Invalid SparkyLink generation identity")
    for field in ("date_a", "date_b"):
        if date.fromisoformat(request[field]).isoformat() != request[field]:
            raise ValueError("Invalid SparkyLink date")
    directory = Path(project_root) / "data" / "sparky_history"
    path = directory / f"user{owner}_{identity}.json"
    with _generation_lock(str(path)), _archive_lock(path):
        if path.exists():
            archive = json.loads(path.read_text(encoding="utf-8"))
            if archive["request"] != request:
                raise ValueError("SparkyLink request identity reused for different inputs")
            _bind_link_presentation(archive, project_root)
            return archive["payload"], str(path)
        result = generator(date_a=request["date_a"], date_b=request["date_b"], user_id=owner,
            force_regen=bool(request.get("force_regen")), save_to_file=bool(request.get("save_to_file", True)),
            use_mock=bool(request.get("mock")),
            agent_run_id=identity,
            analysis_dir=str(Path(project_root) / "data/data_screenshot/analysis"),
            daily_briefs_dir=str(Path(project_root) / "data/daily_briefs"))
        briefing = result.get("briefing")
        if not isinstance(briefing, dict):
            raise RuntimeError("Invalid SparkyLink generator response")
        payload = {"id": identity, "user_id": owner, "date_a": request["date_a"], "date_b": request["date_b"],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "insight": briefing.get("posterior_insight", ""), "concepts": briefing.get("key_concepts", "")}
        if not payload["insight"] and not payload["concepts"]:
            raise RuntimeError("Empty SparkyLink generator response")
        directory.mkdir(parents=True, exist_ok=True)
        archive = {"request": request, "payload": payload}
        if result.get("agent") is not None:
            archive["agent"] = result["agent"]
        presentation = Path(result.get("archived_at") or "")
        directory_root = (Path(project_root) / "data/daily_briefs").resolve()
        if result.get("archived_at") and presentation.resolve().parent == directory_root and presentation.is_file():
            try:
                raw = presentation.read_bytes()
                if type(briefing.get("user_id")) is int and briefing["user_id"] == owner and json.loads(raw) == briefing:
                    archive["presentation"] = {"name": presentation.name, "sha256": hashlib.sha256(raw).hexdigest()}
            except (OSError, ValueError, UnicodeError):
                # The accepted result survives an unavailable optional presentation copy.
                pass
        _atomic_write_json(str(path), archive)
        _bind_link_presentation(archive, project_root)
        return payload, str(path)


def _bind_link_presentation(archive, project_root):
    binding = archive.get("presentation")
    if binding is None: return
    name = binding["name"]
    if not isinstance(name, str) or Path(name).name != name or not name.endswith(".json"):
        raise ValueError("Invalid SparkyLink presentation path; original retained")
    path = Path(project_root) / "data/daily_briefs" / name
    if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == binding["sha256"]:
        _atomic_write_json(str(path) + ".recommendation", {"version": 1, "user_id": archive["payload"]["user_id"],
            "id": archive["payload"]["id"], "sha256": binding["sha256"]})


def link_presentation_receipt(path, user_id):
    receipt = Path(str(path) + ".recommendation")
    if not receipt.exists(): return None
    item = json.loads(receipt.read_text(encoding="utf-8"))
    if not isinstance(item, dict) or type(item.get("version")) is not int or item["version"] != 1 or \
            type(item.get("user_id")) is not int or item["user_id"] != user_id or \
            not isinstance(item.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item["id"]) or \
            not isinstance(item.get("sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"]):
        raise ValueError("Invalid SparkyLink presentation receipt; original retained")
    # A new file version is independent until a new accepted request explicitly binds it.
    return item["id"] if hashlib.sha256(Path(path).read_bytes()).hexdigest() == item["sha256"] else None


def _link_order(item, user_id):
    if not isinstance(item, dict) or type(item.get("user_id")) is not int or item["user_id"] != user_id or \
            not isinstance(item.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", item["id"]):
        raise ValueError("SparkyLink history identity differs")
    for field in ("date_a", "date_b"):
        if not isinstance(item.get(field), str) or date.fromisoformat(item[field]).isoformat() != item[field]:
            raise ValueError("Invalid SparkyLink history date")
    if not isinstance(item.get("created_at"), str): raise ValueError("SparkyLink archive time missing")
    stamp = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
    return stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).astimezone(timezone.utc), item["id"]


def owned_link_pages(user_id):
    base = api_base_url()
    params = {"user_id": user_id, "limit": 100}
    cursor = None
    with requests_session_for_url(base) as session:
        while True:
            response = session.get(f"{base}/sparky-links", params=params, timeout=10)
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, list) or len(page) > 100: raise ValueError("Invalid SparkyLink history page")
            for item in page:
                order = _link_order(item, user_id)
                if cursor is not None and order >= cursor or "insight" in item or "concepts" in item:
                    raise ValueError("SparkyLink metadata cursor or projection differs")
                cursor = order
            yield page
            if len(page) < 100: break
            params.update(before_created_at=page[-1]["created_at"], before_id=page[-1]["id"])


def owned_link_payload(item, user_id):
    _link_order(item, user_id)
    base = api_base_url()
    with requests_session_for_url(base) as session:
        response = session.get(f"{base}/sparky-links/{item['id']}", params={"user_id": user_id}, timeout=10)
        response.raise_for_status()
        payload = response.json()
    _link_order(payload, user_id)
    if any(payload.get(field) != item[field] for field in ("id", "user_id", "date_a", "date_b", "created_at")) or \
            not isinstance(payload.get("insight"), str) or not isinstance(payload.get("concepts"), str) or \
            not (payload["insight"].strip() or payload["concepts"].strip()):
        raise ValueError("Selected SparkyLink history changed or body unavailable")
    return {"user_id": user_id, "posterior_insight": payload["insight"], "key_concepts": payload["concepts"],
        "created_at": payload["created_at"], "prompt_questions": []}


def persist_link_archive(path):
    if os.getenv("LEARNING_DB_DISABLE") == "1":
        return False
    path = Path(path)
    if not re.fullmatch(r"user[1-9]\d*_[A-Za-z0-9_-]{1,64}\.json", path.name):
        return False
    archive = json.loads(path.read_text(encoding="utf-8"))
    payload = archive["payload"]
    if path.name != f"user{payload['user_id']}_{payload['id']}.json":
        raise ValueError("SparkyLink archive owner mismatch")
    # Replay a failed optional cache write without rerunning either model or changing public history.
    agent = archive.get("agent")
    cache_receipt = path.with_suffix(".cache_receipt")
    if isinstance(agent, dict) and agent.get("cache_publication") == "pending" and not cache_receipt.exists():
        try:
            from run.services.sparky_cache import SparkyCache
            cache = SparkyCache(payload["user_id"], session_factory=requests_session_for_url)
            acknowledged = cache.publish(agent)
            _atomic_write_json(str(cache_receipt), {"status": "stored" if acknowledged else "ineligible"})
        except Exception as error:
            status = getattr(getattr(error, "response", None), "status_code", None)
            if status == 409:
                _atomic_write_json(str(cache_receipt), {"status": "stale"})
    receipt = path.with_suffix(".receipt")
    if receipt.exists():
        return True
    url = f"{api_base_url()}/sparky-links"
    with requests_session_for_url(url) as session:
        response = session.post(url, json=payload, timeout=10)
        response.raise_for_status()
        acknowledged = response.json()
        if any(acknowledged.get(field) != payload[field] for field in ("id", "user_id", "date_a", "date_b", "insight", "concepts")):
            raise RuntimeError("SparkyLink history acknowledgement mismatch")
    _atomic_write_json(str(receipt), {"id": payload["id"], "user_id": payload["user_id"]})
    return True


def replay_link_archives(project_root):
    global _replay_cursor
    directory = Path(project_root) / "data/sparky_history"
    paths = sorted(directory.glob("user*.json"))
    if not paths:
        return
    # ponytail: rotate ten files; use a DB outbox when archive scanning becomes costly.
    start = _replay_cursor % len(paths)
    window = [paths[(start + offset) % len(paths)] for offset in range(min(10, len(paths)))]
    _replay_cursor = (start + len(window)) % len(paths)
    for path in window:
        try:
            persist_link_archive(path)
        except Exception:
            # The archive remains the durable pending fact even if the phone loses its response.
            pass


def try_persist_link_archive(path):
    try:
        return persist_link_archive(path)
    except Exception as error:
        print("[sparky_history] retained pending archive", Path(path).name, type(error).__name__)
        return False

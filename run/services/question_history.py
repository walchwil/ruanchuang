"""Restore SQL-only answers into the same immutable archive used by node history."""
import json
import re
from urllib.parse import quote

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.knowledge_trajectory import scoped_session_id
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.sparky_history import _archive_lock, _generation_lock


def _result_from_sql(row):
    return {"query": row["query"], "answer": row["answer"], "rewritten_query": row.get("rewritten_query"),
        "retrieved_node_ids": row.get("retrieved_node_ids"), "retrieval_latency_ms": row.get("retrieval_latency_ms")}


def _legacy_request(scope, row, node_id):
    return {**scope, "query": row["query"], "node_id": node_id, "node_path": row.get("node_path"),
        "node_title": row.get("node_title"), "source": row.get("source"), "save_analysis": False}


def _validate_row(job, row, result=None):
    from run.services.knowledge_questions import _time
    request = job["request"]
    path = request.get("node_path")
    path = " > ".join(path) if isinstance(path, list) else path
    if path != row.get("node_path") or _time(job["accepted_at"]) != _time(row["created_at"]) or any(
        request.get(key) != row.get(key) for key in ("user_id", "tree_id", "node_id", "node_title", "source", "query")):
        raise ValueError("SQL history conflicts with original question")
    if result is not None and any(result[key] != value for key, value in _result_from_sql(row).items() if key in result):
        raise ValueError("SQL answer conflicts with original archive")
    return result


def sql_copy_original(store, identity, job, candidate=None):
    """A verified old import may be hidden only while its complete original still exists."""
    from run.services.knowledge_questions import _hash, _time
    path = store.directory / "jobs" / identity.split(".")[0] / identity.split(".")[1]
    marker = path / "sql_copy.json"
    if not marker.exists():
        if candidate is None or (path / "delivery.json").exists(): return None
        _, original = store._read(candidate)
        row = store.question(candidate)
        if row is None or _hash(candidate) != job["client_request_id"]: return None
        row["created_at"] = original["accepted_at"]
        if job["request"] != _legacy_request(store.scope(original["request"]), row, original["request"].get("node_id")): return None
        _validate_row(job, row, store.result(identity))
        with _generation_lock(str(path)), _archive_lock(path):
            _atomic_write_json(str(marker), {"version": 1, "original_identity": candidate, "input_sha256": job["input_sha256"]})
    link = json.loads(marker.read_text(encoding="utf-8"))
    source = link.get("original_identity", "")
    if link.get("version") != 1 or link.get("input_sha256") != job["input_sha256"] or _hash(source) != job["client_request_id"]:
        raise ValueError("Invalid SQL copy provenance; retained")
    try: _, original = store._read(source)
    except FileNotFoundError: return None
    if store.scope(original["request"]) != store.scope(job["request"]) or _time(original["accepted_at"]) != _time(job["accepted_at"]) or any(
        original["request"].get(key) != job["request"].get(key) for key in ("query", "node_id")):
        raise ValueError("SQL copy original conflicts; retained")
    original_result, copied_result = store.result(source), store.result(identity)
    if original_result is None: return None
    if copied_result is None or any(original_result.get(key) != copied_result.get(key) for key in ("query", "answer", "rewritten_query")):
        raise ValueError("SQL copy answer conflicts; retained")
    return source


def _restore_row(store, scope, row, node_id, receipt_index):
    from run.services.knowledge_questions import _hash, _time
    client_id = row.get("archive_client_request_id")
    request = row.get("archive_request")
    receipt = row.get("client_request_id")
    if request is not None or client_id is not None:
        if not isinstance(request, dict) or not isinstance(client_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", client_id) or store.scope(request) != scope:
            raise ValueError("SQL original question scope unavailable")
        identity = _hash(scope) + "." + _hash([scope, client_id])
        if _hash(identity) != receipt: raise ValueError("SQL original receipt identity mismatch")
    elif receipt in receipt_index:
        identity = receipt_index[receipt]
        _, original = store._read(identity)
        request, client_id = original["request"], original["client_request_id"]
    else:
        client_id = receipt or f"legacy_sql_{row['id']}"
        request = _legacy_request(scope, row, node_id)
        identity = _hash(scope) + "." + _hash([scope, client_id])
    path = store.directory / "jobs" / identity.split(".")[0] / identity.split(".")[1]
    job = {"version": 1, "request": request, "client_request_id": client_id,
        "accepted_at": _time(row["created_at"]).isoformat(), "input_sha256": _hash(request)}
    with _generation_lock(str(path)), _archive_lock(path):
        if (path / "request.json").exists():
            _, existing = store._read(identity)
            if existing["request"] != request: raise ValueError("SQL original input changed")
            result = _validate_row(existing, row, store.result(identity))
            job = existing
        else:
            _validate_row(job, row)
            result = None
        if result is None:
            result = _result_from_sql(row)
            _atomic_write_json(str(path / "result.json"), {"version": 1, "input_sha256": job["input_sha256"],
                "result_sha256": _hash(result), "result": result, "origin": "sql"})
        if not (path / "request.json").exists(): _atomic_write_json(str(path / "request.json"), job)

    # Prior versions imported the SQL receipt hash as a new request ID. Retain its bytes,
    # and mark only an exactly matching reconstruction of this same SQL row as a copy.
    if receipt and receipt != client_id and _hash(identity) == receipt:
        copy_identity = _hash(scope) + "." + _hash([scope, receipt])
        copy_path = store.directory / "jobs" / _hash(scope) / copy_identity.split(".")[1]
        with _generation_lock(str(copy_path)), _archive_lock(copy_path):
            if (copy_path / "request.json").exists():
                _, copy = store._read(copy_identity)
                if copy["request"] == _legacy_request(scope, row, node_id):
                    _validate_row(copy, row, store.result(copy_identity))
                    if not (copy_path / "delivery.json").exists():
                        _atomic_write_json(str(copy_path / "sql_copy.json"), {"version": 1,
                            "original_identity": identity, "input_sha256": copy["input_sha256"]})
    return identity


def restore_sql_history(store, scope, node_id):
    from run.services.knowledge_questions import _hash, _time
    scoped = scoped_session_id(scope["session_id"], scope["user_id"], scope["tree_id"], scope["map_id"])
    candidates = list(dict.fromkeys([scoped, scope["session_id"]]))
    from run.services.question_scopes import scope_snapshot
    cutoff = scope_snapshot(store, scope).get("cleared_before") or store._state(scope).get("cleared_before")
    scope_path = store.directory / "jobs" / _hash(scope)
    receipt_index = {_hash(_hash(scope) + "." + path.name): _hash(scope) + "." + path.name
        for path in scope_path.glob("*") if path.is_dir() and re.fullmatch(r"[a-f0-9]{64}", path.name)}
    for session_id in candidates:
        cursor_path = store.directory / "sql_history" / _hash([scope, node_id, session_id])
        with _generation_lock(str(cursor_path)), _archive_lock(cursor_path):
            cursor = json.loads(cursor_path.read_text(encoding="utf-8")) if cursor_path.exists() else {}
            if cursor.get("version") == 2 and (type(cursor.get("after_id")) is not int or cursor["after_id"] < 0 or
                not isinstance(cursor.get("archives"), list) or any(not isinstance(identity, str) or not re.fullmatch(_hash(scope) + r"\.[a-f0-9]{64}", identity) for identity in cursor["archives"])):
                raise ValueError("Invalid SQL history cursor provenance; retained")
            # A SQL cursor is derived state, never proof that the corresponding archive still exists.
            if cursor.get("version") != 2 or any(not (store.directory / "jobs" / identity.split(".")[0] / identity.split(".")[1] / filename).is_file()
                for identity in cursor.get("archives", []) for filename in ("request.json", "result.json")):
                cursor = {"version": 2, "after_id": 0, "archives": []}
            while True:
                url = f"{api_base_url()}/knowledge-tree/sessions/{quote(session_id, safe='')}/archive"
                with requests_session_for_url(url) as connection:
                    response = connection.get(url, params={"user_id": scope["user_id"], "tree_id": scope["tree_id"],
                        "node_id": node_id, "after_id": cursor["after_id"], "limit": 100}, timeout=(0.3, 3))
                response.raise_for_status()
                payload = response.json()
                if payload.get("version") != 1 or not isinstance(payload.get("items"), list):
                    raise ValueError("SQL history protocol unavailable")
                remote_cutoff = payload.get("cleared_before")
                if remote_cutoff and (not cutoff or _time(remote_cutoff) > _time(cutoff)):
                    cutoff = remote_cutoff
                for row in payload["items"]:
                    if row.get("session_id") != session_id or row.get("user_id") != scope["user_id"] or row.get("tree_id") != scope["tree_id"] or row.get("node_id") != node_id or type(row.get("id")) is not int or row["id"] <= cursor["after_id"]:
                        raise ValueError("SQL question scope/cursor mismatch")
                    if isinstance(row.get("answer"), str) and (not cutoff or _time(row["created_at"]) > _time(cutoff)):
                        identity = _restore_row(store, scope, row, node_id, receipt_index)
                        if identity not in cursor["archives"]: cursor["archives"].append(identity)
                    cursor["after_id"] = row["id"]
                _atomic_write_json(str(cursor_path), cursor)
                if len(payload["items"]) < 100:
                    break
    return cutoff

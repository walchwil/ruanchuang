"""Restore SQL-only answers into the same immutable archive used by node history."""
import json
from urllib.parse import quote

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.knowledge_trajectory import scoped_session_id
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.sparky_history import _archive_lock, _generation_lock


def restore_sql_history(store, scope, node_id):
    from run.services.knowledge_questions import _hash, _time
    scoped = scoped_session_id(scope["session_id"], scope["user_id"], scope["tree_id"], scope["map_id"])
    candidates = list(dict.fromkeys([scoped, scope["session_id"]]))
    cutoff = None
    for session_id in candidates:
        cursor_path = store.directory / "sql_history" / _hash([scope, node_id, session_id])
        with _generation_lock(str(cursor_path)), _archive_lock(cursor_path):
            cursor = json.loads(cursor_path.read_text(encoding="utf-8")) if cursor_path.exists() else {"after_id": 0}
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
                    client_id = row.get("client_request_id") or f"legacy_sql_{row['id']}"
                    identity = _hash(scope) + "." + _hash([scope, client_id])
                    path = store.directory / "jobs" / _hash(scope) / _hash([scope, client_id])
                    request = {**scope, "query": row["query"], "node_id": node_id, "node_path": row.get("node_path"),
                        "node_title": row.get("node_title"), "source": row.get("source"), "save_analysis": False}
                    job = {"version": 1, "request": request, "client_request_id": client_id,
                        "accepted_at": _time(row["created_at"]).isoformat(), "input_sha256": _hash(request)}
                    if isinstance(row.get("answer"), str):
                        with _generation_lock(str(path)), _archive_lock(path):
                            if not (path / "request.json").exists():
                                result = {"query": row["query"], "answer": row["answer"], "rewritten_query": row.get("rewritten_query")}
                                # Result first, request last: partial imports are invisible to replay/history.
                                _atomic_write_json(str(path / "result.json"), {"version": 1, "input_sha256": job["input_sha256"],
                                    "result_sha256": _hash(result), "result": result})
                                _atomic_write_json(str(path / "request.json"), job)
                            else:
                                _, existing = store._read(identity)
                                if existing["request"]["query"] != row["query"] or store.scope(existing["request"]) != scope:
                                    raise ValueError("SQL history identity conflicts with archive")
                    cursor = {"after_id": row["id"]}
                    _atomic_write_json(str(cursor_path), cursor)
                if len(payload["items"]) < 100:
                    break
    return cutoff

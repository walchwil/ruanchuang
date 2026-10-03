"""Scoped HTTP trajectory gateway with bounded durable local restoration."""

from __future__ import annotations

import os
import hashlib
import json
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from .learning_db import requests_session_for_url


def _base_url() -> str:
    return (os.getenv("LEARNING_DB_API_BASE_URL") or "http://localhost:8000/api/v1").rstrip("/")


def scoped_session_id(session_id, user_id=None, tree_id=None, map_id=None):
    if user_id is None:
        return session_id
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("Invalid session account")
    identity = json.dumps([user_id, str(tree_id or "").strip(), map_id, session_id], ensure_ascii=False, separators=(",", ":"))
    return "kt1_" + hashlib.sha256(identity.encode()).hexdigest()


def load_recent_questions(session_id: str, limit: int = 10, user_id=None, tree_id=None, map_id=None, store=None) -> List[Dict[str, Any]]:
    """Load recent trajectory rows; return an empty list when the DB is unavailable."""
    if not session_id:
        return []
    from run.services.knowledge_questions import KnowledgeQuestionStore, _time
    if store is None:
        from pathlib import Path
        store = KnowledgeQuestionStore(os.getenv("KNOWLEDGE_QUESTION_DIR") or Path(__file__).resolve().parents[2] / "data/knowledge_questions")
    remote = []
    scope = {"session_id": session_id, "user_id": user_id, "tree_id": tree_id, "map_id": map_id}
    from run.services.question_scopes import mobile_tree_scope, scope_snapshot
    linked = mobile_tree_scope(scope)
    remote_cutoff = None
    if linked and os.getenv("LEARNING_DB_DISABLE") != "1":
        try:
            snapshot = scope_snapshot(store, scope, refresh=True, include_trajectory=True)
            remote, remote_cutoff = snapshot.get("recent_questions", []), snapshot.get("cleared_before")
        except Exception:
            pass  # The bounded SQL probe cannot prevent answering with durable local context.
    local, cutoff = store.local_questions(session_id, user_id, tree_id, map_id, limit=limit)
    if remote_cutoff and (not cutoff or _time(remote_cutoff) > _time(cutoff)): cutoff = remote_cutoff
    scoped = scoped_session_id(session_id, user_id, tree_id, map_id)
    candidates = [scoped] if scoped == session_id else [scoped, session_id]
    try:
        for identity in candidates:
            if linked: break  # The owned linked trajectory is fetched in one bounded SQL request above.
            if os.getenv("LEARNING_DB_DISABLE") == "1": break
            url = f"{_base_url()}/knowledge-tree/sessions/{quote(identity, safe='')}/questions"
            with requests_session_for_url(url) as session:
                response = session.get(url, params={"limit": max(1, min(int(limit), 100)),
                    "user_id": user_id, "tree_id": tree_id}, timeout=(0.05, 0.25))
            if response.ok:
                remote_cutoff = response.headers.get("X-Knowledge-Cleared-Before")
                if remote_cutoff and (not cutoff or _time(remote_cutoff) > _time(cutoff)):
                    cutoff = remote_cutoff
                payload = response.json()
                if isinstance(payload, list):
                    # Older servers may ignore scope parameters. Validate every returned row too.
                    safe = [row for row in payload if isinstance(row, dict) and row.get("user_id") == user_id
                        and str(row.get("tree_id") or "").strip() == str(tree_id or "").strip()]
                    if safe:
                        remote = safe
                        break
    except Exception:
        pass
    merged = {}
    for row in remote + local:
        try:
            created = _time(row["created_at"])
            if cutoff and created <= _time(cutoff): continue
            identity = (created, row.get("node_id"), row.get("query"), row.get("answer"))
            merged[identity] = row
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(merged.values(), key=lambda row: (_time(row["created_at"]), str(row.get("id") or row.get("client_request_id") or "")))[-limit:]


def record_question(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Persist one question after a response has been produced."""
    session_id = str(payload.get("session_id") or "").strip()
    if not session_id or os.getenv("LEARNING_DB_DISABLE") == "1":
        return None
    url = f"{_base_url()}/knowledge-tree/questions"
    try:
        with requests_session_for_url(url) as session:
            response = session.post(url, json={**payload, "session_id": scoped_session_id(session_id,
                payload.get("user_id"), payload.get("tree_id"), payload.get("map_id"))}, timeout=(0.2, 2.0))
        if response.ok:
            body = response.json()
            return body if isinstance(body, dict) else None
    except Exception:
        pass
    return None


def clear_session(session_id: str, user_id=None, tree_id=None, map_id=None, cleared_before=None) -> bool:
    if not session_id or os.getenv("LEARNING_DB_DISABLE") == "1":
        return False
    try:
        scoped = scoped_session_id(session_id, user_id, tree_id, map_id)
        candidates = [scoped] if scoped == session_id else [scoped, session_id]
        results = []
        for identity in candidates:
            url = f"{_base_url()}/knowledge-tree/sessions/{quote(identity, safe='')}"
            with requests_session_for_url(url) as session:
                probe = session.get(url, params={"user_id": user_id, "tree_id": tree_id}, timeout=(0.15, 1.0))
                if probe.headers.get("X-Knowledge-Session-Scope") != "1" or probe.status_code not in (200, 404):
                    return False
                if cleared_before and probe.headers.get("X-Knowledge-Clear-Receipt") != "1": return False
                response = session.delete(url, params={"user_id": user_id, "tree_id": tree_id,
                    "cleared_before": cleared_before, "archive_session_id": session_id,
                    "archive_map_id": map_id}, timeout=(0.15, 1.0))
            # An older server must not silently delete unscoped history.
            results.append(response.ok and response.headers.get("X-Knowledge-Session-Scope") == "1")
            if cleared_before:
                from run.services.knowledge_questions import _time
                if response.headers.get("X-Knowledge-Clear-Receipt") != "1" or _time(response.json()["cleared_before"]) < _time(cleared_before):
                    return False
        return all(results)
    except Exception:
        return False

"""Verified mobile tree session links, derived from owned map creation receipts."""
import hashlib
import json
import re

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.knowledge_trajectory import scoped_session_id
from run.services.sparky_history import _archive_lock, _generation_lock


def mobile_tree_scope(scope):
    return type(scope.get("user_id")) is int and scope["user_id"] > 0 and bool(re.fullmatch(
        r"tree_chat_[A-Za-z0-9_-]{1,160}_" + str(scope["user_id"]), scope.get("session_id") or ""))


def _validate(snapshot, scope):
    if snapshot.get("version") != 1 or snapshot.get("scope") != scope or not isinstance(snapshot.get("scopes"), list) or scope not in snapshot["scopes"]:
        raise ValueError("Invalid linked question scopes")
    members, proofs, map_id = snapshot["scopes"], snapshot.get("proofs"), snapshot.get("map_id")
    if members == [scope] and proofs == [] and map_id is None: return snapshot
    if type(map_id) is not int or map_id <= 0 or not isinstance(proofs, list): raise ValueError("Invalid map link proof")
    canonical = {**scope, "map_id": map_id, "session_id": f"tree_chat_server_{map_id}_{scope['user_id']}"}
    if canonical not in members: raise ValueError("Missing canonical question scope")
    for member in members:
        if not isinstance(member, dict) or set(member) != set(scope) or any(member[key] != scope[key] for key in ("user_id", "tree_id")):
            raise ValueError("Linked question owner/root mismatch")
        if member == canonical: continue
        match = re.fullmatch(r"tree_chat_([A-Za-z0-9_-]{1,160})_" + str(scope["user_id"]), member.get("session_id") or "")
        if member.get("map_id") is not None or not match or match[1].startswith("server_") or {
            "session_id": member["session_id"], "client_request_id": hashlib.sha256(match[1].encode()).hexdigest()} not in proofs:
            raise ValueError("Unproven local tree session link")
    return snapshot


def scope_snapshot(store, scope, *, refresh=False, include_trajectory=False):
    from run.services.knowledge_questions import _hash, _time
    base = {"version": 1, "scope": scope, "scopes": [scope], "proofs": []}
    if not mobile_tree_scope(scope): return base
    path = store.directory / "scope_links" / (_hash(scope) + ".json")
    cached = _validate(json.loads(path.read_text(encoding="utf-8")), scope) if path.exists() else base
    snapshot = cached
    if refresh:
        url = api_base_url() + "/knowledge-tree/scopes"
        with requests_session_for_url(url) as connection:
            response = connection.get(url, params={**scope, "include_trajectory": include_trajectory},
                timeout=(0.05, 0.25) if include_trajectory else (0.3, 3))
        response.raise_for_status()
        snapshot = _validate(response.json(), scope)
        if snapshot.get("map_id") and snapshot.get("map_id") == cached.get("map_id"):
            # A previously verified local scope may not have delivered its first SQL question yet.
            snapshot["scopes"] = list({json.dumps(item, sort_keys=True): item for item in cached["scopes"] + snapshot["scopes"]}.values())
            snapshot["proofs"] = list({json.dumps(item, sort_keys=True): item for item in cached["proofs"] + snapshot["proofs"]}.values())
    cutoffs = [store._state(member).get("cleared_before") for member in snapshot["scopes"]]
    cutoffs.extend([snapshot.get("cleared_before"), cached.get("cleared_before")])
    cutoff = max((value for value in cutoffs if value), key=_time, default=None)
    snapshot["cleared_before"] = cutoff
    if include_trajectory:
        allowed = {identity for member in snapshot["scopes"] for identity in (
            member["session_id"], scoped_session_id(member["session_id"], member["user_id"], member["tree_id"], member["map_id"]))}
        rows = snapshot.get("recent_questions", [])
        if not isinstance(rows, list) or len(rows) > 10 or any(not isinstance(row, dict) or row.get("session_id") not in allowed or
            row.get("user_id") != scope["user_id"] or row.get("tree_id") != scope["tree_id"] for row in rows):
            raise ValueError("Unproven linked trajectory")
    if refresh:
        # Persist only derived links/cutoffs. Hydration never takes a classroom state lock inside the QA LRU lock.
        for member in snapshot["scopes"]:
            link_path = store.directory / "scope_links" / (_hash(member) + ".json")
            with _generation_lock(str(link_path)), _archive_lock(link_path):
                _atomic_write_json(str(link_path), {key: value for key, value in {**snapshot, "scope": member}.items()
                    if key != "recent_questions"})
    return snapshot


def share_node_clears(store, scopes, node_id):
    from run.services.knowledge_questions import _hash
    for scope in scopes:
        path = store._chat_visibility_path(scope, node_id).parent / "clears"
        for receipt_path in path.glob("*.json"):
            body = json.loads(receipt_path.read_text(encoding="utf-8"))
            if body.get("scope") != scope or not isinstance(body.get("node_id"), str) or not body["node_id"] or receipt_path.stem != _hash(body.get("clear_id")):
                raise ValueError("Invalid linked node clear receipt")
            if body["node_id"] != node_id: continue
            for member in scopes:
                target = store._chat_visibility_path(member, node_id).parent / "clears" / receipt_path.name
                if target.exists() and json.loads(target.read_text(encoding="utf-8")) != {**body, "scope": member}:
                    raise ValueError("Linked node clear identity conflict")
                hidden = {_hash(_hash(member) + "." + _hash([member, request])) for request in body["request_ids"]}
                if not target.exists() or not hidden <= store._chat_hidden(member, node_id):
                    store.hide_chat(**member, node_id=node_id, clear_id=body["clear_id"], request_ids=body["request_ids"])

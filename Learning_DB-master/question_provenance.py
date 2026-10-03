"""Pure question identity rules shared by SQL writes and additive upgrades."""
import hashlib
import json
import re


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def sql_session_key(scope):
    return "kt1_" + hashlib.sha256(json.dumps([scope["user_id"], str(scope["tree_id"] or "").strip(), scope["map_id"],
        scope["session_id"]], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def local_map_request_id(session_id, user_id, map_id=None):
    match = re.fullmatch(r"tree_chat_([A-Za-z0-9_-]{1,160})_" + str(user_id), session_id or "")
    if map_id is not None or not match or match[1].startswith("server_"): return None
    return hashlib.sha256(match[1].encode()).hexdigest()

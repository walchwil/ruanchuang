"""Exact-card reflections: immutable inputs, model checkpoints and SQL commit receipts."""
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

from fastapi import HTTPException
from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.sparky_history import _archive_lock, _generation_lock
from skill.review_schedule import advance_review

_cursor = 0


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()


def complete_card_reflection(payload, root, generate, questions):
    owner, identity, card_id = payload.get("user_id"), payload.get("client_request_id"), payload.get("card_id")
    if type(owner) is not int or owner <= 0 or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value or "")
        for value in (identity, card_id)) or not isinstance(payload.get("original_json"), dict) or not str(payload.get("user_reflect") or "").strip():
        raise HTTPException(422, "Exact card, original content and reflection identity are required")
    body = {key: payload.get(key) for key in ("user_id", "card_id", "client_request_id", "original_json", "user_reflect", "target_date")}
    path = Path(root) / "data/card_reflections" / digest([owner, identity])
    gate = path / "execution.json"
    with _generation_lock(str(gate)), _archive_lock(gate):
        request_path = path / "request.json"
        if request_path.exists():
            if json.loads(request_path.read_text(encoding="utf-8")) != body:
                raise HTTPException(409, "Reflection identity reused for different input")
        else:
            _atomic_write_json(str(request_path), body)
        result_path = path / "result.json"
        base = api_base_url()
        with requests_session_for_url(base) as session:
            if result_path.exists():
                result = json.loads(result_path.read_text(encoding="utf-8"))
                if result.get("input_sha256") != digest(body) or result.get("result_sha256") != digest(result.get("raw_json")):
                    raise ValueError("Reflection checkpoint damaged; retained")
            else:
                model_path = path / "model_result.json"
                if model_path.exists():
                    model = json.loads(model_path.read_text(encoding="utf-8"))
                    if model.get("input_sha256") != digest(body) or model.get("model_sha256") != digest(model.get("raw_json")):
                        raise ValueError("Reflection model checkpoint damaged; retained")
                    raw = model["raw_json"]
                    revision = model["expected_revision"]
                    node = raw.get("data") if isinstance(raw.get("data"), dict) else raw
                else:
                    response = session.get(f"{base}/knowledge-cards/{card_id}", params={"user_id": owner}, timeout=(0.3, 3))
                    if response.status_code == 404: raise HTTPException(404, "Knowledge card not found")
                    response.raise_for_status()
                    card = response.json()
                    if card.get("id") != card_id or card.get("user_id") != owner:
                        raise HTTPException(404, "Knowledge card not found")
                    if card.get("raw_json") != body["original_json"]:
                        raise HTTPException(409, "Card changed on another device; reflection retained")
                    raw = copy.deepcopy(body["original_json"])
                    node = raw.get("data") if isinstance(raw.get("data"), dict) else raw
                    source = {**node, "target_date": body["target_date"] or node.get("target_date")}
                    updated = generate(source, body["user_reflect"])
                    if not isinstance(updated, dict) or not isinstance(updated.get("key_concepts"), str) or not updated["key_concepts"].strip():
                        raise RuntimeError("Reflection model did not produce a complete answer")
                    node.update(posterior_insight=updated.get("posterior_insight", node.get("posterior_insight", "")),
                        key_concepts=updated["key_concepts"], user_reflect=body["user_reflect"], User_reflect=body["user_reflect"],
                        updated_at=datetime.now(timezone.utc).isoformat())
                    advance_review(node)
                    revision = card.get("server_revision")
                    _atomic_write_json(str(model_path), {"input_sha256": digest(body), "expected_revision": revision,
                        "raw_json": raw, "model_sha256": digest(raw)})
                prompts = questions(posterior_insight=node.get("posterior_insight", ""), key_concepts=node["key_concepts"], count=3)
                if not isinstance(prompts, list) or any(not isinstance(value, str) for value in prompts):
                    raise RuntimeError("Reflection questions are incomplete")
                node.update(prompt_questions=prompts, prompt_question="\n".join(prompts))
                result = {"input_sha256": digest(body), "result_sha256": digest(raw),
                    "expected_revision": revision, "raw_json": raw}
                _atomic_write_json(str(result_path), result)
            response = session.post(f"{base}/knowledge-cards/{card_id}/reflection", json={
                "user_id": owner, "client_request_id": identity, **result}, timeout=(0.3, 3))
            if response.status_code in (404, 409, 410):
                raise HTTPException(response.status_code, "Card changed or was deleted; reflection retained")
            response.raise_for_status()
            receipt = response.json()
            expected = {"version": 1, "user_id": owner, "card_id": card_id, "client_request_id": identity,
                "input_sha256": result["input_sha256"], "result_sha256": result["result_sha256"]}
            if any(receipt.get(key) != value for key, value in expected.items()) or not isinstance(receipt.get("card"), dict):
                raise ValueError("Incomplete reflection receipt; original retained")
            acknowledged = receipt["card"]
            if acknowledged.get("id") != card_id or acknowledged.get("user_id") != owner or not isinstance(acknowledged.get("raw_json"), dict):
                raise ValueError("Reflection receipt belongs to another card")
            if receipt.get("superseded") is not False and receipt.get("superseded") is not True:
                raise ValueError("Missing reflection revision acknowledgement")
            if not receipt["superseded"] and (acknowledged.get("server_revision") != receipt.get("applied_revision") or digest(acknowledged["raw_json"]) != result["result_sha256"]):
                raise ValueError("Reflection body was not acknowledged")
            node = acknowledged["raw_json"].get("data")
            if not isinstance(node, dict):
                node = acknowledged["raw_json"]
            _atomic_write_json(str(path / "receipt.json"), receipt)
            return {**node, "reflection_receipt": {**receipt, "user_reflect": body["user_reflect"],
                "original_json": body["original_json"], "original_sha256": digest(body["original_json"])}}


def replay_card_reflections(root, generate, questions, limit=5):
    global _cursor
    paths = sorted((Path(root) / "data/card_reflections").glob("*/request.json"))
    if not paths: return
    for offset in range(min(limit, len(paths))):
        path = paths[(_cursor + offset) % len(paths)]
        if (path.parent / "receipt.json").exists(): continue
        try: complete_card_reflection(json.loads(path.read_text(encoding="utf-8")), root, generate, questions)
        except Exception as error: print("[card_reflections] original retained", path.parent.name, type(error).__name__)
    _cursor = (_cursor + min(limit, len(paths))) % len(paths)

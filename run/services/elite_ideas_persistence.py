"""Best-effort persistence of Elite Ideas into Learning_DB.

This adapter owns idempotency, field normalization, and child foreign-key
resolution. HTTP routes should only schedule it.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from datetime import datetime
from typing import Any, Dict, Optional

import requests

from run.services.learning_db import api_base_url as _learning_db_api_base_url
from run.services.learning_db import requests_session_for_url as _requests_session_for_url

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
project_root = PROJECT_ROOT


def _truncate_str(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    try:
        value = str(value).strip()
    except Exception:
        return ""
    return value[:max_len] if max_len > 0 else value


def _to_int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        value = str(value).strip()
        return int(value) if value else None
    except Exception:
        return None


def _relpath_for_db(path_value: Any, *, max_len: int = 100) -> str:
    if not isinstance(path_value, str) or not path_value.strip():
        return ""
    raw = path_value.strip()
    try:
        if os.path.isabs(raw):
            rel = os.path.relpath(raw, project_root)
        else:
            rel = os.path.relpath(os.path.join(project_root, raw.replace("/", os.sep)), project_root)
        rel = rel.replace(os.sep, "/")
    except Exception:
        rel = os.path.basename(raw)
    return rel[:max_len]

def _learning_db_elite_ideas_enabled() -> bool:
    if os.getenv("LEARNING_DB_DISABLE") == "1":
        return False
    if os.getenv("LEARNING_DB_ELITE_IDEAS_DISABLE") == "1":
        return False
    return True


def _learning_db_elite_ideas_timeout_secs() -> float:
    for k in ("LEARNING_DB_ELITE_IDEAS_TIMEOUT_SECS", "LEARNING_DB_TIMEOUT_SECS"):
        v = str(os.getenv(k, "")).strip()
        if not v:
            continue
        try:
            t = float(v)
            if t > 0:
                return t
        except Exception:
            pass
    return 10.0


_LEARNING_DB_ELITE_IDEAS_PERSIST_LOCK = threading.Lock()


def _learning_db_elite_ideas_persist_index_path() -> str:
    # 与 Elite Ideas 落盘目录同级，避免额外配置
    d = os.path.join(project_root, "data", "elite_ideas")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "learning_db_persist_index.json")


def _load_learning_db_persist_index() -> Dict[str, Any]:
    path = _learning_db_elite_ideas_persist_index_path()
    try:
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _atomic_write_json(path: str, obj: Dict[str, Any]) -> None:
    # Flush the complete archive before atomically replacing the visible file.
    try:
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
    except Exception:
        pass

    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=os.path.dirname(path) or None)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


def _hash_json_obj(obj: Any) -> str:
    try:
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except Exception:
        raw = str(obj).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _normalize_elite_ideas_payload_for_db(*, payload: Dict[str, Any], source_path: str) -> Dict[str, Any]:
    """只保留 DB 相关字段，生成稳定可 hash 的结构（用于幂等 key）。"""

    cards_raw = payload.get("elite_idea_cards")
    cases_raw = payload.get("elite_idea_cases")
    resources_raw = payload.get("external_resources")

    cards: list[dict] = []
    if isinstance(cards_raw, list):
        for i, c in enumerate(cards_raw):
            if not isinstance(c, dict):
                continue
            idx = _to_int_or_none(c.get("card_index"))
            if idx is None:
                idx = i
            cards.append(
                {
                    "card_index": idx,
                    "daily_brief_id": _to_int_or_none(c.get("daily_brief_id")),
                    "origin_concept": _truncate_str(c.get("origin_concept", ""), 100),
                    "meta_idea_name": _truncate_str(c.get("meta_idea_name", ""), 100),
                    "meta_explanation": _truncate_str(c.get("meta_explanation", ""), 100),
                    "create_at": _truncate_str(c.get("create_at", ""), 64),
                }
            )
    cards.sort(key=lambda x: int(x.get("card_index") or 0))

    cases: list[dict] = []
    if isinstance(cases_raw, list):
        for c in cases_raw:
            if not isinstance(c, dict):
                continue
            cases.append(
                {
                    "card_index": _to_int_or_none(c.get("card_index")),
                    "case_title": _truncate_str(c.get("case_title", ""), 100),
                    "case_content": _truncate_str(c.get("case_content", ""), 100),
                    "image_path": _relpath_for_db(c.get("image_path", ""), max_len=100),
                    "query_rewrite": _truncate_str(c.get("query_rewrite", ""), 10000),
                }
            )

    resources: list[dict] = []
    if isinstance(resources_raw, list):
        for r in resources_raw:
            if not isinstance(r, dict):
                continue
            resources.append(
                {
                    "card_index": _to_int_or_none(r.get("card_index")),
                    "title": _truncate_str(r.get("title", ""), 100),
                    "url": _truncate_str(r.get("url", ""), 100),
                    "LLM_context": _truncate_str(r.get("LLM_context", ""), 10000),
                    "source": _truncate_str(r.get("source", ""), 100),
                }
            )

    # 尽量用相对路径做归因，但不强依赖
    try:
        rel_source = os.path.relpath(source_path, project_root).replace(os.sep, "/")
    except Exception:
        rel_source = os.path.basename(source_path)

    return {"source": rel_source, "cards": cards, "cases": cases, "resources": resources}


def _resolve_card_id_for_child(
    *,
    index_hint: Any,
    direct_id_hint: Any,
    idx_to_db_id: Dict[int, int],
    fallback_card_id: Optional[int],
) -> Optional[int]:
    """为 case/resource 解析外键 card_id/meta_id。

    - 优先用 card_index（0/1）映射到新插入的 card.id
    - 其次尝试 meta_id/card_id（若它是 0/1 或 1/2 这种 index）
    - 最后仅在只有 1 张卡时才 fallback
    """

    idx = _to_int_or_none(index_hint)
    if idx is not None:
        if idx in idx_to_db_id:
            return idx_to_db_id[idx]
        if (idx - 1) in idx_to_db_id:
            return idx_to_db_id[idx - 1]

    did = _to_int_or_none(direct_id_hint)
    if did is not None:
        if did in idx_to_db_id:
            return idx_to_db_id[did]
        if (did - 1) in idx_to_db_id:
            return idx_to_db_id[did - 1]

    return fallback_card_id


def _try_persist_elite_ideas_file_to_learning_db(*, elite_ideas_json_path: str) -> None:
    """把落盘的 Elite Ideas（*_elite_ideas_db.json）写入 Learning_DB。

    约束：best-effort（失败不抛出异常、不影响主流程）。
    只写入 DB 存在的列；对超长字段做截断；先写 card 拿到 id，再写 case/resource 回填外键。
    """

    if not _learning_db_elite_ideas_enabled():
        return

    p = str(elite_ideas_json_path or "").strip()
    if not p:
        return

    if not os.path.exists(p) or not os.path.isfile(p):
        return

    try:
        with open(p, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return

    if not isinstance(payload, dict):
        return

    normalized = _normalize_elite_ideas_payload_for_db(payload=payload, source_path=p)
    persist_key = _hash_json_obj(normalized)

    # 幂等：同一份 payload 只入库一次（可续写，避免重复）
    with _LEARNING_DB_ELITE_IDEAS_PERSIST_LOCK:
        index = _load_learning_db_persist_index()
        entry = index.get(persist_key)
        if isinstance(entry, dict) and entry.get("status") == "done":
            return

        if not isinstance(entry, dict):
            entry = {
                "status": "partial",
                "created_at": datetime.utcnow().isoformat() + "Z",
                "source": normalized.get("source"),
                "cards": {},
                "cases_done": [],
                "resources_done": [],
            }
            index[persist_key] = entry
            _atomic_write_json(_learning_db_elite_ideas_persist_index_path(), index)

    cards = payload.get("elite_idea_cards")
    cases = payload.get("elite_idea_cases")
    resources = payload.get("external_resources")

    if not isinstance(cards, list):
        cards = []
    if not isinstance(cases, list):
        cases = []
    if not isinstance(resources, list):
        resources = []

    base_url = _learning_db_api_base_url()
    url_cards = f"{base_url}/elite-idea-cards"
    url_cases = f"{base_url}/elite-idea-cases"
    url_resources = f"{base_url}/external-resources"
    timeout = _learning_db_elite_ideas_timeout_secs()

    def _post(url: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with _requests_session_for_url(url) as session:
            resp = session.post(url, json=body, timeout=timeout)
        if not (200 <= resp.status_code < 300):
            if os.getenv("LEARNING_DB_VERBOSE") == "1":
                try:
                    print("[Learning_DB] persist elite_ideas failed", url, resp.status_code, (resp.text or "")[:500])
                except Exception:
                    pass
            return None
        try:
            data = resp.json()
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    idx_to_db_id: Dict[int, int] = {}
    fallback_card_id: Optional[int] = None

    # 从索引恢复已插入的 cards（用于续写/避免重复）
    try:
        cards_map = entry.get("cards") if isinstance(entry, dict) else None
        if isinstance(cards_map, dict):
            for k, v in cards_map.items():
                ki = _to_int_or_none(k)
                vi = _to_int_or_none(v)
                if ki is not None and vi is not None:
                    idx_to_db_id[ki] = vi
            if len(idx_to_db_id) == 1:
                fallback_card_id = list(idx_to_db_id.values())[0]
    except Exception:
        pass

    # 1) insert cards
    for i, c in enumerate([x for x in cards if isinstance(x, dict)]):
        daily_brief_id = _to_int_or_none(c.get("daily_brief_id"))
        idx = _to_int_or_none(c.get("card_index"))
        if idx is None:
            idx = i

        # 幂等：card 已插入则跳过
        if idx in idx_to_db_id:
            continue

        body = {
            "daily_brief_id": daily_brief_id,
            "origin_concept": _truncate_str(c.get("origin_concept", ""), 100),
            "meta_idea_name": _truncate_str(c.get("meta_idea_name", ""), 100),
            "meta_explanation": _truncate_str(c.get("meta_explanation", ""), 100),
            "create_at": _truncate_str(c.get("create_at", ""), 64) or datetime.utcnow().isoformat(),
        }
        try:
            data = _post(url_cards, body)
        except Exception:
            data = None
        if not isinstance(data, dict):
            continue
        db_id = _to_int_or_none(data.get("id"))
        if db_id is None:
            continue
        idx_to_db_id[idx] = db_id
        if fallback_card_id is None:
            fallback_card_id = db_id

        # 及时落盘索引，避免崩溃后重复插 card
        with _LEARNING_DB_ELITE_IDEAS_PERSIST_LOCK:
            index = _load_learning_db_persist_index()
            e = index.get(persist_key)
            if isinstance(e, dict):
                cards_map = e.get("cards")
                if not isinstance(cards_map, dict):
                    cards_map = {}
                    e["cards"] = cards_map
                cards_map[str(idx)] = db_id
                index[persist_key] = e
                _atomic_write_json(_learning_db_elite_ideas_persist_index_path(), index)

    # 2) insert cases
    cases_done: set[str] = set()
    try:
        raw_done = entry.get("cases_done") if isinstance(entry, dict) else None
        if isinstance(raw_done, list):
            for x in raw_done:
                if isinstance(x, str) and x:
                    cases_done.add(x)
    except Exception:
        pass

    for case in [x for x in cases if isinstance(x, dict)]:
        meta_id = _resolve_card_id_for_child(
            index_hint=case.get("card_index"),
            direct_id_hint=case.get("meta_id"),
            idx_to_db_id=idx_to_db_id,
            fallback_card_id=fallback_card_id if len(idx_to_db_id) == 1 else None,
        )
        if meta_id is None:
            continue

        body = {
            "meta_id": meta_id,
            "case_title": _truncate_str(case.get("case_title", ""), 100),
            "case_content": _truncate_str(case.get("case_content", ""), 100),
            "image_path": _relpath_for_db(case.get("image_path", ""), max_len=100),
            "query_rewrite": _truncate_str(case.get("query_rewrite", ""), 10000),
        }

        case_key = _hash_json_obj({"meta_id": meta_id, **body})
        if case_key in cases_done:
            continue

        try:
            data = _post(url_cases, body)
            if isinstance(data, dict) and _to_int_or_none(data.get("id")) is not None:
                cases_done.add(case_key)
                with _LEARNING_DB_ELITE_IDEAS_PERSIST_LOCK:
                    index = _load_learning_db_persist_index()
                    e = index.get(persist_key)
                    if isinstance(e, dict):
                        e["cases_done"] = sorted(cases_done)
                        index[persist_key] = e
                        _atomic_write_json(_learning_db_elite_ideas_persist_index_path(), index)
        except Exception:
            pass

    # 3) insert external resources
    resources_done: set[str] = set()
    try:
        raw_done = entry.get("resources_done") if isinstance(entry, dict) else None
        if isinstance(raw_done, list):
            for x in raw_done:
                if isinstance(x, str) and x:
                    resources_done.add(x)
    except Exception:
        pass

    for r in [x for x in resources if isinstance(x, dict)]:
        card_id = _resolve_card_id_for_child(
            index_hint=r.get("card_index"),
            direct_id_hint=r.get("card_id"),
            idx_to_db_id=idx_to_db_id,
            fallback_card_id=fallback_card_id if len(idx_to_db_id) == 1 else None,
        )
        if card_id is None:
            continue

        body = {
            "card_id": card_id,
            "title": _truncate_str(r.get("title", ""), 100),
            "url": _truncate_str(r.get("url", ""), 100),
            "LLM_context": _truncate_str(r.get("LLM_context", ""), 10000),
            "source": _truncate_str(r.get("source", ""), 100),
        }

        res_key = _hash_json_obj({"card_id": card_id, **body})
        if res_key in resources_done:
            continue

        try:
            data = _post(url_resources, body)
            if isinstance(data, dict) and _to_int_or_none(data.get("id")) is not None:
                resources_done.add(res_key)
                with _LEARNING_DB_ELITE_IDEAS_PERSIST_LOCK:
                    index = _load_learning_db_persist_index()
                    e = index.get(persist_key)
                    if isinstance(e, dict):
                        e["resources_done"] = sorted(resources_done)
                        index[persist_key] = e
                        _atomic_write_json(_learning_db_elite_ideas_persist_index_path(), index)
        except Exception:
            pass

    # 若 cards 已写入且所有 case/resource 都已标记完成，则标记 done
    try:
        expected_card_indices: set[int] = set()
        for c in normalized.get("cards", []) if isinstance(normalized, dict) else []:
            if isinstance(c, dict):
                ci = _to_int_or_none(c.get("card_index"))
                if ci is not None:
                    expected_card_indices.add(ci)
        cards_complete = expected_card_indices.issubset(set(idx_to_db_id.keys())) and len(expected_card_indices) > 0

        expected_cases = [x for x in (normalized.get("cases") or []) if isinstance(x, dict)] if isinstance(normalized, dict) else []
        expected_resources = [x for x in (normalized.get("resources") or []) if isinstance(x, dict)] if isinstance(normalized, dict) else []
        # 只要 case/resource 数组为空，就认为完成；否则以 done 集合大小为准
        cases_complete = (len(expected_cases) == 0) or (len(cases_done) >= len(expected_cases))
        resources_complete = (len(expected_resources) == 0) or (len(resources_done) >= len(expected_resources))

        if cards_complete and cases_complete and resources_complete:
            with _LEARNING_DB_ELITE_IDEAS_PERSIST_LOCK:
                index = _load_learning_db_persist_index()
                e = index.get(persist_key)
                if isinstance(e, dict):
                    e["status"] = "done"
                    e["done_at"] = datetime.utcnow().isoformat() + "Z"
                    index[persist_key] = e
                    _atomic_write_json(_learning_db_elite_ideas_persist_index_path(), index)
    except Exception:
        pass



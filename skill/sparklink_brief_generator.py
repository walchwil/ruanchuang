import os
import json
import time
import glob
import uuid
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Any, Optional

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.brief_inputs import owned_brief_pages


DATA_SCREENSHOT_ROOT = os.path.join("data", "data_screenshot")
ANALYSIS_DIR = os.path.join(DATA_SCREENSHOT_ROOT, "analysis")
DAILY_BRIEFS_DIR = os.path.join("data", "daily_briefs")


EXPECTED_BRIEF_KEYS = [
    "user_id",
    "target_date",
    "posterior_insight",
    "key_concepts",
    "created_at",
    "next_review_date",
    "review_stage",
    "user_reflect",
    "source_handouts",
    "handout_count",
    "process_time",
]


def _load_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _extract_date_from_saved_record(record: dict) -> str:
    dt = record.get("screenshot_datetime") or record.get("saved_at")
    if not dt:
        return ""
    return str(dt)[:10]


def _resolve_screenshot_files_for_date(*, target_date: str, analysis_dir: str, user_id: int) -> list[str]:
    if not os.path.isdir(analysis_dir):
        return []

    candidates: list[str] = []
    for fname in os.listdir(analysis_dir):
        if not fname.endswith("_full_info.json"):
            continue
        fpath = os.path.join(analysis_dir, fname)
        if not os.path.isfile(fpath):
            continue
        try:
            record = _load_json(fpath)
            rec_date = _extract_date_from_saved_record(record)
            if rec_date == target_date and isinstance(record.get("user_id"), int) and record["user_id"] == user_id:
                candidates.append(fpath)
        except Exception:
            continue

    candidates.sort(key=os.path.getmtime, reverse=True)
    return candidates


def _load_screenshot_info(path: str) -> dict:
    record = _load_json(path)
    return {
        "meta": {
            "photo_id": record.get("photo_id"),
            "source_file": record.get("source_file"),
            "image_path": record.get("image_path"),
            "screenshot_timestamp": record.get("screenshot_timestamp"),
            "screenshot_datetime": record.get("screenshot_datetime"),
            "saved_at": record.get("saved_at"),
        },
        "extracted": record.get("analyzer_result", record).get("data", record.get("analyzer_result", record)),
    }


def _load_all_briefs_by_date(*, target_date: str, daily_briefs_dir: str, user_id: int) -> tuple[list[dict], list[str]]:
    pattern = os.path.join(daily_briefs_dir, f"brief_{target_date}_user*.json")
    paths = [p for p in glob.glob(pattern) if os.path.isfile(p)]
    paths.sort(key=os.path.getmtime, reverse=True)
    briefs: list[dict] = []
    owned_paths: list[str] = []
    for p in paths:
        try:
            record = _load_json(p)
            if isinstance(record.get("user_id"), int) and record["user_id"] == user_id:
                briefs.append(record)
                owned_paths.append(p)
        except Exception:
            continue
    if os.getenv("LEARNING_DB_DISABLE") != "1":
        remote = _owned_remote_briefs(target_date, user_id)
        ids = {item["daily_brief_id"] for item in remote}
        requests = {item["client_request_id"] for item in remote if item["client_request_id"] is not None}
        request_rows = {item["client_request_id"]: item["daily_brief_id"] for item in remote if item["client_request_id"] is not None}
        retained, retained_paths = [], []
        for brief, path in zip(briefs, owned_paths):
            identity = brief.get("_pdf_request_id")
            daily_id = brief.get("daily_brief_id")
            if identity in requests and daily_id is not None and request_rows[identity] != daily_id:
                raise ValueError("Local classroom receipt identities disagree; original retained")
            if identity in requests or daily_id in ids:
                continue  # Proven duplicate: SQL (including newer reflections) is authoritative.
            if daily_id is not None:
                # A previously acknowledged file cannot replace a missing/deleted remote row.
                raise ValueError("Acknowledged classroom brief is missing from its archive day; original retained")
            retained.append(brief)
            retained_paths.append(path)
        briefs = [item["brief"] for item in remote] + retained
        owned_paths = [f"daily-brief:{item['daily_brief_id']}" for item in remote] + retained_paths
    if not briefs: raise FileNotFoundError(f"日期 {target_date} 没有当前账号的简报")
    return briefs, owned_paths


def _owned_remote_briefs(target_date, user_id):
    return [item for page in owned_brief_pages(user_id, target_date=target_date,
        session_factory=requests_session_for_url) for item in page]


def _owned_remote_screenshots(target_date, user_id, existing_ids):
    """Recover inputs from durable DB even on a generation node without the original archive directory."""
    if os.getenv("LEARNING_DB_DISABLE") == "1": return [], []
    base = api_base_url()
    with requests_session_for_url(base) as session:
        response = session.get(base + "/sparky/discovery/inputs",
            params={"user_id": user_id, "external_date": target_date}, timeout=(0.5, 8))
        response.raise_for_status()
        page = response.json()
    if page.get("user_id") != user_id or page.get("external_date") != target_date:
        raise ValueError("Wrong screenshot input owner/date")
    found, paths = [], []
    for row in page["items"]:
        key = row["meta"]["photo_id"]
        if key in existing_ids: continue
        found.append(row)
        paths.append("photo:" + key.removeprefix(f"user{user_id}_"))
        existing_ids.add(key)
    return found, paths



def _brief_minimal_view(brief: dict) -> dict:
    if not isinstance(brief, dict):
        return {"target_date": None, "posterior_insight": "", "key_concepts": "", "source_handouts": []}
    return {
        "target_date": brief.get("target_date"),
        "posterior_insight": brief.get("posterior_insight", ""),
        "key_concepts": brief.get("key_concepts", ""),
        "source_handouts": _brief_sources(brief),
    }


def _brief_sources(brief):
    value = brief.get("source_handouts") or []
    if isinstance(value, str): value = value.split("、")  # Existing SQL converter's list separator.
    return [title for title in value if isinstance(title, str) and title] if isinstance(value, list) else []


def _build_prompt_payload(
    *,
    date_a: str,
    date_b: str,
    extracurricular_screenshots: list[dict],
    in_class_daily_briefs: list[dict],
    in_class_elite_ideas: Optional[list[dict]] = None,
) -> dict:
    return {
        "date_a": date_a,
        "date_b": date_b,
        "extracurricular_screenshots": extracurricular_screenshots,
        "in_class_daily_briefs": [_brief_minimal_view(b) for b in in_class_daily_briefs],
        "in_class_elite_ideas": in_class_elite_ideas or [],
    }


def _validate_brief_schema(result: dict):
    actual_keys = list(result.keys())
    if actual_keys != EXPECTED_BRIEF_KEYS:
        raise ValueError(
            "输出字段不匹配每日简报标准。"
            f"\n期望: {EXPECTED_BRIEF_KEYS}"
            f"\n实际: {actual_keys}"
        )


def process_sparklink_brief(
    *,
    date_a: str,
    date_b: str,
    user_id: int = 0,
    force_regen: bool = False,
    save_to_file: bool = True,
    use_mock: bool = False,
    analysis_dir: Optional[str] = None,
    daily_briefs_dir: Optional[str] = None,
    agent_run_id: Optional[str] = None,
) -> dict[str, Any]:
    """生成 SparkLink 融合简报：date_a(课外截图) × date_b(课内简报)。

    - date_a: 从 data/data_screenshot/analysis 选取当天 *_full_info.json（课外信息）
    - date_b: 从 data/daily_briefs 扫描当天所有 brief_{date_b}_user*.json（课内知识）

    返回：
    - success: bool
    - briefing: dict (每日简报 schema)
    - archived_at: str (若 save_to_file)
    - inputs: dict (用于调试)
    """

    analysis_dir = analysis_dir or ANALYSIS_DIR
    daily_briefs_dir = daily_briefs_dir or DAILY_BRIEFS_DIR

    archived_at = os.path.join(
        daily_briefs_dir,
        f"sparklink_brief_{date_a}_{date_b}_user{user_id}.json",
    )
    if user_id <= 0: raise ValueError("SparkyLink requires a known input owner")
    scope_path = archived_at + ".scope"

    # New requests use current reflections and ideas. Date-pair caches hid updates.
    # Same-request retries remain deduplicated by generate_owned_link / graph checkpoint.

    start = time.time()
    began = time.monotonic()
    from run.services.sparky_agent import Budgets
    budgets = Budgets.from_env()
    deadline = began + budgets.seconds

    screenshot_paths = _resolve_screenshot_files_for_date(target_date=date_a, analysis_dir=analysis_dir, user_id=user_id)
    extracurricular = [_load_screenshot_info(p) for p in screenshot_paths]
    existing_ids = {_load_json(p).get("photo_id") for p in screenshot_paths}
    try:
        recovered, remote_paths = _owned_remote_screenshots(date_a, user_id, existing_ids)
        extracurricular.extend(recovered)
        screenshot_paths.extend(remote_paths)
    except Exception:
        # An outage must not silently generate from only part of the available owned input set.
        # Archived inputs suffice only when no remote history service has been configured/enabled.
        if os.getenv("LEARNING_DB_DISABLE") != "1": raise
    if not extracurricular: raise FileNotFoundError(f"日期 {date_a} 没有可验证归属的截图分析，旧无归属结果保留待迁移")

    try:
        in_class_briefs, brief_paths = _load_all_briefs_by_date(target_date=date_b, daily_briefs_dir=daily_briefs_dir, user_id=user_id)
    except FileNotFoundError:
        # A poor date choice can be rescued by history search.
        in_class_briefs, brief_paths = [], []

    from run.services.sparky_search import LearningSources, digest
    from run.services.sparky_agent import SparkyAgent
    root = Path(__file__).resolve().parents[1]
    primary = []
    for brief, path in zip(in_class_briefs, brief_paths):
        view = _brief_minimal_view(brief)
        identity = path if path.startswith("daily-brief:") else "local-brief:" + Path(path).name
        title = "、".join(view["source_handouts"]) or "每日简报"
        cache_payload = {key: view[key] for key in ("posterior_insight", "key_concepts", "source_handouts")}
        text = str(view["posterior_insight"] or "") + "\n" + str(view["key_concepts"] or "")
        primary.append({"source_id": identity, "kind": "brief", "target_date": date_b, "title": title,
            "text": text, "revision": digest([title, text, cache_payload]), "payload": cache_payload})
    provider = LearningSources(user_id, root, session_factory=requests_session_for_url,
        local_sources=primary, deadline=deadline)
    import requests
    try:
        extra = provider.selected_extras(date_b)
    except (requests.RequestException, OSError):
        provider.unavailable.append("selected_auxiliary_material")
        extra = []
    prompt_payload = _build_prompt_payload(
        date_a=date_a, date_b=date_b, extracurricular_screenshots=extracurricular,
        in_class_daily_briefs=in_class_briefs,
        in_class_elite_ideas=[row["payload"] for row in extra if row["kind"] == "elite"],
    )
    run_key = digest([user_id, agent_run_id or uuid.uuid4().hex])
    runtime = Path(daily_briefs_dir).parent / "sparky_agents" / f"user{user_id}_{run_key}"
    agent = SparkyAgent(provider, runtime, mock=use_mock, budgets=budgets, deadline=deadline)
    if not use_mock and os.getenv("LEARNING_DB_DISABLE") != "1":
        from run.services.sparky_cache import SparkyCache
        agent.cache = SparkyCache(user_id, session_factory=requests_session_for_url, deadline=deadline)
    merged = agent.run(date_a=date_a, date_b=date_b,
        screenshots=prompt_payload["extracurricular_screenshots"], sources=primary + extra)
    if agent.cache and merged["discovery_status"] == "found" and not merged["cache_ids"]:
        try:
            receipt = agent.cache.publish(merged)
            merged["cache_publication"] = "stored" if receipt else "ineligible"
        except Exception as error:
            merged["cache_publication"] = "pending"
            merged["trace"].append({"node": "cache_publication", "error": type(error).__name__})

    # 与原每日简报保持同结构，避免前端改动
    target_date = date_b
    next_review_date = (
        datetime.strptime(target_date, "%Y-%m-%d") + timedelta(days=1)
    ).strftime("%Y-%m-%d")

    source_handouts: list[str] = []
    actual_ids = {source["source_id"] for source in merged["actual_sources"]}
    used_briefs = [row["payload"] for row in primary + extra
        if row["source_id"] in actual_ids and row["kind"] == "brief"]
    for source in merged["actual_sources"]:
        if source["kind"] == "brief" and source["source_id"] not in {row["source_id"] for row in primary + extra}:
            source_handouts.append(source["title"])
    for b in used_briefs:
        if isinstance(b, dict):
            source_handouts.extend(_brief_sources(b))

    dedup_source_handouts = list(dict.fromkeys([x for x in source_handouts if x]))

    briefing = {
        "user_id": int(user_id),
        "target_date": target_date,
        "posterior_insight": merged.get("posterior_insight", ""),
        "key_concepts": merged.get("key_concepts", ""),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "next_review_date": next_review_date,
        "review_stage": 0,
        "user_reflect": "",
        "source_handouts": dedup_source_handouts,
        "handout_count": len(dedup_source_handouts),
        "process_time": f"{time.time() - start:.2f}s",
    }

    _validate_brief_schema(briefing)

    wrote_path = ""
    if save_to_file:
        os.makedirs(daily_briefs_dir, exist_ok=True)
        _atomic_write_json(archived_at, briefing)
        _atomic_write_json(scope_path, {"user_id": user_id, "version": 2})
        wrote_path = archived_at

    return {
        "success": True,
        "stage": "generated",
        "briefing": briefing,
        "archived_at": wrote_path,
        "agent": merged,
        "inputs": {
            "date_a": date_a,
            "date_b": date_b,
            "screenshot_paths": screenshot_paths,
            "brief_paths": brief_paths,
            "use_mock": use_mock,
            "force_regen": force_regen,
        },
    }

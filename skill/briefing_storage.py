"""File storage primitives for daily briefings and handouts.

These helpers deliberately know nothing about LLMs or review rules.  The
generator module composes them with domain logic and database persistence.
"""

from __future__ import annotations

import glob
import json
import os
import time
import tempfile
from datetime import datetime, timezone
from typing import Any, Callable


def atomic_write_text(path: str, text: str) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    handle, pending = tempfile.mkstemp(prefix=".tmp_", suffix=".pending", dir=parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as output:
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        os.replace(pending, path)
    finally:
        if os.path.exists(pending):
            os.unlink(pending)


def normalize_source_handouts(source_handouts: object) -> str:
    if isinstance(source_handouts, str):
        return source_handouts.strip()
    if isinstance(source_handouts, list):
        return "、".join(x.strip() for x in source_handouts if isinstance(x, str) and x.strip())
    return ""


def find_daily_brief_path(*, daily_briefs_dir: str, user_id: int, target_date: str) -> str:
    legacy_path = os.path.join(daily_briefs_dir, f"brief_{target_date}_user{user_id}.json")
    candidates = [legacy_path] if os.path.isfile(legacy_path) else []
    pattern = os.path.join(daily_briefs_dir, f"brief_{target_date}_user{user_id}_*.json")
    candidates.extend(p for p in glob.glob(pattern) if os.path.isfile(p))
    if not candidates:
        raise FileNotFoundError(f"未找到简报文件: {legacy_path} 或 {pattern}，请先生成今日简报")
    return max(candidates, key=os.path.getmtime)


def load_today_handouts(*, handout_dir: str, target_date: str | None = None, user_id: int | None = None) -> list[dict]:
    target_date = target_date or datetime.now().strftime("%Y-%m-%d")
    if not os.path.isdir(handout_dir):
        return []

    handouts: list[dict] = []
    for fname in os.listdir(handout_dir):
        if not fname.endswith("_handout.json"):
            continue
        if user_id is not None and not fname.startswith(f"user{user_id}_"):
            continue
        path = os.path.join(handout_dir, fname)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            generated_at = data.get("meta", {}).get("generated_at", "")
            if generated_at == target_date or datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d") == target_date:
                handouts.append(data)
        except Exception as exc:
            print(f"⚠️ 读取讲义失败 {fname}: {exc}")
    return handouts


def load_latest_handout(
    *,
    handout_dir: str,
    source_file: str | None = None,
    handout_filename: str | None = None,
) -> dict:
    if handout_filename:
        name = os.path.basename(handout_filename)
        path = handout_filename if os.path.isabs(handout_filename) else os.path.join(handout_dir, name)
        return _read_object(path, f"未找到讲义文件: {path}")

    if not os.path.isdir(handout_dir):
        raise FileNotFoundError(f"讲义目录不存在: {handout_dir}")

    candidates = [
        os.path.join(handout_dir, name)
        for name in os.listdir(handout_dir) if name.endswith("_handout.json")
    ]
    if source_file:
        candidates = [
            path for path in candidates
            if _matches_source(path, source_file)
        ]
    if not candidates:
        detail = f"未找到与 source_file 匹配的讲义: {source_file}" if source_file else f"讲义目录为空: {handout_dir}"
        raise FileNotFoundError(detail)
    return _read_object(max(candidates, key=os.path.getmtime), "讲义内容不是合法 JSON 对象")


def save_daily_brief_payload(
    *,
    payload: dict,
    user_id: int,
    daily_briefs_dir: str,
    persist: Callable[[dict], int | None] | None = None,
) -> str:
    os.makedirs(daily_briefs_dir, exist_ok=True)
    if isinstance(payload, dict):
        payload.setdefault("user_id", user_id)
        payload.setdefault("origin", payload.get("origin") or "PDF")
        payload.setdefault("User_reflect", payload.get("User_reflect") or payload.get("user_reflect") or "")
        if persist is not None:
            try:
                daily_brief_id = persist(payload)
                if daily_brief_id is not None:
                    payload["daily_brief_id"] = daily_brief_id
            except Exception:
                pass
    day = datetime.now().strftime("%Y-%m-%d")
    path = os.path.join(daily_briefs_dir, f"brief_{day}_user{user_id}_{int(time.time())}.json")
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))
    return path


def to_minimal_daily_brief_response(*, payload: dict) -> dict:
    questions = payload.get("prompt_questions")
    questions = [q for q in questions if isinstance(q, str) and q.strip()] if isinstance(questions, list) else []
    return {
        "posterior_insight": payload.get("posterior_insight", ""),
        "key_concepts": payload.get("key_concepts", ""),
        "prompt_questions": questions,
        "created_at": payload.get("created_at") or "",
        "updated_at": payload.get("updated_at") or "",
    }


def _read_object(path: str, missing_message: str) -> dict:
    if not os.path.exists(path):
        raise FileNotFoundError(missing_message)
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("讲义内容不是合法 JSON 对象")
    return data


def _matches_source(path: str, source_file: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        source = (obj.get("meta", {}) or {}).get("source_file", "")
        return source == source_file or os.path.basename(source) == os.path.basename(source_file)
    except Exception:
        return False



def build_daily_brief_create_payload(payload: dict) -> dict[str, Any]:
    """将本项目的简报 payload 映射为 Learning_DB API 的 DailyBriefCreate 结构。"""

    user_id = payload.get("user_id")

    posterior_insight = payload.get("posterior_insight")
    if not isinstance(posterior_insight, str):
        posterior_insight = str(posterior_insight) if posterior_insight is not None else ""
    posterior_insight = truncate_chars(posterior_insight, 100)

    key_concepts = payload.get("key_concepts")
    if not isinstance(key_concepts, str):
        key_concepts = str(key_concepts) if key_concepts is not None else ""

    created_at = payload.get("created_at")
    if isinstance(created_at, str) and created_at.strip():
        created_at_value: Any = created_at
    elif isinstance(created_at, datetime):
        created_at_value = created_at.isoformat()
    else:
        created_at_value = datetime.now(timezone.utc).isoformat()

    review_stage = payload.get("review_stage")
    if not isinstance(review_stage, int):
        try:
            review_stage = int(review_stage)
        except Exception:
            review_stage = 0

    user_reflect = payload.get("User_reflect")
    if not isinstance(user_reflect, str):
        user_reflect = payload.get("user_reflect")
    if not isinstance(user_reflect, str):
        user_reflect = ""

    source_handouts_raw = payload.get("source_handouts")
    source_handouts = truncate_chars(normalize_source_handouts(source_handouts_raw), 100)

    origin = payload.get("origin")
    if origin not in ("SC", "PDF"):
        origin = "PDF"

    prompt_question = payload.get("prompt_question")
    if not isinstance(prompt_question, str) or not prompt_question.strip():
        qs = payload.get("prompt_questions")
        if isinstance(qs, list):
            prompt_question = "\n".join([q.strip() for q in qs if isinstance(q, str) and q.strip()])
        else:
            prompt_question = ""

    return {
        "user_id": user_id,
        "posterior_insight": posterior_insight,
        "key_concepts": key_concepts,
        "created_at": created_at_value,
        "review_stage": review_stage,
        "User_reflect": user_reflect,
        "source_handouts": source_handouts,
        "origin": origin,
        "prompt_question": prompt_question,
    }


def truncate_chars(text: str, max_chars: int) -> str:
    value = (text or "").strip()
    return value if len(value) <= max_chars else value[:max_chars - 1] + "…"


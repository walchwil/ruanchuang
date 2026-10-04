"""Recommendations endpoints behind the common authenticated gateway."""
from fastapi import APIRouter
from pathlib import Path
import asyncio
from contextlib import closing
import os
import json
import glob
from datetime import datetime, timezone
from fastapi import HTTPException
from skill.recommendation_engine import analyze_user_profile
from run.api.gateway_schemas import UserProfileRequest, RecommendRequest
from skill.ebbinghaus_recommender import recommend_ebbinghaus_brief
from skill.daily_briefing_generator import to_minimal_daily_brief_response
from run.services.brief_inputs import owned_brief_pages
from run.services.sparky_history import owned_link_pages, owned_link_payload, link_presentation_receipt

router = APIRouter()
project_root = str(Path(__file__).resolve().parents[2])

def _read_owned_brief(path, user_id):
    try:
        with open(path, encoding="utf-8") as source:
            payload = json.load(source)
        if isinstance(payload, dict) and type(payload.get("user_id")) is int and payload["user_id"] == user_id:
            return payload
    except (OSError, ValueError, UnicodeError):
        pass
    return None

def _scan_daily_brief_files_for_user(*, user_id: int) -> list[str]:
    """从 data/daily_briefs 扫描指定用户的简报文件路径（兼容多种命名）。"""

    briefs_dir = os.path.join(project_root, "data", "daily_briefs")
    if not os.path.isdir(briefs_dir):
        return []

    patterns = [
        os.path.join(briefs_dir, f"brief_*_user{user_id}.json"),
        os.path.join(briefs_dir, f"brief_*_user{user_id}_*.json"),
        os.path.join(briefs_dir, f"sparklink_brief_*_user{user_id}.json"),
    ]

    paths: list[str] = []
    for pat in patterns:
        paths.extend([p for p in glob.glob(pat) if os.path.isfile(p)])

    # 去重 + 按 mtime 新到旧
    seen: set[str] = set()
    deduped = [p for p in paths if not (p in seen or seen.add(p)) and _read_owned_brief(p, user_id) is not None]
    deduped.sort(key=os.path.getmtime, reverse=True)
    return deduped


def _build_user_history_from_daily_briefs(*, user_id: int):
    """Keep known file mtimes; enumerate SQL metadata without loading every card body."""
    paths = _scan_daily_brief_files_for_user(user_id=user_id)
    remote = [] if os.getenv("LEARNING_DB_DISABLE") == "1" else [item
        for page in owned_brief_pages(user_id, include_body=False) for item in page]
    by_id = {item["daily_brief_id"]: item for item in remote}
    by_request = {item["client_request_id"]: item for item in remote if item["client_request_id"] is not None}
    links = [] if os.getenv("LEARNING_DB_DISABLE") == "1" else [item for page in owned_link_pages(user_id) for item in page]
    by_link = {item["id"]: item for item in links}
    if len(by_link) != len(links): raise ValueError("Ambiguous SparkyLink history identity")
    if len(by_request) != sum(item["client_request_id"] is not None for item in remote):
        raise ValueError("Ambiguous classroom request identity")
    candidates, seen, seen_links = [], set(), set()
    for path in paths:
        payload = _read_owned_brief(path, user_id)
        if payload is None:
            continue
        row_id, request_id = payload.get("daily_brief_id"), payload.get("_pdf_request_id")
        link_id = link_presentation_receipt(path, user_id) if os.getenv("LEARNING_DB_DISABLE") != "1" else None
        if link_id is not None:
            if row_id is not None or request_id is not None or link_id not in by_link:
                raise ValueError("SparkyLink receipt missing or conflicting; original retained")
            if link_id in seen_links: continue
            seen_links.add(link_id)
            candidates.append({"path": path, "remote": None, "sparky": by_link[link_id], "viewed_at": int(os.path.getmtime(path))})
            continue
        if row_id is not None and (type(row_id) is not int or row_id <= 0) or \
                request_id is not None and (not isinstance(request_id, str) or not request_id):
            raise ValueError("Invalid local classroom receipt; original retained")
        item = by_id.get(row_id) if row_id is not None else by_request.get(request_id)
        if os.getenv("LEARNING_DB_DISABLE") != "1" and (row_id is not None or request_id is not None):
            if item is None or row_id is not None and item["daily_brief_id"] != row_id or \
                    request_id is not None and item["client_request_id"] != request_id:
                raise ValueError("Local classroom receipt missing or conflicting; original retained")
        if item is not None:
            if item["daily_brief_id"] in seen: continue
            seen.add(item["daily_brief_id"])
        candidates.append({"path": path, "remote": item, "viewed_at": int(os.path.getmtime(path))})
    for item in reversed(remote):
        if item["daily_brief_id"] in seen: continue
        when = item["archive_created_at"]
        timestamp = datetime.fromisoformat(when.replace("Z", "+00:00")) if when is not None else None
        # No original file mtime survived: archive time is the existing heuristic's fallback, not a view log.
        viewed_at = int(timestamp.replace(tzinfo=timestamp.tzinfo or timezone.utc).timestamp()) if timestamp else None
        candidates.append({"path": None, "remote": item, "viewed_at": viewed_at})
    for item in links:
        if item["id"] in seen_links: continue
        stamp = datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))
        candidates.append({"path": None, "remote": None, "sparky": item,
            "viewed_at": int(stamp.replace(tzinfo=stamp.tzinfo or timezone.utc).timestamp())})
    candidates.sort(key=lambda item: item["viewed_at"] if item["viewed_at"] is not None else float("-inf"), reverse=True)
    history = [{"brief_id": i, "last_view_time": item["viewed_at"]} for i, item in enumerate(candidates) if item["viewed_at"] is not None]
    return history, len(candidates), candidates


def _recommendation_payload(candidate, user_id):
    if candidate.get("sparky") is not None:
        return owned_link_payload(candidate["sparky"], user_id)
    item = candidate["remote"]
    if item is None:
        return _read_owned_brief(candidate["path"], user_id)
    with closing(owned_brief_pages(user_id, after_id=item["daily_brief_id"] - 1, limit=1)) as pages:
        page = next(pages)
    if len(page) != 1 or any(page[0].get(field) != item.get(field) for field in
            ("daily_brief_id", "client_request_id", "card_id", "archive_created_at", "target_date")):
        raise ValueError("Selected classroom input changed; retry without replacing originals")
    return page[0]["brief"]


@router.post("/analyze_profile")
async def analyze_profile(request: UserProfileRequest):
    """分析用户行为数据，生成用户画像"""
    try:
        user_history = [item.dict() for item in request.user_history]
        result = analyze_user_profile(user_history)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/recommend")
async def recommend_content(request: RecommendRequest):
    """基于用户历史生成推荐内容（艾宾浩斯曲线）"""
    try:
        # 提取用户历史
        user_history = request.user_history

        # 调用改进版艾宾浩斯推荐算法
        recommend_ids = recommend_ebbinghaus_brief(
            user_history=user_history,
            total_briefs=request.total_briefs,
            top_k=request.limit
        )

        return {
            "recommend_brief_ids": recommend_ids,
            "success": True
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/recommend")
async def recommend_content_get(user_id: int = 3, limit: int = 1):
    """基于已确认归属的文件与 SQL DailyBrief/SparkyLink 生成推荐内容（艾宾浩斯曲线）。

    你希望的测试方式：curl 一下就能跑算法，不用每次手动拼 user_history。
    - user_id 默认 3
    - limit 默认 1

    保留文件 mtime 作为 last_view_time 的近似；仅存于 SQL 的记录回退到归档时间。
    先分页读取 SQL 元数据，选中后才读取正文；可信回执关联的卡片提供当前正文。
    SparkyLink 文件只通过显式请求回执与文件哈希关联 SQL 快照，不按日期或文字合并。

    返回：
    - limit=1 时：直接返回 1 篇简报（posterior_insight/key_concepts/prompt_questions/created_at）。
    - limit>1 时：直接返回简报数组，每个元素同样这 4 个字段。

    说明：此接口不返回 updated_at（更新简报接口会返回）。
    """
    try:
        user_history, total_briefs, candidates = await asyncio.to_thread(_build_user_history_from_daily_briefs, user_id=user_id)
        if total_briefs <= 0:
            empty = to_minimal_daily_brief_response(payload={})
            empty.pop("updated_at", None)
            return empty if (limit or 1) <= 1 else []

        recommend_ids = recommend_ebbinghaus_brief(
            user_history=user_history,
            total_briefs=total_briefs,
            top_k=limit,
        )

        briefs: list[dict] = []
        for brief_id in recommend_ids:
            if not isinstance(brief_id, int) or brief_id < 0 or brief_id >= len(candidates):
                continue
            candidate = candidates[brief_id]
            payload = await asyncio.to_thread(_recommendation_payload, candidate, user_id)
            if payload is None:
                continue

            minimal = to_minimal_daily_brief_response(payload=payload)
            minimal.pop("updated_at", None)
            # 兜底：部分旧简报文件可能没有 created_at，这里回退到文件 mtime
            try:
                if not isinstance(minimal.get("created_at"), str) or not minimal.get("created_at").strip():
                    when = candidate["viewed_at"]
                    minimal["created_at"] = datetime.utcfromtimestamp(when).isoformat() + "Z" if when is not None else ""
            except Exception:
                minimal["created_at"] = minimal.get("created_at") or ""
            # 兼容部分简报 key_concepts 为 dict 的情况：接口统一返回 string，便于前端直接展示
            kc = minimal.get("key_concepts")
            if not isinstance(kc, str):
                minimal["key_concepts"] = json.dumps(kc, ensure_ascii=False, indent=2) if kc is not None else ""
            pi = minimal.get("posterior_insight")
            if not isinstance(pi, str):
                minimal["posterior_insight"] = str(pi) if pi is not None else ""

            briefs.append(minimal)

        if (limit or 1) <= 1:
            return briefs[0] if briefs else to_minimal_daily_brief_response(payload={})
        return briefs
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=503, detail="Recommendation inputs unavailable; retry after recovery") from e

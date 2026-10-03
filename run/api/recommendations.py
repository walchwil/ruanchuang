"""Recommendations endpoints behind the common authenticated gateway."""
from fastapi import APIRouter
from pathlib import Path
import os
import json
import glob
from datetime import datetime
from fastapi import HTTPException
from skill.recommendation_engine import analyze_user_profile
from run.api.gateway_schemas import UserProfileRequest, RecommendRequest
from skill.ebbinghaus_recommender import recommend_ebbinghaus_brief
from skill.daily_briefing_generator import to_minimal_daily_brief_response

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


def _build_user_history_from_daily_briefs(*, user_id: int) -> tuple[list[dict], int, list[str]]:
    """基于本地简报文件构造 recommend_ebbinghaus_brief 所需的 user_history。

    说明：当前项目未落盘“用户真实浏览日志”，因此这里采用最小可行的近似：
    - 把每份简报映射为一个 brief_id（按文件 mtime 从新到旧排列）；
    - last_view_time 使用文件 mtime（epoch seconds）。

    这样能让算法按“距离上次查看越久 -> 越需要复习”的方向工作。
    """

    paths = _scan_daily_brief_files_for_user(user_id=user_id)
    total_briefs = len(paths)
    user_history: list[dict] = []

    for brief_id, p in enumerate(paths):
        try:
            last_view_time = int(os.path.getmtime(p))
        except Exception:
            continue
        user_history.append({"brief_id": brief_id, "last_view_time": last_view_time})

    return user_history, total_briefs, paths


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
    """基于本地简报文件生成推荐内容（艾宾浩斯曲线）。

    你希望的测试方式：curl 一下就能跑算法，不用每次手动拼 user_history。
    - user_id 默认 3
    - limit 默认 1

    当前实现用 data/daily_briefs 下的文件 mtime 作为 last_view_time 的近似。

    返回：
    - limit=1 时：直接返回 1 篇简报（posterior_insight/key_concepts/prompt_questions/created_at）。
    - limit>1 时：直接返回简报数组，每个元素同样这 4 个字段。

    说明：此接口不返回 updated_at（更新简报接口会返回）。
    """
    try:
        user_history, total_briefs, paths = _build_user_history_from_daily_briefs(user_id=user_id)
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
            if not isinstance(brief_id, int) or brief_id < 0 or brief_id >= len(paths):
                continue
            path = paths[brief_id]
            payload = _read_owned_brief(path, user_id)
            if payload is None:
                continue

            minimal = to_minimal_daily_brief_response(payload=payload)
            minimal.pop("updated_at", None)
            # 兜底：部分旧简报文件可能没有 created_at，这里回退到文件 mtime
            try:
                if not isinstance(minimal.get("created_at"), str) or not minimal.get("created_at").strip():
                    minimal["created_at"] = datetime.utcfromtimestamp(os.path.getmtime(path)).isoformat() + "Z"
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
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

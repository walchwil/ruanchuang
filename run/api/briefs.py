"""Briefs endpoints behind the common authenticated gateway."""
from fastapi import APIRouter
from pathlib import Path
import asyncio
from fastapi import HTTPException, BackgroundTasks
from fastapi import Path as PathParam, Query
import json
import os
from fastapi.responses import JSONResponse
from run.api.gateway_schemas import DailyBriefingRequest, UpdateBriefingRequest, DailyBriefMinimalResponse, SparkLinkBriefRequest
from run.services.sparky_history import generate_owned_link, try_persist_link_archive
from skill.daily_briefing_generator import generate_daily_briefing, update_daily_briefing, load_daily_briefing, to_minimal_daily_brief_response
from skill.sparklink_brief_generator import process_sparklink_brief

router = APIRouter()
project_root = str(Path(__file__).resolve().parents[2])
_search_warmup = None
_nightly_service = None
_nightly_task = None


@router.on_event("startup")
async def warm_sparky_search():
    global _search_warmup, _nightly_service, _nightly_task
    if os.getenv("SPARKY_PREWARM_SEARCH", "1") == "1" and (_search_warmup is None or _search_warmup.done()):
        from run.services.sparky_search import prewarm_search
        _search_warmup = asyncio.create_task(asyncio.to_thread(prewarm_search))
    if (os.getenv("SPARKY_DISCOVERY_ENABLED", "1") == "1" and os.getenv("LEARNING_DB_DISABLE") != "1"
            and os.getenv("LEARNING_DB_INTERNAL_TOKEN") and (_nightly_task is None or _nightly_task.done())):
        from run.services.sparky_discovery import NightlySparky, discovery_loop
        _nightly_service = NightlySparky(project_root)
        _nightly_task = asyncio.create_task(discovery_loop(_nightly_service))


@router.on_event("shutdown")
async def finish_sparky_warmup():
    global _nightly_task, _nightly_service, _search_warmup
    if _nightly_task is not None:
        _nightly_task.cancel()
        try: await _nightly_task
        except asyncio.CancelledError: pass
        _nightly_task, _nightly_service = None, None
    if _search_warmup is not None:
        await _search_warmup
        _search_warmup = None


@router.get("/sparky-search/health")
async def get_sparky_search_health():
    from run.services.sparky_search import search_health
    return search_health()


@router.get("/sparky-discovery/health")
async def get_sparky_discovery_health():
    return {"enabled": _nightly_service is not None, "hour": int(os.getenv("SPARKY_DISCOVERY_HOUR", "23")),
        "lookback_days": 5, "status": _nightly_service.status if _nightly_service else None,
        "disabled_reason": None if _nightly_service else "disabled_or_no_service_credential"}


@router.get("/sparky-link-agent/{client_request_id}")
async def get_sparky_agent_result(client_request_id: str = PathParam(pattern=r"^[A-Za-z0-9_-]{1,64}$"),
    user_id: int = Query(..., ge=1)):
    """Owned backend diagnostics; existing Android responses/interactions are unchanged."""
    path = Path(project_root) / "data/sparky_history" / f"user{user_id}_{client_request_id}.json"
    if not path.is_file(): raise HTTPException(404, "Sparky result not found")
    archive = await asyncio.to_thread(lambda: json.loads(path.read_text(encoding="utf-8")))
    if archive["request"]["user_id"] != user_id or archive["request"]["client_request_id"] != client_request_id:
        raise HTTPException(404, "Sparky result not found")
    return {"id": client_request_id, "user_id": user_id, "agent": archive.get("agent"),
        "legacy": "agent" not in archive}

@router.post("/generate_daily_briefing")
async def api_generate_daily_briefing(request: DailyBriefingRequest):
    """
    基于当天已处理的 PDF 讲义，生成每日简报。

    返回字段与 DB schema 完全对齐，可直接写入 daily_briefs 表：
    - posterior_insight : 约150字封面摘要（封面页展示）
    - key_concepts      : 简报全文（详情页展示）
    - target_date       : 简报所属日期
    - next_review_date  : Ebbinghaus 首次复习日期（明天）
    - review_stage      : 0（刚生成）
    - user_reflect      : 空字符串（用户后续填写）
    - source_handouts   : 当天参与合成的讲义标题列表
    """
    try:
        result = await asyncio.to_thread(generate_daily_briefing,
            user_id=request.user_id,
            target_date=request.target_date,
        )
        return result
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/get_daily_briefing")
async def api_get_daily_briefing(user_id: int, target_date: str = None):
    """获取指定日期的每日简报（直接读本地文件，不重新生成）"""
    try:
        result = load_daily_briefing(user_id=user_id, target_date=target_date)
        return result
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/update_daily_briefing", response_model=DailyBriefMinimalResponse)
async def api_update_daily_briefing(request: UpdateBriefingRequest):
    """
    融合用户补充内容，更新今日简报。

        流程：读取原简报 → AI 融合用户反思 → 更新 posterior_insight / key_concepts
            → 写入 user_reflect → 覆盖保存文件 → 返回最小三字段（posterior_insight/key_concepts/prompt_questions）

    说明：完整更新后的简报会覆盖写回本地文件（含 User_reflect 等字段）；
    本接口响应体仅返回最小三字段。
    """
    try:
        if any(value is not None for value in (request.card_id, request.client_request_id, request.original_json)):
            from run.services.card_reflections import complete_card_reflection
            from skill.daily_briefing_generator import _update_briefing_via_llm, generate_prompt_questions
            result = await asyncio.to_thread(complete_card_reflection, request.model_dump(), project_root,
                _update_briefing_via_llm, generate_prompt_questions)
            return JSONResponse(result)
        result = await asyncio.to_thread(update_daily_briefing,
            user_id=request.user_id,
            user_reflect=request.user_reflect,
            target_date=request.target_date,
        )
        return to_minimal_daily_brief_response(payload=result)
    except HTTPException:
        raise
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/generate_sparklink_brief")
async def api_generate_sparklink_brief(request: SparkLinkBriefRequest, background_tasks: BackgroundTasks):
    """SparkLink：用 date_a 的课外截图信息关联 date_b 的课内简报，生成融合简报并可选落盘。"""
    try:
        if request.client_request_id is not None:
            try:
                payload, path = await asyncio.to_thread(generate_owned_link, request.model_dump(), project_root, process_sparklink_brief)
            except ValueError as error:
                raise HTTPException(409, str(error)) from error
            background_tasks.add_task(try_persist_link_archive, path)
            return {"posterior_insight": payload["insight"], "key_concepts": payload["concepts"],
                "id": payload["id"], "created_at": payload["created_at"]}
        result = await asyncio.to_thread(process_sparklink_brief,
            date_a=request.date_a,
            date_b=request.date_b,
            user_id=request.user_id,
            force_regen=bool(request.force_regen),
            save_to_file=bool(request.save_to_file),
            use_mock=bool(request.mock),
        )

        briefing = result.get("briefing") if isinstance(result, dict) else None
        if not isinstance(briefing, dict):
            raise HTTPException(status_code=500, detail="SparkLink 生成失败：返回结构异常")

        # 接口对前端只返回最小两字段（落盘路径/缓存命中等信息仅用于服务端内部）
        return {
            "posterior_insight": briefing.get("posterior_insight", ""),
            "key_concepts": briefing.get("key_concepts", ""),
        }
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

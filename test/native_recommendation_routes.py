"""Actual file/ranking routes with controlled response timing and status; no cloud work."""
import asyncio
import json
from fastapi import HTTPException, Query
from fastapi.responses import JSONResponse, Response
from check_recommendations import attach_recommendations
from run.services.elite_ideas_persistence import _atomic_write_json


def attach_recommendation_routes(app, directory, audit, audit_lock):
    data = directory / "recommendation-data"
    briefs = data / "data/daily_briefs"
    briefs.mkdir(parents=True)
    for owner in (1, 2):
        (briefs / f"brief_native_user{owner}.json").write_text(json.dumps({"user_id": owner,
            "posterior_insight": f"Native private recommendation {owner}", "key_concepts": f"Native concept {owner}",
            "prompt_questions": [f"Native question {owner}"]}), encoding="utf-8")
    attach_recommendations(app, data)
    modes = {1: "normal", 2: "normal"}
    gates = {owner: asyncio.Event() for owner in modes}
    for gate in gates.values(): gate.set()
    with audit_lock:
        audit.update(recommendation_holds=[], recommendation_releases=[])
        _atomic_write_json(str(directory / "audit.json"), audit)

    @app.post("/native/recommendation-control")
    async def control(user_id: int = Query(...), mode: str = Query(...)):
        if user_id not in modes or mode not in {"normal", "hold", "error", "malformed"}:
            raise HTTPException(422, "Unknown disposable recommendation fault")
        modes[user_id] = mode
        if mode == "hold": gates[user_id].clear()
        else: gates[user_id].set()
        return {"mode": mode}

    @app.middleware("http")
    async def controlled_response(request, call_next):
        response = await call_next(request)
        if request.url.path != "/recommend" or request.method != "GET" or response.status_code != 200:
            return response
        owner = int(request.query_params["user_id"])
        mode = modes[owner]
        if mode == "hold":
            with audit_lock:
                audit["recommendation_holds"].append(owner)
                _atomic_write_json(str(directory / "audit.json"), audit)
            await gates[owner].wait()
            with audit_lock:
                audit["recommendation_releases"].append(owner)
                _atomic_write_json(str(directory / "audit.json"), audit)
        elif mode in {"error", "malformed"}:
            async for _ in response.body_iterator: pass
            if mode == "error":
                return JSONResponse({"posterior_insight": "Native failed-response content",
                    "key_concepts": "Native failed-response content", "prompt_questions": []}, status_code=503)
            return Response(content="{broken", media_type="application/json")
        return response

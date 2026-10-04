"""Actual file/ranking routes with controlled response timing and status; no cloud work."""
import asyncio
import json
from fastapi import HTTPException, Query
from fastapi.responses import JSONResponse, Response
from check_recommendations import attach_recommendations
from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.learning_db import api_base_url, requests_session_for_url


def attach_recommendation_routes(app, directory, audit, audit_lock):
    data = directory / "recommendation-data"
    briefs = data / "data/daily_briefs"
    briefs.mkdir(parents=True)
    row_ids = {}
    for owner in (1, 2):
        payload = {"user_id": owner,
            "posterior_insight": f"Native private recommendation {owner}", "key_concepts": f"Native concept {owner}",
            "prompt_questions": [f"Native question {owner}"], "created_at": "2026-10-01T00:00:00Z"}
        identity = f"native-recommendation-{owner}"
        base = api_base_url()
        with requests_session_for_url(base) as session:
            response = session.post(base + "/daily-briefs", json={"user_id": owner, "client_request_id": identity,
                "key_concepts": "Original classroom body before reflection", "created_at": payload["created_at"]}, timeout=10)
            response.raise_for_status()
            row_id = response.json()["id"]
            row_ids[owner] = row_id
            response = session.post(base + "/knowledge-cards", json={"id": identity + "_card", "user_id": owner,
                "created_at": payload["created_at"], "raw_json": payload}, timeout=10)
            response.raise_for_status()
        (briefs / f"brief_native_user{owner}.json").write_text(json.dumps({**payload, "daily_brief_id": row_id,
            "_pdf_request_id": identity}), encoding="utf-8")
    attach_recommendations(app, data)
    modes = {1: "normal", 2: "normal"}
    gates = {owner: asyncio.Event() for owner in modes}
    for gate in gates.values(): gate.set()
    with audit_lock:
        audit.update(recommendation_holds=[], recommendation_releases=[], recommendation_files_removed=False,
            recommendation_sparky_only=False)
        _atomic_write_json(str(directory / "audit.json"), audit)

    @app.post("/native/recommendation-control")
    async def control(user_id: int = Query(...), mode: str = Query(...)):
        if mode == "sparky_only" and user_id in modes:
            if not audit["recommendation_files_removed"]: raise HTTPException(409, "Remove fixture files first")
            def replace_sources():
                base = api_base_url()
                with requests_session_for_url(base) as session:
                    for owner in modes:
                        response = session.delete(base + f"/daily-briefs/{row_ids[owner]}", params={"user_id": owner}, timeout=10)
                        response.raise_for_status()
                        response = session.post(base + "/sparky-links", json={"id": f"native-sparky-{owner}",
                            "user_id": owner, "date_a": "2026-09-30", "date_b": "2026-10-01",
                            "created_at": "2026-10-01T00:00:00Z", "insight": f"Native Sparky recommendation {owner}",
                            "concepts": f"Native Sparky concept {owner}"}, timeout=10)
                        response.raise_for_status()
            await asyncio.to_thread(replace_sources)
            with audit_lock:
                audit["recommendation_sparky_only"] = True
                _atomic_write_json(str(directory / "audit.json"), audit)
            return {"mode": mode}
        if mode == "remove_files" and user_id in modes:
            for owner in modes:
                (briefs / f"brief_native_user{owner}.json").unlink()
            with audit_lock:
                audit["recommendation_files_removed"] = True
                _atomic_write_json(str(directory / "audit.json"), audit)
            return {"mode": mode}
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

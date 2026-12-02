"""The repository-search contract consumed by the existing Android page."""
import os
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, HTTPException, Query

router = APIRouter()


@router.get("/opensource/projects")
async def projects(keyword: str = Query(min_length=1, max_length=200),
                   language: str = Query("python", max_length=40),
                   pageNum: int = Query(1, ge=1, le=100),
                   pageSize: int = Query(10, ge=1, le=100)):
    query = keyword + (f" language:{language}" if language else "")
    headers = {"Accept": "application/vnd.github+json"}
    if token := os.getenv("GITHUB_API_KEY"):
        headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.get("https://api.github.com/search/repositories", headers=headers,
                params={"q": query, "sort": "stars", "order": "desc", "page": pageNum, "per_page": pageSize})
            response.raise_for_status()
            result = response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise HTTPException(502, "GitHub search unavailable or rate limited; retry later") from error
    return {"code": 200, "message": "success", "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": {"keyword": keyword, "language": language, "pageNum": pageNum, "pageSize": pageSize,
                     "total": result["total_count"], "projects": [
        {"title": item["name"], "author": item["owner"]["login"], "description": item.get("description") or "",
         "stars": str(item["stargazers_count"]), "forks": str(item["forks_count"]), "tag": item.get("language") or "",
         "isAvatar": True, "avatarUrl": item["owner"].get("avatar_url", ""), "url": item["html_url"]}
        for item in result["items"]]}}

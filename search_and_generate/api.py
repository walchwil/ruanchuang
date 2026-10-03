"""Shared API-key helpers and the GitHub-search FastAPI service.

The original workspace used this module for the Bocha/Qwen client helpers;
the imported repository later added the GitHub-search HTTP endpoints here.
Both responsibilities are kept so existing search/generation callers and the
Android-facing API remain available from one module.
"""

import os
import sys
from datetime import date
from typing import Any, Dict, List, Optional

from openai import OpenAI


def _read_env_value(name: str) -> Optional[str]:
    value = os.getenv(name)
    if value:
        return value
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as env_file:
            for line in env_file:
                key, separator, raw_value = line.partition("=")
                if separator and key.strip() == name:
                    return raw_value.strip().strip('"').strip("'")
    return None


def get_bocha_api_key():
    return _read_env_value("BOCHA_API_KEY")


def get_qwen_client():
    qwen_api_key = _read_env_value("DASHSCOPE_API_KEY")
    if not qwen_api_key:
        return None
    return OpenAI(
        api_key=qwen_api_key,
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )


# GitHub-search service -----------------------------------------------------
try:
    from fastapi import FastAPI, HTTPException
except ModuleNotFoundError:  # keep client helpers importable without API extras
    class HTTPException(Exception):
        def __init__(self, status_code: int, detail: str):
            super().__init__(detail)
            self.status_code = status_code
            self.detail = detail

    class FastAPI:  # minimal decorator-compatible fallback for local helpers/tests
        def __init__(self, *args, **kwargs):
            self.title = kwargs.get("title")

        def post(self, *args, **kwargs):
            return lambda func: func

from pydantic import BaseModel, Field

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _github_search_functions():
    """Load GitHub search functions lazily to avoid the generate/api cycle."""
    try:
        from .github_search import search_repos_by_keyword, search_repos_by_report
    except ImportError:  # 兼容：直接运行脚本
        from github_search import search_repos_by_keyword, search_repos_by_report
    return search_repos_by_keyword, search_repos_by_report


app = FastAPI(
    title="GitHub 仓库搜索 API",
    description="提供关键词搜索和每日简报搜索 GitHub 仓库功能",
    version="1.0.0",
)


def get_db_connection():
    """Open the configured MySQL connection, returning None on failure."""
    try:
        import pymysql
        from urllib.parse import urlparse

        raw_url = os.getenv(
            "DATABASE_URL",
            "mysql+pymysql://root:password@localhost:3306/Learning_DB",
        )
        parsed = urlparse(raw_url.replace("mysql+pymysql://", "mysql://", 1))
        return pymysql.connect(
            host=parsed.hostname or "localhost",
            port=parsed.port or 3306,
            user=parsed.username or "root",
            password=parsed.password or "",
            database=(parsed.path or "/Learning_DB").lstrip("/"),
            charset="utf8mb4",
        )
    except Exception as exc:
        print(f"数据库连接失败: {exc}")
        return None


def get_daily_brief_from_db(
    brief_id: int = None,
    user_id: int = None,
    target_date: date = None,
):
    db = get_db_connection()
    if not db:
        return None
    try:
        import pymysql

        cursor = db.cursor(pymysql.cursors.DictCursor)
        if brief_id:
            cursor.execute("SELECT * FROM daily_briefs WHERE id = %s", (brief_id,))
        elif user_id and target_date:
            cursor.execute(
                "SELECT * FROM daily_briefs WHERE user_id = %s AND target_date = %s",
                (user_id, target_date),
            )
        elif user_id:
            cursor.execute(
                "SELECT * FROM daily_briefs WHERE user_id = %s "
                "ORDER BY target_date DESC LIMIT 1",
                (user_id,),
            )
        else:
            cursor.execute("SELECT * FROM daily_briefs ORDER BY id DESC LIMIT 1")
        return cursor.fetchone()
    except Exception as exc:
        print(f"查询每日简报失败: {exc}")
        return None
    finally:
        db.close()


class GitHubSearchRequest(BaseModel):
    keyword: str = Field(..., description="搜索关键词")
    language: str = Field(default="python", description="编程语言筛选")
    min_stars: int = Field(default=1000, description="最少星标数")
    limit: int = Field(default=10, description="返回结果数量")


class GitHubSearchByReportRequest(BaseModel):
    report: str = Field(..., description="每日简报文本")
    language: str = Field(default="", description="编程语言筛选")
    min_stars: int = Field(default=1000, description="最少星标数")
    limit: int = Field(default=10, description="返回结果数量")


class GitHubSearchByBriefIdRequest(BaseModel):
    brief_id: Optional[int] = None
    user_id: Optional[int] = None
    target_date: Optional[str] = None
    language: str = ""
    min_stars: int = 1000
    limit: int = 10


class GitHubSearchResponse(BaseModel):
    success: bool
    keyword: Optional[str] = None
    brief_id: Optional[int] = None
    language: str
    count: int
    repos: List[Dict[str, Any]]


@app.post("/github/search", response_model=GitHubSearchResponse)
def github_search(request: GitHubSearchRequest):
    search_repos_by_keyword, _ = _github_search_functions()
    repos = search_repos_by_keyword(
        keyword=request.keyword,
        language=request.language,
        min_stars=request.min_stars,
        limit=request.limit,
    )
    return GitHubSearchResponse(
        success=True,
        keyword=request.keyword,
        language=request.language,
        count=len(repos),
        repos=repos,
    )


@app.post("/github/search-by-report", response_model=GitHubSearchResponse)
def github_search_by_report(request: GitHubSearchByReportRequest):
    _, search_repos_by_report = _github_search_functions()
    repos = search_repos_by_report(
        report_text=request.report,
        language=request.language,
        min_stars=request.min_stars,
        limit=request.limit,
    )
    return GitHubSearchResponse(
        success=True,
        language=request.language,
        count=len(repos),
        repos=repos,
    )


@app.post("/github/search-by-brief", response_model=GitHubSearchResponse)
def github_search_by_brief(request: GitHubSearchByBriefIdRequest):
    _, search_repos_by_report = _github_search_functions()
    brief = get_daily_brief_from_db(
        brief_id=request.brief_id,
        user_id=request.user_id,
        target_date=request.target_date,
    )
    if not brief:
        raise HTTPException(status_code=404, detail="未找到每日简报")

    report_text = " ".join(
        str(brief.get(key) or "")
        for key in ("posterior_insight", "key_concepts")
    ).strip()
    if not report_text:
        raise HTTPException(status_code=400, detail="每日简报内容为空")

    repos = search_repos_by_report(
        report_text=report_text,
        language=request.language,
        min_stars=request.min_stars,
        limit=request.limit,
    )
    return GitHubSearchResponse(
        success=True,
        brief_id=brief.get("id"),
        language=request.language,
        count=len(repos),
        repos=repos,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "5000")))

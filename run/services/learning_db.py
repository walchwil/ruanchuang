"""HTTP gateway for the optional Learning_DB service.

The main API treats screenshot persistence as best effort.  Keeping that
policy here prevents every route from knowing URL, proxy, and payload details.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import requests
from DB.auth import verified_user
from fastapi import HTTPException


class LearningSession(requests.Session):
    def request(self, method, url, **kwargs):
        # Service credentials and private bodies must never follow an API redirect.
        kwargs["allow_redirects"] = False
        return super().request(method, url, **kwargs)


def api_base_url() -> str:
    return (os.getenv("LEARNING_DB_API_BASE_URL") or "http://localhost:8000/api/v1").rstrip("/")


def requests_session_for_url(url: str) -> requests.Session:
    """Create a session that bypasses ambient proxies for local services."""
    session = LearningSession()
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    if host in ("localhost", "127.0.0.1"):
        session.trust_env = False
    target = urlparse(api_base_url())
    requested = urlparse(url)
    credential = os.getenv("LEARNING_DB_INTERNAL_TOKEN", "")
    if credential and (requested.scheme, requested.netloc) == (target.scheme, target.netloc):
        session.headers["X-Internal-Token"] = credential
    return session


def try_extract_user_id_from_jwt(token: str | None) -> Optional[int]:
    if not isinstance(token, str) or not token.strip():
        return None
    try:
        return verified_user(token)
    except HTTPException:
        return None


def require_owned_record(resource: str, identity: int, owner: int):
    url = f"{api_base_url()}/{resource}/{identity}"
    try:
        with requests_session_for_url(url) as session:
            response = session.get(url, params={"user_id": owner}, timeout=(0.2, 2))
        if response.status_code == 404:
            raise HTTPException(404, "Related record not found")
        response.raise_for_status()
        record = response.json()
        if record.get("user_id") != owner or record.get("id") != identity:
            raise HTTPException(404, "Related record not found")
        return record
    except requests.RequestException as error:
        raise HTTPException(503, "Related record verification unavailable") from error


def persist_user_screenshot(
    *,
    user_id: Optional[int],
    image_path: str,
    analysis_payload: Dict[str, Any],
    screenshot_ts: int,
    source_file: Optional[str],
    project_root: str | os.PathLike[str] | None = None,
) -> Optional[int]:
    """Best-effort write to ``Learning_DB.user_screenshots``."""
    if os.getenv("LEARNING_DB_DISABLE") == "1":
        return None

    root = Path(project_root) if project_root else Path(__file__).resolve().parents[2]
    url = f"{api_base_url()}/user-screenshots"
    try:
        rel_image_path = os.path.relpath(image_path, root)
    except Exception:
        rel_image_path = os.path.basename(image_path)

    payload = {
        "source_file": source_file,
        "screenshot_timestamp": screenshot_ts,
        "image_path": rel_image_path,
        "analysis": analysis_payload,
    }
    body = {
        "user_id": user_id,
        "image_path": rel_image_path[:100],
        "vlm_analysis": json.dumps(payload, ensure_ascii=False),
        "upload_date": datetime.fromtimestamp(int(screenshot_ts)).date().isoformat(),
    }

    def post(data: Dict[str, Any]) -> requests.Response:
        with requests_session_for_url(url) as session:
            return session.post(url, json=data, timeout=10)

    try:
        response = post(body)
        if 200 <= response.status_code < 300:
            result = response.json()
            return result.get("id") if isinstance(result, dict) and isinstance(result.get("id"), int) else None

        try:
            response_text = (response.text or "").lower()
        except Exception:
            response_text = ""
        if os.getenv("LEARNING_DB_VERBOSE") == "1":
            try:
                print("[Learning_DB] persist user_screenshot failed", response.status_code, (response.text or "")[:500])
            except Exception:
                pass

        # Preserve the existing FK fallback: an unknown user may still have a
        # useful screenshot record with a NULL user_id.
        if user_id is not None and any(
            marker in response_text
            for marker in ("foreign key constraint fails", "fk_userscreenshots_userinformation", "cannot add or update a child row")
        ):
            retry = dict(body)
            retry["user_id"] = None
            response = post(retry)
            if 200 <= response.status_code < 300:
                result = response.json()
                return result.get("id") if isinstance(result, dict) and isinstance(result.get("id"), int) else None
        return None
    except Exception:
        return None


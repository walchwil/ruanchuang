"""Validated, account-owned brief pages shared by generation and recommendation reads."""
from datetime import datetime
import re
from run.services.learning_db import api_base_url, requests_session_for_url


def owned_brief_pages(user_id, *, target_date=None, include_body=True, after_id=0, limit=100, session_factory=None):
    base = api_base_url()
    params = {"user_id": user_id, "limit": limit, "after_id": after_id}
    if target_date is not None: params["target_date"] = target_date
    if not include_body: params["include_body"] = "false"
    with (session_factory or requests_session_for_url)(base) as session:
        while True:
            response = session.get(f"{base}/daily-briefs/learning-inputs", params=params, timeout=10)
            response.raise_for_status()
            page = response.json()
            if not isinstance(page, list) or len(page) > limit:
                raise ValueError("Invalid classroom input page; originals retained")
            cursor = params["after_id"]
            for item in page:
                if not isinstance(item, dict) or type(item.get("version")) is not int or item["version"] != 1 or \
                        type(item.get("user_id")) is not int or item["user_id"] != user_id or \
                        type(item.get("daily_brief_id")) is not int or item["daily_brief_id"] <= cursor:
                    raise ValueError("Classroom input identity or cursor differs; originals retained")
                identity = item.get("client_request_id")
                if identity is not None and (not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity)):
                    raise ValueError("Invalid classroom request identity")
                if item.get("card_id") is not None and (identity is None or item["card_id"] != f"{identity}_card"):
                    raise ValueError("Classroom card identity differs")
                if target_date is None:
                    if "archive_created_at" not in item or "target_date" not in item:
                        raise ValueError("Classroom enumeration protocol unavailable")
                    when = item["archive_created_at"]
                    if when is not None and (not isinstance(when, str) or datetime.fromisoformat(when.replace("Z", "+00:00")).date().isoformat() != item["target_date"]):
                        raise ValueError("Classroom archive date differs")
                    if when is None and item["target_date"] is not None: raise ValueError("Classroom archive time missing")
                if include_body:
                    brief = item.get("brief")
                    if not isinstance(brief, dict) or type(brief.get("user_id")) is not int or brief["user_id"] != user_id or \
                            brief.get("target_date") != (target_date if target_date is not None else item["target_date"]):
                        raise ValueError("Classroom brief scope differs")
                    if not isinstance(brief.get("key_concepts"), str) or not brief["key_concepts"].strip():
                        raise ValueError("Classroom brief body unavailable; originals retained")
                elif "brief" not in item or item["brief"] is not None:
                    raise ValueError("Classroom metadata response unexpectedly contains a body")
                cursor = item["daily_brief_id"]
            yield page
            if len(page) < limit: break
            params["after_id"] = cursor

"""Profile HTTP adapter; no LangGraph, model calls or preference inference."""
import os

import requests
from fastapi import HTTPException
from pydantic import ValidationError

from knowledge_tree.personalization import (
    ClassroomProfileSnapshot, ClassroomProfileWrite, build_personalization,
)
from run.services.learning_db import api_base_url, requests_session_for_url


def _profile_request(user_id: int, body: ClassroomProfileWrite | None = None):
    if os.getenv("LEARNING_DB_DISABLE") == "1":
        raise HTTPException(503, "Classroom profile service unavailable")
    url = api_base_url() + "/classroom/profile"
    try:
        with requests_session_for_url(url) as session:
            if body is None:
                response = session.get(url, params={"user_id": user_id}, timeout=(0.2, 2))
            else:
                response = session.put(url, json=body.model_dump(mode="json"), timeout=(0.2, 2))
        if response.status_code in (404, 409):
            detail = "User not found" if response.status_code == 404 else "Profile changed; reload before editing"
            raise HTTPException(response.status_code, detail)
        response.raise_for_status()
        snapshot = ClassroomProfileSnapshot.model_validate(response.json())
        if snapshot.user_id != user_id:
            raise ValueError("Profile account mismatch")
        if body is not None and (
            snapshot.revision != body.expected_revision + 1
            or snapshot.preferences != body.preferences
        ):
            raise ValueError("Profile write acknowledgement mismatch")
        return snapshot
    except (requests.RequestException, ValidationError, ValueError):
        raise HTTPException(503, "Classroom profile service unavailable")


def read_profile(user_id: int):
    return _profile_request(user_id)


def write_profile(body: ClassroomProfileWrite):
    return _profile_request(body.user_id, body)


def prepare_personalization(user_id: int, *, overrides=None):
    """Optional prepare-stage read; unavailable preferences never fabricate a profile."""
    try:
        snapshot = read_profile(user_id)
    except HTTPException as error:
        if error.status_code != 503:
            raise
        return build_personalization(user_id, unavailable=True, overrides=overrides)
    return build_personalization(user_id, snapshot, overrides=overrides)

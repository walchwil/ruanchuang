"""Focused regression check for the shared screenshot orchestration service."""

from __future__ import annotations

import json
import base64
from pathlib import Path

from run.services.screenshot_service import process_screenshot
from run.services.learning_db import try_extract_user_id_from_jwt


def test_process_screenshot_archives_once_and_returns_metadata(tmp_path: Path) -> None:
    calls: list[dict] = []

    def analyzer(data: bytes) -> dict:
        assert data == b"image"
        return {"summary": "ok"}

    def persist(**kwargs):
        calls.append(kwargs)
        return 42

    result = process_screenshot(
        b"image",
        filename="lesson.png",
        user_id=7,
        analyzer=analyzer,
        archive_suffix="full_info",
        persist_callback=persist,
        project_root=tmp_path,
    )

    assert result["summary"] == "ok"
    assert result["user_screenshot_id"] == 42
    archived = Path(result["analysis_archived_at"])
    image = Path(result["image_path"])
    assert image.read_bytes() == b"image"
    assert json.loads(archived.read_text(encoding="utf-8"))["summary"] == "ok"
    assert calls[0]["user_id"] == 7
    assert calls[0]["image_path"] == str(image)


def test_learning_db_gateway_reads_user_id_from_jwt_payload() -> None:
    payload = base64.urlsafe_b64encode(b'{"user_id": 9}').decode().rstrip("=")
    assert try_extract_user_id_from_jwt(f"header.{payload}.signature") == 9
    assert try_extract_user_id_from_jwt("not-a-jwt") is None


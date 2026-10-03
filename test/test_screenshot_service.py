"""Focused regression check for the shared screenshot orchestration service."""

from __future__ import annotations

import json
import base64
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
from jose import jwt

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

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


def test_learning_db_gateway_requires_verified_jwt() -> None:
    payload = base64.urlsafe_b64encode(b'{"user_id": 9}').decode().rstrip("=")
    key = "isolated-screenshot-test-signing-key"
    with patch.dict(os.environ, {"JWT_SECRET_KEY": key}):
        token = jwt.encode({"user_id": 9, "sub": "screenshot@test",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5)}, key, algorithm="HS256")
        assert try_extract_user_id_from_jwt(token) == 9
        assert try_extract_user_id_from_jwt(f"header.{payload}.signature") is None
        assert try_extract_user_id_from_jwt("not-a-jwt") is None


if __name__ == "__main__":
    directory = ROOT / "data/test"
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="screenshot-service-", dir=directory) as temporary:
        test_process_screenshot_archives_once_and_returns_metadata(Path(temporary))
    test_learning_db_gateway_requires_verified_jwt()
    print("2 screenshot service checks passed")


"""Screenshot archiving and analysis orchestration.

The analyzer supplies domain output; this service owns the side effects that
are common to both screenshot endpoints.
"""

from __future__ import annotations

import os
import time
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from run.services.elite_ideas_persistence import _atomic_write_json


def atomic_write_bytes(path: Path, body: bytes):
    handle, temporary = tempfile.mkstemp(prefix=".tmp_", suffix=".pending", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(3):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # Windows can briefly deny a destination while another atomic replacement completes.
                if os.name != "nt" or attempt == 2:
                    raise
                time.sleep(.01)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def process_screenshot(
    image_bytes: bytes,
    *,
    filename: str | None,
    user_id: int | None,
    analyzer: Callable[[bytes], dict[str, Any]],
    archive_suffix: str,
    persist_callback: Callable[..., int | None] | None = None,
    project_root: str | os.PathLike[str] | None = None,
    archive_id: str | None = None,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """Analyze one screenshot, archive both artifacts, and return the result."""

    root = Path(project_root) if project_root else Path(__file__).resolve().parents[2]
    data_root = root / "data" / "data_screenshot"
    images_dir = data_root / "images"
    analysis_dir = data_root / "analysis"
    images_dir.mkdir(parents=True, exist_ok=True)
    analysis_dir.mkdir(parents=True, exist_ok=True)

    timestamp = created_at.timestamp() if created_at else int(time.time())
    source_name = Path((filename or "screenshot").replace("\\", "/")).name
    _, ext = os.path.splitext(source_name)
    ext = ext or ".png"
    key = archive_id or f"{int(timestamp)}_{uuid.uuid4().hex}"
    image_path = images_dir / f"{key}{ext if ext.lower() in {'.png', '.jpg', '.jpeg', '.webp', '.heic', '.avif', '.gif'} else '.img'}"
    analysis_path = analysis_dir / f"{key}_{archive_suffix}.json"
    atomic_write_bytes(image_path, image_bytes)

    result = analyzer(image_bytes)
    if not isinstance(result, dict):
        raise TypeError("screenshot analyzer must return a dict")

    screenshot_datetime = (datetime.fromtimestamp(timestamp, timezone.utc) if created_at else datetime.fromtimestamp(timestamp)).strftime("%Y-%m-%d %H:%M:%S")
    archived = {
        **result,
        "source_file": filename,
        "user_id": user_id,
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "screenshot_timestamp": timestamp,
        "screenshot_datetime": screenshot_datetime,
        "image_path": str(image_path),
        "photo_id": archive_id,
        "analyzer_result": result,
    }
    _atomic_write_json(str(analysis_path), archived)

    screenshot_db_id = None
    if persist_callback is not None:
        screenshot_db_id = persist_callback(
            user_id=user_id,
            image_path=str(image_path),
            analysis_payload=result,
            screenshot_ts=timestamp,
            source_file=filename,
        )

    response = dict(result)
    response.update(
        {
            "image_path": str(image_path),
            "analysis_archived_at": str(analysis_path),
            "screenshot_timestamp": timestamp,
            "screenshot_datetime": screenshot_datetime,
        }
    )
    if screenshot_db_id is not None:
        response["user_screenshot_id"] = screenshot_db_id
    return response


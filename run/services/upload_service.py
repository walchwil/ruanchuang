"""Small boundary service for storing uploaded files."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import BinaryIO


def save_upload(file_obj: BinaryIO, filename: str | None, upload_dir: str | os.PathLike[str]) -> str:
    """Persist an uploaded stream and return its path.

    The caller still decides which domain processor runs next; this function
    only centralizes the repeated upload side effect.
    """

    name = Path((filename or "upload.bin").replace("\\", "/")).name
    if name in {"", ".", ".."}:
        raise ValueError("Invalid upload filename")
    path = Path(upload_dir) / uuid.uuid4().hex / name
    from run.services.storage_capacity import require_space
    require_space(upload_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix(path.suffix + ".pending")
    with pending.open("xb") as output:
        while chunk := file_obj.read(4 * 1024 * 1024):
            require_space(path.parent, len(chunk))
            output.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    pending.replace(path)
    return str(path)


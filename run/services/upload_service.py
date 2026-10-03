"""Small boundary service for storing uploaded files."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import BinaryIO


def save_upload(file_obj: BinaryIO, filename: str | None, upload_dir: str | os.PathLike[str]) -> str:
    """Persist an uploaded stream and return its path.

    The caller still decides which domain processor runs next; this function
    only centralizes the repeated upload side effect.
    """

    path = Path(upload_dir) / (filename or "upload.bin")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as output:
        shutil.copyfileobj(file_obj, output)
    return str(path)


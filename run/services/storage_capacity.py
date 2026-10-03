"""Constant-time admission checks; pending mobile inputs remain retryable on 507."""
import os
from pathlib import Path
import shutil
from fastapi import HTTPException


def require_space(directory, incoming_bytes=0):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    reserve = int(os.getenv("SERVER_STORAGE_RESERVE_BYTES", str(512 * 1024 * 1024)))
    if reserve < 0 or incoming_bytes < 0: raise ValueError("Invalid storage budget")
    if shutil.disk_usage(directory).free < reserve + incoming_bytes:
        raise HTTPException(507, "Server storage temporarily unavailable; retry the original request")

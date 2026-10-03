"""Optional MySQL coordination across hosts sharing the durable job volume.

The filesystem lock remains authoritative for atomic archive commits. MySQL
named locks coordinate admission; connection loss never enables bypassing it.
"""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import threading

_engine = None
_guard = threading.Lock()


def validate_worker_configuration():
    if os.getenv("SERVER_WORKER_MODE", "local") == "shared":
        required = ("JOB_DATABASE_URL", "JOB_STORAGE_ROOT", "KNOWLEDGE_TREE_CHROMA_HOST")
        if any(not os.getenv(key) for key in required):
            raise RuntimeError("Shared workers require MySQL coordination, a shared job volume and remote Chroma")


@contextmanager
def coordinate_job(path):
    global _engine
    configured = os.getenv("JOB_DATABASE_URL")
    if not configured:
        validate_worker_configuration()
        yield
        return
    from sqlalchemy import create_engine, text
    with _guard:
        if _engine is None:
            _engine = create_engine(configured, pool_pre_ping=True, pool_size=20, max_overflow=20,
                pool_timeout=5, connect_args={"connect_timeout": 3})
            if _engine.dialect.name != "mysql":
                raise RuntimeError("JOB_DATABASE_URL must use MySQL")
    root = Path(os.getenv("JOB_STORAGE_ROOT") or Path(__file__).resolve().parents[2]).resolve()
    relative = Path(path).resolve().with_suffix(".lock").relative_to(root).as_posix()
    key = "edu:" + hashlib.sha256(relative.encode()).hexdigest()[:60]
    with _engine.connect() as connection:
        acquired = connection.execute(text("SELECT GET_LOCK(:key, :timeout)"),
            {"key": key, "timeout": 3}).scalar()
        if acquired != 1:
            raise TimeoutError("Job is active on another worker; retry its original identity")
        try:
            yield
        finally:
            try:
                released = connection.execute(text("SELECT RELEASE_LOCK(:key)"), {"key": key}).scalar()
                if released != 1:
                    raise RuntimeError("Job coordinator connection was lost")
            except Exception:
                connection.invalidate()
                raise

"""Create a local SQLite Learning_DB without requiring MySQL or Docker."""

from __future__ import annotations

import os
from pathlib import Path


def default_sqlite_url(project_root: str | os.PathLike[str] | None = None) -> str:
    root = Path(project_root) if project_root else Path(__file__).resolve().parents[1]
    return f"sqlite:///{(root / 'data' / 'learning.db').as_posix()}"


def initialize(url: str | None = None) -> str:
    """Create missing ORM tables and return the URL used."""
    root = Path(__file__).resolve().parents[1]
    service_root = root / "Learning_DB-master"
    import sys

    if str(service_root) not in sys.path:
        sys.path.insert(0, str(service_root))
    os.environ["DATABASE_URL"] = url or default_sqlite_url(root)
    from database import Base, engine

    (root / "data").mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    return os.environ["DATABASE_URL"]


if __name__ == "__main__":
    print(initialize())


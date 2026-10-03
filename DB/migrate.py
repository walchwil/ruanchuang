"""Run the additive compatibility migrations for Learning_DB."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    service_root = root / "Learning_DB-master"
    if str(service_root) not in sys.path:
        sys.path.insert(0, str(service_root))
    if os.getenv("DATABASE_URL") is None:
        os.environ["DATABASE_URL"] = f"sqlite:///{(root / 'data' / 'learning.db').as_posix()}"
    from database import Base, engine, ensure_schema_compatibility, ensure_legacy_parent_indexes

    (root / "data").mkdir(parents=True, exist_ok=True)
    ensure_legacy_parent_indexes()
    Base.metadata.create_all(bind=engine)
    ensure_schema_compatibility()
    print(f"schema ready: {engine.url.drivername}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

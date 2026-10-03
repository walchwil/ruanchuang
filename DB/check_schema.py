"""Validate the Learning_DB schema contract without modifying data."""

from __future__ import annotations

import os
import sys
from pathlib import Path


EXPECTED_TABLES = {
    "user_information",
    "source_documents",
    "daily_briefs",
    "review_logs",
    "knowledge_tree_sessions",
    "knowledge_tree_questions",
    "elite_idea_cards",
    "elite_idea_cases",
    "external_resources",
    "user_screenshots",
    "association_briefs",
    "knowledge_maps",
    "map_interaction_logs",
    "map_cognitive_snapshots",
    "scholar_notes",
    "app_usage_logs",
}

EXPECTED_COLUMNS = {
    "daily_briefs": {"next_review_date"},
    "knowledge_tree_questions": {"tree_id"},
}


def check_database(url: str | None = None) -> tuple[bool, list[str]]:
    """Return ``(ok, messages)`` for connectivity and table presence."""
    project_root = Path(__file__).resolve().parents[1]
    service_root = project_root / "Learning_DB-master"
    if str(service_root) not in sys.path:
        sys.path.insert(0, str(service_root))

    if url:
        os.environ["DATABASE_URL"] = url
    from database import Base, engine  # imported after DATABASE_URL is set
    from sqlalchemy import inspect, text

    messages: list[str] = []
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        tables = set(inspect(engine).get_table_names())
    except Exception as exc:
        return False, [f"database unavailable: {exc}"]

    missing = sorted(EXPECTED_TABLES - tables)
    if missing:
        return False, [f"missing tables: {', '.join(missing)}"]
    missing_columns = []
    inspector = inspect(engine)
    for table_name, expected in EXPECTED_COLUMNS.items():
        actual = {column["name"] for column in inspector.get_columns(table_name)}
        missing_for_table = sorted(expected - actual)
        if missing_for_table:
            missing_columns.append(f"{table_name}: {', '.join(missing_for_table)}")
    if missing_columns:
        return False, [f"missing columns: {'; '.join(missing_columns)}"]
    messages.append(f"connected: {engine.url.drivername}")
    messages.append(f"tables: {len(tables)}")
    return True, messages


def main() -> int:
    url = os.getenv("DATABASE_URL")
    ok, messages = check_database(url)
    for message in messages:
        print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())


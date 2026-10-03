"""Regression checks for daily briefing file storage boundaries."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from skill.briefing_storage import (
    find_daily_brief_path,
    load_latest_handout,
    save_daily_brief_payload,
)


def test_briefing_storage_keeps_latest_payload_and_handout_selection(tmp_path: Path) -> None:
    handouts = tmp_path / "handouts"
    briefs = tmp_path / "daily_briefs"
    handouts.mkdir()
    (handouts / "a_handout.json").write_text(
        json.dumps({"meta": {"source_file": "a.pdf"}}, ensure_ascii=False), encoding="utf-8"
    )
    assert load_latest_handout(handout_dir=str(handouts), source_file="a.pdf")["meta"]["source_file"] == "a.pdf"

    payload = {"posterior_insight": "x", "target_date": datetime.now().strftime("%Y-%m-%d")}
    path = save_daily_brief_payload(payload=payload, user_id=3, daily_briefs_dir=str(briefs))
    assert Path(path).exists()
    assert find_daily_brief_path(daily_briefs_dir=str(briefs), user_id=3, target_date=payload["target_date"])


"""Shared existing review progression for legacy briefs and exact-card reflections."""
from datetime import datetime, timedelta

EBBINGHAUS_INTERVALS = [1, 2, 4, 7, 15, 30, 60, 120]


def advance_review(briefing: dict) -> tuple[int, int, str]:
    try:
        old_stage = int(briefing.get("review_stage", 0))
    except Exception:
        old_stage = 0
    new_stage = old_stage + 1
    today = datetime.now().strftime("%Y-%m-%d")
    interval = EBBINGHAUS_INTERVALS[min(new_stage, len(EBBINGHAUS_INTERVALS) - 1)]
    next_date = (datetime.strptime(today, "%Y-%m-%d") + timedelta(days=interval)).strftime("%Y-%m-%d")
    briefing["review_stage"] = new_stage
    if "next_review_date" in briefing:
        briefing["next_review_date"] = next_date
    return old_stage, new_stage, next_date

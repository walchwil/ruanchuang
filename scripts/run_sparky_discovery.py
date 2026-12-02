"""Enqueue the most recent nightly slot and drain a bounded number of SQL discovery jobs."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
from zoneinfo import ZoneInfo
import os

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / ".env")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="scheduled local date YYYY-MM-DD; default last due slot")
    parser.add_argument("--max-jobs", type=int, default=100)
    parser.add_argument("--mock", action="store_true", help="isolated rule version; no reusable real cache")
    args = parser.parse_args()
    if args.max_jobs < 1: parser.error("max-jobs must be positive")
    from run.services.sparky_discovery import NightlySparky, scheduled_slot
    now = datetime.now(ZoneInfo(os.getenv("SPARKY_CALENDAR_TIMEZONE", "Asia/Shanghai")))
    slot = args.date or scheduled_slot(now, int(os.getenv("SPARKY_DISCOVERY_HOUR", "23")))
    service = NightlySparky(ROOT, mock=args.mock)
    try:
        enqueued = service.enqueue(slot)
        worked = 0
        for _ in range(args.max_jobs):
            if not service.process_one(): break
            worked += 1
        print(json.dumps({"enqueued": enqueued, "processed": worked, **service.status}, ensure_ascii=False))
        return 1 if service.status["failed"] else 0
    except Exception as error:
        print(json.dumps({"status": "failed", "error": type(error).__name__}))
        return 1


if __name__ == "__main__": raise SystemExit(main())

"""Write a reviewable ownership template for old generations; never assigns owners."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from DB.object_archive import file_digest


def inventory(root):
    root = Path(root).resolve()
    result = {}
    for directory, pattern in (("processed_notes", "*_card.json"), ("elite_ideas", "*_elite_ideas_db.json"),
        ("daily_briefs", "*.json"), ("data_screenshot/analysis", "*.json")):
        for path in (root / "data" / directory).glob(pattern):
            if path.is_symlink(): continue
            candidate = None
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(body, dict) and type(body.get("user_id")) is int and body["user_id"] > 0: candidate = body["user_id"]
            except (ValueError, OSError): pass
            result[path.relative_to(root).as_posix()] = {"sha256": file_digest(path), "user_id": None,
                "account_email": "", "candidate_user_id": candidate}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "outputs/legacy_ownership_template.json")
    args = parser.parse_args()
    entries = inventory(ROOT)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Review template: {args.output}; {len(entries)} sources, zero assigned owners")

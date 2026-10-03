"""Private Elite generation checkpoints; presentation/history only read final archives."""
import json
from pathlib import Path
import re

from run.services.elite_ideas_persistence import _atomic_write_json, _hash_json_obj
from run.services.elite_history import owned_filename

_pending_cursor = 0


class EliteGenerationCheckpoint:
    def __init__(self, output_json_path):
        self.output = Path(output_json_path)
        self.path = self.output.with_name(self.output.name.removesuffix("_elite_ideas_db.json") + "_elite_generation.json")

    def read(self):
        if not self.path.exists():
            return None
        state = json.loads(self.path.read_text(encoding="utf-8"))
        request = state.get("request") if isinstance(state, dict) else None
        if not isinstance(request, dict) or state.get("version") != 1 or type(state.get("complete")) is not bool:
            raise ValueError("Invalid Elite checkpoint; retained for repair")
        if state.get("request_sha256") != _hash_json_obj(request):
            raise ValueError("Damaged Elite checkpoint request; retained")
        filename = request.get("handout_filename")
        if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith(".json"):
            raise ValueError("Invalid Elite checkpoint source")
        expected = Path(filename).stem.removesuffix("_handout") + "_elite_ideas_db.json"
        if expected != self.output.name or not isinstance(state.get("handout"), dict) or request.get("handout_sha256") != _hash_json_obj(state["handout"]):
            raise ValueError("Elite checkpoint source mismatch; retained")
        owner = request.get("user_id")
        if owner is not None:
            if type(owner) is not int or owner <= 0:
                raise ValueError("Invalid Elite checkpoint owner")
            owned_filename(filename, owner, "_handout.json")
        if type(request.get("max_tokens")) is not int or not isinstance(request.get("temperature"), (int, float)) or type(request.get("offline")) is not bool:
            raise ValueError("Invalid Elite checkpoint parameters")
        brief = request.get("daily_brief_id")
        if brief is not None and (type(brief) is not int or brief <= 0):
            raise ValueError("Invalid Elite checkpoint brief association")
        for field, expected_type in (("text", str), ("payload", dict)):
            value = state.get(field)
            if value is not None and (not isinstance(value, expected_type) or state.get(field + "_sha256") != _hash_json_obj(value)):
                raise ValueError("Damaged Elite checkpoint result; retained")
        if state["complete"] and (not isinstance(state.get("payload"), dict) or
                not isinstance(state["payload"].get("elite_idea_cards"), list) or len(state["payload"]["elite_idea_cards"]) < 2):
            raise ValueError("Incomplete Elite checkpoint cannot acknowledge completion")
        return state

    def begin(self, *, filename, handout, max_tokens, temperature, offline, force_regen, daily_brief_id, user_id=None):
        request = dict(handout_filename=filename, handout_sha256=_hash_json_obj(handout),
            max_tokens=max_tokens, temperature=temperature, offline=offline, daily_brief_id=daily_brief_id, user_id=user_id)
        previous = self.read()
        # Configuration changes after restart cannot discard an already accepted model result.
        identity = ("handout_filename", "handout_sha256", "max_tokens", "temperature", "user_id")
        if not force_regen and previous and all(previous["request"][field] == request[field] for field in identity):
            if daily_brief_id is not None:
                previous["request"]["daily_brief_id"] = daily_brief_id
            previous["complete"] = False
            self.save(previous)
            return previous
        state = dict(version=1, request=request, handout=handout, text=None, payload=None, complete=False)
        self.save(state)
        return state

    def save(self, state):
        state["request_sha256"] = _hash_json_obj(state["request"])
        for field in ("text", "payload"):
            state[field + "_sha256"] = _hash_json_obj(state[field]) if state.get(field) is not None else None
        _atomic_write_json(str(self.path), state)


def pending_elite_generations(directory):
    global _pending_cursor
    directory = Path(directory)
    if not directory.is_dir():
        return []
    pending = []
    # Only requests with explicit owned document identities participate in automatic replay.
    for path in sorted(directory.glob("user*_elite_generation.json")):
        if not re.fullmatch(r"user[1-9]\d*_[A-Za-z0-9_-]+_elite_generation\.json", path.name):
            continue
        output = path.with_name(path.name.removesuffix("_elite_generation.json") + "_elite_ideas_db.json")
        try:
            checkpoint = EliteGenerationCheckpoint(output)
            state = checkpoint.read()
            if state and state["request"].get("user_id") is not None and not state["complete"]:
                pending.append(path.name)
        except (OSError, ValueError, KeyError):
            # Keep damaged or temporarily unreadable checkpoints; another owned job can still recover.
            continue
    if not pending:
        return []
    # ponytail: rotate file admissions; use a SQL outbox if checkpoint scanning becomes expensive.
    start = _pending_cursor % len(pending)
    _pending_cursor = (start + 2) % len(pending)
    return pending[start:] + pending[:start]


def resume_elite_generation(filename, directory, generator):
    if not re.fullmatch(r"user[1-9]\d*_[A-Za-z0-9_-]+_elite_generation\.json", filename or ""):
        raise ValueError("Invalid owned Elite job")
    output = Path(directory) / (filename.removesuffix("_elite_generation.json") + "_elite_ideas_db.json")
    state = EliteGenerationCheckpoint(output).read()
    if state is None:
        raise FileNotFoundError("Elite checkpoint missing")
    request = state["request"]
    if request.get("user_id") is None:
        raise ValueError("Elite job has no accepted account")
    result = generator(handout_filename=request["handout_filename"], output_dir=str(directory),
        max_tokens=request["max_tokens"], temperature=request["temperature"],
        daily_brief_id=request["daily_brief_id"], user_id=request["user_id"], save_to_file=True, force_regen=False,
        _resume_accepted=True)
    if isinstance(result, dict):
        result["accepted_user_id"] = request["user_id"]
    return result

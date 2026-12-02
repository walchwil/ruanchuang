"""Durable knowledge-tree questions, answer checkpoints and retryable SQL delivery."""
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.knowledge_trajectory import scoped_session_id
from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.sparky_history import _archive_lock, _generation_lock


def _hash(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _time(value):
    if not isinstance(value, str): raise ValueError("Invalid question event timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


class QuestionCleared(ValueError):
    pass


class QuestionAnswerPending(RuntimeError):
    def __init__(self, result):
        super().__init__("Answer generation unavailable; accepted question retained")
        self.result = result


class KnowledgeQuestionStore:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.cursor = 0
        self.analysis_cursor = 0
        self.origin_scan_complete = False

    def _session_path(self, request):
        identity = [request.get("user_id"), request.get("tree_id"), request.get("map_id"), request["session_id"]]
        return self.directory / "sessions" / (_hash(identity) + ".json")

    def _state(self, request):
        path = self._session_path(request)
        if not path.exists(): return {}
        state = json.loads(path.read_text(encoding="utf-8"))
        if state.get("version") != 1 or state.get("scope") != self.scope(request):
            raise ValueError("Invalid question session state; retained")
        return state

    @contextmanager
    def _classroom_lock(self, request):
        from run.services.question_scopes import scope_snapshot
        members = scope_snapshot(self, self.scope(request))["scopes"]
        with ExitStack() as locks:
            # Sorted member gates also wait for an older worker already running the local scope alone.
            for gate in sorted({self._session_path(member) for member in members}):
                locks.enter_context(_generation_lock(str(gate)))
                locks.enter_context(_archive_lock(gate))
            yield members

    @staticmethod
    def scope(request):
        return {key: request.get(key) for key in ("user_id", "tree_id", "map_id", "session_id")}

    def _read(self, identity):
        if not re.fullmatch(r"[a-f0-9]{64}\.[a-f0-9]{64}", identity or ""):
            raise ValueError("Invalid question job ID")
        scope_key, job_key = identity.split(".")
        path = self.directory / "jobs" / scope_key / job_key
        request_path = path / "request.json"
        pending_path = self._pending_path(identity)
        if not request_path.exists() and pending_path.exists():
            _atomic_write_json(str(request_path), json.loads(pending_path.read_text(encoding="utf-8")))
        job = json.loads(request_path.read_text(encoding="utf-8"))
        request = job.get("request")
        if job.get("version") != 1 or not isinstance(request, dict) or job.get("input_sha256") != _hash(request):
            raise ValueError("Invalid question request; retained")
        if scope_key != _hash(self.scope(request)) or job_key != _hash([self.scope(request), job.get("client_request_id")]):
            raise ValueError("Question identity does not match its scope")
        _time(job["accepted_at"])
        return path, job

    def accept(self, request):
        request = dict(request)
        client_id = request.pop("client_request_id", None) or uuid.uuid4().hex
        request.pop("include_history", None)
        request.pop("debug", None)
        # Default new fields must not change durable identities of older pending questions.
        if request.get("answer_mode") == "fast": request.pop("answer_mode")
        if request.get("node_content") is None: request.pop("node_content", None)
        if request.get("parent_turn_id") is None: request.pop("parent_turn_id", None)
        request["query"] = str(request.get("query") or "").strip()
        if not request["query"] or not request.get("session_id") or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", client_id):
            raise ValueError("Invalid question request")
        owner = request.get("user_id")
        if owner is not None and (type(owner) is not int or owner <= 0):
            raise ValueError("Invalid question account")
        identity = _hash(self.scope(request)) + "." + _hash([self.scope(request), client_id])
        path = self.directory / "jobs" / Path(*identity.split("."))
        gate = self._session_path(request)
        with self._classroom_lock(request) as members:
            if (path / "request.json").exists() or self._pending_path(identity).exists():
                _, job = self._read(identity)
                if job["input_sha256"] != _hash(request):
                    raise ValueError("Question request ID reused for different input")
                self._check_clear(job)
                return identity
            state = self._state(request)
            accepted = datetime.now(timezone.utc)
            from run.services.question_scopes import scope_snapshot
            linked_cutoff = scope_snapshot(self, self.scope(request)).get("cleared_before")
            if linked_cutoff: accepted = max(accepted, _time(linked_cutoff) + timedelta(microseconds=1))
            for member in members:
                member_state = self._state(member)
                for field in ("last_accepted_at", "cleared_before"):
                    if member_state.get(field): accepted = max(accepted, _time(member_state[field]) + timedelta(microseconds=1))
            job = {"version": 1, "request": request, "client_request_id": client_id,
                "accepted_at": accepted.isoformat(), "input_sha256": _hash(request)}
            _atomic_write_json(str(self._pending_path(identity)), job)
            _atomic_write_json(str(path / "request.json"), job)
            _atomic_write_json(str(gate), {**state, "version": 1, "scope": self.scope(request),
                "last_accepted_at": job["accepted_at"]})
            return identity

    def _pending_path(self, identity, category="pending"):
        scope_key, job_key = identity.split(".")
        return self.directory / category / scope_key / (job_key + ".json")

    def acknowledgement(self, identity):
        _, job = self._read(identity)
        return {"requestId": job["client_request_id"], "receiptId": _hash(identity), "acceptedAt": job["accepted_at"]}

    def _chat_visibility_path(self, scope, node_id):
        return self.directory / "chat_visibility" / _hash(scope) / (_hash(node_id) + ".json")

    def _chat_hidden(self, scope, node_id):
        path = self._chat_visibility_path(scope, node_id)
        if not path.exists(): return set()
        state = json.loads(path.read_text(encoding="utf-8"))
        ids = state.get("receipt_ids")
        if state.get("version") != 1 or state.get("scope") != scope or state.get("node_id") != node_id or not isinstance(ids, list) or any(not isinstance(i, str) or not re.fullmatch(r"[a-f0-9]{64}", i) for i in ids):
            raise ValueError("Invalid node visibility checkpoint; retained")
        return set(ids)

    def hide_chat(self, session_id, user_id, tree_id, map_id, node_id, clear_id, request_ids):
        scope = {"session_id": session_id, "user_id": user_id, "tree_id": tree_id, "map_id": map_id}
        if type(user_id) is not int or user_id <= 0 or not tree_id or not node_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", clear_id or "") or not isinstance(request_ids, list) or any(not isinstance(i, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", i) for i in request_ids):
            raise ValueError("Invalid node clear identity")
        path = self._chat_visibility_path(scope, node_id)
        body = {"scope": scope, "node_id": node_id, "clear_id": clear_id, "request_ids": sorted(set(request_ids))}
        receipt_path = path.parent / "clears" / (_hash(clear_id) + ".json")
        with _generation_lock(str(path)), _archive_lock(path):
            if receipt_path.exists():
                if json.loads(receipt_path.read_text(encoding="utf-8")) != body:
                    raise ValueError("Node clear identity reused")
            # Clear only submitted/displayed original IDs. A delayed retry cannot hide newer questions.
            receipts = {_hash(_hash(scope) + "." + _hash([scope, i])) for i in body["request_ids"]}
            hidden = self._chat_hidden(scope, node_id) | receipts
            _atomic_write_json(str(path), {"version": 1, "scope": scope, "node_id": node_id, "receipt_ids": sorted(hidden)})
            _atomic_write_json(str(receipt_path), body)
        return True

    def chat_history(self, session_id, user_id, tree_id, map_id, node_id, limit=50, before=None, *, restore_sql=False):
        from run.services.question_scopes import scope_snapshot, share_node_clears
        scope = {"session_id": session_id, "user_id": user_id, "tree_id": tree_id, "map_id": map_id}
        snapshot = scope_snapshot(self, scope, refresh=restore_sql)
        members = snapshot["scopes"]
        if len(members) > 1: share_node_clears(self, members, node_id)
        states = [(self._state(member).get("cleared_before"), self._chat_hidden(member, node_id)) for member in members]
        pages = [self._chat_history(**member, node_id=node_id, limit=limit, before=before, restore_sql=restore_sql) for member in members]
        cutoff = max((page["_clearedBefore"] for page in pages if page["_clearedBefore"]), key=_time, default=None)
        rows = {row["receiptId"]: row for page in pages for row in page["items"] if not cutoff or _time(row["acceptedAt"]) > _time(cutoff)}
        ordered = sorted(rows.values(), key=lambda row: (_time(row["acceptedAt"]), row["receiptId"]), reverse=True)
        if states != [(self._state(member).get("cleared_before"), self._chat_hidden(member, node_id)) for member in members]:
            raise RuntimeError("Linked history changed while reading; retry restoration")
        has_more = len(ordered) > limit or any(page["nextCursor"] for page in pages)
        selected = ordered[:limit]
        cursor = json.dumps([selected[-1]["acceptedAt"], selected[-1]["receiptId"]], separators=(",", ":")) if has_more and selected else None
        return {"items": list(reversed(selected)), "nextCursor": cursor}

    def _chat_history(self, session_id, user_id, tree_id, map_id, node_id, limit=50, before=None, *, restore_sql=False):
        """Explicit node restoration; never invoked by the question/model hot path."""
        scope = {"session_id": session_id, "user_id": user_id, "tree_id": tree_id, "map_id": map_id}
        if type(user_id) is not int or user_id <= 0 or not tree_id or not node_id or not 1 <= limit <= 100:
            raise ValueError("Invalid node history scope")
        boundary = None
        if before:
            try:
                timestamp, receipt = json.loads(before)
                if not re.fullmatch(r"[a-f0-9]{64}", receipt): raise ValueError()
                boundary = (_time(timestamp), receipt)
            except (TypeError, ValueError): raise ValueError("Invalid node history cursor") from None
        cutoff = self._state(scope).get("cleared_before")
        effective_cutoff = cutoff
        if restore_sql:
            from run.services.question_history import restore_sql_history
            remote_cutoff = restore_sql_history(self, scope, node_id)
            if remote_cutoff and (not effective_cutoff or _time(remote_cutoff) > _time(effective_cutoff)):
                effective_cutoff = remote_cutoff
        hidden = self._chat_hidden(scope, node_id)
        from run.services.question_history import sql_copy_original
        paths = [path for path in (self.directory / "jobs" / _hash(scope)).glob("*") if path.is_dir()]
        identities = {path.parent.name + "." + path.name: path for path in paths}
        candidates = {_hash(scope) + "." + _hash([scope, _hash(identity)]): identity for identity in identities}
        copies = {}
        for identity, path in identities.items():
            if identity not in candidates and not (path / "sql_copy.json").exists(): continue
            _, job = self._read(identity)
            if job["request"].get("node_id") != node_id: continue
            if effective_cutoff and _time(job["accepted_at"]) <= _time(effective_cutoff): continue
            try: original = sql_copy_original(self, identity, job, candidates.get(identity))
            except QuestionCleared: continue
            if original: copies[identity] = original
        display_hidden = hidden | {_hash(original) for copy, original in copies.items() if _hash(copy) in hidden}
        rows = []
        # ponytail: explicit history scans one scope's archives; use an indexed archive catalogue when history volume warrants it.
        # Immutable requests and atomic results allow reading without holding the classroom/model lock.
        for path in paths:
            identity = path.parent.name + "." + path.name
            _, job = self._read(identity)
            if self.scope(job["request"]) != scope: raise ValueError("History archive scope mismatch")
            if job["request"].get("node_id") != node_id: continue
            receipt = _hash(identity)
            if receipt in display_hidden or identity in copies: continue
            order = (_time(job["accepted_at"]), receipt)
            if effective_cutoff and order[0] <= _time(effective_cutoff): continue
            if boundary and order >= boundary: continue
            try: result = self.result(identity)
            except QuestionCleared: continue
            if result is None: continue
            rows.append({**self.acknowledgement(identity), "query": result["query"], "answer": result["answer"],
                "learningAnalysis": result.get("learning_analysis"), "nodeId": node_id})
            rows.sort(key=lambda row: (_time(row["acceptedAt"]), row["receiptId"]), reverse=True)
            del rows[limit + 1:]
        if self._state(scope).get("cleared_before") != cutoff or self._chat_hidden(scope, node_id) != hidden:
            raise RuntimeError("History changed while reading; retry restoration")
        has_more = len(rows) > limit
        page = rows[:limit]
        cursor = json.dumps([page[-1]["acceptedAt"], page[-1]["receiptId"]], separators=(",", ":")) if has_more else None
        return {"items": list(reversed(page)), "nextCursor": cursor, "_clearedBefore": effective_cutoff}

    @staticmethod
    def _identity(path):
        return path.parent.name + "." + path.stem

    def _finish_checkpoint(self, identity, job):
        gate = self._session_path(job["request"])
        state = self._state(job["request"])
        recent = {entry["identity"]: entry for entry in state.get("recent", [])}
        recent[identity] = {"identity": identity, "accepted_at": job["accepted_at"]}
        entries = sorted(recent.values(), key=lambda entry: (_time(entry["accepted_at"]), entry["identity"]))[-50:]
        _atomic_write_json(str(self._pending_path(identity, "delivery_pending")),
            {"version": 1, "identity": identity, "input_sha256": job["input_sha256"]})
        result = self.result(identity)
        if result.get("classroom_recap") is not None:
            _atomic_write_json(str(self._pending_path(identity, "brief_pending")),
                {"version": 1, "identity": identity, "input_sha256": job["input_sha256"]})
        if job["request"].get("save_analysis", True) and (job["request"].get("defer_analysis", True) or result.get("inline_learning_episode")):
            _atomic_write_json(str(self._pending_path(identity, "analysis_pending")),
                {"version": 1, "identity": identity, "input_sha256": job["input_sha256"]})
        _atomic_write_json(str(gate), {**state, "version": 1, "scope": self.scope(job["request"]), "recent": entries})
        pending = self._pending_path(identity)
        if pending.exists():
            envelope = json.loads(pending.read_text(encoding="utf-8"))
            if envelope != job: raise ValueError("Pending question changed; retained")
            pending.unlink()

    def _check_clear(self, job):
        state = self._state(job["request"])
        from run.services.question_scopes import scope_snapshot
        cutoffs = [state.get("cleared_before"), scope_snapshot(self, self.scope(job["request"])).get("cleared_before")]
        cutoff = max((value for value in cutoffs if value), key=_time, default=None)
        if cutoff and _time(job["accepted_at"]) <= _time(cutoff):
            raise QuestionCleared("Question history was cleared")

    def result(self, identity):
        path, job = self._read(identity)
        self._check_clear(job)
        if (path / "deleted.json").exists():
            deleted = json.loads((path / "deleted.json").read_text(encoding="utf-8"))
            if deleted != {"version": 1, "identity": identity, "input_sha256": job["input_sha256"]}:
                raise ValueError("Invalid question deletion receipt; retained")
            raise QuestionCleared("Question history was cleared")
        if not (path / "result.json").exists(): return None
        envelope = json.loads((path / "result.json").read_text(encoding="utf-8"))
        result = envelope.get("result")
        if envelope.get("version") != 1 or envelope.get("input_sha256") != job["input_sha256"] or not isinstance(result, dict):
            raise ValueError("Invalid question result; retained")
        if not isinstance(result.get("answer"), str) or result.get("query") != job["request"]["query"] or envelope.get("result_sha256") != _hash(result):
            raise ValueError("Question answer checkpoint is damaged; retained")
        return result

    def run(self, identity, answer):
        path, job = self._read(identity)
        # Same classroom questions/clears are serialized across shared-directory workers.
        with self._classroom_lock(job["request"]) as members:
            self._check_clear(job)
            if self.result(identity) is not None: return self._run_locked(identity, answer)
            pending = []
            paths = [entry for member in members for entry in (self.directory / "pending" / _hash(member)).glob("*.json")]
            for entry in paths:
                candidate_id = self._identity(entry)
                try:
                    candidate_path, candidate = self._read(candidate_id)
                    if (candidate_path / "attempt.json").exists(): continue
                    if candidate_id != identity and _time(candidate["accepted_at"]) < _time(job["accepted_at"]):
                        pending.append((_time(candidate["accepted_at"]), candidate_id))
                except Exception as error:
                    print("[knowledge_questions] predecessor retained", candidate_id, type(error).__name__)
            # Accepted earlier questions shape later answers even if a worker restarts or arrives late.
            for _, earlier_id in sorted(pending):
                try: self._run_locked(earlier_id, answer)
                except Exception as error:
                    print("[knowledge_questions] predecessor retained", earlier_id, type(error).__name__)
            return self._run_locked(identity, answer)

    def _run_locked(self, identity, answer):
        path, job = self._read(identity)
        self._check_clear(job)
        result = self.result(identity)
        if result is None:
            try:
                result = answer({**job["request"], "_accepted_at": job["accepted_at"], "_job_id": identity})
            except Exception as error:
                _atomic_write_json(str(path / "attempt.json"), {"version": 1, "input_sha256": job["input_sha256"],
                    "attempted_at": datetime.now(timezone.utc).isoformat(), "error_type": type(error).__name__})
                raise
            if not isinstance(result, dict) or result.get("query") != job["request"]["query"] or not isinstance(result.get("answer"), str):
                raise ValueError("Invalid generated answer; accepted question retained")
            _atomic_write_json(str(path / "result.json"), {"version": 1, "input_sha256": job["input_sha256"],
                "result_sha256": _hash(result), "result": result})
        if self._pending_path(identity).exists(): self._finish_checkpoint(identity, job)
        return result

    def question(self, identity):
        path, job = self._read(identity)
        result = self.result(identity)
        if result is None: return None
        request = job["request"]
        payload = {key: request.get(key) for key in ("user_id", "tree_id", "node_id", "node_title", "source")}
        node_path = request.get("node_path")
        payload.update(session_id=scoped_session_id(request["session_id"], request.get("user_id"),
            request.get("tree_id"), request.get("map_id")), query=result["query"], answer=result["answer"],
            node_path=" > ".join(node_path) if isinstance(node_path, list) else node_path,
            rewritten_query=result.get("rewritten_query"), retrieved_node_ids=result.get("retrieved_node_ids", []),
            retrieval_latency_ms=result.get("retrieval_latency_ms"), accepted_at=job["accepted_at"])
        if request.get("user_id") is not None:
            payload.update(client_request_id=_hash(identity), archive_client_request_id=job["client_request_id"], archive_request=request)
        return payload

    def deliver(self, identity):
        if os.getenv("LEARNING_DB_DISABLE") == "1": return False
        path, job = self._read(identity)
        receipt_lock = path / "delivery.json"
        # SQL outages must not hold the classroom lock before the next model call.
        with _generation_lock(str(receipt_lock)), _archive_lock(receipt_lock):
            self._check_clear(job)
            if (path / "delivery.json").exists():
                receipt = json.loads((path / "delivery.json").read_text(encoding="utf-8"))
                if receipt.get("version") != 1 or receipt.get("identity") != identity or receipt.get("input_sha256") != job["input_sha256"] or receipt.get("result_sha256") != _hash(self.result(identity)) or type(receipt.get("question_id")) is not int or receipt["question_id"] <= 0:
                    raise ValueError("Invalid question delivery receipt; retained")
                if receipt.get("archive_origin_sha256") == _hash([job["client_request_id"], job["request"]]):
                    self._pending_path(identity, "delivery_pending").unlink(missing_ok=True)
                    return True
            payload = self.question(identity)
            if payload is None: return False
            if payload.get("user_id") is None: return False  # Never invent an owner for old/guest questions.
            url = api_base_url() + "/knowledge-tree/questions"
            with requests_session_for_url(url) as session:
                response = session.post(url, json=payload, timeout=(0.2, 2.0))
            if response.status_code == 410:
                if response.headers.get("X-Knowledge-Question-Receipt") != "1":
                    raise ValueError("Unproven question deletion; retained")
                # A durable SQL clear tombstone prevents late delivery resurrection.
                _atomic_write_json(str(path / "deleted.json"), {"version": 1, "identity": identity,
                    "input_sha256": job["input_sha256"]})
                self._pending_path(identity, "delivery_pending").unlink(missing_ok=True)
                return True
            response.raise_for_status()
            row = response.json()
            keys = ("session_id", "user_id", "query", "answer", "tree_id", "node_id", "node_path", "node_title",
                "source", "rewritten_query", "retrieved_node_ids", "retrieval_latency_ms", "client_request_id", "archive_client_request_id", "archive_request")
            if response.headers.get("X-Knowledge-Question-Receipt") != "1" or row.get("request_version") != 1 or any(row.get(key) != payload.get(key) for key in keys) or type(row.get("id")) is not int or row["id"] <= 0:
                raise ValueError("Question history did not acknowledge its scope/body/request")
            if _time(row["created_at"]) != _time(job["accepted_at"]):
                raise ValueError("Question history did not preserve acceptance time")
            self._check_clear(job)
            _atomic_write_json(str(path / "delivery.json"), {"version": 1, "identity": identity,
                "input_sha256": job["input_sha256"], "result_sha256": _hash(self.result(identity)), "question_id": row["id"],
                "archive_origin_sha256": _hash([job["client_request_id"], job["request"]])})
            self._pending_path(identity, "delivery_pending").unlink(missing_ok=True)
            return True

    def try_deliver(self, identity):
        try: return self.deliver(identity)
        except QuestionCleared: return True
        except Exception as error:
            print("[knowledge_questions] retained", identity, type(error).__name__)
            return False

    def brief_status(self, identity):
        path, job = self._read(identity)
        result = self.result(identity)
        if result is None: return "not_ready"
        receipt_path = path / "brief_receipt.json"
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if (receipt.get("version") != 1 or receipt.get("identity") != identity
                    or receipt.get("input_sha256") != job["input_sha256"] or receipt.get("result_sha256") != _hash(result)
                    or receipt.get("status") not in ("saved", "deleted")):
                raise ValueError("Invalid classroom recap receipt; retained")
            if receipt["status"] == "saved" and (not isinstance(receipt.get("card_id"), str) or not receipt["card_id"]):
                raise ValueError("Invalid classroom recap card receipt; retained")
            return receipt["status"]
        if result.get("brief_saved"): return "saved"  # Proven v1 tool result; do not append a second note.
        if result.get("recap_decision") == "rejected": return "rejected"
        return "pending" if result.get("classroom_recap") is not None else "not_requested"

    def deliver_brief(self, identity):
        """Deliver a validated callback recap without creating a QA session or calling a model."""
        path, job = self._read(identity)
        receipt_path = path / "brief_receipt.json"
        # Separate from the classroom generation lock: a SQL outage must not block the next answer.
        with _generation_lock(str(receipt_path)), _archive_lock(receipt_path):
            result = self.result(identity)
            status = self.brief_status(identity)
            if status in ("saved", "deleted", "not_requested", "rejected"):
                self._pending_path(identity, "brief_pending").unlink(missing_ok=True)
                return status in ("saved", "not_requested")
            if result is None or os.getenv("LEARNING_DB_DISABLE") == "1": return False
            from run.services.classroom_agent import AppendArgs, append_daily_brief
            recap = result["classroom_recap"]
            if job["request"].get("answer_mode") != "callback" or type(job["request"].get("user_id")) is not int:
                raise ValueError("Classroom recap requires an owned callback question")
            sources = recap["sources"]
            known = {source["source_id"]: source for source in result.get("memory_sources", [])}
            args = AppendArgs(summary=recap["summary"], source_ids=[source["source_id"] for source in sources])
            if any(known.get(source["source_id"]) != source for source in sources):
                raise ValueError("Classroom recap contains an unproven source")
            receipt = {"version": 1, "identity": identity, "input_sha256": job["input_sha256"],
                "result_sha256": _hash(result)}
            try:
                saved = append_daily_brief(job["request"]["user_id"], identity, job["accepted_at"], args, sources)
                receipt.update(status="saved", card_id=saved["card_id"])
            except Exception as error:
                # A trusted 410 is terminal. Never recreate a user-deleted recap on retry.
                if getattr(getattr(error, "response", None), "status_code", None) != 410: raise
                receipt["status"] = "deleted"
            _atomic_write_json(str(receipt_path), receipt)
            self._pending_path(identity, "brief_pending").unlink(missing_ok=True)
            return receipt["status"] == "saved"

    def try_deliver_brief(self, identity):
        try: return self.deliver_brief(identity)
        except QuestionCleared:
            self._pending_path(identity, "brief_pending").unlink(missing_ok=True)
            return False
        except Exception as error:
            print("[knowledge_questions] recap retained", identity, type(error).__name__)
            return False

    def status(self, session_id, user_id, tree_id, map_id, client_request_id):
        scope = {"session_id": session_id, "user_id": user_id, "tree_id": tree_id, "map_id": map_id}
        identity = _hash(scope) + "." + _hash([scope, client_request_id])
        path, job = self._read(identity)
        self._check_clear(job)
        result = self.result(identity)
        return {**self.acknowledgement(identity), "answerStatus": "saved" if result is not None else "pending",
            "answer": result["answer"] if result is not None else None, "briefStatus": self.brief_status(identity),
            "answerMode": job["request"].get("answer_mode", "fast"),
            "runtime": (result or {}).get("runtime", "rag"), "learningMemory": (result or {}).get("learning_memory"),
            "analysisStatus": self.analysis_status(identity)}

    def analysis_status(self, identity):
        path, job = self._read(identity)
        result = self.result(identity)
        if not job["request"].get("save_analysis", True): return "not_requested"
        receipt_path, checkpoint_path = path / "analysis_receipt.json", path / "analysis.json"
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            expected = {"version": 1, "identity": identity, "input_sha256": job["input_sha256"],
                "analysis_id": "kt_analysis_" + _hash(identity)}
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            if receipt != expected or checkpoint.get("result_sha256") != _hash(result):
                raise ValueError("Learning analysis receipt damaged; retained")
            if checkpoint.get("version") == 2:
                from knowledge_tree.learning_memory import validate_episode, episode_text
                inputs = result.get("analysis_inputs") or {}
                validate_episode(checkpoint["episode"], inputs.get("evidence", []), inputs.get("previous_claim_refs", []))
                if checkpoint.get("episode_sha256") != _hash(checkpoint["episode"]) or checkpoint.get("analysis") != episode_text(checkpoint["episode"]):
                    raise ValueError("Learning analysis content damaged; retained")
            elif checkpoint.get("version") != 1 or not isinstance(checkpoint.get("analysis"), str):
                raise ValueError("Invalid learning analysis checkpoint")
            return "completed"
        if result and result.get("analysis_id") and not job["request"].get("defer_analysis", True): return "completed"
        return "pending"

    def _analysis_metadata(self, job):
        from run.services.question_scopes import scope_snapshot
        request = job["request"]
        linked = scope_snapshot(self, self.scope(request))
        if linked.get("cleared_before") and _time(job["accepted_at"]) <= _time(linked["cleared_before"]):
            raise QuestionCleared("Linked question history was cleared")
        node_path = request.get("node_path")
        metadata = {"userId": request.get("user_id"), "mapId": linked.get("map_id") or request.get("map_id"),
            "treeId": request.get("tree_id"), "nodeId": request.get("node_id"), "nodeTitle": request.get("node_title"),
            "nodePath": " > ".join(node_path) if isinstance(node_path, list) else node_path}
        return {key: value for key, value in metadata.items() if value is not None}

    def analyze(self, identity, generate, save):
        path, job = self._read(identity)
        if not job["request"].get("save_analysis", True): return None
        if not job["request"].get("defer_analysis", True) and not (self.result(identity) or {}).get("inline_learning_episode"): return None
        analysis_path = path / "analysis.json"
        # Optional cloud analysis must not hold the classroom lock or delay the next answer.
        with _generation_lock(str(analysis_path)), _archive_lock(analysis_path):
            result = self.result(identity)
            if result is None: return None
            analysis_id = "kt_analysis_" + _hash(identity)
            receipt_path = path / "analysis_receipt.json"
            expected_receipt = {"version": 1, "identity": identity, "input_sha256": job["input_sha256"], "analysis_id": analysis_id}
            if receipt_path.exists():
                if json.loads(receipt_path.read_text(encoding="utf-8")) != expected_receipt:
                    raise ValueError("Invalid analysis receipt; retained")
                self._pending_path(identity, "analysis_pending").unlink(missing_ok=True)
                return analysis_id

            if analysis_path.exists():
                checkpoint = json.loads(analysis_path.read_text(encoding="utf-8"))
                if checkpoint.get("version") not in (1, 2) or checkpoint.get("result_sha256") != _hash(result) or not isinstance(checkpoint.get("analysis"), str):
                    raise ValueError("Invalid analysis checkpoint; retained")
                if checkpoint.get("version") == 2:
                    from knowledge_tree.learning_memory import validate_episode
                    inputs = result.get("analysis_inputs") or {}
                    validate_episode(checkpoint["episode"], inputs.get("evidence", []), inputs.get("previous_claim_refs", []))
                    if checkpoint.get("episode_sha256") != _hash(checkpoint["episode"]):
                        raise ValueError("Learning episode checkpoint damaged; retained")
                analysis = checkpoint["analysis"]
            else:
                if json.loads((path / "result.json").read_text(encoding="utf-8")).get("origin") == "sql":
                    raise RuntimeError("SQL-only answer lacks original analysis inputs; retained")
                attempt_path = path / "analysis_attempt.json"
                attempt = json.loads(attempt_path.read_text(encoding="utf-8")) if attempt_path.exists() else {}
                if attempt.get("retry_after") and datetime.now(timezone.utc) < _time(attempt["retry_after"]):
                    raise RuntimeError("Background analysis retry is backing off")
                try:
                    generated = generate(result)
                    episode = None
                    if isinstance(generated, dict):
                        from knowledge_tree.learning_memory import validate_episode, episode_text
                        inputs = result.get("analysis_inputs") or {}
                        episode = validate_episode(generated, inputs.get("evidence", []), inputs.get("previous_claim_refs", []))
                        analysis = episode_text(episode)
                    else:
                        analysis = generated
                    if not isinstance(analysis, str) or not analysis.strip() or analysis.startswith(("生成学习分析失败", "LLM 客户端未初始化")):
                        raise RuntimeError("Optional analysis unavailable; retained")
                except Exception as error:
                    count = int(attempt.get("attempts", 0)) + 1
                    _atomic_write_json(str(attempt_path), {"version": 1, "result_sha256": _hash(result),
                        "attempts": count, "error_type": type(error).__name__,
                        "retry_after": (datetime.now(timezone.utc) + timedelta(seconds=min(3600, 30 * 2 ** min(count, 7)))).isoformat()})
                    raise
                checkpoint = {"version": 1, "result_sha256": _hash(result), "analysis": analysis}
                if episode is not None:
                    inputs = result["analysis_inputs"]
                    checkpoint.update(version=2, episode=episode, episode_sha256=_hash(episode),
                        covered_turn_refs=[row["turn_ref"] for row in inputs["evidence"]],
                        tree_revision=inputs.get("tree_revision"), extractor_version="learning-episode-v1")
                _atomic_write_json(str(analysis_path), checkpoint)
                attempt_path.unlink(missing_ok=True)
            gate = self._session_path(job["request"])
            metadata = self._analysis_metadata(job)
            with _generation_lock(str(gate)), _archive_lock(gate):
                self._check_clear(job)
                if checkpoint.get("version") == 2:
                    from run.services.learning_episode_store import index_episode
                    index_episode(self, identity, job, checkpoint)
                    metadata.update(episodeVersion=2, jobIdentity=identity,
                        treeRevision=checkpoint.get("tree_revision") or "unlinked")
                saved = save(query=result["query"], learning_analysis=analysis, doc_id=analysis_id,
                    metadata=metadata)
                if saved != analysis_id: raise ValueError("Analysis index did not acknowledge stable identity")
                _atomic_write_json(str(receipt_path), expected_receipt)
                self._pending_path(identity, "analysis_pending").unlink(missing_ok=True)
                return analysis_id

    def rebuild_analysis_index(self, qa_for_scope, limit=10):
        """Audit committed analysis text; missing vectors never trigger a new model call."""
        paths = sorted((self.directory / "jobs").glob("*/*/analysis.json"))
        if not paths: return 0
        restored = 0
        for offset in range(min(limit, len(paths))):
            checkpoint_path = paths[(self.analysis_cursor + offset) % len(paths)]
            identity = checkpoint_path.parent.parent.name + "." + checkpoint_path.parent.name
            try:
                path, job = self._read(identity)
                request = job["request"]
                if type(request.get("user_id")) is not int or request["user_id"] <= 0:
                    continue
                with _generation_lock(str(checkpoint_path)), _archive_lock(checkpoint_path):
                    result = self.result(identity)
                    checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
                    if result is None or checkpoint.get("version") not in (1, 2) or checkpoint.get("result_sha256") != _hash(result) or not isinstance(checkpoint.get("analysis"), str):
                        raise ValueError("Invalid analysis source; retained")
                    if checkpoint.get("version") == 2:
                        from knowledge_tree.learning_memory import validate_episode
                        inputs = result.get("analysis_inputs") or {}
                        validate_episode(checkpoint["episode"], inputs.get("evidence", []), inputs.get("previous_claim_refs", []))
                        if checkpoint.get("episode_sha256") != _hash(checkpoint["episode"]):
                            raise ValueError("Learning episode checkpoint damaged; retained")
                        from run.services.learning_episode_store import index_episode
                        index_episode(self, identity, job, checkpoint)
                    qa = qa_for_scope(request)
                    analysis_id = "kt_analysis_" + _hash(identity)
                    metadata = self._analysis_metadata(job)
                    if checkpoint.get("version") == 2:
                        metadata.update(episodeVersion=2, jobIdentity=identity,
                            treeRevision=checkpoint.get("tree_revision") or "unlinked")
                    current = qa.learning_search.collection.get(ids=[analysis_id], include=["documents", "metadatas"])
                    if current["ids"] and current["documents"][0] == checkpoint["analysis"] and all(current["metadatas"][0].get(k) == v for k, v in metadata.items()):
                        continue
                    self._check_clear(job)
                    saved = qa.save_learning_analysis(query=result["query"], learning_analysis=checkpoint["analysis"],
                        metadata=metadata, doc_id=analysis_id)
                    if saved != analysis_id: raise ValueError("Analysis rebuild identity mismatch")
                    restored += 1
            except QuestionCleared:
                continue
            except Exception as error:
                print("[knowledge_analysis] rebuild retained", identity, type(error).__name__)
        self.analysis_cursor = (self.analysis_cursor + min(limit, len(paths))) % len(paths)
        return restored

    def local_questions(self, session_id, user_id=None, tree_id=None, map_id=None, limit=10, before=None, include_pending=False):
        from run.services.question_scopes import scope_snapshot
        scope = {"session_id": session_id, "user_id": user_id, "tree_id": tree_id, "map_id": map_id}
        snapshot = scope_snapshot(self, scope)
        rows, cutoffs = [], [snapshot.get("cleared_before")]
        for member in snapshot["scopes"]:
            current, member_cutoff = self._local_questions(**member, limit=limit, before=before, include_pending=include_pending)
            rows.extend(current)
            cutoffs.append(member_cutoff)
        cutoff = max((value for value in cutoffs if value), key=_time, default=None)
        rows = [row for row in rows if not cutoff or _time(row["created_at"]) > _time(cutoff)]
        return sorted(rows, key=lambda row: (_time(row["created_at"]), row.get("client_request_id", "")))[-limit:], cutoff

    def parent_question(self, request, parent_turn_id, *, before):
        """Resolve an explicit client request directly, independent of the recent-history window."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", parent_turn_id or ""): return None
        from run.services.question_scopes import scope_snapshot
        snapshot = scope_snapshot(self, self.scope(request))
        for scope in snapshot["scopes"]:
            identity = _hash(scope) + "." + _hash([scope, parent_turn_id])
            try:
                _, job = self._read(identity)
                if _time(job["accepted_at"]) >= _time(before): continue
                if snapshot.get("cleared_before") and _time(job["accepted_at"]) <= _time(snapshot["cleared_before"]): continue
                row = self._trajectory_question(identity, job, include_pending=True)
                if row is not None: return row
            except (FileNotFoundError, QuestionCleared):
                continue
        return None

    def _trajectory_question(self, identity, job, *, include_pending):
        row = self.question(identity)
        if row is None and include_pending:
            request = job["request"]
            row = {**self.scope(request), "query": request["query"], "answer": None,
                "node_id": request.get("node_id"), "node_path": request.get("node_path"),
                "node_title": request.get("node_title"), "accepted_at": job["accepted_at"]}
        if row is not None:
            row["created_at"] = row.pop("accepted_at")
            row.update(client_request_id=_hash(identity), turn_ref=_hash(identity), job_identity=identity,
                parent_turn_id=job["request"].get("parent_turn_id"), archive_client_request_id=job["client_request_id"])
            scene_path = self.directory / "jobs" / Path(*identity.split("."))
            if (scene_path / "classroom_scene.json").exists():
                from run.services.classroom_context import prepare_scene
                scene = prepare_scene(scene_path, job, {})
                row.update(tree_revision=scene.get("tree_revision"), node_title=scene.get("node_title"),
                    node_path=scene.get("node_path"))
        return row

    def _local_questions(self, session_id, user_id=None, tree_id=None, map_id=None, limit=10, before=None, include_pending=False):
        scope = {"session_id": session_id, "user_id": user_id, "tree_id": tree_id, "map_id": map_id}
        state = self._state(scope)
        rows = []
        identities = {entry["identity"]: entry["accepted_at"] for entry in state.get("recent", [])}
        scope_key = _hash(scope)
        for pending in (self.directory / "pending" / scope_key).glob("*.json"):
            identity = self._identity(pending)
            try:
                _, job = self._read(identity)
                identities[identity] = job["accepted_at"]
            except Exception as error:
                print("[knowledge_questions] retained damaged trace", identity, type(error).__name__)
        ordered = sorted(identities, key=lambda identity: (_time(identities[identity]), identity), reverse=True)
        for identity in ordered:
            accepted_at = identities[identity]
            if before and _time(accepted_at) >= _time(before): continue
            if state.get("cleared_before") and _time(accepted_at) <= _time(state["cleared_before"]): break
            try:
                path, job = self._read(identity)
                if self.scope(job["request"]) != scope: continue
                if before and _time(job["accepted_at"]) >= _time(before): continue
                row = self._trajectory_question(identity, job, include_pending=include_pending)
                if row is not None:
                    rows.append(row)
                    if len(rows) >= limit: break
            except QuestionCleared: continue
            except Exception as error:
                print("[knowledge_questions] retained damaged trace", identity, type(error).__name__)
        rows.sort(key=lambda row: (_time(row["created_at"]), row["client_request_id"]))
        return rows[-limit:], state.get("cleared_before")

    def clear(self, session_id, user_id=None, tree_id=None, map_id=None, clear_history=None):
        scope = {"session_id": session_id, "user_id": user_id, "tree_id": tree_id, "map_id": map_id}
        gate = self._session_path(scope)
        with self._classroom_lock(scope) as members:
            state = self._state(scope)
            cutoff = max([datetime.now(timezone.utc)] + [_time(self._state(member)["last_accepted_at"])
                for member in members if self._state(member).get("last_accepted_at")])
            from run.services.question_scopes import scope_snapshot
            previous_cutoff = scope_snapshot(self, scope).get("cleared_before")
            if previous_cutoff: cutoff = max(cutoff, _time(previous_cutoff))
            _atomic_write_json(str(gate), {**state, "version": 1, "scope": scope,
                "cleared_before": cutoff.isoformat(), "clear_delivered": False})
            if clear_history is not None: clear_history()
        return self.try_clear(scope)

    def try_clear(self, scope):
        from run.services.knowledge_trajectory import clear_session
        from run.services.question_scopes import scope_snapshot
        gate = self._session_path(scope)
        delivery_lock = gate.with_name(gate.stem + "_clear.json")
        try:
            with _generation_lock(str(delivery_lock)), _archive_lock(delivery_lock):
                state = self._state(scope)
                if state.get("clear_delivered"): return True
                cutoff = state.get("cleared_before")
                if not cutoff: return True
                snapshot = scope_snapshot(self, scope, refresh=os.getenv("LEARNING_DB_DISABLE") != "1")
                if snapshot.get("cleared_before") and _time(snapshot["cleared_before"]) > _time(cutoff):
                    cutoff = snapshot["cleared_before"]
                    with _generation_lock(str(gate)), _archive_lock(gate):
                        current = self._state(scope)
                        if _time(current["cleared_before"]) > _time(cutoff): return False
                        _atomic_write_json(str(gate), {**current, "cleared_before": cutoff, "clear_delivered": False})
                for member in snapshot["scopes"]:
                    if not clear_session(**member, cleared_before=cutoff): return False
                with _generation_lock(str(gate)), _archive_lock(gate):
                    current = self._state(scope)
                    if current.get("cleared_before") != cutoff: return False
                    _atomic_write_json(str(gate), {**current, "clear_delivered": True})
                return True
        except Exception as error:
            print("[knowledge_questions] clear retained", gate.stem, type(error).__name__)
            return False

    def replay(self, answer, finish_analysis=None, limit=10):
        if not self.origin_scan_complete:
            # Once per worker startup, enqueue old proven deliveries for bounded, model-free SQL enrichment.
            # This scan runs in the existing background thread, never in a classroom request.
            for receipt_path in (self.directory / "jobs").glob("*/*/delivery.json"):
                identity = receipt_path.parent.parent.name + "." + receipt_path.parent.name
                try:
                    _, job = self._read(identity)
                    if type(job["request"].get("user_id")) is not int or job["request"]["user_id"] <= 0: continue
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    if receipt.get("archive_origin_sha256") == _hash([job["client_request_id"], job["request"]]): continue
                    if receipt.get("version") != 1 or receipt.get("identity") != identity or receipt.get("input_sha256") != job["input_sha256"] or receipt.get("result_sha256") != _hash(self.result(identity)):
                        raise ValueError("Invalid legacy delivery receipt; retained")
                    _atomic_write_json(str(self._pending_path(identity, "delivery_pending")),
                        {"version": 1, "identity": identity, "input_sha256": job["input_sha256"]})
                except QuestionCleared: continue
                except Exception as error:
                    print("[knowledge_questions] origin upgrade retained", identity, type(error).__name__)
            self.origin_scan_complete = True
        # Only durable pending directories are scanned; completed history stays out of the hot path.
        paths = sorted((self.directory / "pending").glob("*/*.json"))
        paths += sorted((self.directory / "delivery_pending").glob("*/*.json"))
        paths += sorted((self.directory / "analysis_pending").glob("*/*.json"))
        paths += sorted((self.directory / "brief_pending").glob("*/*.json"))
        paths = [path for path in paths if not path.name.startswith(".tmp_")]
        if paths:
            start = self.cursor % len(paths)
            window = [paths[(start + offset) % len(paths)] for offset in range(min(limit, len(paths)))]
            self.cursor = (start + len(window)) % len(paths)
            for path in window:
                identity = self._identity(path)
                try:
                    self.run(identity, answer)
                    self.try_deliver(identity)
                    self.try_deliver_brief(identity)
                    if finish_analysis is not None: finish_analysis(identity)
                except QuestionCleared:
                    # User-authorized clear made this pending marker obsolete; keep original evidence.
                    for category in ("pending", "delivery_pending", "analysis_pending", "brief_pending"):
                        self._pending_path(identity, category).unlink(missing_ok=True)
                except Exception as error:
                    print("[knowledge_questions] replay retained", identity, type(error).__name__)
        for path in (self.directory / "sessions").glob("*.json"):
            try:
                state = json.loads(path.read_text(encoding="utf-8"))
                if state.get("cleared_before") and not state.get("clear_delivered"):
                    self.try_clear(state["scope"])
            except Exception as error:
                print("[knowledge_questions] clear replay retained", path.stem, type(error).__name__)

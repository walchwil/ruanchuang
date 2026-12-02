"""Rebuildable SQLite catalogue of immutable, evidence-backed question analysis archives."""
from contextlib import contextmanager
import json
import sqlite3

from knowledge_tree.learning_memory import LearningEpisode, episode_text, memory_terms


@contextmanager
def catalogue(store):
    store.directory.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(store.directory / "learning_episodes.sqlite", timeout=5)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("""CREATE TABLE IF NOT EXISTS episodes (
            identity TEXT PRIMARY KEY, scope TEXT NOT NULL, accepted_at TEXT NOT NULL,
            node_id TEXT, tree_revision TEXT, text TEXT NOT NULL)""")
        connection.execute("CREATE INDEX IF NOT EXISTS episode_scope_time ON episodes(scope, accepted_at)")
        connection.execute("""CREATE TABLE IF NOT EXISTS claim_updates (
            claim_ref TEXT NOT NULL, identity TEXT NOT NULL, scope TEXT NOT NULL, accepted_at TEXT NOT NULL,
            PRIMARY KEY (claim_ref, identity))""")
        yield connection
        connection.commit()
    finally:
        connection.close()


def index_episode(store, identity, job, checkpoint):
    from run.services.knowledge_questions import _hash
    if checkpoint.get("version") != 2: return
    episode = LearningEpisode.model_validate(checkpoint["episode"]).model_dump(mode="json")
    request = job["request"]
    with catalogue(store) as db:
        db.execute("INSERT OR REPLACE INTO episodes VALUES (?, ?, ?, ?, ?, ?)",
            (identity, _hash(store.scope(request)), job["accepted_at"], request.get("node_id"),
                checkpoint.get("tree_revision"), episode_text(episode)))
        db.execute("DELETE FROM claim_updates WHERE identity = ?", (identity,))
        db.executemany("INSERT INTO claim_updates VALUES (?, ?, ?, ?)",
            [(ref, identity, _hash(store.scope(request)), job["accepted_at"])
                for claim in episode["claims"] for ref in claim["supersedes"]])


def retrieve_episodes(store, request, *, before, query, node_id, tree_revision, related_ids=(), semantic_identities=(), limit=6):
    """SQL narrows candidates; original archives/clear state establish validity, never the index."""
    from run.services.knowledge_questions import _hash, _time, QuestionCleared
    from run.services.question_scopes import scope_snapshot
    scopes = scope_snapshot(store, store.scope(request))["scopes"]
    keys = [_hash(scope) for scope in scopes]
    node_ids = list(dict.fromkeys([node_id, *related_ids]))
    wanted = memory_terms(query, limit=12)
    slots = ",".join("?" for _ in keys)
    nodes = ",".join("?" for _ in node_ids)
    lexical = " + ".join("CASE WHEN instr(text, ?) > 0 THEN 1 ELSE 0 END" for _ in wanted) or "0"
    semantic = list(dict.fromkeys(semantic_identities))[:12]
    sem_slots = ",".join("?" for _ in semantic)
    semantic_score = f"CASE WHEN identity IN ({sem_slots}) THEN 10 ELSE 0 END" if semantic else "0"
    with catalogue(store) as db:
        candidates = db.execute(f"""SELECT identity, accepted_at,
            (CASE WHEN node_id IN ({nodes}) THEN 8 ELSE 0 END + {lexical} + {semantic_score}) AS score
            FROM episodes WHERE scope IN ({slots}) AND accepted_at < ?
            ORDER BY score DESC, accepted_at DESC LIMIT 80""", (*node_ids, *wanted, *semantic, *keys, before)).fetchall()
    def verify(identity):
        try:
            path, job = store._read(identity)
            accepted = job["accepted_at"]
            if store.scope(job["request"]) not in scopes or _time(accepted) >= _time(before): return None
            store._check_clear(job)
            result = store.result(identity)
            checkpoint = json.loads((path / "analysis.json").read_text(encoding="utf-8"))
            if (checkpoint.get("version") != 2 or checkpoint.get("result_sha256") != _hash(result)
                    or checkpoint.get("episode_sha256") != _hash(checkpoint.get("episode"))
                    or checkpoint.get("tree_revision") != tree_revision): return None
            # Source turns may have been individually deleted after the analysis was generated.
            evidence = result.get("analysis_inputs", {}).get("evidence", [])
            allowed = {row["turn_ref"] for row in evidence}
            from knowledge_tree.learning_memory import validate_episode
            validate_episode(checkpoint["episode"], evidence, result["analysis_inputs"].get("previous_claim_refs", []))
            if set(checkpoint.get("covered_turn_refs", [])) != allowed: return None
            for row in evidence:
                source_id = row.get("job_identity")
                if source_id:
                    source_path, source_job = store._read(source_id)
                    source_result = store.result(source_id)
                    if (store.scope(source_job["request"]) not in scopes or row["turn_ref"] != _hash(source_id)
                            or _time(source_job["accepted_at"]) > _time(accepted)
                            or source_job["request"]["query"] != row.get("query")): return None
                    if row.get("answer") is not None and (source_result is None or source_result["answer"] != row["answer"]): return None
            receipt = _hash(identity)
            episode = checkpoint["episode"]
            return {"episode_ref": receipt, "accepted_at": accepted, "node_id": job["request"].get("node_id"),
                "covered_turn_refs": checkpoint["covered_turn_refs"],
                "claims": [{**claim, "claim_ref": f"claim:{receipt}:{i}"} for i, claim in enumerate(episode["claims"])],
                "summary": episode["summary"], "focus": episode["focus"],
                "explanation_attempts": episode["explanation_attempts"], "unresolved_items": episode["unresolved_items"]}
        except (QuestionCleared, ValueError, KeyError, OSError, TypeError):
            return None
    valid = []
    for identity, _, _ in candidates:
        row = verify(identity)
        if row is not None: valid.append(row)
        if len(valid) >= limit: break
    # A correction cannot disappear just because the older misconception has a higher retrieval score.
    refs = [claim["claim_ref"] for episode in valid for claim in episode["claims"]]
    if refs:
        with catalogue(store) as db:
            updates = db.execute(f"""SELECT DISTINCT identity FROM claim_updates
                WHERE claim_ref IN ({','.join('?' for _ in refs)}) AND scope IN ({slots}) AND accepted_at < ?
                ORDER BY accepted_at DESC LIMIT 12""", (*refs, *keys, before)).fetchall()
        for (identity,) in updates:
            correction = verify(identity)
            if correction and correction["episode_ref"] not in {row["episode_ref"] for row in valid}:
                valid.insert(0, correction)
    # Later corrections retire old claims even when lexical ranking puts the old episode first.
    retired = {ref for episode in valid for claim in episode["claims"] for ref in claim["supersedes"]}
    for episode in valid:
        episode["claims"] = [claim for claim in episode["claims"] if claim["claim_ref"] not in retired]
        episode["historical_only"] = bool(retired) and not episode["claims"]
    return valid

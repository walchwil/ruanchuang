"""Evidence-backed learning episodes and bounded, framework-independent context selection."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from knowledge_tree.memory_terms import memory_terms

CORRECTION_PATTERN = r"不是这个|你理解错|我说的是|不对|不是.*意思|纠正"


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()


def strict_json_schema(model):
    schema = model.model_json_schema()
    def visit(value):
        if isinstance(value, dict):
            value.pop("default", None)
            if "properties" in value:
                value["required"] = list(value["properties"])
                value["additionalProperties"] = False
            for child in value.values(): visit(child)
        elif isinstance(value, list):
            for child in value: visit(child)
    visit(schema)
    return schema


def turn_ref(row):
    """Prefer the durable receipt; a legacy SQL row still has an explicit stable identity."""
    return str(row.get("turn_ref") or row.get("receipt_id") or row.get("client_request_id")
        or ("sql:" + str(row["id"]) if row.get("id") is not None else
            "legacy:" + digest({k: row.get(k) for k in ("created_at", "node_id", "query", "answer")})))


def event_time(row):
    text = row.get("created_at")
    if not text: return datetime.min.replace(tzinfo=timezone.utc)
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class LearningClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    concept: str = Field(min_length=1, max_length=180)
    claim: str = Field(min_length=1, max_length=600)
    kind: Literal["student_report", "student_performance", "model_inference"]
    status: Literal["supported", "unresolved", "contradicted"]
    evidence_refs: list[str] = Field(min_length=1, max_length=12)
    supersedes: list[str] = Field(max_length=12)


class LearningEpisode(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    summary: str = Field(min_length=1, max_length=1000)
    focus: str = Field(min_length=1, max_length=300)
    claims: list[LearningClaim] = Field(max_length=8)
    explanation_attempts: list[str] = Field(max_length=6)
    unresolved_items: list[str] = Field(max_length=6)


def validate_episode(value, evidence, previous_claim_refs=()):
    episode = LearningEpisode.model_validate(value)
    allowed = {turn_ref(row): row for row in evidence}
    previous = set(previous_claim_refs)
    for claim in episode.claims:
        if not claim.concept.strip() or not claim.claim.strip():
            raise ValueError("Empty learning claim")
        if not set(claim.evidence_refs) <= allowed.keys():
            raise ValueError("Learning claim cites unavailable evidence")
        if not set(claim.supersedes) <= previous:
            raise ValueError("Learning claim revises an unavailable claim")
        if any(not str(allowed[ref].get("query") or "").strip() for ref in claim.evidence_refs):
            raise ValueError("Learning claim has no student evidence")
        if claim.supersedes and evidence and turn_ref(evidence[-1]) not in claim.evidence_refs:
            raise ValueError("A revised learning claim must cite the current student event")
    if not episode.summary.strip() or not episode.focus.strip():
        raise ValueError("Empty learning episode")
    return episode.model_dump(mode="json")


def episode_text(episode):
    lines = ["学习事件：" + episode["summary"], "当前疑点：" + episode["focus"]]
    for claim in episode.get("claims", []):
        lines.append(f"[{claim['kind']}/{claim['status']}] {claim['concept']}：{claim['claim']}")
    if episode.get("unresolved_items"):
        lines.append("尚未解决：" + "；".join(episode["unresolved_items"]))
    if episode.get("explanation_attempts"):
        lines.append("已尝试解释（不代表学生掌握）：" + "；".join(episode["explanation_attempts"]))
    return "\n".join(lines)


def concept_states(episodes):
    """L2 is a revisable concept view over L1 evidence, not an ungrounded global ability label."""
    grouped = {}
    for episode in sorted(episodes, key=lambda row: str(row.get("accepted_at") or ""), reverse=True):
        for claim in episode.get("claims", []):
            concept = claim["concept"]
            row = grouped.setdefault(concept, {"concept": concept, "observations": [], "source_episode_refs": []})
            row["observations"].append({key: claim[key] for key in ("claim_ref", "kind", "status") if key in claim})
            if episode["episode_ref"] not in row["source_episode_refs"]:
                row["source_episode_refs"].append(episode["episode_ref"])
    return list(grouped.values())[:8]


def semantic_blocks(text):
    """Keep paragraphs/formula blocks together instead of scoring individual sentences."""
    return [block.strip() for block in re.split(r"\n\s*\n", str(text)) if block.strip()]


def bounded_excerpt(text, focus, budget):
    text = str(text or "").strip()
    if len(text) <= budget:
        return text, False
    blocks = semantic_blocks(text)
    # A long single paragraph is indivisible: never invent a complete derivation from a cut sentence.
    if len(blocks) < 2:
        return "[原文超过本块预算，未完整载入；需要时检索原文]", True
    wanted = set(memory_terms(focus, limit=32))
    ranked = sorted(enumerate(blocks), key=lambda pair: (
        -len(wanted.intersection(memory_terms(pair[1], limit=64))), pair[0]))
    selected, size = [], 0
    for index, block in ranked:
        if size + len(block) + 24 > budget:
            continue
        selected.append((index, block))
        size += len(block) + 24
    return "\n\n[部分原文未载入]\n\n".join(block for _, block in sorted(selected)), True


def select_trajectory(rows, query, node_id, related_ids=(), parent_turn_id=None, limit=8):
    """Preserve causal parent, recent pronouns and corrections before older relevant detours."""
    unique = {turn_ref(row): row for row in rows if isinstance(row, dict) and row.get("query")}
    rows = sorted(unique.values(), key=lambda row: (event_time(row), turn_ref(row)))
    parent = next((row for row in rows if parent_turn_id in
        (turn_ref(row), row.get("archive_client_request_id"), row.get("request_id"))), None) if parent_turn_id else None
    wanted = set(memory_terms(query, limit=32))
    related = set(related_ids)
    def score(row):
        text = " ".join(str(row.get(k) or "") for k in ("query", "answer", "node_title"))
        return (8 * (row.get("node_id") == node_id) + 3 * (row.get("node_id") in related)
            + len(wanted.intersection(memory_terms(text, limit=64))))
    pinned = ([parent] if parent is not None else []) + rows[-3:]
    corrections = [row for row in rows if re.search(CORRECTION_PATTERN, row["query"])]
    pinned += corrections[-2:]
    selected = {turn_ref(row): row for row in pinned}
    for row in sorted(rows, key=lambda row: (score(row), event_time(row)), reverse=True):
        if len(selected) >= limit: break
        selected.setdefault(turn_ref(row), row)
    return sorted(selected.values(), key=lambda row: (event_time(row), turn_ref(row)))


def learning_packet(rows, episodes, *, query, node_id, related_ids=(), parent_turn_id=None,
                    max_chars=18000):
    selected = select_trajectory(rows, query, node_id, related_ids, parent_turn_id)
    selected_refs = {turn_ref(row) for row in selected}
    # Raw student words remain available even for covered episodes; summaries are fallible hypotheses.
    covered = set().union(*(set(row.get("covered_turn_refs", [])) for row in episodes)) if episodes else set()
    raw = []
    for row in selected:
        ref = turn_ref(row)
        raw.append({"turn_ref": ref, "created_at": row.get("created_at"), "node_id": row.get("node_id"),
            "node_title": row.get("node_title"), "parent_turn_id": row.get("parent_turn_id"),
            "tree_revision": row.get("tree_revision"),
            "query": row["query"], "answer": row.get("answer"), "analysis_covered": ref in covered})
    packet = {"version": 1, "raw_turns": raw, "episodes": episodes, "concept_states": concept_states(episodes),
        "unprocessed_turn_refs": sorted(selected_refs - covered),
        "parent_turn_id": parent_turn_id, "parent_available": parent_turn_id is None or any(
            parent_turn_id in (turn_ref(row), row.get("archive_client_request_id"), row.get("request_id")) for row in selected),
        "omitted_turn_count": max(0, len(rows) - len(selected)), "omitted_episode_count": 0}
    protected_refs = {turn_ref(row) for row in selected if parent_turn_id in
        (turn_ref(row), row.get("archive_client_request_id"), row.get("request_id"))} if parent_turn_id else set()
    # Drop optional old history before touching the causal parent or a user's correction.
    def encoded_size(): return len(json.dumps(packet, ensure_ascii=False))
    while encoded_size() > max_chars and packet["episodes"]:
        packet["episodes"] = packet["episodes"][:-1]
        packet["omitted_episode_count"] += 1
        packet["concept_states"] = concept_states(packet["episodes"])
    for item in raw:
        if encoded_size() <= max_chars: break
        if item["turn_ref"] in protected_refs or re.search(CORRECTION_PATTERN, item["query"]): continue
        if item.get("answer"):
            item["answer"], item["answer_excerpted"] = bounded_excerpt(item["answer"], query, 2000)
    while encoded_size() > max_chars and len(raw) > 1:
        removable = next((item for item in raw[:-1] if item["turn_ref"] not in protected_refs and
            not re.search(CORRECTION_PATTERN, item["query"])), None)
        if removable is None: break
        raw.remove(removable)
        packet["omitted_turn_count"] += 1
    covered = set().union(*(set(row.get("covered_turn_refs", [])) for row in packet["episodes"])) if packet["episodes"] else set()
    for item in raw: item["analysis_covered"] = item["turn_ref"] in covered
    packet["unprocessed_turn_refs"] = [item["turn_ref"] for item in raw if not item["analysis_covered"]]
    packet["budget_exceeded"] = encoded_size() > max_chars
    return packet

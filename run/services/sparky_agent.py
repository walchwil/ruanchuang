"""Bounded, checkpointed LangGraph for idea discovery; the public response stays two strings."""
from __future__ import annotations
from skill.responses_api import response_request, response_text

from dataclasses import dataclass
import json
import os
import re
from pathlib import Path
import time
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.checkpoint.sqlite import SqliteSaver

from run.services.sparky_prompts import WORKER, CRITIC, PLAN, CACHE_ROUTE
from run.services.sparky_protocol import (Association, WorkerReply, Assessment, CriticReply, SearchPlan,
    compact_screenshots, screenshot_signature, pipeline_revision, CacheRouteReply)
from run.services.sparky_search import HybridSearch, digest, split_text, terms
from run.services.elite_ideas_persistence import _atomic_write_json


@dataclass(frozen=True)
class Budgets:
    rounds: int = 3
    tools: int = 3
    model_calls: int = 8
    seconds: float = 150
    context_chars: int = 42000

    @classmethod
    def from_env(cls):
        values = cls(rounds=int(os.getenv("SPARKY_MAX_ROUNDS", "3")),
            tools=int(os.getenv("SPARKY_MAX_TOOL_CALLS", "3")),
            model_calls=int(os.getenv("SPARKY_MAX_MODEL_CALLS", "8")),
            seconds=float(os.getenv("SPARKY_MAX_SECONDS", "150")),
            context_chars=int(os.getenv("SPARKY_CONTEXT_CHARS", "42000")))
        if not (1 <= values.rounds <= 6 and 0 <= values.tools <= 8 and 2 <= values.model_calls <= 16
                and 5 <= values.seconds <= 160 and 8000 <= values.context_chars <= 100000):
            raise ValueError("Invalid Sparky budgets")
        return values


class AgentState(TypedDict, total=False):
    date_a: str
    date_b: str
    screenshots: list[dict]
    sources: dict
    context: dict
    candidates: list[dict]
    assessments: list[dict]
    accepted: list[dict]
    rejected: list[dict]
    rounds: int
    tools: int
    model_calls: int
    searches: list[str]
    reads: list[str]
    trace: list[dict]
    unavailable: list[str]
    plan: dict
    stop_reason: str
    result: dict
    no_progress: int
    retrieval_empty: bool
    cache_ids: list[str]
    cache_options: list[dict]
    pipeline_revision: str


class SparkyModelError(RuntimeError):
    """A provider/schema failure is not a weak association or request identity conflict."""


def excerpt(text, focus, budget):
    if len(text) <= budget: return text, False
    chunks = list(split_text(text, size=max(500, min(2000, budget // 2)), overlap=180))
    wanted = set(terms(focus))
    ranked = sorted(chunks, key=lambda c: (-len(wanted.intersection(terms(c[2]))), c[0]))
    chosen, used = [], 0
    for row in ranked:
        if used + len(row[2]) > budget: continue
        chosen.append(row)
        used += len(row[2])
    return "\n[…中间部分未载入…]\n".join(row[2] for row in sorted(chosen)), True


def packet(screenshots, sources, budget, focus=""):
    external_budget, brief_budget, elite_budget = int(budget * .3), int(budget * .5), int(budget * .2)
    external = []
    visible_images = screenshots[:min(30, max(1, external_budget // 450))]
    per_image = max(200, external_budget // max(1, len(visible_images)) - 120)
    for row in visible_images:
        text, clipped = excerpt(json.dumps(row["content"], ensure_ascii=False), focus, per_image)
        external.append({"source_id": row["source_id"], "text": text, "excerpted": clipped})
    classroom = []
    focus = focus or " ".join(str(row["content"].get("summary") or "") for row in screenshots)
    wanted = set(terms(focus))
    for kind, allowance in (("brief", brief_budget), ("elite", elite_budget)):
        rows = [row for row in sources if row["kind"] == kind]
        rows = sorted(rows, key=lambda row: -len(wanted.intersection(terms(row["title"] + " " + row["text"]))))
        rows = rows[:max(1, allowance // 650)]
        per_source = max(300, allowance // max(1, len(rows)) - 300)
        for row in rows:
            text, clipped = excerpt(row["text"], focus, per_source)
            classroom.append({key: row[key] for key in ("source_id", "kind", "target_date", "revision")}
                | {"title": row["title"][:180]}
                | {"text": text, "excerpted": clipped or row.get("excerpted", False)})
    result = {"extracurricular_screenshots": external, "classroom_sources": classroom,
        "primary_material": "每日简报", "auxiliary_material": "Elite Ideas"}
    while len(json.dumps(result, ensure_ascii=False)) > budget and (len(classroom) > 1 or len(external) > 1):
        if len(classroom) > 1: classroom.pop()
        else: external.pop()
    result["omitted_materials"] = max(0, len(sources) - len(classroom))
    result["omitted_screenshots"] = max(0, len(screenshots) - len(external))
    return result


def pleasant_length(text, limit):
    """Last-resort display bound, favouring complete sentences. No extra rewriting/critic round."""
    text = text.strip()
    if len(text) <= limit: return text
    cut = text[:limit - 1]
    ends = list(re.finditer(r"[。！？.!?](?:\s|$)|[。！？]", cut))
    if ends:
        return cut[:ends[-1].end()].rstrip()
    line = cut.rfind("\n")
    if line >= limit // 2: return cut[:line].rstrip()
    return cut.rstrip() + "…"


def render_associations(rows, sources, preferred_date):
    """Only approved text reaches the legacy two-string card. Merge sections, not long articles."""
    sections = {"课外信息要点": [], "课内简报要点": [], "关联点列表": [], "建议的复习/练习路径": []}
    for row in rows:
        text = row["key_concepts"]
        blocks = list(re.finditer(r"(?:^|\n)##\s*([^\n]+)\n([\s\S]*?)(?=\n##\s*|\Z)", text))
        if not blocks:
            sections["关联点列表"].append(text)
            continue
        for match in blocks:
            title, body = match[1].strip(), match[2].strip()
            destination = next((name for name in sections if name in title), "关联点列表")
            if body: sections[destination].append(body)
    limits = {"课外信息要点": 100, "课内简报要点": 120, "关联点列表": 400, "建议的复习/练习路径": 100}
    body = "\n\n".join("## " + title + "\n" + pleasant_length("\n".join(dict.fromkeys(parts)), limits[title])
        for title, parts in sections.items() if parts)
    identities = list(dict.fromkeys(identity for row in rows for identity in row["classroom_source_ids"]))
    expanded = [sources[identity] for identity in identities if sources[identity]["target_date"] != preferred_date]
    if expanded:
        captions = "；".join(f"{s['target_date'] or '日期未记录'} · {pleasant_length(s['title'], 30)}" for s in expanded)
        body += "\n\n## 课内参考\n" + pleasant_length(captions, 100)
    insight = pleasant_length("\n".join(row["posterior_insight"] for row in rows), 160)
    return insight, body


class SparkyAgent:
    def __init__(self, provider, runtime_dir, *, model_call=None, mock=False, budgets=None, search_factory=HybridSearch, deadline=None, cache=None):
        self.provider, self.runtime_dir = provider, Path(runtime_dir)
        self.model_call, self.mock = model_call, mock
        self.budgets, self.search_factory = budgets or Budgets.from_env(), search_factory
        self.search_index = None
        self.cache = cache
        self.deadline = deadline if deadline is not None else time.monotonic() + self.budgets.seconds
        self.provider.deadline = self.deadline
        if cache is not None: cache.deadline = self.deadline

    def _cache_result(self, state, *, preferred_date=None, queries=()):
        if self.cache is None: return None
        began = time.perf_counter()
        try:
            found = self.cache.lookup(images=state["screenshots"], day=state["date_a"],
                preferred_date=preferred_date, queries=queries, refresh=preferred_date is None)
        except ValueError: raise
        except Exception as error:
            state["trace"].append({"node": "cache", "status": "unavailable", "error": type(error).__name__})
            return None  # Optional cache outages fall back to normal discovery, not a false absence.
        event = {"node": "cache", "status": "hit" if found["items"] else "miss",
            "stale_count": found.get("stale_count", 0), "latency_ms": round((time.perf_counter() - began) * 1000, 2),
            "cache_ids": [row["cache_id"] for row in found["items"]]}
        state["trace"].append(event)
        if not found["items"]: return None
        return self._reuse_entries(state, found["items"])

    def _reuse_entries(self, state, entries):
        sources = state["sources"].copy()
        for entry in entries:
            sources.update({row["source_id"]: row for row in entry["sources"]})
        return {"accepted": [row["association"] for row in entries], "sources": sources,
            "assessments": [row["assessment"] for row in entries], "trace": state["trace"],
            "cache_ids": [row["cache_id"] for row in entries], "stop_reason": "cache_hit"}

    def cache_probe(self, state):
        selected = self._cache_result(state, preferred_date=state["date_b"])
        if selected: return selected
        options = []
        if self.cache is not None:
            try: options = self.cache.lookup(images=state["screenshots"], day=state["date_a"])["items"]
            except ValueError: raise
            except Exception: pass
        return {"trace": state["trace"], "cache_options": options}

    def after_cache(self, state):
        route_allowed = state.get("cache_options") and self.budgets.tools > 0 and self.budgets.model_calls - state["model_calls"] >= 3
        return "finish" if state.get("accepted") else "route_cached" if route_allowed else "worker"

    def route_cached(self, state):
        payload = {"preferred_classroom_date": state["date_b"],
            "selected_materials": [{"source_id": row["source_id"], "kind": row["kind"],
                "title": row["title"], "text": row["text"][:450]} for row in state["context"]["classroom_sources"][:8]],
            "screenshots": [{"source_id": row["source_id"], "text": row["text"][:650]}
                for row in state["context"]["extracurricular_screenshots"][:6]],
            "cached_links": [{"id": row["cache_id"], **{key: row["association"][key] for key in
                ("shared_idea", "mapping", "learning_value")}, "classroom_sources": row["sources"]}
                for row in state["cache_options"]]}
        raw = self._call("cache_route", CACHE_ROUTE, payload, state)
        try: route = CacheRouteReply.model_validate(raw)
        except ValueError as error: raise SparkyModelError("Cache router returned an invalid selection") from error
        available = {row["cache_id"] for row in state["cache_options"]}
        if not set(route.cache_ids) <= available: raise SparkyModelError("Cache router invented a cache identity")
        return {"plan": {"action": "reuse_cached" if route.action == "reuse_cached" else "selected",
            "source_ids": route.cache_ids, "queries": [], "focus": "", "reason": route.reason},
            "model_calls": state["model_calls"], "trace": state["trace"]}

    def after_route(self, state): return "retrieve" if state["plan"]["action"] == "reuse_cached" else "worker"

    def _exhausted(self, state):
        return time.monotonic() >= self.deadline or state["model_calls"] >= self.budgets.model_calls

    def _call(self, stage, prompt, payload, state):
        if self._exhausted(state): raise TimeoutError("Sparky model budget exhausted")
        began = time.perf_counter()
        ordinal = state["model_calls"]
        state["model_calls"] += 1
        receipt = self.runtime_dir / f"call_{ordinal + 1}_{stage}.json"
        input_hash = digest([stage, prompt, payload])
        prior = json.loads(receipt.read_text(encoding="utf-8")) if receipt.exists() else {}
        if prior and prior["input_hash"] != input_hash:
            raise SparkyModelError("Model call input changed during checkpoint recovery")
        if "reply" in prior:
            state["trace"].append({**prior["trace"], "replayed": True})
            return prior["reply"]
        attempts = prior.get("attempts", 0)
        if attempts >= 2: raise SparkyModelError("Model call retry budget exhausted")
        _atomic_write_json(str(receipt), {"input_hash": input_hash, "attempts": attempts + 1})
        usage = None
        if self.model_call:
            reply = self.model_call(stage, prompt, payload)
        elif self.mock:
            reply = self._mock(stage, payload)
        else:
            from skill.text_models import create_text_client, text_model
            remaining = max(1, self.deadline - time.monotonic())
            client = create_text_client(timeout=min(40, remaining))
            try:
                response = client.responses.create(model=text_model(),
                    **response_request([{"role": "system", "content": prompt},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]),
                    text={'format': {'type': 'json_object'}}, temperature=.3 if stage == "worker" else .1,
                    max_output_tokens={"worker": 2500, "critic": 900, "plan": 600, "cache_route": 250}[stage], store=False)
                reply = json.loads(response_text(response))
                if response.usage: usage = response.usage.model_dump()
            finally: client.close()
        event = {"node": stage, "model_call": ordinal + 1,
            "latency_ms": round((time.perf_counter() - began) * 1000, 2),
            "input_chars": len(json.dumps(payload, ensure_ascii=False)), "usage": usage}
        _atomic_write_json(str(receipt), {"input_hash": input_hash, "attempts": attempts + 1,
            "reply": reply, "trace": event})
        state["trace"].append(event)
        return reply

    def _mock(self, stage, payload):
        if stage == "worker":
            sources = payload["classroom_sources"]
            if not sources: return {"associations": []}
            primary = next((row for row in sources if row["kind"] == "brief"), sources[0])
            return {"associations": [{"candidate_id": "mock-association",
                "screenshot_ids": [payload["extracurricular_screenshots"][0]["source_id"]],
                "classroom_source_ids": [primary["source_id"]], "shared_idea": "Mock 思想关联",
                "mapping": "Mock：用于联调，不代表真实模型评判", "learning_value": "Mock 学习启发",
                "boundary": "仅联调", "posterior_insight": "Mock: 已完成课堂与课外思想关联联调。",
                "key_concepts": "Mock: 课外信息要点 → 课内简报要点 → 思想关联 → 复习/练习路径。"}]}
        if stage == "critic":
            return {"assessments": [{"candidate_id": row["candidate_id"], "naturalness": 95,
                "transfer_value": 95, "reasonableness": 95, "information_sufficient": True,
                "reason": "Mock评判", "missing_information": "", "search_queries": [], "read_source_ids": []}
                for row in payload["candidates"]]}
        return {"action": "stop", "queries": [], "source_ids": [], "focus": "", "reason": "Mock停止"}

    def worker(self, state):
        if self._exhausted(state) or state["rounds"] >= self.budgets.rounds or state["model_calls"] + 2 > self.budgets.model_calls:
            return {"stop_reason": "budget_exhausted", "candidates": []}
        state["rounds"] += 1
        if not state["context"]["classroom_sources"]:
            return {"candidates": [], "rounds": state["rounds"]}
        payload = {**state["context"], "date_a": state["date_a"], "date_b": state["date_b"],
            "rejected_candidates": state["rejected"][-6:]}
        raw = self._call("worker", WORKER, payload, state)
        try: reply = WorkerReply.model_validate(raw)
        except ValueError as error: raise SparkyModelError("Worker returned an invalid result") from error
        candidates = [row.model_dump() for row in reply.associations]
        allowed = {row["source_id"] for row in payload["classroom_sources"]}
        anchors = {row["source_id"] for row in payload["extracurricular_screenshots"]}
        ids = [row["candidate_id"] for row in candidates]
        if len(ids) != len(set(ids)): raise SparkyModelError("Duplicate association IDs")
        for row in candidates:
            if not set(row["classroom_source_ids"]) <= allowed or not set(row["screenshot_ids"]) <= anchors:
                raise SparkyModelError("Worker referenced unknown materials")
        return {"candidates": candidates, "rounds": state["rounds"],
            "model_calls": state["model_calls"], "trace": state["trace"]}

    def critic(self, state):
        if not state["candidates"]: return {"assessments": []}
        if self._exhausted(state): return {"stop_reason": "budget_exhausted", "assessments": []}
        # Critic judges the actual text too, but headings/duplicated auxiliary fields need no second narration.
        payload = {**state["context"], "candidates": [{key: row[key] for key in
            ("candidate_id", "screenshot_ids", "classroom_source_ids", "shared_idea", "mapping", "learning_value", "boundary", "key_concepts")}
            for row in state["candidates"]]}
        raw = self._call("critic", CRITIC, payload, state)
        try: reply = CriticReply.model_validate(raw)
        except ValueError as error: raise SparkyModelError("Critic returned an invalid result") from error
        checked = {row.candidate_id: row for row in reply.assessments}
        expected = {row["candidate_id"] for row in state["candidates"]}
        if len(checked) != len(reply.assessments) or set(checked) != expected:
            raise SparkyModelError("Critic omitted or invented candidates")
        accepted, rejected, assessments = state["accepted"].copy(), state["rejected"].copy(), []
        for candidate in state["candidates"]:
            judgment = checked[candidate["candidate_id"]]
            assessments.append({**judgment.model_dump(), "weighted_score": judgment.total, "passed": judgment.passed})
            if judgment.passed:
                accepted.append({**candidate, "weighted_score": judgment.total})
            else:
                rejected.append({"shared_idea": candidate["shared_idea"], "mapping": candidate["mapping"],
                    "reason": judgment.reason, "missing_information": judgment.missing_information,
                    "information_sufficient": judgment.information_sufficient,
                    "classroom_source_ids": candidate["classroom_source_ids"]})
        state["trace"].append({"node": "assessment", "round": state["rounds"], "items": assessments})
        return {"accepted": accepted, "rejected": rejected, "assessments": assessments,
            "model_calls": state["model_calls"], "trace": state["trace"]}

    def after_critic(self, state):
        if state["accepted"] or state.get("stop_reason"): return "finish"
        if self._exhausted(state) or state["rounds"] >= self.budgets.rounds or state["tools"] >= self.budgets.tools:
            return "finish"
        return "plan"

    def plan(self, state):
        if self._exhausted(state): return {"stop_reason": "budget_exhausted"}
        if not state["context"]["classroom_sources"]:
            try:
                if not self.provider.all(): return {"stop_reason": "empty_library"}
            except ValueError: raise
            except Exception:
                return {"stop_reason": "search_unavailable", "unavailable": state["unavailable"] + ["classroom_search"]}
        payload = {"date_a": state["date_a"], "date_b": state["date_b"],
            "screenshots": state["context"]["extracurricular_screenshots"],
            "materials": [{key: row[key] for key in ("source_id", "kind", "title", "target_date")}
                for row in state["context"]["classroom_sources"]],
            "assessments": state["assessments"], "rejected": state["rejected"][-6:],
            "past_queries": state["searches"], "past_reads": state["reads"],
            "remaining_tools": self.budgets.tools - state["tools"]}
        payload["known_cached_links"] = [{"id": row["cache_id"], "shared_idea": row["association"]["shared_idea"]}
            for row in state.get("cache_options", [])]
        payload["last_search_result"] = next((event for event in reversed(state["trace"])
            if event.get("node") == "retrieve"), None)
        raw = self._call("plan", PLAN, payload, state)
        try: decision = SearchPlan.model_validate(raw).model_dump()
        except ValueError as error: raise SparkyModelError("Search planner returned an invalid action") from error
        if decision["action"] == "stop": return {"plan": decision, "stop_reason": "model_stop",
            "model_calls": state["model_calls"], "trace": state["trace"]}
        return {"plan": decision, "model_calls": state["model_calls"], "trace": state["trace"]}

    def after_plan(self, state): return "finish" if state.get("stop_reason") else "retrieve"

    def retrieve(self, state):
        if self._exhausted(state) or state["tools"] >= self.budgets.tools:
            return {"stop_reason": "budget_exhausted"}
        began = time.perf_counter()
        decision = state["plan"]
        state["tools"] += 1
        sources, reads, searches = state["sources"].copy(), state["reads"].copy(), state["searches"].copy()
        new_context = []
        unavailable = state["unavailable"].copy()
        event = {"node": "retrieve", "action": decision["action"]}
        try:
            if decision["action"] == "reuse_cached":
                entries = {row["cache_id"]: row for row in state["cache_options"]}
                if not set(decision["source_ids"]) <= set(entries): raise SparkyModelError("Unknown cached result identity")
                # Revalidate after model routing; a concurrent edit/delete must never reuse an old approval.
                fresh = self.cache.lookup(images=state["screenshots"], day=state["date_a"], refresh=True)
                entries = {row["cache_id"]: row for row in fresh["items"]}
                if not set(decision["source_ids"]) <= set(entries):
                    return {"tools": state["tools"], "retrieval_empty": True, "cache_options": [],
                        "trace": state["trace"] + [{"node": "retrieve", "action": "reuse_cached", "result_count": 0,
                            "status": "cache_changed"}], "no_progress": state.get("no_progress", 0) + 1}
                chosen = [entries[key] for key in dict.fromkeys(decision["source_ids"])]
                state["trace"].append({"node": "retrieve", "action": "reuse_cached", "result_count": len(chosen),
                    "cache_ids": list(dict.fromkeys(decision["source_ids"]))})
                return {**self._reuse_entries(state, chosen), "tools": state["tools"]}
            elif decision["action"] in {"search", "search_cached"}:
                cached = self._cache_result(state, queries=decision["queries"])
                if cached: return {**cached, "tools": state["tools"]}
                if decision["action"] == "search_cached":
                    signature = "cache:" + "|".join(sorted(q.lower().strip() for q in decision["queries"]))
                    if signature in state["searches"]: return {"stop_reason": "repeated_query", "tools": state["tools"], "trace": state["trace"]}
                    event.update(result_count=0, latency_ms=round((time.perf_counter() - began) * 1000, 2))
                    return {"tools": state["tools"], "trace": state["trace"] + [event], "retrieval_empty": True,
                        "searches": state["searches"] + [signature], "no_progress": state.get("no_progress", 0) + 1}
                fresh = [q for q in decision["queries"] if " ".join(q.lower().split()) not in searches]
                if not fresh: return {"stop_reason": "repeated_query", "tools": state["tools"]}
                searches.extend(" ".join(q.lower().split()) for q in fresh)
                if self.search_index is None:
                    corpus = self.provider.all()
                    self.search_index = self.search_factory(corpus, self.provider.owner,
                        self.provider.root / "data/sparky_search", deadline=self.deadline)
                # A weak proposed association does not invalidate every other idea in that source.
                result = self.search_index.search(fresh, limit=6)
                event.update({key: value for key, value in result.items() if key != "items"})
                unavailable.extend(result.get("unavailable", []))
                for row in result["items"]:
                    full = self.search_index.sources[row["source_id"]]
                    sources[row["source_id"]] = full
                    new_context.append(row)
            else:
                for identity in decision["source_ids"]:
                    # One detail expansion per source prevents variations of the same missing-information loop.
                    if identity in reads: continue
                    if identity in sources:
                        row = self.provider.read_details(sources[identity], decision["focus"])
                        sources[identity] = row
                        new_context.append(row)
                    else:
                        screenshot = next((row for row in state["screenshots"] if row["source_id"] == identity), None)
                        if screenshot is None: raise ValueError("Read requested unknown source")
                        raw, clipped = excerpt(json.dumps(screenshot["content"], ensure_ascii=False), decision["focus"], 10000)
                        state["context"]["extracurricular_screenshots"] = [
                            {"source_id": identity, "text": raw, "excerpted": clipped} if row["source_id"] == identity else row
                            for row in state["context"]["extracurricular_screenshots"]]
                        new_context = list(sources.values())
                    reads.append(identity)
        except (ValueError, SparkyModelError):
            raise  # account/protocol/ID errors must never become an innocent empty search.
        except Exception as error:
            unavailable.append("classroom_search" if decision["action"] == "search" else "source_read")
            event["error"] = type(error).__name__
        event.update(latency_ms=round((time.perf_counter() - began) * 1000, 2), result_count=len(new_context))
        trace = state["trace"] + [event]
        update = {"sources": sources, "reads": reads, "searches": searches, "tools": state["tools"],
            "trace": trace, "unavailable": list(dict.fromkeys(unavailable))}
        if not new_context:
            failures = state.get("no_progress", 0) + 1
            if decision["action"] == "read" or failures >= 2:
                return {**update, "stop_reason": "search_unavailable" if event.get("error") else "no_new_material",
                    "no_progress": failures, "retrieval_empty": True}
            # A failed query can be reformulated using tool feedback, without rerunning the old Worker.
            return {**update, "no_progress": failures, "retrieval_empty": True}
        if decision["action"] == "read":
            expanded = {row["source_id"]: row for row in state["context"]["classroom_sources"]}
            expanded.update({row["source_id"]: row for row in new_context})
            new_context = list(expanded.values())
        prior_signature = digest(state["context"]["classroom_sources"])
        context = packet(state["screenshots"], new_context, self.budgets.context_chars, decision["focus"])
        if decision["action"] == "read":
            context["extracurricular_screenshots"] = state["context"]["extracurricular_screenshots"]
        if digest(context["classroom_sources"]) == prior_signature and decision["action"] == "search":
            return {**update, "stop_reason": "no_new_material"}
        return {**update, "context": context, "no_progress": 0, "retrieval_empty": False}

    def after_retrieve(self, state):
        if state.get("stop_reason") or self._exhausted(state): return "finish"
        if state.get("retrieval_empty") and state["tools"] >= self.budgets.tools: return "finish"
        return "plan" if state.get("retrieval_empty") else "worker"

    def finish(self, state):
        stop = state.get("stop_reason") or ("accepted" if state["accepted"] else
            "budget_exhausted" if self._exhausted(state) or state["rounds"] >= self.budgets.rounds
            or state["tools"] >= self.budgets.tools else "completed")
        rows = sorted(state["accepted"], key=lambda row: -row["weighted_score"])[:2]
        selected_ids = list(dict.fromkeys(identity for row in rows for identity in row["classroom_source_ids"]))
        actual = [{key: state["sources"][identity][key] for key in ("source_id", "kind", "target_date", "title", "revision")}
            | ({"detail_revision": state["sources"][identity]["detail_revision"]} if state["sources"][identity].get("detail_revision") else {})
            for identity in selected_ids]
        dates = sorted({row["target_date"] for row in actual if row["target_date"]})
        if rows:
            insight, body = render_associations(rows, state["sources"], state["date_b"])
        else:
            insight = "这批材料里暂未发现足够自然、有启发的思想关联。"
            if state["unavailable"]:
                insight = "这次关联发现尚未完成，部分学习材料暂时无法读取。"
            body = (f"课外截图日期：{state['date_a']}\n优先参考的课内日期：{state['date_b']}\n\n"
                "本次没有把较弱的相似性扩写成关联。可以保留这些课外线索，后续结合新的课堂知识再次发现。")
            if state["searches"]: body += "\n\n已尝试查找其他日期的课堂简报和思想；这不表示所有历史材料都没有关联。"
            if stop == "budget_exhausted": body += "\n本次已达到处理预算，仍有内容尚未确定。"
            if state["unavailable"]: body += "\n部分读取或检索未完成，本次结果不代表没有关联。"
        result = {"version": 2, "engine": "langgraph", "discovery_status": "found" if rows else "undetermined"
                if state["unavailable"] or stop == "budget_exhausted" else "not_found_in_scope",
            "stop_reason": stop, "requested_dates": {"external": state["date_a"], "classroom": state["date_b"]},
            "execution_status": "budget_limited" if stop == "budget_exhausted" else "degraded" if state["unavailable"] else "completed",
            "actual_sources": actual, "actual_dates": dates, "associations": rows,
            "assessments": state["assessments"], "trace": state["trace"],
            "model_calls": state["model_calls"], "rounds": state["rounds"], "tool_calls": state["tools"],
            "queries": state["searches"], "unavailable": state["unavailable"],
            "score_weights": {"naturalness": .4, "transfer_value": .4, "reasonableness": .2},
            "pass_rule": "weighted_score > 90 and information_sufficient",
            "mock": self.mock, "posterior_insight": insight, "key_concepts": body}
        fingerprint, anchors = screenshot_signature(state["screenshots"])
        result.update(screenshot_fingerprint=fingerprint, screenshot_anchors=anchors,
            pipeline_revision=state["pipeline_revision"], cache_ids=state.get("cache_ids", []))
        return {"result": result, "stop_reason": stop}

    def run(self, *, date_a, date_b, screenshots, sources):
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        graph = StateGraph(AgentState)
        for name in ("cache_probe", "route_cached", "worker", "critic", "plan", "retrieve", "finish"):
            graph.add_node(name, getattr(self, name))
        graph.add_edge(START, "cache_probe")
        graph.add_conditional_edges("cache_probe", self.after_cache)
        graph.add_conditional_edges("route_cached", self.after_route)
        graph.add_edge("worker", "critic")
        graph.add_conditional_edges("critic", self.after_critic)
        graph.add_conditional_edges("plan", self.after_plan)
        graph.add_conditional_edges("retrieve", self.after_retrieve)
        graph.add_edge("finish", END)
        config = {"configurable": {"thread_id": "sparky"},
            "recursion_limit": self.budgets.rounds * 2 + self.budgets.tools * 2 + 8}
        with SqliteSaver.from_conn_string(str(self.runtime_dir / "graph.sqlite")) as checkpointer:
            app = graph.compile(checkpointer=checkpointer)
            previous = app.get_state(config)
            if previous.values:
                if previous.values["date_a"] != date_a or previous.values["date_b"] != date_b:
                    raise ValueError("Sparky graph request identity differs")
                if previous.values.get("result") and not previous.next: return previous.values["result"]
                if previous.values.get("pipeline_revision") != pipeline_revision():
                    raise SparkyModelError("Incomplete graph uses an older pipeline; start a new request identity")
                initial = None
            else:
                images = compact_screenshots(screenshots)
                initial = {"date_a": date_a, "date_b": date_b, "screenshots": images,
                    "sources": {row["source_id"]: row for row in sources},
                    "context": packet(images, sources, self.budgets.context_chars), "candidates": [],
                    "assessments": [], "accepted": [], "rejected": [], "rounds": 0, "tools": 0,
                    "model_calls": 0, "searches": [], "reads": [], "trace": [],
                    "unavailable": self.provider.unavailable.copy(), "stop_reason": ""}
                initial.update(no_progress=0, retrieval_empty=False, cache_ids=[], cache_options=[], pipeline_revision=pipeline_revision())
            final = app.invoke(initial, config=config)
            return final["result"]

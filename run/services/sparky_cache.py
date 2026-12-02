"""Cache tools only reuse the same OCR set and SQL-validated classroom revisions."""
import time

from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.sparky_protocol import CacheEntry, screenshot_signature, pipeline_revision, Association, Assessment
from run.services.sparky_search import terms


class SparkyCache:
    def __init__(self, owner, *, session_factory=requests_session_for_url, deadline=None):
        self.owner, self.session_factory, self.deadline = owner, session_factory, deadline
        self.revision = pipeline_revision()
        self.expanded = None

    def request(self, method, path, *, params=None, body=None):
        left = self.deadline - time.monotonic() if self.deadline else 8
        if left <= 0: raise TimeoutError("Sparky cache budget exhausted")
        base = api_base_url()
        with self.session_factory(base) as session:
            method_call = getattr(session, method.lower())
            kwargs = {"timeout": (0.5, min(4, left))}
            if params is not None: kwargs["params"] = params
            if body is not None: kwargs["json"] = body
            response = method_call(base + path, **kwargs)
            response.raise_for_status()
            return response.json()

    def lookup(self, *, images, day, preferred_date=None, queries=(), refresh=False):
        fingerprint, current_anchors = screenshot_signature(images)
        signature = (day, fingerprint, self.revision)
        params = {"user_id": self.owner, "external_date": day,
            "screenshot_fingerprint": fingerprint, "pipeline_revision": self.revision}
        if preferred_date: params["classroom_date"] = preferred_date
        if not refresh and not preferred_date and self.expanded and self.expanded[0] == signature:
            payload = self.expanded[1]
        else:
            payload = self.request("GET", "/sparky/discovery/cache", params=params)
            if not preferred_date: self.expanded = (signature, payload)
        if payload.get("user_id") != self.owner or not isinstance(payload.get("items"), list):
            raise ValueError("Cached association account/protocol differs")
        inverse = {value: key for key, value in current_anchors.items()}
        wanted = set(terms(" ".join(queries)))
        items = []
        for value in payload["items"]:
            entry = CacheEntry.model_validate({k: value[k] for k in CacheEntry.model_fields})
            if (not entry.assessment.passed or set(entry.anchors.values()) != set(current_anchors.values()) or
                entry.assessment.candidate_id != entry.association.candidate_id):
                raise ValueError("Invalid cached association approval/anchors")
            if preferred_date and {s["target_date"] for s in entry.sources} != {preferred_date}:
                raise ValueError("Cached selected-date scope differs")
            if set(entry.association.classroom_source_ids) != {s["source_id"] for s in entry.sources}:
                raise ValueError("Cached association sources differ")
            candidate = entry.association.model_dump()
            candidate["screenshot_ids"] = [inverse[entry.anchors[key]] for key in candidate["screenshot_ids"]]
            candidate["weighted_score"] = entry.assessment.total
            overlap = len(wanted.intersection(terms(candidate["shared_idea"] + " " + candidate["mapping"])))
            if wanted and not overlap: continue
            items.append({"cache_id": value["id"], "association": candidate,
                "assessment": {**entry.assessment.model_dump(), "weighted_score": entry.assessment.total, "passed": True},
                "sources": entry.sources, "query_overlap": overlap})
        items.sort(key=lambda row: (-row["query_overlap"], -row["association"]["weighted_score"], row["cache_id"]))
        return {"items": items[:2], "stale_count": payload.get("stale_count", 0)}

    def publication(self, result):
        entries = []
        assessed = {row["candidate_id"]: row for row in result["assessments"]}
        sources = {row["source_id"]: row for row in result["actual_sources"]}
        if (result.get("mock") or result.get("cache_ids") or result.get("pipeline_revision") != self.revision
            or not result.get("screenshot_fingerprint")): return None
        for row in result["associations"]:
            chosen = [sources[key] for key in row["classroom_source_ids"]]
            # Unacknowledged local classroom files cannot be verified by the SQL cache.
            if any(s["source_id"].startswith("local-") for s in chosen): continue
            entries.append({"association": {key: row[key] for key in Association.model_fields},
                "assessment": {key: assessed[row["candidate_id"]][key] for key in Assessment.model_fields},
                "anchors": result["screenshot_anchors"], "sources": chosen})
        return {"user_id": self.owner, "external_date": result["requested_dates"]["external"],
            "screenshot_fingerprint": result["screenshot_fingerprint"],
            "pipeline_revision": self.revision, "entries": entries} if entries else None

    def publish(self, result):
        payload = self.publication(result)
        return self.request("POST", "/sparky/discovery/cache", body=payload) if payload else None

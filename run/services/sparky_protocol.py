"""Shared small data contracts; safe to import in the Learning DB without a graph/encoder."""
import hashlib
import json
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Association(StrictModel):
    candidate_id: str = Field(min_length=1, max_length=80)
    screenshot_ids: list[str] = Field(min_length=1, max_length=30)
    classroom_source_ids: list[str] = Field(min_length=1, max_length=10)
    shared_idea: str = Field(min_length=1, max_length=1200)
    mapping: str = Field(min_length=1, max_length=2000)
    learning_value: str = Field(min_length=1, max_length=1200)
    boundary: str = Field(max_length=1200)
    posterior_insight: str = Field(min_length=1, max_length=2000)
    key_concepts: str = Field(min_length=1, max_length=12000)


class WorkerReply(StrictModel):
    associations: list[Association] = Field(max_length=3)


class Assessment(StrictModel):
    candidate_id: str
    naturalness: float = Field(ge=0, le=100, allow_inf_nan=False, strict=True)
    transfer_value: float = Field(ge=0, le=100, allow_inf_nan=False, strict=True)
    reasonableness: float = Field(ge=0, le=100, allow_inf_nan=False, strict=True)
    information_sufficient: bool = Field(strict=True)
    reason: str = Field(min_length=1, max_length=1200)
    missing_information: str = Field(max_length=1000)
    search_queries: list[str] = Field(max_length=3)
    read_source_ids: list[str] = Field(max_length=2)

    @model_validator(mode="after")
    def concrete_gap(self):
        if not self.information_sufficient and not self.missing_information:
            raise ValueError("Insufficient information requires a concrete gap")
        if any(not q.strip() or len(q) > 500 for q in self.search_queries):
            raise ValueError("Invalid critic search query")
        return self

    @property
    def total(self):
        # Do not round before routing: exactly 90 must fail.
        return (40 * self.naturalness + 40 * self.transfer_value + 20 * self.reasonableness) / 100

    @property
    def passed(self): return self.information_sufficient and self.total > 90


class CriticReply(StrictModel):
    assessments: list[Assessment] = Field(max_length=3)


class SearchPlan(StrictModel):
    action: Literal["search", "search_cached", "reuse_cached", "read", "stop"]
    queries: list[str] = Field(max_length=3)
    source_ids: list[str] = Field(max_length=2)
    focus: str = Field(max_length=1000)
    reason: str = Field(max_length=1000)

    @model_validator(mode="after")
    def usable_action(self):
        if self.action in {"search", "search_cached"} and (not self.queries or any(not q.strip() or len(q) > 500 for q in self.queries)):
            raise ValueError("Search requires concrete queries")
        if self.action == "read" and (not self.source_ids or not self.focus):
            raise ValueError("Read requires sources and focus")
        if self.action == "reuse_cached" and not self.source_ids:
            raise ValueError("Cache reuse requires a supplied cache identity")
        return self


def compact_screenshots(rows):
    """Keep scientific content, questions and uncertainty; omit duplicate UI/layout/entity serialization."""
    result = []
    for index, row in enumerate(rows):
        extracted = row.get("extracted", {})
        if not isinstance(extracted, dict): extracted = {"content": extracted}
        core = {key: extracted[key] for key in ("summary", "ocr_text", "structured_content",
            "questions_issues", "questions_and_issues", "questions", "uncertain", "content") if key in extracted}
        if not core: core = extracted
        ocr = str(core.get("ocr_text") or "")
        if isinstance(core.get("structured_content"), dict):
            # A structured formula/table/code block is retained; only a verbatim duplicate STRING is removed.
            core["structured_content"] = {key: value for key, value in core["structured_content"].items()
                if not (isinstance(value, str) and value and value in ocr)}
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        result.append({"source_id": f"screenshot:{index + 1}", "content": core,
            "identity": str(meta.get("photo_id") or "")})
    return result


def screenshot_signature(images):
    anchors = {row["source_id"]: digest([row.get("identity", ""), row["content"]]) for row in images}
    return digest(sorted(anchors.values())), anchors


def pipeline_revision():
    import os
    from run.services.sparky_prompts import WORKER, CRITIC, PLAN, CACHE_ROUTE
    return digest(["sparky-cache-v2", WORKER, CRITIC, PLAN, CACHE_ROUTE, os.getenv("LLM_MODEL", ""),
        os.getenv("SPARKY_CALENDAR_TIMEZONE", "Asia/Shanghai"), [40, 40, 20, 90]])


class CacheRouteReply(StrictModel):
    action: Literal["selected", "reuse_cached"]
    cache_ids: list[str] = Field(max_length=2)
    reason: str = Field(max_length=150)

    @model_validator(mode="after")
    def require_selection(self):
        if self.action == "reuse_cached" and not self.cache_ids: raise ValueError("Missing cache selection")
        return self


class CacheEntry(StrictModel):
    association: Association
    assessment: Assessment
    sources: list[dict] = Field(min_length=1, max_length=10)
    anchors: dict[str, str]

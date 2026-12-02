"""Owned learning memories and atomic, additive daily classroom recaps."""
from datetime import date, datetime, timezone
import hashlib
import json
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import or_, cast, String, case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import (get_db, UserInformation, KnowledgeTreeQuestion, EliteIdeaSnapshot,
    EliteIdeaCard, DailyBrief, KnowledgeCardSnapshot, KnowledgeMap, ClassroomBriefEntry)
from knowledge_tree.memory_terms import memory_terms

router = APIRouter()


class MemorySearch(BaseModel):
    user_id: int = Field(..., ge=1)
    query: str = Field(..., min_length=1, max_length=500)
    kinds: list[Literal["question", "elite", "brief", "tree"]] = Field(default_factory=lambda: ["question", "elite", "brief", "tree"], max_length=4)
    limit: int = Field(8, ge=1, le=12)
    before: datetime | None = None


@router.post("/classroom/memory/search")
def search_memory(body: MemorySearch, db: Session = Depends(get_db)):
    terms = memory_terms(body.query)
    if not terms: return {"version": 1, "user_id": body.user_id, "items": []}
    candidates = []
    before = body.before
    if before is not None:
        before = (before.replace(tzinfo=timezone.utc) if before.tzinfo is None else before.astimezone(timezone.utc)).replace(tzinfo=None)

    def as_of(rows, column):
        return rows.filter(column < before) if before is not None else rows

    def add(kind, rows, title, content):
        for row in rows:
            heading, text = str(title(row) or ""), str(content(row) or "")
            score = sum(term in (heading + " " + text).lower() for term in terms) + sum(term in heading.lower() for term in terms)
            candidates.append({"kind": kind, "id": str(row.id), "title": heading[:200], "text": text[:1600],
                "created_at": row.created_at.isoformat() if getattr(row, "created_at", None) else None,
                "score": score, "tree_id": getattr(row, "tree_id", None), "node_id": getattr(row, "node_id", None)})

    def matches(columns):
        return or_(*(column.contains(term, autoescape=True) for column in columns for term in terms))

    def relevance(columns):
        return sum(case((column.contains(term, autoescape=True), 1), else_=0) for column in columns for term in terms)

    # ponytail: bounded SQL lexical recall supplements the existing semantic tree index;
    # add a dedicated memory vector index only after measured semantic misses warrant it.
    if "question" in body.kinds:
        rows = db.query(KnowledgeTreeQuestion).filter(KnowledgeTreeQuestion.user_id == body.user_id,
            matches([KnowledgeTreeQuestion.query, KnowledgeTreeQuestion.node_title, KnowledgeTreeQuestion.answer]))
        rows = as_of(rows, KnowledgeTreeQuestion.created_at)
        add("question", rows.order_by(relevance([KnowledgeTreeQuestion.query, KnowledgeTreeQuestion.node_title, KnowledgeTreeQuestion.answer]).desc(), KnowledgeTreeQuestion.created_at.desc(), KnowledgeTreeQuestion.id.desc()).limit(24).all(),
            lambda r: r.node_title, lambda r: f"问题：{r.query}\n回答：{r.answer or ''}")
    if "elite" in body.kinds:
        rows = db.query(EliteIdeaSnapshot).filter(EliteIdeaSnapshot.user_id == body.user_id,
            matches([EliteIdeaSnapshot.title, EliteIdeaSnapshot.description, EliteIdeaSnapshot.category]))
        rows = as_of(rows, EliteIdeaSnapshot.created_at)
        add("elite", rows.order_by(relevance([EliteIdeaSnapshot.title, EliteIdeaSnapshot.description, EliteIdeaSnapshot.category]).desc(), EliteIdeaSnapshot.created_at.desc(), EliteIdeaSnapshot.id.desc()).limit(24).all(),
            lambda r: r.title, lambda r: r.description)
        # Legacy relational ideas require a proven owned parent, never filename inference.
        rows = db.query(EliteIdeaCard).join(DailyBrief).filter(DailyBrief.user_id == body.user_id,
            matches([EliteIdeaCard.meta_idea_name, EliteIdeaCard.meta_explanation, EliteIdeaCard.origin_concept]))
        rows = as_of(rows, EliteIdeaCard.create_at)
        add("elite", rows.order_by(relevance([EliteIdeaCard.meta_idea_name, EliteIdeaCard.meta_explanation, EliteIdeaCard.origin_concept]).desc(), EliteIdeaCard.create_at.desc(), EliteIdeaCard.id.desc()).limit(12).all(),
            lambda r: r.meta_idea_name, lambda r: r.meta_explanation)
    if "brief" in body.kinds:
        rows = db.query(KnowledgeCardSnapshot).filter(KnowledgeCardSnapshot.user_id == body.user_id,
            matches([KnowledgeCardSnapshot.header_title, cast(KnowledgeCardSnapshot.raw_json, String)]))
        rows = as_of(rows, KnowledgeCardSnapshot.created_at)
        def card_text(row):
            raw = row.raw_json
            node = raw.get("data") if isinstance(raw.get("data"), dict) else raw
            return "\n".join(str(node.get(k) or "") for k in ("posterior_insight", "key_concepts", "user_reflect", "User_reflect"))
        add("brief", rows.order_by(relevance([KnowledgeCardSnapshot.header_title, cast(KnowledgeCardSnapshot.raw_json, String)]).desc(), KnowledgeCardSnapshot.created_at.desc(), KnowledgeCardSnapshot.id.desc()).limit(24).all(),
            lambda r: r.header_title, card_text)
        rows = db.query(DailyBrief).filter(DailyBrief.user_id == body.user_id,
            matches([DailyBrief.key_concepts, DailyBrief.posterior_insight, DailyBrief.User_reflect]))
        rows = as_of(rows, DailyBrief.created_at)
        add("brief", rows.order_by(relevance([DailyBrief.key_concepts, DailyBrief.posterior_insight, DailyBrief.User_reflect]).desc(), DailyBrief.created_at.desc(), DailyBrief.id.desc()).limit(12).all(),
            lambda r: r.posterior_insight, lambda r: f"{r.key_concepts or ''}\n{r.User_reflect or ''}")
    if "tree" in body.kinds:
        rows = db.query(KnowledgeMap).filter(KnowledgeMap.user_id == body.user_id,
            matches([cast(KnowledgeMap.map_json, String)]))
        rows = as_of(rows, KnowledgeMap.created_at)
        add("tree", rows.order_by(relevance([cast(KnowledgeMap.map_json, String)]).desc(), KnowledgeMap.id.desc()).limit(24).all(),
            lambda r: (r.map_json or {}).get("title"), lambda r: json.dumps(r.map_json, ensure_ascii=False))
    candidates.sort(key=lambda r: (r["score"], r["created_at"] or "", r["id"]), reverse=True)
    return {"version": 1, "user_id": body.user_id, "items": candidates[:body.limit]}


class BriefAppend(BaseModel):
    user_id: int = Field(..., ge=1)
    request_id: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    target_date: date
    summary: str = Field(..., min_length=1, max_length=1200)
    sources: list[dict] = Field(default_factory=list, max_length=16)
    created_at: datetime

    @model_validator(mode="after")
    def consistent_calendar_day(self):
        moment = self.created_at.replace(tzinfo=timezone.utc) if self.created_at.tzinfo is None else self.created_at.astimezone(timezone.utc)
        if self.target_date != moment.date(): raise ValueError("Recap date must match the existing UTC card calendar")
        self.created_at = moment
        return self


@router.post("/classroom/brief/append")
def append_brief(body: BriefAppend, db: Session = Depends(get_db)):
    digest = hashlib.sha256(json.dumps(body.model_dump(mode="json"), ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    card_id = "classroom_" + hashlib.sha256(f"{body.user_id}|{body.target_date}".encode()).hexdigest()[:48]
    if db.get(UserInformation, body.user_id) is None: raise HTTPException(404, "Account not found")

    def receipt(entry):
        if entry.input_sha256 != digest: raise HTTPException(409, "Classroom note identity reused")
        if db.get(KnowledgeCardSnapshot, entry.card_id) is None: raise HTTPException(410, "Classroom recap was deleted")
        return {"version": 1, "user_id": body.user_id, "request_id": body.request_id, "card_id": entry.card_id,
            "input_sha256": digest, "target_date": body.target_date.isoformat(), "status": "saved"}

    for _ in range(3):
        entry = db.get(ClassroomBriefEntry, (body.user_id, body.request_id))
        if entry is not None: return receipt(entry)
        card = db.query(KnowledgeCardSnapshot).filter_by(id=card_id, user_id=body.user_id).with_for_update().first()
        labels = "、".join(str(s.get("title") or s.get("source_id") or "")[:200] for s in body.sources)
        block = f"\n\n### 课堂问答回顾\n{body.summary.strip()}\n\n来源：{labels}\n记录时间：{body.created_at.isoformat()}"
        if card is None:
            if db.query(ClassroomBriefEntry).filter_by(user_id=body.user_id, target_date=body.target_date).first():
                raise HTTPException(410, "Classroom recap was deleted; original retained")
            raw = {"posterior_insight": "课堂中的知识连接与提问回顾", "key_concepts": block.strip(),
                "prompt_questions": [], "target_date": body.target_date.isoformat(), "created_at": body.created_at.isoformat()}
            card = KnowledgeCardSnapshot(id=card_id, user_id=body.user_id, raw_json=raw,
                created_at=body.created_at.replace(tzinfo=None), header_title="课堂问答回顾", category="课堂回顾", server_revision=uuid4().hex)
            db.add(card)
        else:
            raw = json.loads(json.dumps(card.raw_json))
            node = raw.get("data") if isinstance(raw.get("data"), dict) else raw
            node["key_concepts"] = str(node.get("key_concepts") or "") + block
            revision = uuid4().hex
            updated = db.query(KnowledgeCardSnapshot).filter_by(id=card_id, user_id=body.user_id,
                server_revision=card.server_revision).update({"raw_json": raw, "server_revision": revision}, synchronize_session=False)
            if updated != 1:
                db.rollback()
                continue
        entry = ClassroomBriefEntry(user_id=body.user_id, request_id=body.request_id, input_sha256=digest,
            card_id=card_id, target_date=body.target_date, summary=body.summary, sources=body.sources,
            created_at=body.created_at.replace(tzinfo=None))
        db.add(entry)
        try:
            db.commit()
            db.expire_all()
            return receipt(entry)
        except IntegrityError:
            db.rollback()
    raise HTTPException(409, "Classroom recap changed; retry original request")

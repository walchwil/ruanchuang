"""Immutable, account-owned SparkyLink history and retry receipts."""

from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from database import SparkyLinkSnapshot, get_db

router = APIRouter()


class LinkSummary(BaseModel):
    id: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    user_id: int = Field(..., gt=0)
    date_a: date
    date_b: date
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def utc_naive(cls, value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value

    class Config:
        from_attributes = True


class LinkPayload(LinkSummary):
    insight: str
    concepts: str

    @model_validator(mode="after")
    def nonempty_result(self):
        if not self.insight.strip() and not self.concepts.strip():
            raise ValueError("SparkyLink result is empty")
        return self


def existing_receipt(card, payload):
    # Retry never changes an existing result or its creation order.
    if card.user_id != payload.user_id:
        raise HTTPException(409, "SparkyLink identity belongs to another account")
    if any(getattr(card, field) != getattr(payload, field) for field in ("date_a", "date_b", "insight", "concepts")):
        raise HTTPException(409, "SparkyLink identity already has a different result")
    return card


@router.post("/sparky-links", response_model=LinkPayload)
def save_link(payload: LinkPayload, db: Session = Depends(get_db)):
    existing = db.get(SparkyLinkSnapshot, payload.id)
    if existing is not None:
        return existing_receipt(existing, payload)
    card = SparkyLinkSnapshot(**payload.model_dump())
    db.add(card)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.get(SparkyLinkSnapshot, payload.id)
        if existing is None:
            raise
        return existing_receipt(existing, payload)
    db.refresh(card)
    return card


@router.get("/sparky-links", response_model=list[LinkSummary])
def list_links(user_id: int, limit: int = Query(100, ge=1, le=100),
               before_created_at: Optional[datetime] = None, before_id: Optional[str] = None,
               date_a: Optional[date] = None, date_b: Optional[date] = None, db: Session = Depends(get_db)):
    if (before_created_at is None) != (before_id is None):
        raise HTTPException(422, "Use a complete history cursor")
    query = db.query(SparkyLinkSnapshot).options(defer(SparkyLinkSnapshot.insight), defer(SparkyLinkSnapshot.concepts)).filter(
        SparkyLinkSnapshot.user_id == user_id)
    if date_a is not None:
        query = query.filter(SparkyLinkSnapshot.date_a == date_a)
    if date_b is not None:
        query = query.filter(SparkyLinkSnapshot.date_b == date_b)
    if before_created_at is not None:
        boundary = LinkSummary.utc_naive(before_created_at)
        query = query.filter(or_(SparkyLinkSnapshot.created_at < boundary,
            and_(SparkyLinkSnapshot.created_at == boundary, SparkyLinkSnapshot.id < before_id)))
    return query.order_by(SparkyLinkSnapshot.created_at.desc(), SparkyLinkSnapshot.id.desc()).limit(limit).all()


@router.get("/sparky-links/{link_id}", response_model=LinkPayload)
def get_link(link_id: str, user_id: int, db: Session = Depends(get_db)):
    card = db.query(SparkyLinkSnapshot).filter_by(id=link_id, user_id=user_id).first()
    if card is None:
        raise HTTPException(404, "SparkyLink result not found")
    return card

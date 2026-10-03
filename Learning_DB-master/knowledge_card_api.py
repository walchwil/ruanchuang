"""Stable card identity and summary/detail endpoints for bounded mobile caches."""

from datetime import date, datetime, time, timezone
from typing import Literal, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, defer
from sqlalchemy.exc import IntegrityError

from database import KnowledgeCardSnapshot, KnowledgeCardReflectionReceipt, UserInformation, get_db
import hashlib
import json

router = APIRouter()


class CardSummary(BaseModel):
    id: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    user_id: int
    created_at: datetime
    pdf_display_name: Optional[str] = None
    pdf_uri: Optional[str] = None
    category: Optional[str] = None
    color_hex: Optional[str] = None
    header_title: Optional[str] = None
    header_subtitle: Optional[str] = None
    footer_quote: Optional[str] = None
    server_revision: Optional[str] = None

    @field_validator("created_at")
    @classmethod
    def utc_naive(cls, value: datetime) -> datetime:
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value

    class Config:
        from_attributes = True


class CardPayload(CardSummary):
    raw_json: dict


class CardCreationReceipt(CardPayload):
    request_version: int = 1


class CardReflectionCommit(BaseModel):
    user_id: int = Field(..., ge=1)
    client_request_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{1,64}$")
    input_sha256: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    result_sha256: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    expected_revision: Optional[str] = Field(None, max_length=64)
    raw_json: dict


@router.post("/knowledge-cards/{card_id}/reflection")
def commit_card_reflection(card_id: str, payload: CardReflectionCommit, db: Session = Depends(get_db)):
    digest = hashlib.sha256(json.dumps(payload.raw_json, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()
    if digest != payload.result_sha256:
        raise HTTPException(422, "Reflection result hash mismatch")
    key = (payload.user_id, payload.client_request_id)
    def response(receipt):
        if receipt.card_id != card_id or receipt.input_sha256 != payload.input_sha256 or receipt.result_sha256 != digest:
            raise HTTPException(409, "Reflection identity changed")
        card = db.get(KnowledgeCardSnapshot, card_id)
        if card is None or card.user_id != payload.user_id:
            raise HTTPException(410, "Reflected card was deleted")
        return {"version": 1, "user_id": payload.user_id, "card_id": card_id,
            "client_request_id": payload.client_request_id, "input_sha256": receipt.input_sha256,
            "result_sha256": receipt.result_sha256, "applied_revision": receipt.applied_revision,
            "superseded": card.server_revision != receipt.applied_revision,
            "card": CardPayload.model_validate(card).model_dump(mode="json")}
    receipt = db.get(KnowledgeCardReflectionReceipt, key)
    if receipt is not None: return response(receipt)
    card = db.get(KnowledgeCardSnapshot, card_id)
    if card is None or card.user_id != payload.user_id:
        raise HTTPException(404, "Knowledge card not found")
    revision = uuid4().hex
    updated = db.query(KnowledgeCardSnapshot).filter_by(id=card_id, user_id=payload.user_id,
        server_revision=payload.expected_revision).update(
            {"raw_json": payload.raw_json, "server_revision": revision}, synchronize_session=False)
    if updated != 1:
        db.rollback()
        # A concurrent replay may have committed the same receipt while this request waited.
        receipt = db.get(KnowledgeCardReflectionReceipt, key)
        if receipt is not None: return response(receipt)
        raise HTTPException(409, "Card changed while reflection was generated; original input retained")
    receipt = KnowledgeCardReflectionReceipt(user_id=payload.user_id, client_request_id=payload.client_request_id,
        card_id=card_id, input_sha256=payload.input_sha256, result_sha256=digest, applied_revision=revision)
    db.add(receipt)
    try: db.commit()
    except IntegrityError:
        db.rollback()
        receipt = db.get(KnowledgeCardReflectionReceipt, key)
        if receipt is None: raise
    db.expire_all()
    return response(receipt)


@router.post("/knowledge-cards/create", response_model=CardCreationReceipt)
def create_card_once(payload: CardPayload, db: Session = Depends(get_db)):
    """Generation retries return the current row, including later user reflections."""
    if payload.user_id <= 0:
        raise HTTPException(422, "A positive card account is required")
    if db.get(UserInformation, payload.user_id) is None:
        raise HTTPException(404, "User not found")
    card = db.get(KnowledgeCardSnapshot, payload.id)
    if card is None:
        card = KnowledgeCardSnapshot(**payload.model_dump(exclude={"server_revision"}), server_revision=uuid4().hex)
        db.add(card)
        try:
            db.commit()
            db.refresh(card)
        except IntegrityError:
            db.rollback()
            card = db.get(KnowledgeCardSnapshot, payload.id)
            if card is None:
                raise
    if card.user_id != payload.user_id:
        raise HTTPException(409, "Knowledge card belongs to another user")
    return card


@router.post("/knowledge-cards", response_model=CardPayload)
def save_card(payload: CardPayload, db: Session = Depends(get_db)):
    values = payload.model_dump(exclude={"server_revision"})
    card = db.get(KnowledgeCardSnapshot, payload.id)
    if card is None:
        card = KnowledgeCardSnapshot(**values, server_revision=uuid4().hex)
        db.add(card)
    else:
        if card.user_id != payload.user_id:
            raise HTTPException(409, "Knowledge card belongs to another user")
        # Identity and creation order survive reflection updates and upload retries.
        values.pop("created_at")
        if any(getattr(card, key) != value for key, value in values.items()):
            for key, value in values.items():
                setattr(card, key, value)
            card.server_revision = uuid4().hex
    db.commit()
    db.refresh(card)
    return card


@router.get("/knowledge-cards", response_model=list[CardSummary])
def list_cards(
    user_id: int,
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=100),
    order: Literal["asc", "desc"] = "desc",
    cursor_created_at: Optional[datetime] = None,
    cursor_id: Optional[str] = None,
    start_at: Optional[datetime] = None,
    end_at: Optional[datetime] = None,
    db: Session = Depends(get_db),
):
    if (cursor_created_at is None) != (cursor_id is None) or (cursor_id is not None and skip):
        raise HTTPException(422, "Use a complete cursor without skip")
    query = (
        db.query(KnowledgeCardSnapshot)
        .options(defer(KnowledgeCardSnapshot.raw_json))
        .filter(KnowledgeCardSnapshot.user_id == user_id)
    )
    if start_at is not None:
        query = query.filter(KnowledgeCardSnapshot.created_at >= CardSummary.utc_naive(start_at))
    if end_at is not None:
        query = query.filter(KnowledgeCardSnapshot.created_at < CardSummary.utc_naive(end_at))
    if cursor_created_at is not None:
        boundary = CardSummary.utc_naive(cursor_created_at)
        newer = order == "asc"
        query = query.filter(or_(
            KnowledgeCardSnapshot.created_at > boundary if newer else KnowledgeCardSnapshot.created_at < boundary,
            and_(KnowledgeCardSnapshot.created_at == boundary,
                KnowledgeCardSnapshot.id > cursor_id if newer else KnowledgeCardSnapshot.id < cursor_id),
        ))
    sort = (KnowledgeCardSnapshot.created_at, KnowledgeCardSnapshot.id)
    return query.order_by(*(column.asc() if order == "asc" else column.desc() for column in sort)).offset(skip).limit(limit).all()


@router.get("/knowledge-cards/calendar/dates", response_model=list[date])
def card_dates(user_id: int, start_date: date, end_date: date, db: Session = Depends(get_db)):
    # Preserve the existing card calendar's UTC day contract; Home uses its own local-day range.
    if not 0 < (end_date - start_date).days <= 31:
        raise HTTPException(422, "Request one calendar month at a time")
    day = func.date(KnowledgeCardSnapshot.created_at)
    rows = db.query(day).filter(
        KnowledgeCardSnapshot.user_id == user_id,
        KnowledgeCardSnapshot.created_at >= datetime.combine(start_date, time.min),
        KnowledgeCardSnapshot.created_at < datetime.combine(end_date, time.min),
    ).distinct().order_by(day).all()
    return [row[0] for row in rows]


@router.get("/knowledge-cards/{card_id}", response_model=CardPayload)
def get_card(card_id: str, user_id: int, db: Session = Depends(get_db)):
    card = db.query(KnowledgeCardSnapshot).filter_by(id=card_id, user_id=user_id).first()
    if card is None:
        raise HTTPException(404, "Knowledge card not found")
    return card

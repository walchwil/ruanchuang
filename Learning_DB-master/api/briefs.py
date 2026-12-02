"""Briefs HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, load_only
from sqlalchemy.exc import IntegrityError
from database import get_db
from database import UserInformation, DailyBrief, DailyBriefRequest, KnowledgeCardSnapshot
from datetime import date, datetime, time, timedelta
from typing import List, Optional
import hashlib
import json
from api_schemas import DailyBriefCreate, DailyBriefResponse, DailyBriefUpdate

router = APIRouter()

@router.post("/daily-briefs", response_model=DailyBriefResponse)
def create_daily_brief(brief: DailyBriefCreate, db: Session = Depends(get_db)):
    receipt_key = (brief.user_id, brief.client_request_id)
    input_hash = hashlib.sha256(json.dumps(brief.model_dump(mode="json", exclude={"client_request_id"}), sort_keys=True,
        ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    if brief.client_request_id is not None:
        if brief.user_id is None or brief.user_id <= 0:
            raise HTTPException(422, "user_id is required with client_request_id")
        if db.get(UserInformation, brief.user_id) is None:
            raise HTTPException(404, "User not found")
        receipt = db.get(DailyBriefRequest, receipt_key)
        if receipt is not None:
            return _daily_brief_from_receipt(receipt, input_hash, db)
    try:
        db_brief = DailyBrief(**brief.model_dump(exclude={"client_request_id"}))
        db.add(db_brief)
        db.flush()
        if brief.client_request_id is not None:
            db.add(DailyBriefRequest(user_id=brief.user_id, client_request_id=brief.client_request_id,
                daily_brief_id=db_brief.id, input_sha256=input_hash))
        db.commit()
        db.refresh(db_brief)
        return db_brief
    except IntegrityError as e:
        db.rollback()
        receipt = db.get(DailyBriefRequest, receipt_key) if brief.client_request_id is not None else None
        if receipt is not None:
            return _daily_brief_from_receipt(receipt, input_hash, db)
        detail = str(getattr(e, "orig", "") or e)
        raise HTTPException(status_code=400, detail=f"DB integrity error: {detail}")


def _daily_brief_from_receipt(receipt, input_hash, db):
    if receipt.input_sha256 != input_hash:
        raise HTTPException(409, "Daily brief request reused for different input")
    brief = db.get(DailyBrief, receipt.daily_brief_id) if receipt.daily_brief_id is not None else None
    if brief is None:
        raise HTTPException(410, "Daily brief was deleted")
    if brief.user_id != receipt.user_id:
        raise HTTPException(409, "Daily brief owner changed")
    return brief


@router.get("/daily-briefs/learning-inputs")
def learning_inputs(target_date: Optional[date] = None, user_id: int = Query(..., ge=1),
    after_id: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
    include_body: bool = True, ids: Optional[str] = None, db: Session = Depends(get_db)):
    """Daily archive day stays fixed; a proven linked card supplies its latest contents."""
    query = db.query(DailyBrief).filter(DailyBrief.user_id == user_id, DailyBrief.id > after_id)
    if ids is not None:
        values = ids.split(",")
        if len(values) > 100 or any(not v.isdecimal() or len(v) > 18 for v in values):
            raise HTTPException(422, "Invalid brief identities")
        query = query.filter(DailyBrief.id.in_([int(v) for v in values]))
    if target_date is not None:
        start = datetime.combine(target_date, time.min)
        query = query.filter(DailyBrief.created_at >= start, DailyBrief.created_at < start + timedelta(days=1))
    if not include_body:
        query = query.options(load_only(DailyBrief.id, DailyBrief.user_id, DailyBrief.created_at))
    rows = query.order_by(DailyBrief.id).limit(limit).all()
    if not rows: return []
    receipts = db.query(DailyBriefRequest).filter(DailyBriefRequest.user_id == user_id,
        DailyBriefRequest.daily_brief_id.in_([row.id for row in rows])).all()
    links = {}
    for receipt in receipts:
        if receipt.daily_brief_id in links:
            raise HTTPException(409, "Ambiguous brief identity; originals retained")
        links[receipt.daily_brief_id] = receipt.client_request_id
    card_ids = [identity + "_card" for identity in links.values()]
    card_query = db.query(KnowledgeCardSnapshot).filter(KnowledgeCardSnapshot.id.in_(card_ids))
    if not include_body:
        card_query = card_query.options(load_only(KnowledgeCardSnapshot.id, KnowledgeCardSnapshot.user_id))
    cards = {card.id: card for card in card_query.all()}
    result = []
    for row in rows:
        request_id = links.get(row.id)
        card_id = request_id + "_card" if request_id else None
        card = cards.get(card_id)
        if card_id is not None and card is None:
            raise HTTPException(503, "Linked classroom card is unavailable; original retained")
        if card is not None and card.user_id != user_id:
            raise HTTPException(409, "Linked card account differs; originals retained")
        archive_date = target_date or (row.created_at.date() if row.created_at else None)
        item = {"version": 1, "user_id": user_id, "daily_brief_id": row.id,
            "client_request_id": request_id, "card_id": card.id if card is not None else None,
            "target_date": archive_date.isoformat() if archive_date else None,
            "archive_created_at": row.created_at.isoformat() if row.created_at else None, "brief": None}
        if not include_body:
            result.append(item)
            continue
        brief = DailyBriefResponse.model_validate(row).model_dump(mode="json")
        brief["prompt_questions"] = (row.prompt_question or "").splitlines()
        if card is not None:
            raw = card.raw_json
            node = raw.get("data") if isinstance(raw, dict) else None
            node = node if isinstance(node, dict) else raw
            if not isinstance(node, dict) or not isinstance(node.get("key_concepts"), str) or not node["key_concepts"].strip():
                raise HTTPException(503, "Linked card contents need repair")
            brief.update(node)
        brief.update(user_id=user_id, target_date=item["target_date"])
        result.append({**item, "brief": brief})
    return result


@router.get("/daily-briefs/{brief_id}", response_model=DailyBriefResponse)
def get_daily_brief(brief_id: int, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_brief = db.query(DailyBrief).filter(DailyBrief.id == brief_id).first()
    if db_brief is None or user_id is not None and db_brief.user_id != user_id:
        raise HTTPException(status_code=404, detail="Daily brief not found")
    return db_brief


@router.get("/daily-briefs", response_model=List[DailyBriefResponse])
def get_daily_briefs(skip: int = 0, limit: int = 100, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    query = db.query(DailyBrief)
    if user_id is not None:
        query = query.filter(DailyBrief.user_id == user_id)
    briefs = query.offset(skip).limit(limit).all()
    return briefs


@router.put("/daily-briefs/{brief_id}", response_model=DailyBriefResponse)
def update_daily_brief(brief_id: int, brief: DailyBriefUpdate, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_brief = db.query(DailyBrief).filter(DailyBrief.id == brief_id).first()
    if db_brief is None or user_id is not None and db_brief.user_id != user_id:
        raise HTTPException(status_code=404, detail="Daily brief not found")
    if user_id is not None and brief.user_id is not None and brief.user_id != user_id:
        raise HTTPException(409, "Daily brief owner cannot change in a scoped update")

    for key, value in brief.dict(exclude_unset=True).items():
        setattr(db_brief, key, value)

    db.commit()
    db.refresh(db_brief)
    return db_brief


@router.delete("/daily-briefs/{brief_id}")
def delete_daily_brief(brief_id: int, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_brief = db.query(DailyBrief).filter(DailyBrief.id == brief_id).first()
    if db_brief is None or user_id is not None and db_brief.user_id != user_id:
        raise HTTPException(status_code=404, detail="Daily brief not found")

    db.query(DailyBriefRequest).filter(DailyBriefRequest.daily_brief_id == brief_id).update(
        {DailyBriefRequest.daily_brief_id: None}, synchronize_session=False)
    db.delete(db_brief)
    db.commit()
    return {"message": "Daily brief deleted successfully"}

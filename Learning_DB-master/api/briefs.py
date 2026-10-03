"""Briefs HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from database import get_db
from database import UserInformation, DailyBrief, DailyBriefRequest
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

"""Activity HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, defer
from sqlalchemy import and_, or_
from database import AppUsageLog, get_db
from database import ReviewLog, MeetingMemo
from typing import List, Optional
from datetime import datetime
from sqlalchemy import func
from api_schemas import AppUsageCreate, AppUsageResponse, AppUsageStatsResponse, MeetingMemoBase, MeetingMemoResponse, MeetingMemoSummaryResponse, ReviewLogCreate, ReviewLogResponse, ReviewLogUpdate

router = APIRouter()

@router.post("/app-usage", response_model=AppUsageResponse)
def record_app_usage(usage: AppUsageCreate, db: Session = Depends(get_db)):
    db_usage = AppUsageLog(**usage.dict())
    db.add(db_usage)
    db.commit()
    db.refresh(db_usage)
    return db_usage


@router.get("/app-usage/stats/{user_id}", response_model=AppUsageStatsResponse)
def get_usage_stats(user_id: int, db: Session = Depends(get_db)):
    today = datetime.now().date()

    results = db.query(
        func.hour(AppUsageLog.start_time).label("hour_slot"),
        func.sum(AppUsageLog.duration_seconds).label("total_duration")
    ).filter(
        AppUsageLog.user_id == user_id,
        func.date(AppUsageLog.start_time) == today
    ).group_by(func.hour(AppUsageLog.start_time)).all()

    data_points = [0.0] * 24

    for row in results:
        hour = row.hour_slot
        if 0 <= hour < 24:
            minutes = round(float(row.total_duration or 0) / 60.0, 1)
            data_points[hour] = minutes

    return {"data_points": data_points}


@router.post("/meeting-memos", response_model=MeetingMemoResponse)
def upsert_meeting_memo(payload: MeetingMemoBase, db: Session = Depends(get_db)):
    """幂等保存会议纪要；移动端可在网络恢复后重复同步。"""
    memo = db.query(MeetingMemo).filter(MeetingMemo.id == payload.id).first()
    now = datetime.utcnow()
    values = payload.dict(exclude={"created_at", "updated_at"}, exclude_unset=True)

    if memo is None:
        memo = MeetingMemo(
            **values,
            created_at=MeetingMemoBase.utc_naive(payload.created_at) or now,
            updated_at=MeetingMemoBase.utc_naive(payload.updated_at) or now,
        )
        db.add(memo)
    else:
        if memo.user_id != payload.user_id:
            raise HTTPException(status_code=409, detail="Meeting memo belongs to another user")
        for key, value in values.items():
            setattr(memo, key, value)
        memo.updated_at = now

    db.commit()
    db.refresh(memo)
    return memo


@router.get("/meeting-memos", response_model=List[MeetingMemoSummaryResponse])
def get_meeting_memos(
    user_id: int,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    before_created_at: Optional[datetime] = None,
    before_id: Optional[str] = Query(None, min_length=1, max_length=64),
    start_at: Optional[datetime] = None,
    end_at: Optional[datetime] = None,
    keyword: Optional[str] = Query(None, max_length=200),
    db: Session = Depends(get_db),
):
    if (before_created_at is None) != (before_id is None) or (before_id is not None and skip):
        raise HTTPException(422, "Supply both cursor fields, without skip")
    query = db.query(MeetingMemo).options(
        defer(MeetingMemo.raw_text), defer(MeetingMemo.points_json),
        defer(MeetingMemo.todos_json), defer(MeetingMemo.minutes_markdown),
    ).filter(MeetingMemo.user_id == user_id)
    if before_created_at is not None:
        boundary = MeetingMemoBase.utc_naive(before_created_at)
        query = query.filter(or_(MeetingMemo.created_at < boundary,
            and_(MeetingMemo.created_at == boundary, MeetingMemo.id < before_id)))
    if start_at is not None:
        query = query.filter(MeetingMemo.created_at >= MeetingMemoBase.utc_naive(start_at))
    if end_at is not None:
        query = query.filter(MeetingMemo.created_at < MeetingMemoBase.utc_naive(end_at))
    if keyword:
        query = query.filter(or_(*(field.contains(keyword, autoescape=True) for field in
            (MeetingMemo.course_name, MeetingMemo.topic, MeetingMemo.summary))))
    return query.order_by(MeetingMemo.created_at.desc(), MeetingMemo.id.desc()).offset(skip).limit(limit).all()


@router.get("/meeting-memos/{memo_id}", response_model=MeetingMemoResponse)
def get_meeting_memo(memo_id: str, user_id: Optional[int] = Query(None), db: Session = Depends(get_db)):
    query = db.query(MeetingMemo).filter(MeetingMemo.id == memo_id)
    if user_id is not None:
        query = query.filter(MeetingMemo.user_id == user_id)
    memo = query.first()
    if memo is None:
        raise HTTPException(status_code=404, detail="Meeting memo not found")
    return memo


@router.delete("/meeting-memos/{memo_id}")
def delete_meeting_memo(memo_id: str, user_id: Optional[int] = Query(None), db: Session = Depends(get_db)):
    query = db.query(MeetingMemo).filter(MeetingMemo.id == memo_id)
    if user_id is not None:
        query = query.filter(MeetingMemo.user_id == user_id)
    memo = query.first()
    if memo is not None:
        db.delete(memo)
        db.commit()
    return {"id": memo_id, "deleted": memo is not None}


@router.post("/review-logs", response_model=ReviewLogResponse)
def create_review_log(log: ReviewLogCreate, db: Session = Depends(get_db)):
    db_log = ReviewLog(**log.dict())
    db.add(db_log)
    db.commit()
    db.refresh(db_log)
    return db_log


@router.get("/review-logs/{log_id}", response_model=ReviewLogResponse)
def get_review_log(log_id: int, db: Session = Depends(get_db)):
    db_log = db.query(ReviewLog).filter(ReviewLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Review log not found")
    return db_log


@router.get("/review-logs", response_model=List[ReviewLogResponse])
def get_review_logs(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    return db.query(ReviewLog).offset(skip).limit(limit).all()


@router.put("/review-logs/{log_id}", response_model=ReviewLogResponse)
def update_review_log(log_id: int, log: ReviewLogUpdate, db: Session = Depends(get_db)):
    db_log = db.query(ReviewLog).filter(ReviewLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Review log not found")
    for key, value in log.dict(exclude_unset=True).items():
        setattr(db_log, key, value)
    db.commit()
    db.refresh(db_log)
    return db_log


@router.delete("/review-logs/{log_id}")
def delete_review_log(log_id: int, db: Session = Depends(get_db)):
    db_log = db.query(ReviewLog).filter(ReviewLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Review log not found")
    db.delete(db_log)
    db.commit()
    return {"message": "Review log deleted successfully"}

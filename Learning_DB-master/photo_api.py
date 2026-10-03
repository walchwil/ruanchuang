"""Owned photo originals, immutable retry receipts and bounded calendar/history reads."""

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import re
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import and_, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from database import PhotoSnapshot, UserInformation, get_db

router = APIRouter()


class PhotoSummary(BaseModel):
    id: str
    user_id: int
    created_at: datetime
    file_name: str
    mime_type: str
    sha256: str
    byte_size: int
    analyzed: bool
    image_url: str


def utc_naive(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def summary(photo):
    return PhotoSummary(id=photo.id, user_id=photo.user_id, created_at=photo.created_at,
        file_name=photo.file_name, mime_type=photo.mime_type, sha256=photo.sha256, byte_size=photo.byte_size,
        analyzed=photo.analysis_json is not None,
        image_url=f"/api/v1/photos/{photo.id}/image?user_id={photo.user_id}")


def image_type(body):
    if body.startswith(b"\x89PNG\r\n\x1a\n"): return "image/png"
    if body.startswith(b"\xff\xd8\xff"): return "image/jpeg"
    if body.startswith(b"RIFF") and body[8:12] == b"WEBP": return "image/webp"
    if body.startswith((b"GIF87a", b"GIF89a")): return "image/gif"
    if body[4:8] == b"ftyp":
        if body[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"): return "image/heic"
        if body[8:12] in (b"avif", b"avis"): return "image/avif"
    raise HTTPException(422, "Unsupported photo encoding")


def owned_photo(db, identity, owner, *, with_image=False):
    query = db.query(PhotoSnapshot).filter_by(id=identity, user_id=owner)
    # Retrieving an analysis for generation must not also load the original image.
    query = query.options(defer(PhotoSnapshot.analysis_json) if with_image else defer(PhotoSnapshot.body))
    photo = query.first()
    if photo is None: raise HTTPException(404, "Photo not found")
    return photo


@router.post("/photos", response_model=PhotoSummary)
def save_photo(file: UploadFile = File(...), id: str = Form(...), user_id: int = Form(...),
               created_at: datetime = Form(...), file_name: str = Form(...), analysis_json: Optional[str] = Form(None),
               db: Session = Depends(get_db)):
    if user_id <= 0 or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", id):
        raise HTTPException(422, "Invalid photo identity")
    if not file_name or len(file_name) > 255: raise HTTPException(422, "Invalid photo name")
    body = file.file.read()
    if not body: raise HTTPException(422, "Empty photo")
    mime = image_type(body)
    digest = hashlib.sha256(body).hexdigest()
    created_at = utc_naive(created_at)
    if analysis_json is not None:
        try:
            parsed = json.loads(analysis_json)
            if not isinstance(parsed, dict): raise ValueError()
            analysis_json = json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except (ValueError, TypeError): raise HTTPException(422, "Invalid photo analysis")
    if db.get(UserInformation, user_id) is None: raise HTTPException(404, "User not found")
    def receipt(existing):
        if (existing.user_id, existing.sha256, existing.created_at, existing.file_name) != (user_id, digest, created_at, file_name):
            raise HTTPException(409, "Photo identity has different owner or input")
        if analysis_json is not None and existing.analysis_json not in (None, analysis_json):
            raise HTTPException(409, "Photo identity has different analysis")
        if existing.analysis_json is None and analysis_json is not None:
            # An imported original may acquire its first analysis; never replace acknowledged content.
            changed = db.query(PhotoSnapshot).filter(PhotoSnapshot.id == id, PhotoSnapshot.analysis_json.is_(None)).update(
                {PhotoSnapshot.analysis_json: analysis_json}, synchronize_session=False)
            db.commit()
            db.refresh(existing)
            if not changed and existing.analysis_json != analysis_json:
                raise HTTPException(409, "Photo identity has different analysis")
        return summary(existing)
    existing = db.get(PhotoSnapshot, id)
    if existing is not None: return receipt(existing)
    photo = PhotoSnapshot(id=id, user_id=user_id, created_at=created_at, file_name=file_name,
        mime_type=mime, sha256=digest, byte_size=len(body), body=body, analysis_json=analysis_json)
    db.add(photo)
    try: db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.get(PhotoSnapshot, id)
        if existing is None: raise
        return receipt(existing)
    db.refresh(photo)
    return summary(photo)


@router.get("/photos/calendar/dates", response_model=list[str])
def photo_dates(user_id: int, start_date: date, end_date: date, db: Session = Depends(get_db)):
    if not 0 < (end_date - start_date).days <= 62: raise HTTPException(422, "Invalid calendar range")
    rows = db.query(func.date(PhotoSnapshot.created_at)).filter(PhotoSnapshot.user_id == user_id,
        PhotoSnapshot.created_at >= datetime.combine(start_date, time.min),
        PhotoSnapshot.created_at < datetime.combine(end_date, time.min)).distinct().all()
    return sorted(str(row[0]) for row in rows)


@router.get("/photos", response_model=list[PhotoSummary])
def photos(user_id: int, limit: int = Query(100, ge=1, le=100), target_date: Optional[date] = None,
           before_created_at: Optional[datetime] = None, before_id: Optional[str] = None, db: Session = Depends(get_db)):
    if (before_created_at is None) != (before_id is None): raise HTTPException(422, "Use a complete photo cursor")
    # Presence is selected without loading either large column into a calendar request.
    rows = db.query(PhotoSnapshot, PhotoSnapshot.analysis_json.isnot(None)).options(
        defer(PhotoSnapshot.body), defer(PhotoSnapshot.analysis_json)).filter(PhotoSnapshot.user_id == user_id)
    if target_date is not None:
        start = datetime.combine(target_date, time.min)
        rows = rows.filter(PhotoSnapshot.created_at >= start, PhotoSnapshot.created_at < start + timedelta(days=1))
    if before_created_at is not None:
        boundary = utc_naive(before_created_at)
        rows = rows.filter(or_(PhotoSnapshot.created_at < boundary,
            and_(PhotoSnapshot.created_at == boundary, PhotoSnapshot.id < before_id)))
    result = []
    for photo, analyzed in rows.order_by(PhotoSnapshot.created_at.desc(), PhotoSnapshot.id.desc()).limit(limit).all():
        # Avoid an ORM deferred-column fetch for each summary.
        result.append(PhotoSummary(id=photo.id, user_id=photo.user_id, created_at=photo.created_at,
            file_name=photo.file_name, mime_type=photo.mime_type, sha256=photo.sha256, byte_size=photo.byte_size,
            analyzed=analyzed, image_url=f"/api/v1/photos/{photo.id}/image?user_id={photo.user_id}"))
    return result


@router.get("/photos/{photo_id}/image")
def photo_image(photo_id: str, user_id: int, db: Session = Depends(get_db)):
    photo = owned_photo(db, photo_id, user_id, with_image=True)
    return Response(photo.body, media_type=photo.mime_type, headers={"ETag": f'"{photo.sha256}"', "Cache-Control": "private, max-age=86400"})


@router.get("/photos/{photo_id}/analysis")
def photo_analysis(photo_id: str, user_id: int, db: Session = Depends(get_db)):
    photo = owned_photo(db, photo_id, user_id)
    if photo.analysis_json is None: raise HTTPException(404, "Historical analysis unavailable")
    return {"id": photo.id, "user_id": photo.user_id, "created_at": photo.created_at, "analysis": json.loads(photo.analysis_json)}

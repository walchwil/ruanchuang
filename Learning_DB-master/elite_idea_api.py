"""Owned Elite Ideas history, bounded date reads and durable image retrieval."""

import base64
import binascii
from datetime import datetime, timezone
import hashlib
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, defer

from database import EliteIdeaSnapshot, EliteIdeaImageAsset, UserInformation, get_db

router = APIRouter()
MAX_IMAGE_BYTES = 15 * 1024 * 1024


class IdeaSummary(BaseModel):
    id: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    user_id: int
    created_at: datetime
    updated_at: Optional[datetime] = None
    category: str
    title: str
    description: str
    history_version: int = 1

    @field_validator("created_at")
    @classmethod
    def normalize_utc(cls, value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value

    class Config:
        from_attributes = True


class IdeaPayload(IdeaSummary):
    instances: list[dict] = Field(..., max_length=100)


def owned_idea(db, idea_id, user_id):
    idea = db.query(EliteIdeaSnapshot).filter_by(id=idea_id, user_id=user_id).first()
    if idea is None:
        raise HTTPException(404, "Elite idea not found")
    return idea


def response_payload(idea):
    instances = []
    for index, original in enumerate(idea.instances):
        instance = {k: v for k, v in original.items() if k not in {"image_asset_id", "image_sha256"}}
        if original.get("image_asset_id"):
            instance["image_url"] = f"/api/v1/elite-ideas/{idea.id}/images/{index}?user_id={idea.user_id}"
            instance["image_sha256"] = original["image_asset_id"]
        instances.append(instance)
    return IdeaPayload.model_validate({
        "id": idea.id, "user_id": idea.user_id, "created_at": idea.created_at,
        "updated_at": idea.updated_at,
        "category": idea.category, "title": idea.title, "description": idea.description,
        "instances": instances,
    })


def decode_image(data_url):
    if not isinstance(data_url, str) or not data_url.startswith("data:"):
        raise HTTPException(422, "Invalid image data URL")
    header, separator, encoded = data_url.partition(",")
    mime_type = header.removeprefix("data:").removesuffix(";base64")
    if not separator or header != f"data:{mime_type};base64" or mime_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(422, "Unsupported image data URL")
    if len(encoded) > ((MAX_IMAGE_BYTES + 2) // 3) * 4:
        raise HTTPException(413, "Elite image is too large")
    try:
        body = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(422, "Invalid image encoding")
    signatures = {
        "image/png": body.startswith(b"\x89PNG\r\n\x1a\n"),
        "image/jpeg": body.startswith(b"\xff\xd8\xff"),
        "image/webp": body.startswith(b"RIFF") and body[8:12] == b"WEBP",
    }
    if len(body) > MAX_IMAGE_BYTES or not signatures[mime_type]:
        raise HTTPException(422, "Image type does not match its body")
    return mime_type, body


@router.post("/elite-ideas", response_model=IdeaPayload)
def save_idea(payload: IdeaPayload, db: Session = Depends(get_db)):
    existing = db.query(EliteIdeaSnapshot).filter_by(id=payload.id).with_for_update().first()
    if existing is not None:
        if existing.user_id != payload.user_id:
            raise HTTPException(409, "Elite idea belongs to another user")
    if db.get(UserInformation, payload.user_id) is None:
        raise HTTPException(404, "User not found")
    instances = []
    assets = {}
    total_image_bytes = 0
    for index, original in enumerate(payload.instances):
        instance = {k: v for k, v in original.items() if k not in {"local_image_path", "image_data_url", "image_asset_id", "image_sha256"}}
        if existing is not None:
            if index >= len(existing.instances):
                continue
            stored = existing.instances[index]
            # Retrying an old snapshot cannot overwrite text or replace an acknowledged image.
            if stored.get("image_asset_id") or any(stored.get(key) != instance.get(key) for key in ("title", "description")):
                instances.append(stored)
                continue
            instance = dict(stored)
        data_url = original.get("image_data_url")
        if data_url:
            mime_type, body = decode_image(data_url)
            total_image_bytes += len(body)
            if total_image_bytes > 60 * 1024 * 1024:
                raise HTTPException(413, "Elite idea images exceed the upload budget")
            asset_id = hashlib.sha256(body).hexdigest()
            assets[asset_id] = (mime_type, body)
            instance["image_asset_id"] = asset_id
        instances.append(instance)
    if existing is not None:
        instances.extend(existing.instances[len(instances):])
        if instances == existing.instances:
            return response_payload(existing)
    try:
        for asset_id, (mime_type, body) in assets.items():
            if db.get(EliteIdeaImageAsset, asset_id) is None:
                # A concurrent card can insert the same content; isolate that collision from the snapshot.
                try:
                    with db.begin_nested():
                        db.add(EliteIdeaImageAsset(id=asset_id, mime_type=mime_type, body=body))
                        db.flush()
                except IntegrityError:
                    pass
        if existing is not None:
            idea = existing
            idea.instances = instances
            idea.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        else:
            idea = EliteIdeaSnapshot(**payload.model_dump(exclude={"instances", "updated_at", "history_version"}), instances=instances)
            db.add(idea)
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.get(EliteIdeaSnapshot, payload.id)
        if existing is None:
            raise
        if existing.user_id != payload.user_id:
            raise HTTPException(409, "Elite idea belongs to another user")
        return response_payload(existing)
    db.refresh(idea)
    return response_payload(idea)


@router.get("/elite-ideas", response_model=list[IdeaSummary])
def list_ideas(
    user_id: int, skip: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
    start_at: Optional[datetime] = None, end_at: Optional[datetime] = None,
    cursor_created_at: Optional[datetime] = None, cursor_id: Optional[str] = None,
    db: Session = Depends(get_db),
):
    if (cursor_created_at is None) != (cursor_id is None) or (cursor_id is not None and skip):
        raise HTTPException(422, "Use a complete cursor without skip")
    query = db.query(EliteIdeaSnapshot).options(defer(EliteIdeaSnapshot.instances)).filter_by(user_id=user_id)
    def utc_naive(value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if start_at is not None:
        query = query.filter(EliteIdeaSnapshot.created_at >= utc_naive(start_at))
    if end_at is not None:
        query = query.filter(EliteIdeaSnapshot.created_at < utc_naive(end_at))
    if start_at is not None and end_at is not None and utc_naive(start_at) >= utc_naive(end_at):
        raise HTTPException(422, "Elite date interval must be increasing")
    if cursor_created_at is not None:
        boundary = utc_naive(cursor_created_at)
        query = query.filter(or_(EliteIdeaSnapshot.created_at < boundary,
            and_(EliteIdeaSnapshot.created_at == boundary, EliteIdeaSnapshot.id < cursor_id)))
    return query.order_by(EliteIdeaSnapshot.created_at.desc(), EliteIdeaSnapshot.id.desc()).offset(skip).limit(limit).all()


@router.get("/elite-ideas/{idea_id}", response_model=IdeaPayload)
def get_idea(idea_id: str, user_id: int, db: Session = Depends(get_db)):
    return response_payload(owned_idea(db, idea_id, user_id))


@router.get("/elite-ideas/{idea_id}/images/{image_index}")
def get_image(idea_id: str, image_index: int, user_id: int, db: Session = Depends(get_db)):
    idea = owned_idea(db, idea_id, user_id)
    if not 0 <= image_index < len(idea.instances):
        raise HTTPException(404, "Elite image not found")
    asset_id = idea.instances[image_index].get("image_asset_id")
    asset = db.get(EliteIdeaImageAsset, asset_id) if asset_id else None
    if asset is None:
        raise HTTPException(404, "Elite image not found")
    return Response(asset.body, media_type=asset.mime_type, headers={
        "Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff",
    })

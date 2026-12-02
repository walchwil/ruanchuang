"""Owned classroom preference snapshots with optimistic revision checks."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import ClassroomPreferenceProfile, UserInformation, get_db
from knowledge_tree.personalization import (
    ClassroomPreferences, ClassroomProfileSnapshot, ClassroomProfileWrite,
)

router = APIRouter()


def _snapshot(user_id, row):
    return ClassroomProfileSnapshot(
        user_id=user_id, revision=row.revision if row else 0,
        preferences=ClassroomPreferences(**row.preferences) if row else ClassroomPreferences(),
        updated_at=row.updated_at if row else None,
    )


@router.get("/classroom/profile", response_model=ClassroomProfileSnapshot)
def get_classroom_profile(user_id: int = Query(..., ge=1), db: Session = Depends(get_db)):
    if db.get(UserInformation, user_id) is None:
        raise HTTPException(404, "User not found")
    return _snapshot(user_id, db.get(ClassroomPreferenceProfile, user_id))


@router.put("/classroom/profile", response_model=ClassroomProfileSnapshot)
def put_classroom_profile(body: ClassroomProfileWrite, db: Session = Depends(get_db)):
    if db.get(UserInformation, body.user_id) is None:
        raise HTTPException(404, "User not found")
    values = body.preferences.model_dump(exclude_none=True)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if body.expected_revision == 0:
        db.add(ClassroomPreferenceProfile(
            user_id=body.user_id, revision=1, preferences=values, updated_at=now,
        ))
    else:
        changed = db.query(ClassroomPreferenceProfile).filter_by(
            user_id=body.user_id, revision=body.expected_revision,
        ).update({"revision": body.expected_revision + 1, "preferences": values,
                  "updated_at": now}, synchronize_session=False)
        if changed != 1:
            db.rollback()
            raise HTTPException(409, "Profile changed; reload before editing")
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Profile changed; reload before editing")
    return ClassroomProfileSnapshot(
        user_id=body.user_id, revision=body.expected_revision + 1,
        preferences=ClassroomPreferences(**values), updated_at=now,
    )

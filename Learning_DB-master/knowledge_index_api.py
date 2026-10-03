"""Transactional desired state for recoverable knowledge-tree vector indexes."""
import hashlib
import json
import os
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Header
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import KnowledgeMap, KnowledgeMapIndexState, UserInformation, get_db

router = APIRouter()


def require_index_service(x_internal_token: Optional[str] = Header(None)):
    configured = os.getenv("LEARNING_DB_INTERNAL_TOKEN", "")
    if not configured:
        raise HTTPException(503, "Index service credential is not configured")
    if not x_internal_token or not secrets.compare_digest(configured, x_internal_token):
        raise HTTPException(401, "Index service credential required")


def tree_revision(body):
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def enqueue_map_index(item, db, *, deleted=False, owner=None):
    """Called inside the existing map transaction, never guesses an unknown owner."""
    user_id = item.user_id if owner is None else owner
    if type(user_id) is not int or user_id <= 0:
        return
    revision = tree_revision(item.map_json)
    if deleted:
        revision = hashlib.sha256(f"deleted|{item.id}|{user_id}|{revision}".encode()).hexdigest()
    state = db.get(KnowledgeMapIndexState, (item.id, user_id), with_for_update=True)
    if state is None:
        state = KnowledgeMapIndexState(map_id=item.id, user_id=user_id, desired_revision=revision, deleted=deleted)
        db.add(state)
    else:
        state.desired_revision = revision
        state.deleted = deleted


class IndexJob(BaseModel):
    protocol_version: int = 1
    map_id: int
    user_id: int
    revision: str
    deleted: bool
    tree: Optional[dict] = None


class IndexAcknowledgement(BaseModel):
    user_id: int = Field(..., ge=1)
    revision: str = Field(..., pattern=r"^[a-f0-9]{64}$")
    deleted: bool


def index_job(state, db):
    tree = None
    if not state.deleted:
        item = db.get(KnowledgeMap, state.map_id)
        if item is not None and item.user_id == state.user_id and isinstance(item.map_json, dict) and tree_revision(item.map_json) == state.desired_revision:
            tree = item.map_json
    # Missing/invalid input is not a deletion. Retain it for a later repair.
    return IndexJob(map_id=state.map_id, user_id=state.user_id, revision=state.desired_revision,
        deleted=state.deleted, tree=tree)


@router.get("/knowledge-map-index/pending", response_model=list[IndexJob], dependencies=[Depends(require_index_service)])
def pending_index_jobs(after_id: int = Query(0, ge=0), after_user_id: int = Query(0, ge=0),
    limit: int = Query(10, ge=1, le=100), audit: bool = False, db: Session = Depends(get_db)):
    # Backfill only owned persisted maps. Each request examines one bounded missing-state window.
    missing = db.query(KnowledgeMap).join(UserInformation, KnowledgeMap.user_id == UserInformation.id).outerjoin(
        KnowledgeMapIndexState, and_(KnowledgeMapIndexState.map_id == KnowledgeMap.id,
            KnowledgeMapIndexState.user_id == KnowledgeMap.user_id)).filter(
        KnowledgeMap.id > after_id, KnowledgeMap.user_id > 0, KnowledgeMapIndexState.map_id.is_(None)
    ).order_by(KnowledgeMap.id).limit(limit).all()
    for item in missing:
        try:
            with db.begin_nested():
                # Re-read the source under its row lock; do not replace a concurrent mutation's job.
                db.refresh(item, with_for_update=True)
                if item.user_id and item.user_id > 0 and db.get(KnowledgeMapIndexState, (item.id, item.user_id), with_for_update=True) is None:
                    enqueue_map_index(item, db)
                db.flush()
        except IntegrityError:
            # Another scan or map mutation won. Do not overwrite its desired revision.
            pass
    db.commit()
    query = db.query(KnowledgeMapIndexState).filter(or_(KnowledgeMapIndexState.map_id > after_id,
        and_(KnowledgeMapIndexState.map_id == after_id, KnowledgeMapIndexState.user_id > after_user_id)))
    if not audit:
        query = query.filter(or_(KnowledgeMapIndexState.acknowledged_revision.is_(None),
            KnowledgeMapIndexState.acknowledged_revision != KnowledgeMapIndexState.desired_revision))
    rows = query.order_by(KnowledgeMapIndexState.map_id, KnowledgeMapIndexState.user_id).limit(limit).all()
    return [index_job(state, db) for state in rows]


@router.get("/knowledge-map-index/{map_id}", response_model=IndexJob, dependencies=[Depends(require_index_service)])
def current_index_job(map_id: int, user_id: int = Query(..., ge=1), db: Session = Depends(get_db)):
    state = db.get(KnowledgeMapIndexState, (map_id, user_id))
    if state is None:
        raise HTTPException(404, "Index job not found for this account")
    return index_job(state, db)


@router.post("/knowledge-map-index/{map_id}/ack", dependencies=[Depends(require_index_service)])
def acknowledge_index(map_id: int, receipt: IndexAcknowledgement, db: Session = Depends(get_db)):
    state = db.get(KnowledgeMapIndexState, (map_id, receipt.user_id))
    if state is None:
        raise HTTPException(404, "Index job not found for this account")
    if not receipt.deleted:
        item = db.get(KnowledgeMap, map_id)
        if item is None or item.user_id != receipt.user_id or not isinstance(item.map_json, dict) or tree_revision(item.map_json) != receipt.revision:
            raise HTTPException(409, "Index source is missing, changed or invalid; job retained")
    updated = db.query(KnowledgeMapIndexState).filter_by(map_id=map_id, user_id=receipt.user_id,
        desired_revision=receipt.revision, deleted=receipt.deleted).update(
            {KnowledgeMapIndexState.acknowledged_revision: receipt.revision}, synchronize_session=False)
    if not updated:
        db.rollback()
        raise HTTPException(409, "Index result is stale; current source still requires indexing")
    db.commit()
    return {"protocol_version": 1, "map_id": map_id, "user_id": receipt.user_id,
        "revision": receipt.revision, "deleted": receipt.deleted}

"""Maps HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, defer
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from database import get_db
from database import UserInformation, SourceDocument, KnowledgeMap, MapInteractionLog, MapCognitiveSnapshot, KnowledgeMapRequest
from typing import List, Optional
from datetime import datetime, timezone
import hashlib
import json
from knowledge_index_api import enqueue_map_index
from api_schemas import KnowledgeMapCreate, KnowledgeMapResponse, KnowledgeMapSummaryResponse, KnowledgeMapUpdate, MapCognitiveSnapshotCreate, MapCognitiveSnapshotResponse, MapCognitiveSnapshotUpdate, MapInteractionLogCreate, MapInteractionLogResponse, MapInteractionLogUpdate

router = APIRouter()

@router.get("/knowledge-map-requests/{client_request_id}", response_model=KnowledgeMapResponse)
def get_knowledge_map_request(client_request_id: str, user_id: int = Query(..., ge=1), db: Session = Depends(get_db)):
    receipt = db.get(KnowledgeMapRequest, (user_id, client_request_id))
    if receipt is None:
        raise HTTPException(404, "Knowledge map request not found")
    return _knowledge_map_from_receipt(receipt, db)


@router.post("/knowledge-maps", response_model=KnowledgeMapResponse)
def create_knowledge_map(km: KnowledgeMapCreate, db: Session = Depends(get_db)):
    receipt_key = (km.user_id, km.client_request_id)
    if km.client_request_id is not None:
        if km.user_id is None:
            raise HTTPException(status_code=422, detail="user_id is required with client_request_id")
        if db.get(UserInformation, km.user_id) is None:
            raise HTTPException(status_code=404, detail="User not found")
        receipt = db.get(KnowledgeMapRequest, receipt_key)
        if receipt is not None:
            return _knowledge_map_receipt_with_source(receipt, km, db)
        _validate_map_source(km, db)
    db_km = KnowledgeMap(**km.model_dump(exclude={"client_request_id"}))
    _refresh_map_summary(db_km)
    db.add(db_km)
    try:
        db.flush()
        enqueue_map_index(db_km, db)
        if km.client_request_id is not None:
            db.add(KnowledgeMapRequest(
                user_id=km.user_id, client_request_id=km.client_request_id,
                knowledge_map_id=db_km.id,
            ))
        # The map and receipt commit together. A competing retry loses on the primary key.
        db.commit()
    except IntegrityError:
        db.rollback()
        receipt = db.get(KnowledgeMapRequest, receipt_key) if km.client_request_id is not None else None
        if receipt is None:
            raise
        return _knowledge_map_receipt_with_source(receipt, km, db)
    db.refresh(db_km)
    return db_km


def _knowledge_map_from_receipt(receipt: KnowledgeMapRequest, db: Session):
    tree = db.get(KnowledgeMap, receipt.knowledge_map_id) if receipt.knowledge_map_id is not None else None
    if tree is None:
        # Retain the receipt on deletion so a late upload retry cannot resurrect the tree.
        raise HTTPException(status_code=410, detail="Knowledge map was deleted")
    if tree.user_id != receipt.user_id:
        raise HTTPException(status_code=409, detail="Knowledge map owner changed")
    return tree


def _validate_map_source(km, db):
    if km.source_doc_id is None:
        return
    source = db.get(SourceDocument, km.source_doc_id)
    if source is None or source.user_id != km.user_id:
        raise HTTPException(404, "Source document not found for this account")


def _knowledge_map_receipt_with_source(receipt, km, db):
    tree = _knowledge_map_from_receipt(receipt, db)
    if tree.source_doc_id is None and km.source_doc_id is not None:
        _validate_map_source(km, db)
        # Only fill a missing link; preserve concurrent edits and a known document association.
        db.query(KnowledgeMap).filter(KnowledgeMap.id == tree.id, KnowledgeMap.user_id == km.user_id,
            KnowledgeMap.source_doc_id.is_(None)).update({KnowledgeMap.source_doc_id: km.source_doc_id}, synchronize_session=False)
        db.commit()
        db.refresh(tree)
    return tree


def _count_tree_nodes(node) -> int:
    """统计知识树节点数；旧数据结构异常时仍返回可用的摘要。"""
    pending, count = [node], 0
    while pending:
        current = pending.pop()
        if not isinstance(current, dict): continue
        count += 1
        children = current.get("children")
        if isinstance(children, list): pending.extend(children)
    return count


def _map_projection(body):
    tree = body if isinstance(body, dict) else {}
    return {"title": next((tree.get(key) for key in ("title", "name") if isinstance(tree.get(key), str) and tree[key]), None),
        "summary": tree.get("summary") if isinstance(tree.get("summary"), str) else None,
        "node_count": _count_tree_nodes(body), "summary_ready": True,
        "server_revision": hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()}


def _refresh_map_summary(item):
    for field, value in _map_projection(item.map_json).items(): setattr(item, field, value)


def _backfill_map_summary(item, db, *, with_body=False):
    projection = _map_projection(item.map_json)
    changed = db.query(KnowledgeMap).filter(KnowledgeMap.id == item.id, KnowledgeMap.summary_ready == False).update(
        projection, synchronize_session=False)
    if changed:
        for field, value in projection.items(): set_committed_value(item, field, value)
    else:
        # A concurrent PUT already computed the new projection. A locking read sees it on MySQL too.
        db.refresh(item, attribute_names=None if with_body else list(projection), with_for_update=True)
    if not with_body: db.expire(item, ["map_json"])


@router.get(
    "/knowledge-maps/summary",
    response_model=List[KnowledgeMapSummaryResponse],
)
def get_knowledge_map_summaries(
    user_id: Optional[int] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    before_created_at: Optional[datetime] = None,
    before_id: Optional[int] = Query(None, ge=1),
    db: Session = Depends(get_db),
):
    """返回知识树列表所需的元数据，不下发完整 map_json。"""
    if before_created_at is not None and before_id is None:
        raise HTTPException(422, "Knowledge map cursor requires before_id")
    query = db.query(KnowledgeMap, SourceDocument.file_name).outerjoin(
        SourceDocument, KnowledgeMap.source_doc_id == SourceDocument.id).options(defer(KnowledgeMap.map_json))
    if user_id is not None:
        query = query.filter(KnowledgeMap.user_id == user_id)

    if before_id is not None:
        if before_created_at is None:
            # SQL DESC places old rows with NULL timestamps last; they still need complete pagination.
            query = query.filter(KnowledgeMap.created_at.is_(None), KnowledgeMap.id < before_id)
        else:
            boundary = before_created_at.astimezone(timezone.utc).replace(tzinfo=None) if before_created_at.tzinfo else before_created_at
            query = query.filter(or_(KnowledgeMap.created_at < boundary, KnowledgeMap.created_at.is_(None),
                and_(KnowledgeMap.created_at == boundary, KnowledgeMap.id < before_id)))
    maps = query.order_by(KnowledgeMap.created_at.desc(), KnowledgeMap.id.desc()).offset(skip).limit(limit).all()
    result = []
    backfilled = False
    for item, file_name in maps:
        if not item.summary_ready:
            # Backfill only the requested legacy page once. Later list reads do not load large JSON.
            _backfill_map_summary(item, db)
            backfilled = True
        result.append(
            KnowledgeMapSummaryResponse(
                id=item.id,
                user_id=item.user_id,
                source_doc_id=item.source_doc_id,
                file_name=file_name,
                title=item.title,
                node_count=item.node_count,
                summary=item.summary,
                created_at=item.created_at,
                server_revision=item.server_revision,
            )
        )
    if backfilled: db.commit()
    return result


@router.get("/knowledge-maps/{km_id}", response_model=KnowledgeMapResponse)
def get_knowledge_map(km_id: int, user_id: Optional[int] = Query(None), db: Session = Depends(get_db)):
    query = db.query(KnowledgeMap).filter(KnowledgeMap.id == km_id)
    if user_id is not None:
        query = query.filter(KnowledgeMap.user_id == user_id)
    db_km = query.first()
    if db_km is None:
        raise HTTPException(status_code=404, detail="Knowledge map not found")
    if not db_km.summary_ready:
        _backfill_map_summary(db_km, db, with_body=True)
        db.commit()
    return db_km


@router.get("/knowledge-maps", response_model=List[KnowledgeMapResponse])
def get_knowledge_maps(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=100),
    user_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
):
    query = db.query(KnowledgeMap).order_by(KnowledgeMap.created_at.desc(), KnowledgeMap.id.desc())
    if user_id is not None:
        query = query.filter(KnowledgeMap.user_id == user_id)
    kmaps = query.offset(skip).limit(limit).all()
    return kmaps


@router.put("/knowledge-maps/{km_id}", response_model=KnowledgeMapResponse)
def update_knowledge_map(km_id: int, km: KnowledgeMapUpdate, db: Session = Depends(get_db)):
    db_km = db.query(KnowledgeMap).filter(KnowledgeMap.id == km_id).with_for_update().first()
    if db_km is None:
        raise HTTPException(status_code=404, detail="Knowledge map not found")
    if "user_id" in km.model_fields_set and km.user_id != db_km.user_id:
        enqueue_map_index(db_km, db, deleted=True)

    for key, value in km.dict(exclude_unset=True).items():
        setattr(db_km, key, value)
    if "map_json" in km.model_fields_set or not db_km.summary_ready:
        _refresh_map_summary(db_km)
    enqueue_map_index(db_km, db)

    db.commit()
    db.refresh(db_km)
    return db_km


@router.delete("/knowledge-maps/{km_id}")
def delete_knowledge_map(km_id: int, db: Session = Depends(get_db)):
    db_km = db.query(KnowledgeMap).filter(KnowledgeMap.id == km_id).with_for_update().first()
    if db_km is None:
        raise HTTPException(status_code=404, detail="Knowledge map not found")
    enqueue_map_index(db_km, db, deleted=True)

    db.query(KnowledgeMapRequest).filter(KnowledgeMapRequest.knowledge_map_id == km_id).update(
        {"knowledge_map_id": None}, synchronize_session=False
    )
    db.delete(db_km)
    db.commit()
    return {"message": "Knowledge map deleted successfully"}


@router.post("/map-interaction-logs", response_model=MapInteractionLogResponse)
def create_map_interaction_log(log: MapInteractionLogCreate, db: Session = Depends(get_db)):
    db_log = MapInteractionLog(**log.dict())
    db.add(db_log)
    db.commit()
    db.refresh(db_log)
    return db_log


@router.get("/map-interaction-logs/{log_id}", response_model=MapInteractionLogResponse)
def get_map_interaction_log(log_id: int, db: Session = Depends(get_db)):
    db_log = db.query(MapInteractionLog).filter(MapInteractionLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Map interaction log not found")
    return db_log


@router.get("/map-interaction-logs", response_model=List[MapInteractionLogResponse])
def get_map_interaction_logs(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    logs = db.query(MapInteractionLog).offset(skip).limit(limit).all()
    return logs


@router.put("/map-interaction-logs/{log_id}", response_model=MapInteractionLogResponse)
def update_map_interaction_log(log_id: int, log: MapInteractionLogUpdate, db: Session = Depends(get_db)):
    db_log = db.query(MapInteractionLog).filter(MapInteractionLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Map interaction log not found")

    for key, value in log.dict(exclude_unset=True).items():
        setattr(db_log, key, value)

    db.commit()
    db.refresh(db_log)
    return db_log


@router.delete("/map-interaction-logs/{log_id}")
def delete_map_interaction_log(log_id: int, db: Session = Depends(get_db)):
    db_log = db.query(MapInteractionLog).filter(MapInteractionLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Map interaction log not found")

    db.delete(db_log)
    db.commit()
    return {"message": "Map interaction log deleted successfully"}


@router.post("/map-cognitive-snapshots", response_model=MapCognitiveSnapshotResponse)
def create_map_cognitive_snapshot(snapshot: MapCognitiveSnapshotCreate, db: Session = Depends(get_db)):
    db_snapshot = MapCognitiveSnapshot(**snapshot.dict())
    db.add(db_snapshot)
    db.commit()
    db.refresh(db_snapshot)
    return db_snapshot


@router.get("/map-cognitive-snapshots/{snapshot_id}", response_model=MapCognitiveSnapshotResponse)
def get_map_cognitive_snapshot(snapshot_id: int, db: Session = Depends(get_db)):
    db_snapshot = db.query(MapCognitiveSnapshot).filter(MapCognitiveSnapshot.id == snapshot_id).first()
    if db_snapshot is None:
        raise HTTPException(status_code=404, detail="Map cognitive snapshot not found")
    return db_snapshot


@router.get("/map-cognitive-snapshots", response_model=List[MapCognitiveSnapshotResponse])
def get_map_cognitive_snapshots(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    snapshots = db.query(MapCognitiveSnapshot).offset(skip).limit(limit).all()
    return snapshots


@router.put("/map-cognitive-snapshots/{snapshot_id}", response_model=MapCognitiveSnapshotResponse)
def update_map_cognitive_snapshot(snapshot_id: int, snapshot: MapCognitiveSnapshotUpdate, db: Session = Depends(get_db)):
    db_snapshot = db.query(MapCognitiveSnapshot).filter(MapCognitiveSnapshot.id == snapshot_id).first()
    if db_snapshot is None:
        raise HTTPException(status_code=404, detail="Map cognitive snapshot not found")

    for key, value in snapshot.dict(exclude_unset=True).items():
        setattr(db_snapshot, key, value)

    db.commit()
    db.refresh(db_snapshot)
    return db_snapshot


@router.delete("/map-cognitive-snapshots/{snapshot_id}")
def delete_map_cognitive_snapshot(snapshot_id: int, db: Session = Depends(get_db)):
    db_snapshot = db.query(MapCognitiveSnapshot).filter(MapCognitiveSnapshot.id == snapshot_id).first()
    if db_snapshot is None:
        raise HTTPException(status_code=404, detail="Map cognitive snapshot not found")

    db.delete(db_snapshot)
    db.commit()
    return {"message": "Map cognitive snapshot deleted successfully"}

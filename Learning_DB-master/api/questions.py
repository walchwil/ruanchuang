"""Questions HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from database import get_db
from database import UserInformation, KnowledgeTreeSession, KnowledgeTreeQuestion, KnowledgeTreeQuestionRequest, KnowledgeMap, KnowledgeMapRequest
from typing import List, Optional
from datetime import datetime, timezone
import hashlib
import json
from question_provenance import digest, sql_session_key, local_map_request_id as _local_map_request_id
from api_schemas import KnowledgeTreeQuestionCreate, KnowledgeTreeQuestionResponse, KnowledgeTreeSessionResponse, KnowledgeTreeSessionUpsert

router = APIRouter()


def _bind_session_origin(session, original):
    raw = original["session_id"]
    receipt = _local_map_request_id(raw, original["user_id"], original.get("map_id"))
    if session.archive_session_id is not None and (session.archive_session_id != raw or session.archive_map_request_id != receipt):
        raise HTTPException(409, "Original session identity is immutable")
    session.archive_session_id, session.archive_map_request_id = raw, receipt


@router.get("/knowledge-tree/scopes")
def linked_question_scopes(session_id: str, user_id: int = Query(..., ge=1), tree_id: str = Query(...),
    map_id: Optional[int] = Query(None, ge=1), include_trajectory: bool = False, db: Session = Depends(get_db)):
    scope = {"user_id": user_id, "tree_id": tree_id, "map_id": map_id, "session_id": session_id}
    receipt_id = _local_map_request_id(session_id, user_id, map_id)
    if receipt_id:
        receipt = db.get(KnowledgeMapRequest, (user_id, receipt_id))
        if receipt is None: return {"version": 1, "scope": scope, "scopes": [scope], "proofs": []}
        map_id = receipt.knowledge_map_id
    elif session_id != f"tree_chat_server_{map_id}_{user_id}" or map_id is None:
        return {"version": 1, "scope": scope, "scopes": [scope], "proofs": []}
    owned_map = db.query(KnowledgeMap.id).filter_by(id=map_id, user_id=user_id).first() if map_id else None
    if owned_map is None: raise HTTPException(410, "Linked knowledge map no longer exists for this account")
    canonical = {**scope, "map_id": map_id, "session_id": f"tree_chat_server_{map_id}_{user_id}"}
    scopes, proofs = [scope], []
    if canonical != scope: scopes.append(canonical)
    if receipt_id: proofs.append({"session_id": session_id, "client_request_id": receipt_id})
    origins = db.query(KnowledgeTreeSession.archive_session_id, KnowledgeTreeSession.archive_map_request_id).join(
        KnowledgeMapRequest, (KnowledgeMapRequest.user_id == KnowledgeTreeSession.user_id) &
        (KnowledgeMapRequest.client_request_id == KnowledgeTreeSession.archive_map_request_id)).filter(
        KnowledgeTreeSession.user_id == user_id, KnowledgeTreeSession.tree_id == tree_id,
        KnowledgeMapRequest.knowledge_map_id == map_id).all()
    for raw, origin in origins:
        if _local_map_request_id(raw, user_id) != origin: raise HTTPException(409, "Invalid stored map/session provenance")
        member = {**scope, "map_id": None, "session_id": raw}
        if member not in scopes: scopes.append(member)
        proof = {"session_id": raw, "client_request_id": origin}
        if proof not in proofs: proofs.append(proof)
    keys = []
    for member in scopes:
        raw = member["session_id"]
        scoped = sql_session_key(member)
        keys.extend([raw, scoped])
    sessions = db.query(KnowledgeTreeSession).filter(KnowledgeTreeSession.session_id.in_(keys),
        KnowledgeTreeSession.user_id == user_id, KnowledgeTreeSession.tree_id == tree_id).all()
    cutoff = max((item.cleared_at for item in sessions if item.cleared_at), default=None)
    recent = []
    if include_trajectory and sessions:
        rows = db.query(KnowledgeTreeQuestion).filter(KnowledgeTreeQuestion.session_id.in_([item.id for item in sessions]),
            KnowledgeTreeQuestion.user_id == user_id, KnowledgeTreeQuestion.tree_id == tree_id)
        if cutoff: rows = rows.filter(KnowledgeTreeQuestion.created_at > cutoff)
        recent = [_question_payload(item) for item in reversed(rows.order_by(KnowledgeTreeQuestion.created_at.desc(),
            KnowledgeTreeQuestion.id.desc()).limit(10).all())]
    return {"version": 1, "scope": scope, "scopes": scopes, "proofs": proofs, "map_id": map_id,
        "recent_questions": recent, "cleared_before": cutoff.isoformat() if cutoff else None}


def _archive_origin(payload):
    original = payload.archive_request
    client_id = payload.archive_client_request_id
    if original is None and client_id is None: return None
    if original is None or client_id is None or payload.client_request_id is None:
        raise HTTPException(400, "Incomplete original question identity")
    scope = {key: original.get(key) for key in ("user_id", "tree_id", "map_id", "session_id")}
    if type(scope["user_id"]) is not int or scope["user_id"] <= 0 or not isinstance(scope["session_id"], str) or not scope["session_id"] or (scope["map_id"] is not None and (type(scope["map_id"]) is not int or scope["map_id"] <= 0)):
        raise HTTPException(400, "Invalid original question scope")
    identity = digest(scope) + "." + digest([scope, client_id])
    scoped = sql_session_key(scope)
    path = original.get("node_path")
    path = " > ".join(path) if isinstance(path, list) and all(isinstance(part, str) for part in path) else path
    if digest(identity) != payload.client_request_id or scoped != payload.session_id or path != payload.node_path or any(
        original.get(key) != getattr(payload, key) for key in ("user_id", "tree_id", "node_id", "node_title", "source", "query")):
        raise HTTPException(409, "Original question does not match its SQL receipt")
    return original


def _receipt_payload(receipt):
    return {"client_request_id": receipt.client_request_id, "request_version": 1,
        "archive_client_request_id": receipt.archive_client_request_id, "archive_request": receipt.archive_request}

def _session_payload(session: KnowledgeTreeSession) -> dict:
    return {
        "id": session.id,
        "session_id": session.session_id,
        "user_id": session.user_id,
        "tree_id": session.tree_id,
        "source": session.source,
        "current_node_id": session.current_node_id,
        "current_node_path": session.current_node_path,
        "current_node_title": session.current_node_title,
        "question_count": session.question_count,
        "started_at": session.started_at,
        "last_active_at": session.last_active_at,
    }


def _question_payload(question: KnowledgeTreeQuestion) -> dict:
    session_key = question.session.session_id if question.session else str(question.session_id)
    return {
        "id": question.id,
        "session_id": session_key,
        "user_id": question.user_id,
        "turn_index": question.turn_index,
        "query": question.query,
        "rewritten_query": question.rewritten_query,
        "tree_id": question.tree_id,
        "node_id": question.node_id,
        "node_path": question.node_path,
        "node_title": question.node_title,
        "retrieved_node_ids": question.retrieved_node_ids,
        "retrieval_latency_ms": question.retrieval_latency_ms,
        "answer": question.answer,
        "source": question.source,
        "created_at": question.created_at,
    }


@router.post("/knowledge-tree/sessions", response_model=KnowledgeTreeSessionResponse)
def upsert_knowledge_tree_session(
    payload: KnowledgeTreeSessionUpsert,
    db: Session = Depends(get_db),
):
    session = (
        db.query(KnowledgeTreeSession)
        .filter(KnowledgeTreeSession.session_id == payload.session_id)
        .first()
    )
    now = datetime.utcnow()
    values = payload.dict(exclude_unset=True)
    if session is None:
        session = KnowledgeTreeSession(
            **values,
            question_count=0,
            started_at=now,
            last_active_at=now,
        )
        db.add(session)
    else:
        if session.user_id != payload.user_id or (payload.tree_id is not None and session.tree_id != payload.tree_id):
            raise HTTPException(409, "Session belongs to a different account or tree")
        for key, value in values.items():
            if value is not None:
                setattr(session, key, value)
        session.last_active_at = now
    db.commit()
    db.refresh(session)
    return _session_payload(session)


@router.get(
    "/knowledge-tree/sessions/{session_id}",
    response_model=KnowledgeTreeSessionResponse,
)
def get_knowledge_tree_session(session_id: str, response: Response, user_id: Optional[int] = Query(None, ge=1),
    tree_id: Optional[str] = None, db: Session = Depends(get_db)):
    session = (
        db.query(KnowledgeTreeSession)
        .filter(KnowledgeTreeSession.session_id == session_id)
        .first()
    )
    if session is None or session.user_id != user_id or (tree_id is not None and session.tree_id != tree_id):
        raise HTTPException(status_code=404, detail="Knowledge tree session not found", headers={"X-Knowledge-Session-Scope": "1", "X-Knowledge-Clear-Receipt": "1"})
    response.headers["X-Knowledge-Session-Scope"] = "1"
    response.headers["X-Knowledge-Clear-Receipt"] = "1"
    return _session_payload(session)


@router.get(
    "/knowledge-tree/sessions/{session_id}/questions",
    response_model=List[KnowledgeTreeQuestionResponse],
)
def get_knowledge_tree_questions(
    session_id: str,
    response: Response,
    limit: int = 20,
    user_id: Optional[int] = Query(None, ge=1),
    tree_id: Optional[str] = None,
    db: Session = Depends(get_db),
):
    limit = max(1, min(limit, 100))
    session = (
        db.query(KnowledgeTreeSession)
        .filter(KnowledgeTreeSession.session_id == session_id)
        .first()
    )
    response.headers["X-Knowledge-Session-Scope"] = "1"
    if session is None or session.user_id != user_id or (tree_id is not None and session.tree_id != tree_id):
        return []
    if session.cleared_at is not None:
        response.headers["X-Knowledge-Cleared-Before"] = session.cleared_at.isoformat()
    questions = (
        db.query(KnowledgeTreeQuestion)
        .filter(KnowledgeTreeQuestion.session_id == session.id)
        .filter(KnowledgeTreeQuestion.user_id == user_id)
        .order_by(KnowledgeTreeQuestion.created_at.desc(), KnowledgeTreeQuestion.id.desc())
        .limit(limit)
        .all()
    )
    return [_question_payload(item) for item in reversed(questions)]


@router.get("/knowledge-tree/sessions/{session_id}/archive")
def archive_questions(session_id: str, user_id: int = Query(..., ge=1), tree_id: str = Query(...),
    node_id: str = Query(...), after_id: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
    db: Session = Depends(get_db)):
    session = db.query(KnowledgeTreeSession).filter_by(session_id=session_id, user_id=user_id, tree_id=tree_id).first()
    if session is None:
        return {"version": 1, "items": [], "cleared_before": None}
    rows = db.query(KnowledgeTreeQuestion).filter_by(session_id=session.id, user_id=user_id, tree_id=tree_id,
        node_id=node_id).filter(KnowledgeTreeQuestion.id > after_id)
    if session.cleared_at is not None:
        rows = rows.filter(KnowledgeTreeQuestion.created_at > session.cleared_at)
    rows = rows.order_by(KnowledgeTreeQuestion.id).limit(limit).all()
    receipts = {receipt.question_id: receipt for receipt in
        db.query(KnowledgeTreeQuestionRequest).filter(KnowledgeTreeQuestionRequest.user_id == user_id,
            KnowledgeTreeQuestionRequest.question_id.in_([item.id for item in rows])).all()}
    return {"version": 1, "items": [{**_question_payload(item), **(_receipt_payload(receipts[item.id]) if item.id in receipts else {"client_request_id": None})} for item in rows],
        "cleared_before": session.cleared_at.isoformat() if session.cleared_at else None}


@router.delete("/knowledge-tree/sessions/{session_id}")
def delete_knowledge_tree_session(session_id: str, response: Response, user_id: Optional[int] = Query(None, ge=1),
    tree_id: Optional[str] = None, cleared_before: Optional[datetime] = None,
    archive_session_id: Optional[str] = Query(None, max_length=255), archive_map_id: Optional[int] = Query(None, ge=1),
    db: Session = Depends(get_db)):
    cutoff = cleared_before or datetime.utcnow()
    if cutoff.tzinfo:
        cutoff = cutoff.astimezone(timezone.utc).replace(tzinfo=None)
    response.headers["X-Knowledge-Session-Scope"] = "1"
    response.headers["X-Knowledge-Clear-Receipt"] = "1"
    origin = {"session_id": archive_session_id, "user_id": user_id, "tree_id": tree_id, "map_id": archive_map_id}
    if archive_session_id is not None and (type(user_id) is not int or user_id <= 0 or not tree_id or
        session_id not in (archive_session_id, sql_session_key(origin))):
        raise HTTPException(409, "Clear origin does not match its scoped session")
    session = db.query(KnowledgeTreeSession).filter_by(session_id=session_id).with_for_update().first()
    if session is not None and (session.user_id != user_id or (tree_id is not None and session.tree_id != tree_id)):
        return {"session_id": session_id, "deleted": False, "cleared_before": cutoff.isoformat()}
    if session is None:
        if user_id is not None and db.get(UserInformation, user_id) is None:
            raise HTTPException(404, "Session account not found")
        session = KnowledgeTreeSession(session_id=session_id, user_id=user_id, tree_id=tree_id, question_count=0)
        db.add(session)
        db.flush()
    if archive_session_id is not None: _bind_session_origin(session, origin)
    session.cleared_at = max(session.cleared_at or cutoff, cutoff)
    questions = db.query(KnowledgeTreeQuestion).filter(KnowledgeTreeQuestion.session_id == session.id,
        KnowledgeTreeQuestion.created_at <= session.cleared_at).all()
    ids = [question.id for question in questions]
    if ids:
        db.query(KnowledgeTreeQuestionRequest).filter(KnowledgeTreeQuestionRequest.user_id == user_id,
            KnowledgeTreeQuestionRequest.question_id.in_(ids)).update(
                {KnowledgeTreeQuestionRequest.question_id: None}, synchronize_session=False)
        for question in questions: db.delete(question)
    db.flush()
    remaining = db.query(KnowledgeTreeQuestion).filter_by(session_id=session.id).order_by(KnowledgeTreeQuestion.turn_index.desc()).first()
    session.question_count = remaining.turn_index if remaining else 0
    if not remaining:
        session.current_node_id = session.current_node_path = session.current_node_title = None
    db.commit()
    return {"session_id": session_id, "deleted": True, "cleared_before": session.cleared_at.isoformat()}


@router.post(
    "/knowledge-tree/questions",
    response_model=KnowledgeTreeQuestionResponse,
)
def record_knowledge_tree_question(payload: KnowledgeTreeQuestionCreate, response: Response,
    db: Session = Depends(get_db)):
    response.headers["X-Knowledge-Question-Receipt"] = "1"
    try:
        return _record_question_once(payload, db)
    except IntegrityError:
        # Another request may have created the session or the same receipt. Re-read the winner.
        db.rollback()
        return _record_question_once(payload, db)


def _record_question_once(payload, db):
    original = _archive_origin(payload)
    # Keep the old fact hash stable; verified origin metadata may enrich the same existing receipt.
    request_hash = hashlib.sha256(json.dumps(payload.model_dump(mode="json", exclude={"client_request_id", "archive_client_request_id", "archive_request"}),
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if payload.client_request_id is not None:
        if type(payload.user_id) is not int or payload.user_id <= 0 or db.get(UserInformation, payload.user_id) is None:
            raise HTTPException(400, "Stable question requests require a known account")
        receipt = db.get(KnowledgeTreeQuestionRequest, (payload.user_id, payload.client_request_id), with_for_update=True)
        if receipt is not None:
            if receipt.input_sha256 != request_hash:
                raise HTTPException(409, "Question request identity reused for different input")
            question = db.get(KnowledgeTreeQuestion, receipt.question_id) if receipt.question_id else None
            if question is None:
                raise HTTPException(410, "Question history was cleared", headers={"X-Knowledge-Question-Receipt": "1"})
            if original is not None:
                if (receipt.archive_request is not None or receipt.archive_client_request_id is not None) and (receipt.archive_request != original or receipt.archive_client_request_id != payload.archive_client_request_id):
                    raise HTTPException(409, "Original question metadata is immutable")
                receipt.archive_request = original
                receipt.archive_client_request_id = payload.archive_client_request_id
                _bind_session_origin(question.session, original)
                db.commit()
            return {**_question_payload(question), **_receipt_payload(receipt)}
    session = (
        db.query(KnowledgeTreeSession)
        .filter(KnowledgeTreeSession.session_id == payload.session_id)
        .with_for_update().first()
    )
    now = datetime.utcnow()
    if session is None:
        session = KnowledgeTreeSession(
            session_id=payload.session_id,
            user_id=payload.user_id,
            tree_id=payload.tree_id,
            source=payload.source,
            current_node_id=payload.node_id,
            current_node_path=payload.node_path,
            current_node_title=payload.node_title,
            question_count=0,
            started_at=now,
            last_active_at=now,
        )
        db.add(session)
        db.flush()
    elif session.user_id != payload.user_id or session.tree_id != payload.tree_id:
        raise HTTPException(409, "Session belongs to a different account or tree")

    if original is not None: _bind_session_origin(session, original)

    accepted = payload.accepted_at or now
    if accepted.tzinfo:
        accepted = accepted.astimezone(timezone.utc).replace(tzinfo=None)
    linked_cutoff = session.cleared_at
    if original is not None:
        links = linked_question_scopes(session_id=original["session_id"], user_id=payload.user_id, tree_id=payload.tree_id,
            map_id=original.get("map_id"), include_trajectory=False, db=db)
        if links.get("cleared_before"):
            linked_cutoff = max(linked_cutoff or datetime.min, datetime.fromisoformat(links["cleared_before"]))
    if linked_cutoff is not None and accepted <= linked_cutoff:
        raise HTTPException(410, "Question was accepted before this history was cleared", headers={"X-Knowledge-Question-Receipt": "1"})
    next_turn = int(session.question_count or 0) + 1
    question = KnowledgeTreeQuestion(
        session_id=session.id,
        user_id=payload.user_id if payload.user_id is not None else session.user_id,
        turn_index=payload.turn_index or next_turn,
        query=payload.query,
        rewritten_query=payload.rewritten_query,
        tree_id=payload.tree_id,
        node_id=payload.node_id,
        node_path=payload.node_path,
        node_title=payload.node_title,
        retrieved_node_ids=payload.retrieved_node_ids,
        retrieval_latency_ms=payload.retrieval_latency_ms,
        answer=payload.answer,
        source=payload.source,
        created_at=accepted,
    )
    db.add(question)
    session.question_count = max(next_turn, int(payload.turn_index or 0))
    session.current_node_id = payload.node_id or session.current_node_id
    session.current_node_path = payload.node_path or session.current_node_path
    session.current_node_title = payload.node_title or session.current_node_title
    session.tree_id = payload.tree_id or session.tree_id
    session.source = payload.source or session.source
    session.last_active_at = now
    db.flush()
    if payload.client_request_id is not None:
        db.add(KnowledgeTreeQuestionRequest(user_id=payload.user_id, client_request_id=payload.client_request_id,
            input_sha256=request_hash, session_key=payload.session_id, question_id=question.id,
            archive_request=original, archive_client_request_id=payload.archive_client_request_id))
    db.commit()
    db.refresh(question)
    return {**_question_payload(question), "client_request_id": payload.client_request_id,
        "request_version": 1 if payload.client_request_id else None,
        "archive_request": original, "archive_client_request_id": payload.archive_client_request_id}

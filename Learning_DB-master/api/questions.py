"""Questions HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from database import get_db
from database import UserInformation, KnowledgeTreeSession, KnowledgeTreeQuestion, KnowledgeTreeQuestionRequest
from typing import List, Optional
from datetime import datetime, timezone
import hashlib
import json
from api_schemas import KnowledgeTreeQuestionCreate, KnowledgeTreeQuestionResponse, KnowledgeTreeSessionResponse, KnowledgeTreeSessionUpsert

router = APIRouter()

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
    receipts = {receipt.question_id: receipt.client_request_id for receipt in
        db.query(KnowledgeTreeQuestionRequest).filter(KnowledgeTreeQuestionRequest.user_id == user_id,
            KnowledgeTreeQuestionRequest.question_id.in_([item.id for item in rows])).all()}
    return {"version": 1, "items": [{**_question_payload(item), "client_request_id": receipts.get(item.id)} for item in rows],
        "cleared_before": session.cleared_at.isoformat() if session.cleared_at else None}


@router.delete("/knowledge-tree/sessions/{session_id}")
def delete_knowledge_tree_session(session_id: str, response: Response, user_id: Optional[int] = Query(None, ge=1),
    tree_id: Optional[str] = None, cleared_before: Optional[datetime] = None, db: Session = Depends(get_db)):
    cutoff = cleared_before or datetime.utcnow()
    if cutoff.tzinfo:
        cutoff = cutoff.astimezone(timezone.utc).replace(tzinfo=None)
    response.headers["X-Knowledge-Session-Scope"] = "1"
    response.headers["X-Knowledge-Clear-Receipt"] = "1"
    session = db.query(KnowledgeTreeSession).filter_by(session_id=session_id).with_for_update().first()
    if session is not None and (session.user_id != user_id or (tree_id is not None and session.tree_id != tree_id)):
        return {"session_id": session_id, "deleted": False, "cleared_before": cutoff.isoformat()}
    if session is None:
        if user_id is not None and db.get(UserInformation, user_id) is None:
            raise HTTPException(404, "Session account not found")
        session = KnowledgeTreeSession(session_id=session_id, user_id=user_id, tree_id=tree_id, question_count=0)
        db.add(session)
        db.flush()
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
    request_hash = hashlib.sha256(json.dumps(payload.model_dump(mode="json", exclude={"client_request_id"}),
        ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if payload.client_request_id is not None:
        if type(payload.user_id) is not int or payload.user_id <= 0 or db.get(UserInformation, payload.user_id) is None:
            raise HTTPException(400, "Stable question requests require a known account")
        receipt = db.get(KnowledgeTreeQuestionRequest, (payload.user_id, payload.client_request_id))
        if receipt is not None:
            if receipt.input_sha256 != request_hash:
                raise HTTPException(409, "Question request identity reused for different input")
            question = db.get(KnowledgeTreeQuestion, receipt.question_id) if receipt.question_id else None
            if question is None:
                raise HTTPException(410, "Question history was cleared", headers={"X-Knowledge-Question-Receipt": "1"})
            return {**_question_payload(question), "client_request_id": payload.client_request_id, "request_version": 1}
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

    accepted = payload.accepted_at or now
    if accepted.tzinfo:
        accepted = accepted.astimezone(timezone.utc).replace(tzinfo=None)
    if session.cleared_at is not None and accepted <= session.cleared_at:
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
            input_sha256=request_hash, session_key=payload.session_id, question_id=question.id))
    db.commit()
    db.refresh(question)
    return {**_question_payload(question), "client_request_id": payload.client_request_id,
        "request_version": 1 if payload.client_request_id else None}

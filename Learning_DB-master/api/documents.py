"""Documents HTTP endpoints; ownership is enforced by the shared database dependency."""
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from database import get_db
from database import UserInformation, SourceDocument, SourceDocumentRequest
from typing import List, Optional
from datetime import date
import os
import hashlib
import json
from api_schemas import SourceDocumentCreate, SourceDocumentResponse, SourceDocumentUpdate

router = APIRouter()

@router.post("/upload-pdf")
async def upload_pdf(
    file: UploadFile = File(...),
    user_email: str = None,
    db: Session = Depends(get_db)
):
    # 验证文件类型
    if not (file.filename or "").lower().endswith('.pdf'):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")

    # 从数据库获取用户信息
    user = None
    if user_email:
        user = db.query(UserInformation).filter(UserInformation.email == user_email).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

    # 创建上传目录
    from database import PROJECT_ROOT
    upload_dir = os.path.join(PROJECT_ROOT, "data", "source_uploads")
    if not os.path.exists(upload_dir):
        os.makedirs(upload_dir)

    # 生成唯一的文件名
    import uuid
    unique_filename = f"{uuid.uuid4()}_{os.path.basename(file.filename.replace(chr(92), '/'))}"
    file_location = os.path.join(upload_dir, unique_filename)

    # 保存文件
    with open(file_location, "wb") as buffer:
        import shutil
        shutil.copyfileobj(file.file, buffer)

    # 创建源文档记录
    from datetime import date
    doc_data = {
        "user_id": user.id if user else None,
        "file_name": file.filename,
        "file_path": file_location,
        "upload_date": date.today(),
        "processed_status": "Pending"  # 新增字段
    }

    db_doc = SourceDocument(**doc_data)
    db.add(db_doc)
    db.commit()
    db.refresh(db_doc)

    return {
        "id": db_doc.id,
        "user_id": db_doc.user_id,
        "file_name": db_doc.file_name,
        "file_path": db_doc.file_path,
        "upload_date": db_doc.upload_date,
        "processed_status": db_doc.processed_status
    }


@router.post("/source-documents", response_model=SourceDocumentResponse)
def create_source_document(doc: SourceDocumentCreate, db: Session = Depends(get_db)):
    input_hash = hashlib.sha256(json.dumps([doc.file_name, doc.file_path], ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    receipt_key = (doc.user_id, doc.client_request_id)
    if doc.client_request_id is not None:
        if doc.user_id is None or doc.user_id <= 0:
            raise HTTPException(422, "user_id is required with client_request_id")
        if db.get(UserInformation, doc.user_id) is None:
            raise HTTPException(404, "User not found")
        receipt = db.get(SourceDocumentRequest, receipt_key)
        if receipt is not None:
            return _source_document_from_receipt(receipt, input_hash, db)
    db_doc = SourceDocument(**doc.model_dump(exclude={"client_request_id"}))
    db.add(db_doc)
    try:
        db.flush()
        if doc.client_request_id is not None:
            db.add(SourceDocumentRequest(user_id=doc.user_id, client_request_id=doc.client_request_id,
                source_document_id=db_doc.id, input_sha256=input_hash))
        db.commit()
    except IntegrityError:
        db.rollback()
        receipt = db.get(SourceDocumentRequest, receipt_key) if doc.client_request_id is not None else None
        if receipt is None:
            raise
        return _source_document_from_receipt(receipt, input_hash, db)
    db.refresh(db_doc)
    return db_doc


def _source_document_from_receipt(receipt, input_hash, db):
    if receipt.input_sha256 != input_hash:
        raise HTTPException(409, "Source document request reused for different input")
    source = db.get(SourceDocument, receipt.source_document_id) if receipt.source_document_id is not None else None
    if source is None:
        raise HTTPException(410, "Source document was deleted")
    if source.user_id != receipt.user_id:
        raise HTTPException(409, "Source document owner changed")
    # Replays retain the original date and any later name/path/status edits.
    return source


@router.get("/source-documents/{doc_id}", response_model=SourceDocumentResponse)
def get_source_document(doc_id: int, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_doc = db.query(SourceDocument).filter(SourceDocument.id == doc_id).first()
    if db_doc is None or user_id is not None and db_doc.user_id != user_id:
        raise HTTPException(status_code=404, detail="Source document not found")
    return db_doc


@router.get("/source-documents", response_model=List[SourceDocumentResponse])
def get_source_documents(skip: int = 0, limit: int = 100, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    query = db.query(SourceDocument)
    if user_id is not None:
        query = query.filter(SourceDocument.user_id == user_id)
    docs = query.offset(skip).limit(limit).all()
    return docs


@router.put("/source-documents/{doc_id}", response_model=SourceDocumentResponse)
def update_source_document(doc_id: int, doc: SourceDocumentUpdate, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_doc = db.query(SourceDocument).filter(SourceDocument.id == doc_id).first()
    if db_doc is None or user_id is not None and db_doc.user_id != user_id:
        raise HTTPException(status_code=404, detail="Source document not found")
    if user_id is not None and doc.user_id is not None and doc.user_id != user_id:
        raise HTTPException(409, "Source document owner cannot change in a scoped update")

    for key, value in doc.dict(exclude_unset=True).items():
        setattr(db_doc, key, value)

    db.commit()
    db.refresh(db_doc)
    return db_doc


@router.delete("/source-documents/{doc_id}")
def delete_source_document(doc_id: int, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_doc = db.query(SourceDocument).filter(SourceDocument.id == doc_id).first()
    if db_doc is None or user_id is not None and db_doc.user_id != user_id:
        raise HTTPException(status_code=404, detail="Source document not found")

    db.query(SourceDocumentRequest).filter(SourceDocumentRequest.source_document_id == doc_id).update(
        {SourceDocumentRequest.source_document_id: None}, synchronize_session=False)
    db.delete(db_doc)
    db.commit()
    return {"message": "Source document deleted successfully"}

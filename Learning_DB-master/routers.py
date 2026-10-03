from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query, Response
from sqlalchemy.orm import Session, defer
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from database import AppUsageLog, get_db
from database import (
    UserInformation, SourceDocument, SourceDocumentRequest, DailyBrief, DailyBriefRequest, EliteIdeaCard,
    EliteIdeaCase, ExternalResource, UserScreenshot, AssociationBrief,
    ScholarNote, KnowledgeMap, MapInteractionLog, MapCognitiveSnapshot,
    ReviewLog, KnowledgeTreeSession, KnowledgeTreeQuestion, KnowledgeTreeQuestionRequest, MeetingMemo, KnowledgeMapRequest
)
from pydantic import BaseModel, Field, field_validator
from typing import List, Optional
from datetime import date, datetime, timezone
import os, utils
import hashlib
import json
from knowledge_index_api import enqueue_map_index

# 创建路由
api_router = APIRouter()

# Pydantic模型定义
# 用户相关模型
class UserBase(BaseModel):
    email: str = Field(..., max_length=100, description="用户邮箱") 
    name: Optional[str] = Field(None, max_length=45)
    gender: Optional[str] = Field(None, pattern="^(male|female)$")
    age: Optional[int] = Field(None, ge=0, le=120)
    current_subject: Optional[str] = Field(None, max_length=100, description="当前科目/主题")

class UserCreate(UserBase):
    password: str = Field(..., min_length=6, description="用户密码")

class UserUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=45)
    gender: Optional[str] = Field(None, pattern="^(male|female)$")
    age: Optional[int] = Field(None, ge=0, le=120)
    current_subject: Optional[str] = Field(None, max_length=100)

class UserResponse(UserBase):
    id: int 
    
    class Config:
        from_attributes = True

# 注册登录模型
class UserAuthRequest(BaseModel):
    email: str = Field(..., description="用户账号")
    password: str = Field(..., max_length=50)

class TokenResponse(BaseModel):
    token: Optional[str] = None
    message: str
    code: int
    user_id: Optional[int] = None


@api_router.post("/register", response_model=TokenResponse)
def register(user_data: UserCreate, db: Session = Depends(get_db)):
    db_user = db.query(UserInformation).filter(UserInformation.email == user_data.email).first()
    if db_user:
        return TokenResponse(token=None, message="邮箱已被注册，请直接登录", code=400)
    
    try:
        hashed_pwd = utils.get_password_hash(user_data.password)
        
        new_user = UserInformation(
            email=user_data.email, 
            password=hashed_pwd,
            name=user_data.name,     
            gender=user_data.gender, 
            age=user_data.age        
        )
        db.add(new_user)
        db.commit()
        db.refresh(new_user)
        
        access_token = utils.create_access_token(data={"sub": new_user.email, "user_id": new_user.id})
        
        return TokenResponse(token=access_token, message="注册成功", code=200, user_id=new_user.id)
    except Exception as e:
        db.rollback()
        return TokenResponse(token=None, message=f"服务器错误: {str(e)}", code=500)

@api_router.post("/login", response_model=TokenResponse)
def login(user_data: UserAuthRequest, db: Session = Depends(get_db)):
    user = db.query(UserInformation).filter(UserInformation.email == user_data.email).first()
    
    if not user or not utils.verify_password(user_data.password, user.password):
        return TokenResponse(token=None, message="账号或密码错误", code=401)
    
    access_token = utils.create_access_token(data={"sub": user.email, "user_id": user.id})
    
    return TokenResponse(token=access_token, message="登录成功", code=200, user_id=user.id)

#使用记录模型
class AppUsageCreate(BaseModel):
    user_id: int
    start_time: datetime
    end_time: datetime
    duration_seconds: int

class AppUsageResponse(AppUsageCreate):
    id: int
    class Config:
        from_attributes = True

class AppUsageStatsResponse(BaseModel):
    data_points: List[float]


# 会议纪要模型必须在路由装饰器执行前定义，否则服务启动时无法解析 response_model。
class MeetingMemoBase(BaseModel):
    id: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    user_id: int
    raw_text: Optional[str] = None
    summary: Optional[str] = None
    points_json: Optional[str] = None
    todos_json: Optional[str] = None
    minutes_markdown: Optional[str] = None
    audio_file_name: Optional[str] = Field(None, max_length=255)
    audio_file_size: Optional[int] = Field(None, ge=0)
    course_name: Optional[str] = Field(None, max_length=255)
    topic: Optional[str] = Field(None, max_length=255)
    duration: Optional[int] = Field(None, ge=0)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    @classmethod
    def utc_naive(cls, value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value and value.tzinfo else value


class MeetingMemoResponse(MeetingMemoBase):
    class Config:
        from_attributes = True


class MeetingMemoSummaryResponse(BaseModel):
    id: str
    user_id: int
    summary: Optional[str] = None
    audio_file_name: Optional[str] = None
    audio_file_size: Optional[int] = None
    course_name: Optional[str] = None
    topic: Optional[str] = None
    duration: Optional[int] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True

# --- API 端点 ---
@api_router.post("/app-usage", response_model=AppUsageResponse)
def record_app_usage(usage: AppUsageCreate, db: Session = Depends(get_db)):
    db_usage = AppUsageLog(**usage.dict())
    db.add(db_usage)
    db.commit()
    db.refresh(db_usage)
    return db_usage

from sqlalchemy import func

@api_router.get("/app-usage/stats/{user_id}", response_model=AppUsageStatsResponse)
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


@api_router.post("/meeting-memos", response_model=MeetingMemoResponse)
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


@api_router.get("/meeting-memos", response_model=List[MeetingMemoSummaryResponse])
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


@api_router.get("/meeting-memos/{memo_id}", response_model=MeetingMemoResponse)
def get_meeting_memo(memo_id: str, user_id: Optional[int] = Query(None), db: Session = Depends(get_db)):
    query = db.query(MeetingMemo).filter(MeetingMemo.id == memo_id)
    if user_id is not None:
        query = query.filter(MeetingMemo.user_id == user_id)
    memo = query.first()
    if memo is None:
        raise HTTPException(status_code=404, detail="Meeting memo not found")
    return memo


@api_router.delete("/meeting-memos/{memo_id}")
def delete_meeting_memo(memo_id: str, user_id: Optional[int] = Query(None), db: Session = Depends(get_db)):
    query = db.query(MeetingMemo).filter(MeetingMemo.id == memo_id)
    if user_id is not None:
        query = query.filter(MeetingMemo.user_id == user_id)
    memo = query.first()
    if memo is not None:
        db.delete(memo)
        db.commit()
    return {"id": memo_id, "deleted": memo is not None}


# 源文档相关模型
class SourceDocumentBase(BaseModel):
    user_id: Optional[int] = None
    file_name: Optional[str] = None
    file_path: Optional[str] = None
    upload_date: date
    processed_status: str = Field(..., pattern="^(Pending|Done|Failed)$")

class SourceDocumentCreate(SourceDocumentBase):
    client_request_id: Optional[str] = Field(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")

class SourceDocumentUpdate(BaseModel):
    user_id: Optional[int] = None
    file_name: Optional[str] = None
    file_path: Optional[str] = None
    upload_date: Optional[date] = None
    processed_status: Optional[str] = Field(None, pattern="^(Pending|Done|Failed)$")

class SourceDocumentResponse(SourceDocumentBase):
    id: int
    request_version: int = 1
    
    class Config:
        from_attributes = True

# 每日简报相关模型
class DailyBriefBase(BaseModel):
    user_id: Optional[int] = None
    posterior_insight: Optional[str] = Field(None, max_length=100)
    key_concepts: Optional[str] = None
    created_at: Optional[datetime] = None
    next_review_date: Optional[date] = None
    review_stage: Optional[int] = None
    User_reflect: Optional[str] = None
    source_handouts: Optional[str] = Field(None, max_length=100)
    origin: Optional[str] = Field(None, pattern="^(SC|PDF)$")
    prompt_question: Optional[str] = None

class DailyBriefCreate(DailyBriefBase):
    client_request_id: Optional[str] = Field(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")

class DailyBriefUpdate(BaseModel):
    user_id: Optional[int] = None
    posterior_insight: Optional[str] = Field(None, max_length=100)
    key_concepts: Optional[str] = None
    review_stage: Optional[int] = None
    next_review_date: Optional[date] = None
    User_reflect: Optional[str] = None
    source_handouts: Optional[str] = Field(None, max_length=100)
    origin: Optional[str] = Field(None, pattern="^(SC|PDF)$")

class DailyBriefResponse(DailyBriefBase):
    id: int
    request_version: int = 1
    
    class Config:
        from_attributes = True


# 复习日志相关模型
class ReviewLogBase(BaseModel):
    user_id: Optional[int] = None
    brief_id: Optional[int] = None
    review_at: Optional[datetime] = None
    feynman_score: Optional[int] = None


class ReviewLogCreate(ReviewLogBase):
    pass


class ReviewLogUpdate(ReviewLogBase):
    pass


class ReviewLogResponse(ReviewLogBase):
    id: int

    class Config:
        from_attributes = True


# 知识树结构感知问答轨迹模型
class KnowledgeTreeSessionBase(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=128)
    user_id: Optional[int] = None
    tree_id: Optional[str] = Field(None, max_length=128)
    source: Optional[str] = Field(None, max_length=255)
    current_node_id: Optional[str] = Field(None, max_length=255)
    current_node_path: Optional[str] = None
    current_node_title: Optional[str] = Field(None, max_length=255)


class KnowledgeTreeSessionUpsert(KnowledgeTreeSessionBase):
    pass


class KnowledgeTreeSessionResponse(KnowledgeTreeSessionBase):
    id: int
    question_count: int
    started_at: datetime
    last_active_at: datetime

    class Config:
        from_attributes = True


class KnowledgeTreeQuestionCreate(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=128)
    user_id: Optional[int] = None
    turn_index: Optional[int] = Field(None, ge=1)
    query: str = Field(..., min_length=1)
    rewritten_query: Optional[str] = None
    tree_id: Optional[str] = Field(None, max_length=128)
    node_id: Optional[str] = Field(None, max_length=255)
    node_path: Optional[str] = None
    node_title: Optional[str] = Field(None, max_length=255)
    retrieved_node_ids: Optional[List[str]] = None
    retrieval_latency_ms: Optional[int] = Field(None, ge=0)
    answer: Optional[str] = None
    source: Optional[str] = Field(None, max_length=255)
    client_request_id: Optional[str] = Field(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    accepted_at: Optional[datetime] = None

    @field_validator("accepted_at")
    @classmethod
    def normalize_acceptance_time(cls, value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value and value.tzinfo else value


class KnowledgeTreeQuestionResponse(BaseModel):
    id: int
    session_id: str
    user_id: Optional[int] = None
    turn_index: int
    query: str
    rewritten_query: Optional[str] = None
    tree_id: Optional[str] = None
    node_id: Optional[str] = None
    node_path: Optional[str] = None
    node_title: Optional[str] = None
    retrieved_node_ids: Optional[List[str]] = None
    retrieval_latency_ms: Optional[int] = None
    answer: Optional[str] = None
    source: Optional[str] = None
    created_at: datetime
    client_request_id: Optional[str] = None
    request_version: Optional[int] = None

    class Config:
        from_attributes = True

# 精英想法卡片相关模型
class EliteIdeaCardBase(BaseModel):
    daily_brief_id: Optional[int] = None
    origin_concept: Optional[str] = Field(None, max_length=100)
    meta_idea_name: Optional[str] = Field(None, max_length=100)
    meta_explanation: Optional[str] = Field(None, max_length=100)
    create_at: Optional[datetime] = None

class EliteIdeaCardCreate(EliteIdeaCardBase):
    pass

class EliteIdeaCardUpdate(BaseModel):
    daily_brief_id: Optional[int] = None
    origin_concept: Optional[str] = Field(None, max_length=100)
    meta_idea_name: Optional[str] = Field(None, max_length=100)
    meta_explanation: Optional[str] = Field(None, max_length=100)

class EliteIdeaCardResponse(EliteIdeaCardBase):
    id: int
    
    class Config:
        from_attributes = True

# API端点
# PDF上传相关API
@api_router.post("/upload-pdf")
async def upload_pdf(
    file: UploadFile = File(...), 
    user_email: str = None, 
    db: Session = Depends(get_db)
):
    # 验证文件类型
    if not file.filename.lower().endswith('.pdf'):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")
    
    # 从数据库获取用户信息
    user = None
    if user_email:
        user = db.query(UserInformation).filter(UserInformation.email == user_email).first()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
    
    # 创建上传目录
    upload_dir = "uploads"
    if not os.path.exists(upload_dir):
        os.makedirs(upload_dir)
    
    # 生成唯一的文件名
    import uuid
    unique_filename = f"{uuid.uuid4()}_{file.filename}"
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

# 精英想法卡片相关模型
class EliteIdeaCardBase(BaseModel):
    daily_brief_id: Optional[int] = None
    origin_concept: Optional[str] = Field(None, max_length=100)
    meta_idea_name: Optional[str] = Field(None, max_length=100)
    meta_explanation: Optional[str] = Field(None, max_length=100)
    create_at: Optional[datetime] = None

class EliteIdeaCardCreate(EliteIdeaCardBase):
    pass

class EliteIdeaCardUpdate(BaseModel):
    daily_brief_id: Optional[int] = None
    origin_concept: Optional[str] = Field(None, max_length=100)
    meta_idea_name: Optional[str] = Field(None, max_length=100)
    meta_explanation: Optional[str] = Field(None, max_length=100)

class EliteIdeaCardResponse(EliteIdeaCardBase):
    id: int
    
    class Config:
        from_attributes = True

# 精英想法案例相关模型
class EliteIdeaCaseBase(BaseModel):
    meta_id: Optional[int] = None
    case_title: Optional[str] = Field(None, max_length=100)
    case_content: Optional[str] = Field(None, max_length=100)
    image_path: Optional[str] = Field(None, max_length=100)
    query_rewrite: Optional[str] = None

class EliteIdeaCaseCreate(EliteIdeaCaseBase):
    pass

class EliteIdeaCaseUpdate(BaseModel):
    meta_id: Optional[int] = None
    case_title: Optional[str] = Field(None, max_length=100)
    case_content: Optional[str] = Field(None, max_length=100)
    image_path: Optional[str] = Field(None, max_length=100)
    query_rewrite: Optional[str] = None

class EliteIdeaCaseResponse(EliteIdeaCaseBase):
    id: int
    
    class Config:
        from_attributes = True

# 外部资源相关模型
class ExternalResourceBase(BaseModel):
    card_id: Optional[int] = None
    title: Optional[str] = Field(None, max_length=100)
    url: Optional[str] = Field(None, max_length=100)
    LLM_context: Optional[str] = None
    source: Optional[str] = Field(None, max_length=100)

class ExternalResourceCreate(ExternalResourceBase):
    pass

class ExternalResourceUpdate(BaseModel):
    card_id: Optional[int] = None
    title: Optional[str] = Field(None, max_length=100)
    url: Optional[str] = Field(None, max_length=100)
    LLM_context: Optional[str] = None
    source: Optional[str] = Field(None, max_length=100)

class ExternalResourceResponse(ExternalResourceBase):
    id: int
    
    class Config:
        from_attributes = True

# 用户截图相关模型
class UserScreenshotBase(BaseModel):
    user_id: Optional[int] = None
    image_path: Optional[str] = Field(None, max_length=100)
    vlm_analysis: Optional[str] = None
    upload_date: Optional[date] = None

class UserScreenshotCreate(UserScreenshotBase):
    pass

class UserScreenshotUpdate(BaseModel):
    user_id: Optional[int] = None
    image_path: Optional[str] = Field(None, max_length=100)
    vlm_analysis: Optional[str] = None
    upload_date: Optional[date] = None

class UserScreenshotResponse(UserScreenshotBase):
    id: int
    
    class Config:
        from_attributes = True

# 关联简报相关模型
class AssociationBriefBase(BaseModel):
    user_id: Optional[int] = None
    content: Optional[str] = None
    notes_date: Optional[date] = None
    screenshot_date: Optional[date] = None
    created_at: Optional[datetime] = None

class AssociationBriefCreate(AssociationBriefBase):
    pass

class AssociationBriefUpdate(BaseModel):
    user_id: Optional[int] = None
    content: Optional[str] = None
    notes_date: Optional[date] = None
    screenshot_date: Optional[date] = None
    created_at: Optional[datetime] = None

class AssociationBriefResponse(AssociationBriefBase):
    id: int
    
    class Config:
        from_attributes = True

# 学者笔记相关模型
class ScholarNoteBase(BaseModel):
    user_id: Optional[int] = None
    daily_brief_id: Optional[int] = None
    note_title: Optional[str] = Field(None, max_length=100)
    note_content: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

class ScholarNoteCreate(ScholarNoteBase):
    pass

class ScholarNoteUpdate(BaseModel):
    user_id: Optional[int] = None
    daily_brief_id: Optional[int] = None
    note_title: Optional[str] = Field(None, max_length=100)
    note_content: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

class ScholarNoteResponse(ScholarNoteBase):
    id: int
    
    class Config:
        from_attributes = True

# 知识图谱相关模型
class KnowledgeMapBase(BaseModel):
    user_id: Optional[int] = None
    source_doc_id: Optional[int] = None
    map_json: Optional[dict] = None
    created_at: Optional[datetime] = None

    @field_validator("created_at")
    @classmethod
    def utc_time(cls, value):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value and value.tzinfo else value

class KnowledgeMapCreate(KnowledgeMapBase):
    client_request_id: Optional[str] = Field(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")

class KnowledgeMapUpdate(BaseModel):
    user_id: Optional[int] = None
    source_doc_id: Optional[int] = None
    map_json: Optional[dict] = None
    created_at: Optional[datetime] = None

class KnowledgeMapResponse(KnowledgeMapBase):
    id: int
    server_revision: Optional[str] = None
    request_version: int = 1
    
    class Config:
        from_attributes = True


class KnowledgeMapSummaryResponse(BaseModel):
    """轻量级知识树列表项。

    列表页不需要把完整 map_json 下发到手机，详情页再按 id 拉取完整结构。
    """

    id: int
    user_id: Optional[int] = None
    source_doc_id: Optional[int] = None
    file_name: Optional[str] = None
    title: Optional[str] = None
    node_count: int = 0
    summary: Optional[str] = None
    created_at: Optional[datetime] = None
    server_revision: Optional[str] = None

    class Config:
        from_attributes = True

# 图谱交互日志相关模型
class MapInteractionLogBase(BaseModel):
    user_id: Optional[int] = None
    source_doc_id: Optional[int] = None
    node_id: Optional[str] = Field(None, max_length=100)
    user_query: Optional[str] = None
    ai_response: Optional[str] = None
    created_at: Optional[datetime] = None
    is_distilled: Optional[int] = None

class MapInteractionLogCreate(MapInteractionLogBase):
    pass

class MapInteractionLogUpdate(BaseModel):
    user_id: Optional[int] = None
    source_doc_id: Optional[int] = None
    node_id: Optional[str] = Field(None, max_length=100)
    user_query: Optional[str] = None
    ai_response: Optional[str] = None
    created_at: Optional[datetime] = None
    is_distilled: Optional[int] = None

class MapInteractionLogResponse(MapInteractionLogBase):
    id: int
    
    class Config:
        from_attributes = True

# 图谱认知快照相关模型
class MapCognitiveSnapshotBase(BaseModel):
    user_id: Optional[int] = None
    source_doc_id: Optional[int] = None
    last_processed_log_id: Optional[int] = None
    snapshot_content: Optional[str] = None
    path_nodes: Optional[dict] = None
    version: Optional[int] = None
    last_log_id: Optional[int] = None

class MapCognitiveSnapshotCreate(MapCognitiveSnapshotBase):
    pass

class MapCognitiveSnapshotUpdate(BaseModel):
    user_id: Optional[int] = None
    source_doc_id: Optional[int] = None
    last_processed_log_id: Optional[int] = None
    snapshot_content: Optional[str] = None
    path_nodes: Optional[dict] = None
    version: Optional[int] = None
    last_log_id: Optional[int] = None

class MapCognitiveSnapshotResponse(MapCognitiveSnapshotBase):
    id: int
    
    class Config:
        from_attributes = True

# API端点
# 用户相关API
@api_router.post("/users", response_model=UserResponse)
def create_user(user: UserCreate, db: Session = Depends(get_db)):
    db_user = UserInformation(**user.dict())
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    return db_user

@api_router.get("/users/{user_id}", response_model=UserResponse)
def get_user(user_id: int, db: Session = Depends(get_db)):
    db_user = db.query(UserInformation).filter(UserInformation.id == user_id).first()
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user

@api_router.get("/users", response_model=List[UserResponse])
def get_users(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    users = db.query(UserInformation).offset(skip).limit(limit).all()
    return users

@api_router.put("/users/{user_id}", response_model=UserResponse)
def update_user(user_id: int, user: UserUpdate, db: Session = Depends(get_db)):
    db_user = db.query(UserInformation).filter(UserInformation.id == user_id).first()
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    
    for key, value in user.dict(exclude_unset=True).items():
        setattr(db_user, key, value)
    
    db.commit()
    db.refresh(db_user)
    return db_user

@api_router.delete("/users/{user_id}")
def delete_user(user_id: int, db: Session = Depends(get_db)):
    db_user = db.query(UserInformation).filter(UserInformation.id == user_id).first()
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    
    db.delete(db_user)
    db.commit()
    return {"message": "User deleted successfully"}

# 源文档相关API
@api_router.post("/source-documents", response_model=SourceDocumentResponse)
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

@api_router.get("/source-documents/{doc_id}", response_model=SourceDocumentResponse)
def get_source_document(doc_id: int, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_doc = db.query(SourceDocument).filter(SourceDocument.id == doc_id).first()
    if db_doc is None or user_id is not None and db_doc.user_id != user_id:
        raise HTTPException(status_code=404, detail="Source document not found")
    return db_doc

@api_router.get("/source-documents", response_model=List[SourceDocumentResponse])
def get_source_documents(skip: int = 0, limit: int = 100, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    query = db.query(SourceDocument)
    if user_id is not None:
        query = query.filter(SourceDocument.user_id == user_id)
    docs = query.offset(skip).limit(limit).all()
    return docs

@api_router.put("/source-documents/{doc_id}", response_model=SourceDocumentResponse)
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

@api_router.delete("/source-documents/{doc_id}")
def delete_source_document(doc_id: int, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_doc = db.query(SourceDocument).filter(SourceDocument.id == doc_id).first()
    if db_doc is None or user_id is not None and db_doc.user_id != user_id:
        raise HTTPException(status_code=404, detail="Source document not found")
    
    db.query(SourceDocumentRequest).filter(SourceDocumentRequest.source_document_id == doc_id).update(
        {SourceDocumentRequest.source_document_id: None}, synchronize_session=False)
    db.delete(db_doc)
    db.commit()
    return {"message": "Source document deleted successfully"}

# 每日简报相关API
@api_router.post("/daily-briefs", response_model=DailyBriefResponse)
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


@api_router.get("/daily-briefs/{brief_id}", response_model=DailyBriefResponse)
def get_daily_brief(brief_id: int, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_brief = db.query(DailyBrief).filter(DailyBrief.id == brief_id).first()
    if db_brief is None or user_id is not None and db_brief.user_id != user_id:
        raise HTTPException(status_code=404, detail="Daily brief not found")
    return db_brief

@api_router.get("/daily-briefs", response_model=List[DailyBriefResponse])
def get_daily_briefs(skip: int = 0, limit: int = 100, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    query = db.query(DailyBrief)
    if user_id is not None:
        query = query.filter(DailyBrief.user_id == user_id)
    briefs = query.offset(skip).limit(limit).all()
    return briefs

@api_router.put("/daily-briefs/{brief_id}", response_model=DailyBriefResponse)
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

@api_router.delete("/daily-briefs/{brief_id}")
def delete_daily_brief(brief_id: int, user_id: Optional[int] = Query(None, ge=1), db: Session = Depends(get_db)):
    db_brief = db.query(DailyBrief).filter(DailyBrief.id == brief_id).first()
    if db_brief is None or user_id is not None and db_brief.user_id != user_id:
        raise HTTPException(status_code=404, detail="Daily brief not found")
    
    db.query(DailyBriefRequest).filter(DailyBriefRequest.daily_brief_id == brief_id).update(
        {DailyBriefRequest.daily_brief_id: None}, synchronize_session=False)
    db.delete(db_brief)
    db.commit()
    return {"message": "Daily brief deleted successfully"}

# 复习日志相关API


# 精英想法卡片相关API
@api_router.post("/elite-idea-cards", response_model=EliteIdeaCardResponse)
def create_elite_idea_card(card: EliteIdeaCardCreate, db: Session = Depends(get_db)):
    db_card = EliteIdeaCard(**card.dict())
    db.add(db_card)
    db.commit()
    db.refresh(db_card)
    return db_card

@api_router.get("/elite-idea-cards/{card_id}", response_model=EliteIdeaCardResponse)
def get_elite_idea_card(card_id: int, db: Session = Depends(get_db)):
    db_card = db.query(EliteIdeaCard).filter(EliteIdeaCard.id == card_id).first()
    if db_card is None:
        raise HTTPException(status_code=404, detail="Elite idea card not found")
    return db_card

@api_router.get("/elite-idea-cards", response_model=List[EliteIdeaCardResponse])
def get_elite_idea_cards(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    cards = db.query(EliteIdeaCard).offset(skip).limit(limit).all()
    return cards

@api_router.put("/elite-idea-cards/{card_id}", response_model=EliteIdeaCardResponse)
def update_elite_idea_card(card_id: int, card: EliteIdeaCardUpdate, db: Session = Depends(get_db)):
    db_card = db.query(EliteIdeaCard).filter(EliteIdeaCard.id == card_id).first()
    if db_card is None:
        raise HTTPException(status_code=404, detail="Elite idea card not found")
    
    for key, value in card.dict(exclude_unset=True).items():
        setattr(db_card, key, value)
    
    db.commit()
    db.refresh(db_card)
    return db_card

@api_router.delete("/elite-idea-cards/{card_id}")
def delete_elite_idea_card(card_id: int, db: Session = Depends(get_db)):
    db_card = db.query(EliteIdeaCard).filter(EliteIdeaCard.id == card_id).first()
    if db_card is None:
        raise HTTPException(status_code=404, detail="Elite idea card not found")
    
    db.delete(db_card)
    db.commit()
    return {"message": "Elite idea card deleted successfully"}

# 精英想法案例相关API
@api_router.post("/elite-idea-cases", response_model=EliteIdeaCaseResponse)
def create_elite_idea_case(case: EliteIdeaCaseCreate, db: Session = Depends(get_db)):
    db_case = EliteIdeaCase(**case.dict())
    db.add(db_case)
    db.commit()
    db.refresh(db_case)
    return db_case

@api_router.get("/elite-idea-cases/{case_id}", response_model=EliteIdeaCaseResponse)
def get_elite_idea_case(case_id: int, db: Session = Depends(get_db)):
    db_case = db.query(EliteIdeaCase).filter(EliteIdeaCase.id == case_id).first()
    if db_case is None:
        raise HTTPException(status_code=404, detail="Elite idea case not found")
    return db_case

@api_router.get("/elite-idea-cases", response_model=List[EliteIdeaCaseResponse])
def get_elite_idea_cases(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    cases = db.query(EliteIdeaCase).offset(skip).limit(limit).all()
    return cases

@api_router.put("/elite-idea-cases/{case_id}", response_model=EliteIdeaCaseResponse)
def update_elite_idea_case(case_id: int, case: EliteIdeaCaseUpdate, db: Session = Depends(get_db)):
    db_case = db.query(EliteIdeaCase).filter(EliteIdeaCase.id == case_id).first()
    if db_case is None:
        raise HTTPException(status_code=404, detail="Elite idea case not found")
    
    for key, value in case.dict(exclude_unset=True).items():
        setattr(db_case, key, value)
    
    db.commit()
    db.refresh(db_case)
    return db_case

@api_router.delete("/elite-idea-cases/{case_id}")
def delete_elite_idea_case(case_id: int, db: Session = Depends(get_db)):
    db_case = db.query(EliteIdeaCase).filter(EliteIdeaCase.id == case_id).first()
    if db_case is None:
        raise HTTPException(status_code=404, detail="Elite idea case not found")
    
    db.delete(db_case)
    db.commit()
    return {"message": "Elite idea case deleted successfully"}

# 外部资源相关API
@api_router.post("/external-resources", response_model=ExternalResourceResponse)
def create_external_resource(resource: ExternalResourceCreate, db: Session = Depends(get_db)):
    db_resource = ExternalResource(**resource.dict())
    db.add(db_resource)
    db.commit()
    db.refresh(db_resource)
    return db_resource

@api_router.get("/external-resources/{resource_id}", response_model=ExternalResourceResponse)
def get_external_resource(resource_id: int, db: Session = Depends(get_db)):
    db_resource = db.query(ExternalResource).filter(ExternalResource.id == resource_id).first()
    if db_resource is None:
        raise HTTPException(status_code=404, detail="External resource not found")
    return db_resource

@api_router.get("/external-resources", response_model=List[ExternalResourceResponse])
def get_external_resources(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    resources = db.query(ExternalResource).offset(skip).limit(limit).all()
    return resources

@api_router.put("/external-resources/{resource_id}", response_model=ExternalResourceResponse)
def update_external_resource(resource_id: int, resource: ExternalResourceUpdate, db: Session = Depends(get_db)):
    db_resource = db.query(ExternalResource).filter(ExternalResource.id == resource_id).first()
    if db_resource is None:
        raise HTTPException(status_code=404, detail="External resource not found")
    
    for key, value in resource.dict(exclude_unset=True).items():
        setattr(db_resource, key, value)
    
    db.commit()
    db.refresh(db_resource)
    return db_resource

@api_router.delete("/external-resources/{resource_id}")
def delete_external_resource(resource_id: int, db: Session = Depends(get_db)):
    db_resource = db.query(ExternalResource).filter(ExternalResource.id == resource_id).first()
    if db_resource is None:
        raise HTTPException(status_code=404, detail="External resource not found")
    
    db.delete(db_resource)
    db.commit()
    return {"message": "External resource deleted successfully"}

# 用户截图相关API
@api_router.post("/user-screenshots", response_model=UserScreenshotResponse)
def create_user_screenshot(screenshot: UserScreenshotCreate, db: Session = Depends(get_db)):
    db_screenshot = UserScreenshot(**screenshot.dict())
    db.add(db_screenshot)
    db.commit()
    db.refresh(db_screenshot)
    return db_screenshot

@api_router.get("/user-screenshots/{screenshot_id}", response_model=UserScreenshotResponse)
def get_user_screenshot(screenshot_id: int, db: Session = Depends(get_db)):
    db_screenshot = db.query(UserScreenshot).filter(UserScreenshot.id == screenshot_id).first()
    if db_screenshot is None:
        raise HTTPException(status_code=404, detail="User screenshot not found")
    return db_screenshot

@api_router.get("/user-screenshots", response_model=List[UserScreenshotResponse])
def get_user_screenshots(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    screenshots = db.query(UserScreenshot).offset(skip).limit(limit).all()
    return screenshots

@api_router.put("/user-screenshots/{screenshot_id}", response_model=UserScreenshotResponse)
def update_user_screenshot(screenshot_id: int, screenshot: UserScreenshotUpdate, db: Session = Depends(get_db)):
    db_screenshot = db.query(UserScreenshot).filter(UserScreenshot.id == screenshot_id).first()
    if db_screenshot is None:
        raise HTTPException(status_code=404, detail="User screenshot not found")
    
    for key, value in screenshot.dict(exclude_unset=True).items():
        setattr(db_screenshot, key, value)
    
    db.commit()
    db.refresh(db_screenshot)
    return db_screenshot

@api_router.delete("/user-screenshots/{screenshot_id}")
def delete_user_screenshot(screenshot_id: int, db: Session = Depends(get_db)):
    db_screenshot = db.query(UserScreenshot).filter(UserScreenshot.id == screenshot_id).first()
    if db_screenshot is None:
        raise HTTPException(status_code=404, detail="User screenshot not found")
    
    db.delete(db_screenshot)
    db.commit()
    return {"message": "User screenshot deleted successfully"}

# 关联简报相关API
@api_router.post("/association-briefs", response_model=AssociationBriefResponse)
def create_association_brief(brief: AssociationBriefCreate, db: Session = Depends(get_db)):
    db_brief = AssociationBrief(**brief.dict())
    db.add(db_brief)
    db.commit()
    db.refresh(db_brief)
    return db_brief

@api_router.get("/association-briefs/{brief_id}", response_model=AssociationBriefResponse)
def get_association_brief(brief_id: int, db: Session = Depends(get_db)):
    db_brief = db.query(AssociationBrief).filter(AssociationBrief.id == brief_id).first()
    if db_brief is None:
        raise HTTPException(status_code=404, detail="Association brief not found")
    return db_brief

@api_router.get("/association-briefs", response_model=List[AssociationBriefResponse])
def get_association_briefs(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    briefs = db.query(AssociationBrief).offset(skip).limit(limit).all()
    return briefs

@api_router.put("/association-briefs/{brief_id}", response_model=AssociationBriefResponse)
def update_association_brief(brief_id: int, brief: AssociationBriefUpdate, db: Session = Depends(get_db)):
    db_brief = db.query(AssociationBrief).filter(AssociationBrief.id == brief_id).first()
    if db_brief is None:
        raise HTTPException(status_code=404, detail="Association brief not found")
    
    for key, value in brief.dict(exclude_unset=True).items():
        setattr(db_brief, key, value)
    
    db.commit()
    db.refresh(db_brief)
    return db_brief

@api_router.delete("/association-briefs/{brief_id}")
def delete_association_brief(brief_id: int, db: Session = Depends(get_db)):
    db_brief = db.query(AssociationBrief).filter(AssociationBrief.id == brief_id).first()
    if db_brief is None:
        raise HTTPException(status_code=404, detail="Association brief not found")
    
    db.delete(db_brief)
    db.commit()
    return {"message": "Association brief deleted successfully"}

# 学者笔记相关API
@api_router.post("/scholar-notes", response_model=ScholarNoteResponse)
def create_scholar_note(note: ScholarNoteCreate, db: Session = Depends(get_db)):
    db_note = ScholarNote(**note.dict())
    db.add(db_note)
    db.commit()
    db.refresh(db_note)
    return db_note

@api_router.get("/scholar-notes/{note_id}", response_model=ScholarNoteResponse)
def get_scholar_note(note_id: int, db: Session = Depends(get_db)):
    db_note = db.query(ScholarNote).filter(ScholarNote.id == note_id).first()
    if db_note is None:
        raise HTTPException(status_code=404, detail="Scholar note not found")
    return db_note

@api_router.get("/scholar-notes", response_model=List[ScholarNoteResponse])
def get_scholar_notes(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    notes = db.query(ScholarNote).offset(skip).limit(limit).all()
    return notes

@api_router.put("/scholar-notes/{note_id}", response_model=ScholarNoteResponse)
def update_scholar_note(note_id: int, note: ScholarNoteUpdate, db: Session = Depends(get_db)):
    db_note = db.query(ScholarNote).filter(ScholarNote.id == note_id).first()
    if db_note is None:
        raise HTTPException(status_code=404, detail="Scholar note not found")
    
    for key, value in note.dict(exclude_unset=True).items():
        setattr(db_note, key, value)
    
    db.commit()
    db.refresh(db_note)
    return db_note

@api_router.delete("/scholar-notes/{note_id}")
def delete_scholar_note(note_id: int, db: Session = Depends(get_db)):
    db_note = db.query(ScholarNote).filter(ScholarNote.id == note_id).first()
    if db_note is None:
        raise HTTPException(status_code=404, detail="Scholar note not found")
    
    db.delete(db_note)
    db.commit()
    return {"message": "Scholar note deleted successfully"}

# 知识图谱相关API
@api_router.get("/knowledge-map-requests/{client_request_id}", response_model=KnowledgeMapResponse)
def get_knowledge_map_request(client_request_id: str, user_id: int = Query(..., ge=1), db: Session = Depends(get_db)):
    receipt = db.get(KnowledgeMapRequest, (user_id, client_request_id))
    if receipt is None:
        raise HTTPException(404, "Knowledge map request not found")
    return _knowledge_map_from_receipt(receipt, db)


@api_router.post("/knowledge-maps", response_model=KnowledgeMapResponse)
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


@api_router.get(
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

@api_router.get("/knowledge-maps/{km_id}", response_model=KnowledgeMapResponse)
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

@api_router.get("/knowledge-maps", response_model=List[KnowledgeMapResponse])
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

@api_router.put("/knowledge-maps/{km_id}", response_model=KnowledgeMapResponse)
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

@api_router.delete("/knowledge-maps/{km_id}")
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

# 图谱交互日志相关API
@api_router.post("/map-interaction-logs", response_model=MapInteractionLogResponse)
def create_map_interaction_log(log: MapInteractionLogCreate, db: Session = Depends(get_db)):
    db_log = MapInteractionLog(**log.dict())
    db.add(db_log)
    db.commit()
    db.refresh(db_log)
    return db_log

@api_router.get("/map-interaction-logs/{log_id}", response_model=MapInteractionLogResponse)
def get_map_interaction_log(log_id: int, db: Session = Depends(get_db)):
    db_log = db.query(MapInteractionLog).filter(MapInteractionLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Map interaction log not found")
    return db_log

@api_router.get("/map-interaction-logs", response_model=List[MapInteractionLogResponse])
def get_map_interaction_logs(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    logs = db.query(MapInteractionLog).offset(skip).limit(limit).all()
    return logs

@api_router.put("/map-interaction-logs/{log_id}", response_model=MapInteractionLogResponse)
def update_map_interaction_log(log_id: int, log: MapInteractionLogUpdate, db: Session = Depends(get_db)):
    db_log = db.query(MapInteractionLog).filter(MapInteractionLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Map interaction log not found")
    
    for key, value in log.dict(exclude_unset=True).items():
        setattr(db_log, key, value)
    
    db.commit()
    db.refresh(db_log)
    return db_log

@api_router.delete("/map-interaction-logs/{log_id}")
def delete_map_interaction_log(log_id: int, db: Session = Depends(get_db)):
    db_log = db.query(MapInteractionLog).filter(MapInteractionLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Map interaction log not found")
    
    db.delete(db_log)
    db.commit()
    return {"message": "Map interaction log deleted successfully"}

# 图谱认知快照相关API
@api_router.post("/map-cognitive-snapshots", response_model=MapCognitiveSnapshotResponse)
def create_map_cognitive_snapshot(snapshot: MapCognitiveSnapshotCreate, db: Session = Depends(get_db)):
    db_snapshot = MapCognitiveSnapshot(**snapshot.dict())
    db.add(db_snapshot)
    db.commit()
    db.refresh(db_snapshot)
    return db_snapshot

@api_router.get("/map-cognitive-snapshots/{snapshot_id}", response_model=MapCognitiveSnapshotResponse)
def get_map_cognitive_snapshot(snapshot_id: int, db: Session = Depends(get_db)):
    db_snapshot = db.query(MapCognitiveSnapshot).filter(MapCognitiveSnapshot.id == snapshot_id).first()
    if db_snapshot is None:
        raise HTTPException(status_code=404, detail="Map cognitive snapshot not found")
    return db_snapshot

@api_router.get("/map-cognitive-snapshots", response_model=List[MapCognitiveSnapshotResponse])
def get_map_cognitive_snapshots(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    snapshots = db.query(MapCognitiveSnapshot).offset(skip).limit(limit).all()
    return snapshots

@api_router.put("/map-cognitive-snapshots/{snapshot_id}", response_model=MapCognitiveSnapshotResponse)
def update_map_cognitive_snapshot(snapshot_id: int, snapshot: MapCognitiveSnapshotUpdate, db: Session = Depends(get_db)):
    db_snapshot = db.query(MapCognitiveSnapshot).filter(MapCognitiveSnapshot.id == snapshot_id).first()
    if db_snapshot is None:
        raise HTTPException(status_code=404, detail="Map cognitive snapshot not found")
    
    for key, value in snapshot.dict(exclude_unset=True).items():
        setattr(db_snapshot, key, value)
    
    db.commit()
    db.refresh(db_snapshot)
    return db_snapshot

@api_router.delete("/map-cognitive-snapshots/{snapshot_id}")
def delete_map_cognitive_snapshot(snapshot_id: int, db: Session = Depends(get_db)):
    db_snapshot = db.query(MapCognitiveSnapshot).filter(MapCognitiveSnapshot.id == snapshot_id).first()
    if db_snapshot is None:
        raise HTTPException(status_code=404, detail="Map cognitive snapshot not found")
    
    db.delete(db_snapshot)
    db.commit()
    return {"message": "Map cognitive snapshot deleted successfully"}


# 复习日志相关 API
@api_router.post("/review-logs", response_model=ReviewLogResponse)
def create_review_log(log: ReviewLogCreate, db: Session = Depends(get_db)):
    db_log = ReviewLog(**log.dict())
    db.add(db_log)
    db.commit()
    db.refresh(db_log)
    return db_log


@api_router.get("/review-logs/{log_id}", response_model=ReviewLogResponse)
def get_review_log(log_id: int, db: Session = Depends(get_db)):
    db_log = db.query(ReviewLog).filter(ReviewLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Review log not found")
    return db_log


@api_router.get("/review-logs", response_model=List[ReviewLogResponse])
def get_review_logs(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    return db.query(ReviewLog).offset(skip).limit(limit).all()


@api_router.put("/review-logs/{log_id}", response_model=ReviewLogResponse)
def update_review_log(log_id: int, log: ReviewLogUpdate, db: Session = Depends(get_db)):
    db_log = db.query(ReviewLog).filter(ReviewLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Review log not found")
    for key, value in log.dict(exclude_unset=True).items():
        setattr(db_log, key, value)
    db.commit()
    db.refresh(db_log)
    return db_log


@api_router.delete("/review-logs/{log_id}")
def delete_review_log(log_id: int, db: Session = Depends(get_db)):
    db_log = db.query(ReviewLog).filter(ReviewLog.id == log_id).first()
    if db_log is None:
        raise HTTPException(status_code=404, detail="Review log not found")
    db.delete(db_log)
    db.commit()
    return {"message": "Review log deleted successfully"}


# 知识树结构感知问答轨迹 API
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


@api_router.post("/knowledge-tree/sessions", response_model=KnowledgeTreeSessionResponse)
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


@api_router.get(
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


@api_router.get(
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


@api_router.delete("/knowledge-tree/sessions/{session_id}")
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


@api_router.post(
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

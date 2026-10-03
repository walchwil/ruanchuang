"""HTTP contracts shared by the Learning API domain routers."""
from pydantic import BaseModel, Field, field_validator
from typing import List, Optional, Dict, Any
from datetime import date, datetime, timezone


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


class UserAuthRequest(BaseModel):
    email: str = Field(..., description="用户账号")
    password: str = Field(..., max_length=50)


class TokenResponse(BaseModel):
    token: Optional[str] = None
    message: str
    code: int
    user_id: Optional[int] = None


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
    archive_client_request_id: Optional[str] = Field(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    archive_request: Optional[Dict[str, Any]] = None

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
    archive_client_request_id: Optional[str] = None
    archive_request: Optional[Dict[str, Any]] = None

    class Config:
        from_attributes = True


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

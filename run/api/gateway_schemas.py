"""Gateway HTTP contracts; existing route paths and JSON aliases are preserved."""
from pydantic import BaseModel, Field, model_validator
from typing import Optional, List, Dict, Any, Literal

class RegisterRequest(BaseModel):
    email: str = Field(..., max_length=100)
    password: str = Field(..., min_length=6)
    name: Optional[str] = Field(None, max_length=45)


class RegisterResponse(BaseModel):
    token: Optional[str] = None
    message: str
    code: int
    user_id: Optional[int] = None


class KnowledgeTreeQARequest(BaseModel):
    session_id: str = Field(..., alias="sessionId")
    query: str = Field(..., min_length=1, max_length=6000)
    answer_mode: Literal["fast", "callback"] = Field(default="fast", alias="answerMode")
    node_content: Optional[str] = Field(default=None, alias="nodeContent", max_length=6000)
    parent_turn_id: Optional[str] = Field(default=None, alias="parentTurnId", min_length=1, max_length=160)
    client_request_id: Optional[str] = Field(default=None, alias="requestId", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    user_id: Optional[int] = Field(default=None, alias="userId", ge=1)
    tree_id: Optional[str] = Field(default=None, alias="treeId")
    map_id: Optional[int] = Field(default=None, alias="mapId", ge=1)
    source: Optional[str] = None
    node_id: Optional[str] = Field(default=None, alias="nodeId")
    node_path: Optional[list[str] | str] = Field(default=None, alias="nodePath")
    node_title: Optional[str] = Field(default=None, alias="nodeTitle")
    n_learning_results: int = Field(default=3, ge=1, le=10, alias="nLearningResults")
    n_qa_results: int = Field(default=5, ge=1, le=10, alias="nQaResults")
    save_analysis: bool = Field(default=True, alias="saveAnalysis")
    defer_analysis: bool = Field(default=True, alias="deferAnalysis")
    include_history: bool = Field(default=False, alias="includeHistory")
    debug: bool = Field(default=False, description="是否返回详细错误（仅用于排障）")

    @model_validator(mode="after")
    def callback_scope(self):
        if self.answer_mode == "callback" and not (self.user_id and self.tree_id and self.node_id):
            raise ValueError("Callback requires an owned knowledge-tree node")
        return self

    class Config:
        populate_by_name = True


class KnowledgeTreeHistoryRequest(BaseModel):
    map_id: Optional[int] = Field(default=None, alias="mapId", ge=1)
    session_id: str = Field(..., alias="sessionId")
    user_id: Optional[int] = Field(default=None, alias="userId", ge=1)
    tree_id: Optional[str] = Field(default=None, alias="treeId")

    class Config:
        populate_by_name = True


class KnowledgeTreeChatHistoryRequest(KnowledgeTreeHistoryRequest):
    user_id: int = Field(..., alias="userId", ge=1)
    tree_id: str = Field(..., alias="treeId", min_length=1)
    node_id: str = Field(..., alias="nodeId", min_length=1)
    limit: int = Field(default=50, ge=1, le=100)
    before: Optional[str] = Field(default=None, max_length=256)


class KnowledgeTreeQuestionStatusRequest(KnowledgeTreeHistoryRequest):
    user_id: int = Field(..., alias="userId", ge=1)
    client_request_id: str = Field(..., alias="requestId", min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class KnowledgeTreeChatClearRequest(KnowledgeTreeChatHistoryRequest):
    clear_id: str = Field(..., alias="clearId", min_length=1, max_length=64)
    request_ids: List[str] = Field(..., alias="requestIds")


class KnowledgeTreeIngestTreeRequest(BaseModel):
    # 二选一：直接传 tree，或按原账号从持久 PDF 作业取结果。
    tree: Optional[Dict[str, Any]] = None
    job_id: Optional[str] = Field(default=None, alias="jobId")
    user_id: Optional[int] = Field(default=None, alias="userId", ge=1)
    collection: str = Field(default="concepts")
    source: str = Field(default="knowledge_tree")
    debug: bool = Field(default=False, description="是否返回详细错误（仅用于排障）")

    class Config:
        populate_by_name = True


class KnowledgeTreeDocumentsAddRequest(BaseModel):
    """兼容旧移动端文档入库协议，统一落到 8001 的 Chroma 实例。"""

    documents: List[str]
    metadatas: Optional[List[Dict[str, Any]]] = None
    ids: Optional[List[str]] = None
    collection: str = "concepts"


class JobCreateResp(BaseModel):
    jobId: str


class JobStatusResp(BaseModel):
    jobId: str
    status: str
    progress: float
    error: Optional[str] = None


class UserHistory(BaseModel):
    title: str
    clicks: int
    duration: float
    tags: List[str]


class UserProfileRequest(BaseModel):
    user_history: List[UserHistory]


class RecommendRequest(BaseModel):
    user_history: List[Dict[str, Any]]  # 兼容 [{"brief_id": 1, "last_view_time": 1670000000}]
    total_briefs: int = 100  # 简报总数（默认100，可由前端或数据库传入）
    limit: int = 3  # 推荐返回的数量 (Top-K)
    source: str = 'rss'  # 'rss' or 'ddgs'
    epsilon: float = 0.1


class QueryRewriteRequest(BaseModel):
    history: List[Dict[str, str]]  # [{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}]
    current_query: str


class DailyBriefingRequest(BaseModel):
    user_id: int                  # 用户 ID（对应 DB users.id）
    target_date: str = None       # 目标日期 "YYYY-MM-DD"，默认今天


class UpdateBriefingRequest(BaseModel):
    user_id: int                  # 用户 ID
    user_reflect: str             # 用户在 App 端输入的补充内容/心得
    target_date: str = None       # 目标日期，默认今天
    card_id: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    client_request_id: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    original_json: Optional[Dict[str, Any]] = None


class ScreenshotBriefAssociationRequest(BaseModel):
    user_id: int
    target_date: str = None
    analysis_file: Optional[str] = None  # 可传绝对路径，或 analysis 目录下文件名


class DailyBriefForDbResponse(BaseModel):
    user_id: int
    posterior_insight: str
    key_concepts: str
    created_at: str
    review_stage: int
    User_reflect: str
    source_handouts: str
    origin: str
    prompt_question: str
    prompt_questions: List[str]


class DailyBriefMinimalResponse(BaseModel):
    posterior_insight: str
    key_concepts: str
    prompt_questions: List[str]
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class SparkLinkBriefRequest(BaseModel):
    date_a: str = Field(..., description="课外截图日期 YYYY-MM-DD（读取 data/data_screenshot/analysis）")
    date_b: str = Field(..., description="课内简报日期 YYYY-MM-DD（扫描 data/daily_briefs/brief_{date_b}_user*.json）")
    user_id: int = Field(0, description="仅用于输出文件命名 sparklink_brief_*_user{user_id}.json")
    mock: bool = Field(False, description="True 则不调用 LLM，用 mock 内容联调")
    save_to_file: bool = Field(True, description="是否落盘到 data/daily_briefs")
    force_regen: bool = Field(False, description="True 则忽略已有 sparklink_brief 缓存，强制重新生成")
    client_request_id: Optional[str] = Field(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


class EliteIdeaCardDbResponse(BaseModel):
    id: Optional[int] = None
    daily_brief_id: Optional[int] = None
    origin_concept: str = ""
    meta_idea_name: str
    meta_explanation: str
    create_at: str

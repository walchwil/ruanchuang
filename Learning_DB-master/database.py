from sqlalchemy import create_engine, Column, Integer, String, Date, DateTime, Enum, Text, ForeignKey, JSON, Boolean, LargeBinary, Index, inspect, text
from sqlalchemy.dialects.mysql import TINYINT, VARCHAR, LONGBLOB, LONGTEXT, DATETIME
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, relationship
import os
from datetime import datetime
from dotenv import load_dotenv
from fastapi import Request, HTTPException

from pathlib import Path
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
load_dotenv(Path(__file__).resolve().parent / ".env")  # Legacy file fills only missing fields.

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_configured_database_url = os.getenv("DATABASE_URL")
if not _configured_database_url and os.getenv("ENVIRONMENT", "").lower() in {"docker", "production"}:
    raise RuntimeError("DATABASE_URL must be configured in docker/production environments")
DATABASE_URL = _configured_database_url or (
    f"sqlite:///{os.path.join(PROJECT_ROOT, 'data', 'learning.db').replace(os.sep, '/')}"
)

engine_kwargs = {"pool_pre_ping": True}
if DATABASE_URL.startswith("sqlite"):
    from sqlalchemy.pool import StaticPool

    engine_kwargs.update(connect_args={"check_same_thread": False})
    if DATABASE_URL in {"sqlite://", "sqlite:///:memory:"}:
        engine_kwargs["poolclass"] = StaticPool
engine = create_engine(DATABASE_URL, **engine_kwargs)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

# 用户信息表
class UserInformation(Base):
    __tablename__ = "user_information"
    __table_args__ = {"sqlite_autoincrement": True}

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(45))
    email = Column(String(45), unique=True, index=True)#邮箱
    password = Column(String(255))#密码（bcrypt hash 长度约 60）
    gender = Column(Enum('male', 'female'))
    age = Column(Integer)
    current_subject = Column(String(100))

    # 关系
    source_documents = relationship("SourceDocument", back_populates="user")
    daily_briefs = relationship("DailyBrief", back_populates="user")
    user_screenshots = relationship("UserScreenshot", back_populates="user")
    association_briefs = relationship("AssociationBrief", back_populates="user")
    scholar_notes = relationship("ScholarNote", back_populates="user")
    knowledge_maps = relationship("KnowledgeMap", back_populates="user")
    map_interaction_logs = relationship("MapInteractionLog", back_populates="user")
    map_cognitive_snapshots = relationship("MapCognitiveSnapshot", back_populates="user")
    classroom_preference_profile = relationship(
        "ClassroomPreferenceProfile", back_populates="user", uselist=False, cascade="all, delete-orphan"
    )


class ClassroomPreferenceProfile(Base):
    """Explicit, editable classroom style; inferred learning evidence is separate."""
    __tablename__ = "classroom_preference_profiles"

    user_id = Column(Integer, ForeignKey("user_information.id"), primary_key=True)
    revision = Column(Integer, nullable=False)
    preferences = Column(JSON, nullable=False)
    updated_at = Column(DateTime, nullable=False)
    user = relationship("UserInformation", back_populates="classroom_preference_profile")

# 源文档表
class SourceDocument(Base):
    __tablename__ = "source_documents"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    file_name = Column(Text().with_variant(LONGTEXT(), "mysql"))
    file_path = Column(Text().with_variant(LONGTEXT(), "mysql"))
    upload_date = Column(Date, nullable=False)
    processed_status = Column(Enum('Pending', 'Done', 'Failed'), nullable=False)

    # 关系
    user = relationship("UserInformation", back_populates="source_documents")
    knowledge_maps = relationship("KnowledgeMap", back_populates="source_document")
    map_interaction_logs = relationship("MapInteractionLog", back_populates="source_document")
    map_cognitive_snapshots = relationship("MapCognitiveSnapshot", back_populates="source_document")


class SourceDocumentRequest(Base):
    __tablename__ = "source_document_requests"
    user_id = Column(Integer, ForeignKey("user_information.id"), primary_key=True)
    client_request_id = Column(String(64).with_variant(VARCHAR(64, charset="utf8mb4", collation="utf8mb4_bin"), "mysql"), primary_key=True)
    source_document_id = Column(Integer, ForeignKey("source_documents.id"), nullable=True)
    input_sha256 = Column(String(64), nullable=False)

# 每日简报表
class DailyBrief(Base):
    __tablename__ = "daily_briefs"
    __table_args__ = (Index("idx_daily_briefs_user_created_id", "user_id", "created_at", "id"),)

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    posterior_insight = Column(String(100))
    key_concepts = Column(Text(100))
    created_at = Column(DateTime, index=True)
    next_review_date = Column(Date)
    review_stage = Column(Integer)
    User_reflect = Column(Text(100))
    source_handouts = Column(String(100))
    origin = Column(Enum('SC','PDF'))
    prompt_question = Column(Text(100))

    # 关系
    user = relationship("UserInformation", back_populates="daily_briefs")
    elite_idea_cards = relationship("EliteIdeaCard", back_populates="daily_brief")
    scholar_notes = relationship("ScholarNote", back_populates="daily_brief")


class DailyBriefRequest(Base):
    __tablename__ = "daily_brief_requests"
    __table_args__ = (Index("idx_daily_brief_requests_user_brief", "user_id", "daily_brief_id"),)
    user_id = Column(Integer, ForeignKey("user_information.id"), primary_key=True)
    client_request_id = Column(String(64).with_variant(VARCHAR(64, charset="ascii", collation="ascii_bin"), "mysql"), primary_key=True)
    daily_brief_id = Column(Integer, ForeignKey("daily_briefs.id"), nullable=True)
    input_sha256 = Column(String(64), nullable=False)


# 复习日志表（外部仓库补充的复习记录能力）
class ReviewLog(Base):
    __tablename__ = "review_logs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    brief_id = Column(Integer, ForeignKey("daily_briefs.id"))
    review_at = Column(DateTime)
    feynman_score = Column(Integer)

    user = relationship("UserInformation")
    daily_brief = relationship("DailyBrief")


# 知识树问答会话（结构化轨迹元数据）
class KnowledgeTreeSession(Base):
    __tablename__ = "knowledge_tree_sessions"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(String(128), unique=True, nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), nullable=True, index=True)
    tree_id = Column(String(128), nullable=True, index=True)
    source = Column(String(255), nullable=True)
    current_node_id = Column(String(255), nullable=True, index=True)
    current_node_path = Column(Text, nullable=True)
    current_node_title = Column(String(255), nullable=True)
    question_count = Column(Integer, nullable=False, default=0)
    started_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    last_active_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    cleared_at = Column(DateTime().with_variant(DATETIME(fsp=6), "mysql"), nullable=True)
    archive_session_id = Column(String(255), nullable=True)
    archive_map_request_id = Column(String(64), nullable=True)
    __table_args__ = (Index("idx_question_session_origin", "user_id", "tree_id", "archive_map_request_id"),)

    questions = relationship(
        "KnowledgeTreeQuestion",
        back_populates="session",
        cascade="all, delete-orphan",
    )


# 知识树问答轨迹（问题、节点上下文和检索摘要）
class KnowledgeTreeQuestion(Base):
    __tablename__ = "knowledge_tree_questions"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(Integer, ForeignKey("knowledge_tree_sessions.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), nullable=True, index=True)
    turn_index = Column(Integer, nullable=False)
    query = Column(Text, nullable=False)
    rewritten_query = Column(Text, nullable=True)
    tree_id = Column(String(128), nullable=True, index=True)
    node_id = Column(String(255), nullable=True, index=True)
    node_path = Column(Text, nullable=True)
    node_title = Column(String(255), nullable=True)
    retrieved_node_ids = Column(JSON, nullable=True)
    retrieval_latency_ms = Column(Integer, nullable=True)
    answer = Column(Text, nullable=True)
    source = Column(String(255), nullable=True)
    created_at = Column(DateTime().with_variant(DATETIME(fsp=6), "mysql"), nullable=False, default=datetime.utcnow)

    session = relationship("KnowledgeTreeSession", back_populates="questions")


class KnowledgeTreeQuestionRequest(Base):
    __tablename__ = "knowledge_tree_question_requests"
    user_id = Column(Integer, primary_key=True)
    client_request_id = Column(String(64), primary_key=True)
    input_sha256 = Column(String(64), nullable=False)
    session_key = Column(String(128), nullable=False)
    # No FK: a cleared question leaves a deletion receipt to reject late retries.
    question_id = Column(Integer, nullable=True)
    archive_client_request_id = Column(String(64), nullable=True)
    archive_request = Column(JSON, nullable=True)
    __table_args__ = (Index("idx_question_receipts_session_user", "session_key", "user_id"),)


# 精英想法卡片表
class EliteIdeaCard(Base):
    __tablename__ = "elite_idea_cards"

    id = Column(Integer, primary_key=True, index=True)
    daily_brief_id = Column(Integer, ForeignKey("daily_briefs.id"))
    origin_concept = Column(String(100)) # 暂时没有用
    meta_idea_name = Column(String(100))
    meta_explanation = Column(String(100))
    create_at = Column(DateTime)

    # 关系
    daily_brief = relationship("DailyBrief", back_populates="elite_idea_cards")
    elite_idea_cases = relationship("EliteIdeaCase", back_populates="elite_idea_card")
    external_resources = relationship("ExternalResource", back_populates="elite_idea_card")

# 精英想法案例表
class EliteIdeaCase(Base):
    __tablename__ = "elite_idea_cases"

    id = Column(Integer, primary_key=True, index=True)
    meta_id = Column(Integer, ForeignKey("elite_idea_cards.id"))
    case_title = Column(String(100))
    case_content = Column(String(100))
    image_path = Column(String(100))
    query_rewrite = Column(Text(100))

    # 关系
    elite_idea_card = relationship("EliteIdeaCard", back_populates="elite_idea_cases")

# 外部资源表
class ExternalResource(Base):
    __tablename__ = "external_resources"

    id = Column(Integer, primary_key=True, index=True)
    card_id = Column(Integer, ForeignKey("elite_idea_cards.id"))
    title = Column(String(100))
    url = Column(String(100))
    LLM_context = Column(Text(100))
    source = Column(String(100))

    # 关系
    elite_idea_card = relationship("EliteIdeaCard", back_populates="external_resources")

# 用户截图表
class UserScreenshot(Base):
    __tablename__ = "user_screenshots"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    image_path = Column(String(100))
    vlm_analysis = Column(Text(100))
    upload_date = Column(Date, index=True)

    # 关系
    user = relationship("UserInformation", back_populates="user_screenshots")

# 关联简报表
class AssociationBrief(Base):
    __tablename__ = "association_briefs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    content = Column(Text(100))
    notes_date = Column(DateTime, ForeignKey("daily_briefs.created_at"))
    screenshot_date = Column(Date, ForeignKey("user_screenshots.upload_date"))
    created_at = Column(DateTime)

    # 关系
    user = relationship("UserInformation", back_populates="association_briefs")


# 知识图谱表
class KnowledgeMap(Base):
    __tablename__ = "knowledge_maps"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    source_doc_id = Column(Integer, ForeignKey("source_documents.id"))
    map_json = Column(JSON)
    created_at = Column(DateTime, default=datetime.utcnow)
    title = Column(Text)
    summary = Column(Text)
    node_count = Column(Integer, nullable=False, default=0)
    summary_ready = Column(Boolean, nullable=False, default=False)
    server_revision = Column(String(64))
    __table_args__ = (Index("idx_maps_user_created_id", "user_id", "created_at", "id"),)

    # 关系
    user = relationship("UserInformation", back_populates="knowledge_maps")
    source_document = relationship("SourceDocument", back_populates="knowledge_maps")


class KnowledgeMapRequest(Base):
    """Durable, account-scoped creation receipts; existing maps need no column migration."""
    __tablename__ = "knowledge_map_requests"

    user_id = Column(Integer, ForeignKey("user_information.id"), primary_key=True)
    client_request_id = Column(
        String(64).with_variant(VARCHAR(64, charset="ascii", collation="ascii_bin"), "mysql"),
        primary_key=True,
    )
    knowledge_map_id = Column(Integer, ForeignKey("knowledge_maps.id"), nullable=True, index=True)


class KnowledgeMapIndexState(Base):
    """One desired index revision per map/account; deletion survives removal of the map."""
    __tablename__ = "knowledge_map_index_states"
    map_id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), primary_key=True)
    desired_revision = Column(String(64), nullable=False)
    deleted = Column(Boolean, nullable=False, default=False)
    acknowledged_revision = Column(String(64), nullable=True)

# 图谱交互日志表
class MapInteractionLog(Base):
    __tablename__ = "map_interaction_logs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    source_doc_id = Column(Integer, ForeignKey("source_documents.id"))
    node_id = Column(String(100))
    user_query = Column(Text(100))
    ai_response = Column(Text(100))
    created_at = Column(DateTime)
    is_distilled = Column(Integer)

    # 关系
    user = relationship("UserInformation", back_populates="map_interaction_logs")
    source_document = relationship("SourceDocument", back_populates="map_interaction_logs")

# 学者笔记表
class ScholarNote(Base):
    __tablename__ = "scholar_notes"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    daily_brief_id = Column(Integer, ForeignKey("daily_briefs.id"))
    note_title = Column(String(100))
    note_content = Column(Text(100))
    created_at = Column(DateTime)
    updated_at = Column(DateTime)

    # 关系
    user = relationship("UserInformation", back_populates="scholar_notes")
    daily_brief = relationship("DailyBrief", back_populates="scholar_notes")


# 图谱认知快照表
class MapCognitiveSnapshot(Base):
    __tablename__ = "map_cognitive_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    source_doc_id = Column(Integer, ForeignKey("source_documents.id"))
    last_processed_log_id = Column(Integer)
    snapshot_content = Column(Text(100))
    path_nodes = Column(JSON)
    version = Column(Integer)
    last_log_id = Column(Integer)

    # 关系
    user = relationship("UserInformation", back_populates="map_cognitive_snapshots")
    source_document = relationship("SourceDocument", back_populates="map_cognitive_snapshots")


class AppUsageLog(Base):
    __tablename__ = "app_usage_logs"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("user_information.id"))
    start_time = Column(DateTime)          # 本次打开 App 的时间
    end_time = Column(DateTime)            # 本次离开 App 的时间
    duration_seconds = Column(Integer)     # 使用时长（秒）

    # 关系
    user = relationship("UserInformation")


class MeetingMemo(Base):
    """服务器端的会议纪要事实记录；音频本体仍由文件/对象存储负责。"""

    __tablename__ = "meeting_memos"
    __table_args__ = (Index("idx_meeting_memos_user_created_id", "user_id", "created_at", "id"),)

    id = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), nullable=False, index=True)
    raw_text = Column(Text, nullable=True)
    summary = Column(Text, nullable=True)
    points_json = Column(Text, nullable=True)
    todos_json = Column(Text, nullable=True)
    minutes_markdown = Column(Text, nullable=True)
    audio_file_name = Column(String(255), nullable=True)
    audio_file_size = Column(Integer, nullable=True)
    course_name = Column(String(255), nullable=True)
    topic = Column(String(255), nullable=True)
    duration = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    user = relationship("UserInformation")


class MeetingMemoTombstone(Base):
    """Deletion intent survives a missing memo and late generation retries."""
    __tablename__ = "meeting_memo_tombstones"
    user_id = Column(Integer, ForeignKey("user_information.id"), primary_key=True)
    memo_id = Column(String(64), primary_key=True)
    deleted_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class EliteIdeaSnapshot(Base):
    """Account-owned complete cards, independent of generated-file/cache lifetimes."""
    __tablename__ = "elite_idea_snapshots"
    __table_args__ = (Index("idx_elite_snapshots_user_created_id", "user_id", "created_at", "id"),)

    id = Column(String(64).with_variant(VARCHAR(64, charset="utf8mb4", collation="utf8mb4_bin"), "mysql"), primary_key=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, index=True)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    category = Column(Text, nullable=False)
    title = Column(Text, nullable=False)
    description = Column(Text, nullable=False)
    instances = Column(JSON, nullable=False)


class EliteIdeaImageAsset(Base):
    """Immutable image bodies, deduplicated by content; access requires an owned snapshot."""
    __tablename__ = "elite_idea_image_assets"

    id = Column(String(64), primary_key=True)
    mime_type = Column(String(32), nullable=False)
    body = Column(LargeBinary().with_variant(LONGBLOB(), "mysql"), nullable=False)


class PhotoSnapshot(Base):
    __tablename__ = "photo_snapshots"
    id = Column(String(64).with_variant(VARCHAR(64, charset="ascii", collation="ascii_bin"), "mysql"), primary_key=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), nullable=False)
    created_at = Column(DateTime().with_variant(DATETIME(fsp=3), "mysql"), nullable=False)
    file_name = Column(String(255), nullable=False)
    mime_type = Column(String(64), nullable=False)
    sha256 = Column(String(64), nullable=False)
    byte_size = Column(Integer, nullable=False)
    body = Column(LargeBinary().with_variant(LONGBLOB(), "mysql"), nullable=False)
    analysis_json = Column(Text().with_variant(LONGTEXT(), "mysql"))
    __table_args__ = (Index("ix_photo_owner_created_id", "user_id", "created_at", "id"),)


class SparkyLinkSnapshot(Base):
    __tablename__ = "sparky_link_snapshots"
    __table_args__ = (Index("idx_sparky_snapshots_user_created_id", "user_id", "created_at", "id"),)

    id = Column(String(64).with_variant(VARCHAR(64, charset="ascii", collation="ascii_bin"), "mysql"), primary_key=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), nullable=False)
    date_a = Column(Date, nullable=False)
    date_b = Column(Date, nullable=False)
    insight = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=False)
    concepts = Column(Text().with_variant(LONGTEXT(), "mysql"), nullable=False)
    created_at = Column(DateTime, nullable=False)


class SparkyDiscoveryCache(Base):
    """Approved reusable associations, separate from user-facing immutable history."""
    __tablename__ = "sparky_discovery_cache"
    id = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), nullable=False)
    external_date = Column(Date, nullable=False)
    screenshot_fingerprint = Column(String(64), nullable=False)
    pipeline_revision = Column(String(64), nullable=False)
    association = Column(JSON, nullable=False)
    assessment = Column(JSON, nullable=False)
    anchors = Column(JSON, nullable=False)
    sources = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    __table_args__ = (Index("ix_sparky_cache_lookup", "user_id", "external_date", "screenshot_fingerprint", "pipeline_revision"),)


class SparkyDiscoveryJob(Base):
    """SQL leases fence concurrent nightly workers; completed jobs are durable receipts."""
    __tablename__ = "sparky_discovery_jobs"
    id = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), nullable=False)
    external_date = Column(Date, nullable=False)
    scheduled_date = Column(Date, nullable=False)
    pipeline_revision = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    lease_token = Column(String(64), nullable=True)
    lease_until = Column(DateTime, nullable=True)
    next_attempt_at = Column(DateTime, nullable=False)
    input_signature = Column(String(64), nullable=True)
    result = Column(JSON, nullable=True)
    updated_at = Column(DateTime, nullable=False)
    __table_args__ = (Index("ix_sparky_jobs_due", "status", "next_attempt_at", "lease_until"),
        Index("ix_sparky_jobs_owner_day", "user_id", "external_date", "scheduled_date"))


class KnowledgeCardSnapshot(Base):
    """Exact mobile card snapshots; multiple cards on the same day keep separate identities."""

    __tablename__ = "knowledge_card_snapshots"
    __table_args__ = (Index("idx_card_snapshots_user_created_id", "user_id", "created_at", "id"),)

    id = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("user_information.id"), nullable=False, index=True)
    raw_json = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False, index=True)
    pdf_display_name = Column(Text, nullable=True)
    pdf_uri = Column(Text, nullable=True)
    category = Column(Text, nullable=True)
    color_hex = Column(Text, nullable=True)
    header_title = Column(Text, nullable=True)
    header_subtitle = Column(Text, nullable=True)
    footer_quote = Column(Text, nullable=True)
    server_revision = Column(String(64), nullable=True)


class ClassroomBriefEntry(Base):
    """Additive callback notes; retain receipts when a recap card is deleted."""
    __tablename__ = "classroom_brief_entries"
    user_id = Column(Integer, ForeignKey("user_information.id"), primary_key=True)
    request_id = Column(String(64), primary_key=True)
    input_sha256 = Column(String(64), nullable=False)
    card_id = Column(String(64), nullable=False)
    target_date = Column(Date, nullable=False)
    summary = Column(Text, nullable=False)
    sources = Column(JSON, nullable=False)
    created_at = Column(DateTime, nullable=False)
    __table_args__ = (Index("idx_classroom_entries_owner_day", "user_id", "target_date"),)


class KnowledgeCardReflectionReceipt(Base):
    """Keep accepted reflection identities even after later edits or deletions."""
    __tablename__ = "knowledge_card_reflection_receipts"
    user_id = Column(Integer, ForeignKey("user_information.id"), primary_key=True)
    client_request_id = Column(String(64).with_variant(VARCHAR(64, charset="utf8mb4", collation="utf8mb4_bin"), "mysql"), primary_key=True)
    card_id = Column(String(64).with_variant(VARCHAR(64, charset="utf8mb4", collation="utf8mb4_bin"), "mysql"), nullable=False)
    input_sha256 = Column(String(64), nullable=False)
    result_sha256 = Column(String(64), nullable=False)
    applied_revision = Column(String(64), nullable=False)


def ensure_legacy_parent_indexes():
    """MySQL requires indexed parent columns before creating legacy date-based FKs."""
    inspector = inspect(engine)
    existing = set(inspector.get_table_names())
    with engine.begin() as connection:
        for table, column in (("daily_briefs", "created_at"), ("user_screenshots", "upload_date")):
            if table in existing and not any((index.get("column_names") or [])[:1] == [column]
                for index in inspector.get_indexes(table)):
                connection.execute(text(f"CREATE INDEX ix_{table}_{column} ON {table} ({column})"))


def get_db(request: Request):
    db = SessionLocal()
    try:
        owner = getattr(request.state, "user_id", None)
        if owner is not None:
            account = db.get(UserInformation, owner)
            if account is None or account.email != getattr(request.state, "subject", None):
                raise HTTPException(401, "Account no longer exists")
            from ownership import scope_session
            scope_session(db, owner)
        yield db
    finally:
        db.close()


def ensure_schema_compatibility() -> None:
    """Apply small additive migrations missing from legacy databases.

    ``create_all`` creates new tables but does not add columns to an existing
    table. This keeps old MySQL volumes and local SQLite databases compatible
    while a full migration framework is still unnecessary for this project.
    """
    inspector = inspect(engine)
    migrations = {
        "knowledge_tree_sessions": {
            "cleared_at": "ALTER TABLE knowledge_tree_sessions ADD COLUMN cleared_at " + ("DATETIME(6)" if engine.dialect.name == "mysql" else "DATETIME"),
            "archive_session_id": "ALTER TABLE knowledge_tree_sessions ADD COLUMN archive_session_id VARCHAR(255)",
            "archive_map_request_id": "ALTER TABLE knowledge_tree_sessions ADD COLUMN archive_map_request_id VARCHAR(64)",
        },
        "knowledge_maps": {
            "title": "ALTER TABLE knowledge_maps ADD COLUMN title TEXT",
            "summary": "ALTER TABLE knowledge_maps ADD COLUMN summary TEXT",
            "node_count": "ALTER TABLE knowledge_maps ADD COLUMN node_count INTEGER NOT NULL DEFAULT 0",
            "summary_ready": "ALTER TABLE knowledge_maps ADD COLUMN summary_ready BOOLEAN NOT NULL DEFAULT 0",
            "server_revision": "ALTER TABLE knowledge_maps ADD COLUMN server_revision VARCHAR(64)",
        },
        "knowledge_card_snapshots": {
            "server_revision": "ALTER TABLE knowledge_card_snapshots ADD COLUMN server_revision VARCHAR(64)",
        },
        "daily_briefs": {
            "next_review_date": "ALTER TABLE daily_briefs ADD COLUMN next_review_date DATE",
        },
        "knowledge_tree_questions": {
            "tree_id": "ALTER TABLE knowledge_tree_questions ADD COLUMN tree_id VARCHAR(128)",
            "source": "ALTER TABLE knowledge_tree_questions ADD COLUMN source VARCHAR(255)",
        },
        "knowledge_tree_question_requests": {
            "archive_client_request_id": "ALTER TABLE knowledge_tree_question_requests ADD COLUMN archive_client_request_id VARCHAR(64)",
            "archive_request": "ALTER TABLE knowledge_tree_question_requests ADD COLUMN archive_request JSON",
        },
    }
    statements = []
    for table_name, columns_to_add in migrations.items():
        existing = {column["name"] for column in inspector.get_columns(table_name)}
        statements.extend(
            statement
            for column_name, statement in columns_to_add.items()
            if column_name not in existing
        )
    index_migrations = {
        "knowledge_tree_questions": ("idx_knowledge_tree_questions_tree_id", "tree_id"),
    }
    for table_name, index_name, columns in (
        ("knowledge_tree_sessions", "idx_question_session_origin", ["user_id", "tree_id", "archive_map_request_id"]),
        ("daily_briefs", "idx_daily_briefs_user_created_id", ["user_id", "created_at", "id"]),
        ("daily_brief_requests", "idx_daily_brief_requests_user_brief", ["user_id", "daily_brief_id"]),
    ):
        if not any((index.get("column_names") or [])[:len(columns)] == columns for index in inspector.get_indexes(table_name)):
            statements.append(f"CREATE INDEX {index_name} ON {table_name} ({', '.join(columns)})")
    for table_name, (index_name, column_name) in index_migrations.items():
        has_column_index = any(
            column_name in (index.get("column_names") or [])
            for index in inspector.get_indexes(table_name)
        )
        if not has_column_index:
            statements.append(f"CREATE INDEX {index_name} ON {table_name} ({column_name})")
    if not any((index.get("column_names") or [])[:3] == ["user_id", "created_at", "id"]
        for index in inspector.get_indexes("meeting_memos")):
        statements.append("CREATE INDEX idx_meeting_memos_user_created_id ON meeting_memos (user_id, created_at, id)")
    if not any((index.get("column_names") or [])[:3] == ["user_id", "created_at", "id"]
        for index in inspector.get_indexes("knowledge_card_snapshots")):
        statements.append("CREATE INDEX idx_card_snapshots_user_created_id ON knowledge_card_snapshots (user_id, created_at, id)")
    if not any((index.get("column_names") or [])[:3] == ["user_id", "created_at", "id"]
        for index in inspector.get_indexes("knowledge_maps")):
        statements.append("CREATE INDEX idx_maps_user_created_id ON knowledge_maps (user_id, created_at, id)")
    if engine.dialect.name == "mysql":
        for table_name, column_name in (("knowledge_tree_questions", "created_at"), ("knowledge_tree_sessions", "cleared_at")):
            column = next((item for item in inspector.get_columns(table_name) if item["name"] == column_name), None)
            if column and getattr(column["type"], "fsp", None) != 6:
                nullability = "NULL" if column["nullable"] else "NOT NULL"
                statements.append(f"ALTER TABLE {table_name} MODIFY COLUMN {column_name} DATETIME(6) {nullability}")
        for column in inspector.get_columns("source_documents"):
            if column["name"] in {"file_name", "file_path"} and not isinstance(column["type"], LONGTEXT):
                statements.append(f"ALTER TABLE source_documents MODIFY COLUMN {column['name']} LONGTEXT NULL")
        with engine.connect() as connection:
            elite_collation = connection.execute(text("SELECT COLLATION_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='elite_idea_snapshots' AND COLUMN_NAME='id'")).scalar_one()
        if elite_collation != "utf8mb4_bin":
            # Binary ordering matches mobile ASCII cursor IDs, while preserving any old Unicode ID.
            statements.append("ALTER TABLE elite_idea_snapshots MODIFY COLUMN id VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL")
    if not any((index.get("column_names") or [])[:3] == ["user_id", "created_at", "id"]
        for index in inspector.get_indexes("elite_idea_snapshots")):
        statements.append("CREATE INDEX idx_elite_snapshots_user_created_id ON elite_idea_snapshots (user_id, created_at, id)")
    if statements:
        with engine.begin() as connection:
            for statement in statements:
                connection.execute(text(statement))
    _restore_session_origins()


def _restore_session_origins():
    """Fill new lookup columns only from previously verified immutable SQL origin receipts."""
    from question_provenance import digest, sql_session_key, local_map_request_id
    with SessionLocal() as db:
        while True:
            rows = db.query(KnowledgeTreeQuestionRequest, KnowledgeTreeSession).join(KnowledgeTreeQuestion,
                KnowledgeTreeQuestionRequest.question_id == KnowledgeTreeQuestion.id).join(KnowledgeTreeSession,
                KnowledgeTreeQuestion.session_id == KnowledgeTreeSession.id).filter(
                KnowledgeTreeSession.archive_session_id.is_(None), KnowledgeTreeQuestionRequest.archive_client_request_id.isnot(None),
                KnowledgeTreeQuestionRequest.archive_request.isnot(None)).limit(100).all()
            if not rows: break
            for receipt, session in rows:
                request = receipt.archive_request
                if not isinstance(request, dict): raise ValueError("Invalid historical question origin; retained")
                scope = {key: request.get(key) for key in ("user_id", "tree_id", "map_id", "session_id")}
                identity = digest(scope) + "." + digest([scope, receipt.archive_client_request_id])
                if (scope["user_id"] != receipt.user_id or scope["user_id"] != session.user_id or scope["tree_id"] != session.tree_id or not isinstance(scope["session_id"], str) or
                    sql_session_key(scope) != session.session_id or receipt.session_key != session.session_id or digest(identity) != receipt.client_request_id):
                    raise ValueError("Historical question origin conflicts with SQL session; retained")
                raw = scope["session_id"]
                origin = local_map_request_id(raw, scope["user_id"], scope["map_id"])
                if session.archive_session_id is not None and (session.archive_session_id != raw or session.archive_map_request_id != origin):
                    raise ValueError("Historical session origins conflict; retained")
                session.archive_session_id, session.archive_map_request_id = raw, origin
            db.commit()

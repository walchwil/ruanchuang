"""Compatibility exports and composition for the Learning API domain routers."""
from fastapi import APIRouter
from api_schemas import (
    UserBase,
    UserCreate,
    UserUpdate,
    UserResponse,
    UserAuthRequest,
    TokenResponse,
    AppUsageCreate,
    AppUsageResponse,
    AppUsageStatsResponse,
    MeetingMemoBase,
    MeetingMemoResponse,
    MeetingMemoSummaryResponse,
    SourceDocumentBase,
    SourceDocumentCreate,
    SourceDocumentUpdate,
    SourceDocumentResponse,
    DailyBriefBase,
    DailyBriefCreate,
    DailyBriefUpdate,
    DailyBriefResponse,
    ReviewLogBase,
    ReviewLogCreate,
    ReviewLogUpdate,
    ReviewLogResponse,
    KnowledgeTreeSessionBase,
    KnowledgeTreeSessionUpsert,
    KnowledgeTreeSessionResponse,
    KnowledgeTreeQuestionCreate,
    KnowledgeTreeQuestionResponse,
    EliteIdeaCardBase,
    EliteIdeaCardCreate,
    EliteIdeaCardUpdate,
    EliteIdeaCardResponse,
    EliteIdeaCaseBase,
    EliteIdeaCaseCreate,
    EliteIdeaCaseUpdate,
    EliteIdeaCaseResponse,
    ExternalResourceBase,
    ExternalResourceCreate,
    ExternalResourceUpdate,
    ExternalResourceResponse,
    UserScreenshotBase,
    UserScreenshotCreate,
    UserScreenshotUpdate,
    UserScreenshotResponse,
    AssociationBriefBase,
    AssociationBriefCreate,
    AssociationBriefUpdate,
    AssociationBriefResponse,
    ScholarNoteBase,
    ScholarNoteCreate,
    ScholarNoteUpdate,
    ScholarNoteResponse,
    KnowledgeMapBase,
    KnowledgeMapCreate,
    KnowledgeMapUpdate,
    KnowledgeMapResponse,
    KnowledgeMapSummaryResponse,
    MapInteractionLogBase,
    MapInteractionLogCreate,
    MapInteractionLogUpdate,
    MapInteractionLogResponse,
    MapCognitiveSnapshotBase,
    MapCognitiveSnapshotCreate,
    MapCognitiveSnapshotUpdate,
    MapCognitiveSnapshotResponse
)
from api.accounts import router as accounts_router, register, login, create_user, get_user, get_users, update_user, delete_user
from api.activity import router as activity_router, record_app_usage, get_usage_stats, upsert_meeting_memo, get_meeting_memos, get_meeting_memo, delete_meeting_memo, create_review_log, get_review_log, get_review_logs, update_review_log, delete_review_log
from api.documents import router as documents_router, upload_pdf, create_source_document, _source_document_from_receipt, get_source_document, get_source_documents, update_source_document, delete_source_document
from api.briefs import router as briefs_router, create_daily_brief, _daily_brief_from_receipt, get_daily_brief, get_daily_briefs, update_daily_brief, delete_daily_brief
from api.ideas import router as ideas_router, create_elite_idea_card, get_elite_idea_card, get_elite_idea_cards, update_elite_idea_card, delete_elite_idea_card, create_elite_idea_case, get_elite_idea_case, get_elite_idea_cases, update_elite_idea_case, delete_elite_idea_case, create_external_resource, get_external_resource, get_external_resources, update_external_resource, delete_external_resource
from api.notes import router as notes_router, create_user_screenshot, get_user_screenshot, get_user_screenshots, update_user_screenshot, delete_user_screenshot, create_association_brief, get_association_brief, get_association_briefs, update_association_brief, delete_association_brief, create_scholar_note, get_scholar_note, get_scholar_notes, update_scholar_note, delete_scholar_note
from api.maps import router as maps_router, get_knowledge_map_request, create_knowledge_map, _knowledge_map_from_receipt, _validate_map_source, _knowledge_map_receipt_with_source, _count_tree_nodes, _map_projection, _refresh_map_summary, _backfill_map_summary, get_knowledge_map_summaries, get_knowledge_map, get_knowledge_maps, update_knowledge_map, delete_knowledge_map, create_map_interaction_log, get_map_interaction_log, get_map_interaction_logs, update_map_interaction_log, delete_map_interaction_log, create_map_cognitive_snapshot, get_map_cognitive_snapshot, get_map_cognitive_snapshots, update_map_cognitive_snapshot, delete_map_cognitive_snapshot
from api.questions import router as questions_router, _session_payload, _question_payload, upsert_knowledge_tree_session, get_knowledge_tree_session, get_knowledge_tree_questions, delete_knowledge_tree_session, record_knowledge_tree_question, _record_question_once

api_router = APIRouter()
api_router.include_router(accounts_router)
api_router.include_router(activity_router)
api_router.include_router(documents_router)
api_router.include_router(briefs_router)
api_router.include_router(ideas_router)
api_router.include_router(notes_router)
api_router.include_router(maps_router)
api_router.include_router(questions_router)

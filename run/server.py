import os
import sys
import time
import json
import uuid
import glob
import shutil
import threading
import base64
import hashlib
import asyncio
from collections import OrderedDict
from datetime import datetime
from fastapi import FastAPI, UploadFile, File, HTTPException, BackgroundTasks, Form, Response, Query, Request
from fastapi.responses import JSONResponse, FileResponse
from pydantic import BaseModel, Field
from typing import List, Dict, Any, Optional

# Resolve local packages before importing skills and API adapters.  This keeps
# both documented entrypoints working: ``python run/server.py`` and
# ``python -m run.server``.
project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if project_root not in sys.path:
    sys.path.insert(0, project_root)
knowledge_tree_root = os.path.join(project_root, "knowledge_tree")
if os.path.isdir(knowledge_tree_root) and knowledge_tree_root not in sys.path:
    sys.path.insert(0, knowledge_tree_root)

from skill.pdf_processor import process_pdf_file
from skill.lecture_handout_generator import process_pdf_to_handout, handout_to_markdown
from skill.screenshot_analyzer import (
    analyze_screenshot_bytes,
    extract_all_info_from_screenshot_bytes,
    analyze_screenshot_brief_association,
)
from skill.recommendation_engine import analyze_user_profile, generate_recommendations
from skill.meeting_transcriber import transcribe_audio_file
from run.services.meeting_transcriptions import pending_meeting_transcriptions, resume_meeting_transcription
from skill.query_rewriter import semantic_rewrite
from skill.config import UPLOAD_DIR
from run.api.gateway_schemas import (
    RegisterRequest,
    RegisterResponse,
    KnowledgeTreeQARequest,
    KnowledgeTreeHistoryRequest,
    KnowledgeTreeChatHistoryRequest,
    KnowledgeTreeChatClearRequest,
    KnowledgeTreeIngestTreeRequest,
    KnowledgeTreeDocumentsAddRequest,
    JobCreateResp,
    JobStatusResp,
    UserHistory,
    UserProfileRequest,
    RecommendRequest,
    QueryRewriteRequest,
    DailyBriefingRequest,
    UpdateBriefingRequest,
    ScreenshotBriefAssociationRequest,
    DailyBriefForDbResponse,
    DailyBriefMinimalResponse,
    SparkLinkBriefRequest,
    EliteIdeaCardDbResponse
)
from run.services.job_stores import QUESTION_JOBS, PDF_JOBS, PDF_DERIVATIVES, PDF_WORKFLOWS
from run.api.knowledge import (
    router as knowledge_router,
    _answer_knowledge_question,
    _complete_knowledge_question,
    _complete_knowledge_question_analysis,
    _kt_create_response,
    _kt_get_chroma_path,
    _kt_get_max_sessions,
    _kt_get_or_create_session,
    _kt_normalize_node_path,
    knowledge_tree_chat_clear,
    knowledge_tree_chat_history,
    knowledge_tree_clear_history,
    knowledge_tree_documents_add,
    knowledge_tree_health,
    knowledge_tree_history,
    knowledge_tree_ingest_tree,
    knowledge_tree_qa_ask
)
from run.services.elite_presentation import (
    read_elite_ideas, _elite_ideas_image_url, _elite_ideas_image_data_url,
    _guess_image_mime_from_path, _bg_generate_elite_ideas_from_handout,
)
from run.api.briefs import router as briefs_router, api_generate_daily_briefing, api_generate_sparklink_brief, api_get_daily_briefing, api_update_daily_briefing
from run.api.recommendations import router as recommendations_router, _build_user_history_from_daily_briefs, _scan_daily_brief_files_for_user, analyze_profile, recommend_content, recommend_content_get
from run.api.screenshots import router as screenshots_router, _try_persist_user_screenshot_to_learning_db, analyze_screenshot, analyze_screenshot_brief_association_api, extract_screenshot_info
from run.api.activities import router as activities_router, meeting_transcribe, query_rewrite
from run.api.chat import (
    router as chat_router,
    ChatRequest,
    ChatHistoryRequest,
    chat,
    get_chat_history,
    clear_chat_history,
)
from run.services.screenshot_service import process_screenshot
from run.services.upload_service import save_upload
from run.services.learning_db import (
    api_base_url as _learning_db_api_base_url,
    persist_user_screenshot as _persist_user_screenshot,
    requests_session_for_url as _requests_session_for_url,
    try_extract_user_id_from_jwt as _try_extract_user_id_from_jwt,
)
from run.services.knowledge_trajectory import (
    load_recent_questions as _load_recent_knowledge_questions,
)
from run.services.elite_ideas_persistence import (
    _try_persist_elite_ideas_file_to_learning_db,
)
from run.services.elite_history import owned_filename, scope_payload, persist_owned_file, replay_owned_files
from run.services.elite_generation import pending_elite_generations, resume_elite_generation
from run.services.legacy_archives import replay_legacy_archives
from run.services.card_reflections import replay_card_reflections
from run.services.sparky_history import generate_owned_link, try_persist_link_archive, replay_link_archives
from run.services.photo_history import generate_owned_photo, try_persist_photo_archive, replay_photo_archives
from run.services.pdf_jobs import PdfJobStore, PdfJobConflict
from run.services.pdf_history import try_deliver_pdf_tree, replay_pdf_history
from run.services.pdf_derivatives import PdfDerivativeStore
from run.services.knowledge_index import flatten_tree_to_docs as _kt_flatten_tree_to_docs, KnowledgeIndexConsumer
from run.services.knowledge_questions import KnowledgeQuestionStore, QuestionCleared, QuestionAnswerPending, _time as _question_time

from skill.ebbinghaus_recommender import recommend_ebbinghaus_brief
from skill.elite_ideas_extractor import process_handout_to_elite_ideas
from skill.daily_briefing_generator import (
    generate_daily_briefing,
    update_daily_briefing,
    load_daily_briefing,
    get_briefs_to_review,
    generate_daily_brief_for_db,
    load_latest_handout_from_storage,
    process_handout_to_daily_brief_for_db,
    save_daily_brief_payload,
    to_minimal_daily_brief_response,
    _build_daily_brief_create_payload,
    _update_briefing_via_llm,
    generate_prompt_questions,
)
from skill.knowledge_tree_generator import process_bytes_to_knowledge_tree
from skill.sparklink_brief_generator import process_sparklink_brief


# 初始化 FastAPI
app = FastAPI(title="PDF to NoteCard API")


@app.on_event("startup")
async def _prepare_knowledge_encoder():
    # Prepare inside the serving process before recovery threads or requests can load models.
    from knowledge_tree.chroma_search import get_owned_embedding_function, get_chroma_client
    def prepare():
        encoder = get_owned_embedding_function()
        vectors = encoder(["知识树服务启动语义检索检查"])
        if len(vectors) != 1 or not len(vectors[0]):
            raise RuntimeError("Knowledge encoder startup verification failed")
        get_chroma_client(_kt_get_chroma_path())
        print(f"Knowledge encoder ready in serving process: {getattr(encoder, 'device', 'hash fixture')}, "
              f"{len(vectors[0])} dimensions", flush=True)
    await asyncio.to_thread(prepare)

from run.services.job_coordination import validate_worker_configuration
validate_worker_configuration()
app.include_router(chat_router)
app.include_router(knowledge_router)
app.include_router(briefs_router)
app.include_router(recommendations_router)
app.include_router(screenshots_router)
app.include_router(activities_router)
from run.api.pdf_workflows import router as pdf_workflows_router
app.include_router(pdf_workflows_router)
from run.api.open_source import router as open_source_router
app.include_router(open_source_router)


@app.post("/register", response_model=RegisterResponse)
async def register_user(request: RegisterRequest):
    """注册用户（写入 Learning_DB）。

    前端只需传 email + password；本服务会转发到 Learning_DB 的 /register 完成入库。
    """

    base_url = _learning_db_api_base_url()
    url = f"{base_url}/register"

    name = request.name
    if not isinstance(name, str) or not name.strip():
        try:
            name = (request.email.split("@", 1)[0] or "").strip() or None
        except Exception:
            name = None

    payload: Dict[str, Any] = {
        "email": request.email,
        "password": request.password,
        "name": name,
    }

    with _requests_session_for_url(url) as session:
        try:
            resp = session.post(url, json=payload, timeout=10)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Learning_DB 注册接口不可用: {e}")

    try:
        data = resp.json()
    except Exception:
        raise HTTPException(status_code=502, detail=f"Learning_DB 返回非 JSON: HTTP {resp.status_code}")

    if not isinstance(data, dict) or "code" not in data or "message" not in data:
        raise HTTPException(status_code=502, detail=f"Learning_DB 返回结构异常: HTTP {resp.status_code}")

    # 兼容：若 Learning_DB 老版本没返回 user_id，则从 token 里解析出来回填
    if isinstance(data, dict) and data.get("user_id") is None:
        uid = _try_extract_user_id_from_jwt(data.get("token"))
        if uid is not None:
            data["user_id"] = uid

    return data


# ===== Knowledge Tree (RAG QA) 会话缓存 =====


# Elite Ideas 落盘目录（使用绝对路径，避免启动 cwd 不同导致读写不一致）
ELITE_IDEAS_DIR = os.path.join(project_root, "data", "elite_ideas")
ELITE_IDEAS_IMAGE_DIR = os.path.join(ELITE_IDEAS_DIR, "images")
os.makedirs(ELITE_IDEAS_IMAGE_DIR, exist_ok=True)

# 对前端暴露 Elite Ideas 图片静态访问路径：/elite_ideas/images/{filename}
@app.get("/elite_ideas/images/{filename}")
def owned_elite_image(filename: str, request: Request):
    # Legacy image filenames carry no owner. Verify an owned archive references them.
    if os.path.basename(filename) != filename or filename in {".", ".."}:
        raise HTTPException(404, "Image not found")
    owner = request.state.user_id
    def references(value):
        if isinstance(value, dict):
            return any(os.path.basename(str(value.get(key, "")).replace("\\", "/")) == filename
                for key in ("image_path", "image_url")) or any(references(item) for item in value.values())
        return isinstance(value, list) and any(references(item) for item in value)
    allowed = request.state.internal_service
    if not allowed:
        for path in glob.glob(os.path.join(ELITE_IDEAS_DIR, f"user{owner}_*_elite_ideas_db.json")):
            try:
                with open(path, encoding="utf-8") as archive:
                    if references(json.load(archive)):
                        allowed = True
                        break
            except (OSError, ValueError):
                continue
    path = os.path.realpath(os.path.join(ELITE_IDEAS_IMAGE_DIR, filename))
    root = os.path.realpath(ELITE_IDEAS_IMAGE_DIR)
    if not allowed or os.path.commonpath([root, path]) != root or not os.path.isfile(path):
        raise HTTPException(404, "Image not found")
    return FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})


def _persist_owned_elite_file(path: str, user_id: int) -> None:
    try:
        persist_owned_file(path, user_id, _elite_ideas_image_data_url, _elite_ideas_image_url)
    except Exception as error:
        print("[elite_history] retained pending archive", os.path.basename(path), type(error).__name__)


def _run_elite_generation_job(filename):
    result = resume_elite_generation(filename, ELITE_IDEAS_DIR, process_handout_to_elite_ideas)
    if not isinstance(result, dict) or not result.get("success"):
        raise RuntimeError("Elite generation remains pending")
    owner = result["accepted_user_id"]
    _persist_owned_elite_file(result["output_json_path"], owner)


@app.on_event("startup")
async def _start_elite_history_replay():
    pdf_tasks = {}
    derivative_tasks = {}
    async def replay_loop():
        recovery_round = 0
        while True:
            try:
                # Recover accepted PDF jobs after restart, with at most two recovery calls in flight.
                for job_id, task in list(pdf_tasks.items()):
                    if task.done():
                        try:
                            task.result()
                        except Exception as error:
                            print("[pdf_jobs] retained input", job_id, type(error).__name__)
                        del pdf_tasks[job_id]
                for key, task in list(derivative_tasks.items()):
                    if task.done():
                        try:
                            task.result()
                        except Exception as error:
                            print("[pdf_derivatives] retained input", key, type(error).__name__)
                        del derivative_tasks[key]
                pending = [("tree", job_id) for job_id in await asyncio.to_thread(PDF_JOBS.pending_ids)]
                pending += [("handout", job_id) for job_id in await asyncio.to_thread(PDF_DERIVATIVES.inputs.pending_ids)]
                pending += [("brief", job_id) for job_id in await asyncio.to_thread(PDF_DERIVATIVES.pending_briefs)]
                pending += [("elite", filename) for filename in await asyncio.to_thread(pending_elite_generations, ELITE_IDEAS_DIR)]
                # New accepted DAG stages have their own bounded admission and retry receipts.
                pending = [(kind, identity) for kind, identity in pending if not PDF_WORKFLOWS.managed(kind, identity)]
                meetings = await asyncio.to_thread(pending_meeting_transcriptions, project_root)
                if meetings:
                    offset = recovery_round % len(meetings)
                    pending += [("meeting", path) for path in meetings[offset:] + meetings[:offset]]
                # Rotate priorities so a sustained tree backlog cannot starve accepted derivatives.
                kinds = ("tree", "handout", "brief", "elite", "meeting")
                priorities = kinds[recovery_round % len(kinds):] + kinds[:recovery_round % len(kinds)]
                recovery_round += 1
                for kind, job_id in sorted(pending, key=lambda item: priorities.index(item[0])):
                    if kind == "tree":
                        if job_id not in pdf_tasks and len(pdf_tasks) + len(derivative_tasks) < 2:
                            pdf_tasks[job_id] = asyncio.create_task(asyncio.to_thread(_run_knowledge_tree_job, job_id))
                            pdf_tasks[job_id].add_done_callback(lambda done: None if done.cancelled() else done.exception())
                        continue
                    key = (kind, job_id)
                    if key not in derivative_tasks and len(pdf_tasks) + len(derivative_tasks) < 2:
                        run_job = (_run_handout_job if kind == "handout" else
                                   _run_pdf_brief_job if kind == "brief" else
                                   _run_elite_generation_job if kind == "elite" else
                                   lambda path: resume_meeting_transcription(path, transcribe_audio_file))
                        derivative_tasks[key] = asyncio.create_task(asyncio.to_thread(run_job, job_id))
                        # Collect errors even when shutdown occurs before the next polling round.
                        derivative_tasks[key].add_done_callback(lambda done: None if done.cancelled() else done.exception())
                results = await asyncio.gather(
                    asyncio.to_thread(replay_owned_files, ELITE_IDEAS_DIR, _elite_ideas_image_data_url, _elite_ideas_image_url),
                    asyncio.to_thread(replay_link_archives, project_root),
                    asyncio.to_thread(replay_photo_archives, project_root),
                    asyncio.to_thread(replay_legacy_archives, project_root),
                    asyncio.to_thread(replay_card_reflections, project_root, _update_briefing_via_llm, generate_prompt_questions),
                    asyncio.to_thread(replay_pdf_history, PDF_JOBS),
                    asyncio.to_thread(PDF_DERIVATIVES.replay, _build_daily_brief_create_payload, handout_to_markdown), return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        print("[learning_history] replay will retry", type(result).__name__)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print("[elite_history] replay will retry", type(error).__name__)
            await asyncio.sleep(30)
    app.state.elite_history_replay = asyncio.create_task(replay_loop())


@app.on_event("shutdown")
async def _stop_elite_history_replay():
    task = getattr(app.state, "elite_history_replay", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@app.on_event("startup")
async def _start_knowledge_index_replay():
    consumer = KnowledgeIndexConsumer(_kt_get_chroma_path())
    async def replay_loop():
        while True:
            try:
                await asyncio.to_thread(consumer.run_once)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print("[knowledge_index] replay will retry", type(error).__name__)
            await asyncio.sleep(30)
    app.state.knowledge_index_replay = asyncio.create_task(replay_loop())


@app.on_event("shutdown")
async def _stop_knowledge_index_replay():
    task = getattr(app.state, "knowledge_index_replay", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ===== 知识树异步 Job 持久存储 =====


def _run_handout_job(job_id):
    return PDF_DERIVATIVES.run_handout(job_id, process_pdf_to_handout, handout_to_markdown)


def _run_pdf_brief_job(job_id):
    response = PDF_DERIVATIVES.run_brief(job_id, process_handout_to_daily_brief_for_db, to_minimal_daily_brief_response)
    PDF_DERIVATIVES.try_deliver_brief(job_id, _build_daily_brief_create_payload)
    return response


def _run_knowledge_tree_job(job_id: str):
    """Run the existing tree generator from a durable, verified input."""
    try:
        PDF_JOBS.run(job_id, process_bytes_to_knowledge_tree)
    except Exception as e:
        print("[pdf_jobs] retained input for retry", job_id, type(e).__name__)
    try_deliver_pdf_tree(PDF_JOBS, job_id)


# ===== 数据模型定义 =====


@app.post("/process_pdf")
async def process_pdf(file: UploadFile = File(...)):
    """上传 PDF 文件 -> 返回 卡片 JSON（逻辑委托给 skill.ai_handlers）"""
    start_time = time.time()

    try:
        file_path = save_upload(file.file, file.filename, UPLOAD_DIR)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"文件上传失败: {e}")

    try:
        result = await asyncio.to_thread(process_pdf_file, file_path, filename=file.filename)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/generate_handout", status_code=204)
async def generate_handout(
    file: UploadFile = File(...),
    background_tasks: BackgroundTasks = None,
    user_id: Optional[int] = Form(None, ge=1),
    request_id: Optional[str] = Form(None, pattern=r"^[A-Za-z0-9_-]{1,64}$"),
    source_file_name: Optional[str] = Form(None),
    source_file_path: Optional[str] = Form(None),
    source_upload_date: Optional[str] = Form(None),
):
    """上传 PDF 文件 -> 生成并落盘讲义（JSON + Markdown），并自动生成对应 Elite Ideas（后台任务）。

    返回：204（不返回内容）。
    """
    start_time = time.time()

    if user_id is not None and request_id is not None:
        fields = (source_file_name, source_file_path, source_upload_date)
        if any(value is not None for value in fields) and not all(value is not None for value in fields):
            raise HTTPException(422, "Source metadata must be supplied together")
        metadata = dict(file_name=source_file_name, file_path=source_file_path, upload_date=source_upload_date) if all(value is not None for value in fields) else None
        try:
            job_id = await asyncio.to_thread(PDF_DERIVATIVES.submit_handout, file.file, file.filename or "upload.pdf", user_id, request_id, metadata)
            filename = await asyncio.to_thread(_run_handout_job, job_id)
            return Response(status_code=204, headers={"X-Handout-Filename": filename, "X-PDF-Request-Version": "1"})
        except PdfJobConflict as error:
            raise HTTPException(409, str(error))
        except ValueError as error:
            raise HTTPException(422, str(error))
        except HTTPException:
            raise
        except Exception as error:
            raise HTTPException(500, str(error))

    try:
        filename = f"user{user_id}_{request_id or uuid.uuid4().hex}.pdf" if user_id is not None else file.filename
        file_path = save_upload(file.file, filename, UPLOAD_DIR)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"文件上传失败: {e}")

    try:
        handout_result = await asyncio.to_thread(process_pdf_to_handout, file_path, filename=filename)

        # 新增 handout 后，自动生成对应 elite ideas（不阻塞主请求）
        archived_at = None
        if isinstance(handout_result, dict):
            archived_at = handout_result.get("archived_at")
        if archived_at and background_tasks is not None and user_id is None:
            background_tasks.add_task(_bg_generate_elite_ideas_from_handout, archived_at)

        headers = {"X-Handout-Filename": os.path.basename(archived_at)} if archived_at else {}
        return Response(status_code=204, headers=headers)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/upload_pdf_generate_daily_brief", response_model=DailyBriefMinimalResponse)
async def upload_pdf_generate_daily_brief(
    response: Response,
    user_id: int = Form(...),
    source_file: Optional[str] = Form(None),
    handout_filename: Optional[str] = Form(None),
    request_id: Optional[str] = Form(None, pattern=r"^[A-Za-z0-9_-]{1,59}$"),
):
    """生成每日简报（按 daily_briefs 表字段对齐，含 prompt_questions）。

    只从 data/handouts 读取已生成讲义来生成简报：
    - 默认取最新的一篇讲义
    - 也可用 source_file 或 handout_filename 精确定位
    """

    if request_id is not None:
        try:
            job_id = await asyncio.to_thread(PDF_DERIVATIVES.submit_brief, user_id, request_id, handout_filename, load_latest_handout_from_storage)
            result = await asyncio.to_thread(_run_pdf_brief_job, job_id)
            response.headers["X-PDF-Request-Version"] = "1"
            return result
        except PdfJobConflict as error:
            raise HTTPException(409, str(error))
        except ValueError as error:
            raise HTTPException(422, str(error))
        except FileNotFoundError as error:
            raise HTTPException(404, str(error))
        except Exception as error:
            raise HTTPException(500, str(error))

    # 读存储讲义（默认取最新讲义，也可用 source_file/handout_filename 精确定位）
    try:
        if handout_filename and handout_filename.startswith("user"):
            try:
                owned_filename(handout_filename, user_id, "_handout.json")
            except ValueError as error:
                raise HTTPException(422, str(error))
            source_file = None
        handout = load_latest_handout_from_storage(
            source_file=source_file,
            handout_filename=handout_filename,
        )
        full_payload = await asyncio.to_thread(process_handout_to_daily_brief_for_db,
            handout=handout,
            user_id=user_id,
            origin="PDF",
            prompt_questions_count=3,
        )

        archived_at = save_daily_brief_payload(payload=full_payload, user_id=user_id)
        full_payload["archived_at"] = archived_at

        return to_minimal_daily_brief_response(payload=full_payload)
    except HTTPException:
        raise
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/extract_elite_ideas", status_code=204)
async def extract_elite_ideas(
    background_tasks: BackgroundTasks,
    source_file: Optional[str] = Form(None),
    handout_filename: Optional[str] = Form(None),
    daily_brief_id: Optional[int] = Form(None),
    force_regen: bool = Form(False),
    user_id: Optional[int] = Form(None, ge=1),
):
    """从已落盘讲义提取 Elite Ideas（固定 2 条）并落盘，不返回内容。

    - 不需要上传 PDF。
    - 默认选择 data/handouts 下最新讲义。
    - 若对应的 *_elite_ideas_db.json 已存在，则直接复用（除非 force_regen=true）。
    - 若传入 daily_brief_id，会写入到落盘 JSON 的 elite_idea_cards[*].daily_brief_id。
    """
    try:
        if user_id is not None:
            if daily_brief_id is not None:
                from run.services.learning_db import require_owned_record
                await asyncio.to_thread(require_owned_record, "daily-briefs", daily_brief_id, user_id)
            try:
                owned_filename(handout_filename, user_id, "_handout.json")
            except ValueError as error:
                raise HTTPException(422, str(error))
            source_file = None
        result = await asyncio.to_thread(process_handout_to_elite_ideas,
            source_file=source_file,
            handout_filename=handout_filename,
            save_to_file=True,
            force_regen=force_regen,
            daily_brief_id=daily_brief_id,
            user_id=user_id,
        )
        if not isinstance(result, dict) or not result.get("success"):
            raise HTTPException(status_code=500, detail=str(result.get("error", "Elite Ideas 生成失败")))

        # 最小日志：用于定位“没生成/命中缓存/路径不一致”等问题
        try:
            print(
                "[extract_elite_ideas] stage=", result.get("stage"),
                "handout=", result.get("handout_path"),
                "out_json=", result.get("output_json_path"),
            )
        except Exception:
            pass

        # 防御性校验：确保主产物 JSON 确实已落盘
        out_json_path = result.get("output_json_path")
        if not out_json_path or not os.path.exists(out_json_path):
            raise HTTPException(status_code=500, detail="Elite Ideas 落盘失败：未找到输出 JSON")

        # best-effort：后台落库，不影响接口返回
        if background_tasks is not None and user_id is None:
            try:
                background_tasks.add_task(
                    _try_persist_elite_ideas_file_to_learning_db,
                    elite_ideas_json_path=out_json_path,
                )
            except Exception:
                pass

        if user_id is not None:
            background_tasks.add_task(_persist_owned_elite_file, out_json_path, user_id)
        return Response(status_code=204, headers={"X-Elite-Filename": os.path.basename(out_json_path)})
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/get_elite_ideas")
async def api_get_elite_ideas(user_id: Optional[int] = Query(None, ge=1), filename: Optional[str] = None):
    return await asyncio.to_thread(read_elite_ideas, user_id, filename, ELITE_IDEAS_DIR,
        _elite_ideas_image_url, _elite_ideas_image_data_url, _bg_generate_elite_ideas_from_handout)


## 已移除：/daily_briefing/review_list
## 为避免与“艾宾浩斯算法推荐接口”混淆，保留 /recommend（GET/POST）作为唯一推荐入口。


# ===== 知识树 Job 接口（与前端约定的三个接口）=====

@app.post("/v1/pdf/jobs", response_model=JobCreateResp)
async def create_pdf_job(background_tasks: BackgroundTasks, file: UploadFile = File(...),
                         user_id: Optional[int] = Form(None, ge=1),
                         request_id: Optional[str] = Form(None, pattern=r"^[A-Za-z0-9_-]{1,64}$"),
                         source_file_name: Optional[str] = Form(None),
                         source_file_path: Optional[str] = Form(None),
                         source_upload_date: Optional[str] = Form(None)):
    """上传 PDF -> 异步生成知识树，返回 jobId（前端随后轮询状态）"""
    if file.content_type != "application/pdf":
        raise HTTPException(status_code=400, detail="Only PDF supported (application/pdf)")

    try:
        fields = (source_file_name, source_file_path, source_upload_date)
        if any(field is not None for field in fields) and not all(field is not None for field in fields):
            raise ValueError("All PDF source metadata fields are required together")
        metadata = {"file_name": source_file_name, "file_path": source_file_path, "upload_date": source_upload_date} if source_file_name is not None else None
        job_id = await asyncio.to_thread(PDF_JOBS.submit, file.file, file.filename or "upload.pdf", user_id, request_id, source_metadata=metadata)
    except PdfJobConflict as error:
        raise HTTPException(status_code=409, detail=str(error))
    except ValueError as error:
        raise HTTPException(status_code=400 if str(error) == "Empty PDF" else 422, detail=str(error))
    background_tasks.add_task(_run_knowledge_tree_job, job_id)
    return JobCreateResp(jobId=job_id)


@app.get("/v1/pdf/jobs/{job_id}", response_model=JobStatusResp)
def get_pdf_job(job_id: str, user_id: Optional[int] = Query(None, ge=1)):
    """轮询 Job 状态：queued | extracting | llm | done | error"""
    try:
        j = PDF_JOBS.status(job_id, user_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="job not found")
    return JobStatusResp(
        jobId=job_id,
        status=j["status"],
        progress=float(j["progress"]),
        error=j["error"],
    )


@app.get("/v1/pdf/jobs/{job_id}/result")
def get_pdf_job_result(job_id: str, user_id: Optional[int] = Query(None, ge=1)):
    """获取已完成 Job 的知识树结果（status=done 时才可取）"""
    try:
        result = PDF_JOBS.result(job_id, user_id)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="job not found")
    if result is None:
        raise HTTPException(status_code=409, detail="job not done")
    return JSONResponse(content=result)


# ===== Knowledge Tree (RAG QA) 接入到 8001 =====


@app.on_event("startup")
async def _start_knowledge_question_replay():
    async def replay_loop():
        while True:
            try:
                await asyncio.to_thread(QUESTION_JOBS.replay, _answer_knowledge_question, _complete_knowledge_question_analysis)
                await asyncio.to_thread(QUESTION_JOBS.rebuild_analysis_index,
                    lambda request: _kt_get_or_create_session(request["session_id"], request["user_id"],
                        request.get("tree_id"), request.get("map_id")))
            except asyncio.CancelledError:
                raise
            except Exception as error:
                print("[knowledge_questions] recovery will retry", type(error).__name__)
            await asyncio.sleep(30)
    app.state.knowledge_question_replay = asyncio.create_task(replay_loop())


@app.on_event("shutdown")
async def _stop_knowledge_question_replay():
    task = getattr(app.state, "knowledge_question_replay", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


from DB.auth import secure_routes
from run.services.principal_validation import validate_principal, close_principal_client
app.add_event_handler("shutdown", close_principal_client)
secure_routes(app, public={"/register", "/knowledge_tree/health"}, gateway=True,
    service_only={"/api/v1/documents/add", "/knowledge_tree/ingest/tree"}, principal_validator=validate_principal)

# 启动命令提示
if __name__ == "__main__":
    print("启动服务中... 请在浏览器访问 http://127.0.0.1:8001/docs 查看接口文档")
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)

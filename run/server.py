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
from fastapi import FastAPI, UploadFile, File, HTTPException, BackgroundTasks, Form, Response, Query
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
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
from skill.query_rewriter import semantic_rewrite
from skill.config import UPLOAD_DIR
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
from run.services.sparky_history import generate_owned_link, try_persist_link_archive, replay_link_archives
from run.services.photo_history import generate_owned_photo, try_persist_photo_archive, replay_photo_archives
from run.services.pdf_jobs import PdfJobStore, PdfJobConflict
from run.services.pdf_history import try_deliver_pdf_tree, replay_pdf_history
from run.services.pdf_derivatives import PdfDerivativeStore
from run.services.knowledge_index import flatten_tree_to_docs as _kt_flatten_tree_to_docs, KnowledgeIndexConsumer
from run.services.knowledge_questions import KnowledgeQuestionStore, QuestionCleared, QuestionAnswerPending, _time as _question_time

QUESTION_JOBS = KnowledgeQuestionStore(os.getenv("KNOWLEDGE_QUESTION_DIR") or os.path.join(project_root, "data", "knowledge_questions"))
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
)
from skill.knowledge_tree_generator import process_bytes_to_knowledge_tree
from skill.sparklink_brief_generator import process_sparklink_brief


def _scan_daily_brief_files_for_user(*, user_id: int) -> list[str]:
    """从 data/daily_briefs 扫描指定用户的简报文件路径（兼容多种命名）。"""

    briefs_dir = os.path.join(project_root, "data", "daily_briefs")
    if not os.path.isdir(briefs_dir):
        return []

    patterns = [
        os.path.join(briefs_dir, f"brief_*_user{user_id}.json"),
        os.path.join(briefs_dir, f"brief_*_user{user_id}_*.json"),
        os.path.join(briefs_dir, f"sparklink_brief_*_user{user_id}.json"),
    ]

    paths: list[str] = []
    for pat in patterns:
        paths.extend([p for p in glob.glob(pat) if os.path.isfile(p)])

    # 去重 + 按 mtime 新到旧
    seen: set[str] = set()
    deduped = [p for p in paths if not (p in seen or seen.add(p))]
    deduped.sort(key=os.path.getmtime, reverse=True)
    return deduped


def _build_user_history_from_daily_briefs(*, user_id: int) -> tuple[list[dict], int, list[str]]:
    """基于本地简报文件构造 recommend_ebbinghaus_brief 所需的 user_history。

    说明：当前项目未落盘“用户真实浏览日志”，因此这里采用最小可行的近似：
    - 把每份简报映射为一个 brief_id（按文件 mtime 从新到旧排列）；
    - last_view_time 使用文件 mtime（epoch seconds）。

    这样能让算法按“距离上次查看越久 -> 越需要复习”的方向工作。
    """

    paths = _scan_daily_brief_files_for_user(user_id=user_id)
    total_briefs = len(paths)
    user_history: list[dict] = []

    for brief_id, p in enumerate(paths):
        try:
            last_view_time = int(os.path.getmtime(p))
        except Exception:
            continue
        user_history.append({"brief_id": brief_id, "last_view_time": last_view_time})

    return user_history, total_briefs, paths


# 初始化 FastAPI
app = FastAPI(title="PDF to NoteCard API")
app.include_router(chat_router)


class RegisterRequest(BaseModel):
    email: str = Field(..., max_length=100)
    password: str = Field(..., min_length=6)
    name: Optional[str] = Field(None, max_length=45)


class RegisterResponse(BaseModel):
    token: Optional[str] = None
    message: str
    code: int
    user_id: Optional[int] = None


def _try_persist_user_screenshot_to_learning_db(
    *,
    user_id: Optional[int],
    image_path: str,
    analysis_payload: Dict[str, Any],
    screenshot_ts: int,
    source_file: Optional[str],
) -> Optional[int]:
    return _persist_user_screenshot(
        user_id=user_id,
        image_path=image_path,
        analysis_payload=analysis_payload,
        screenshot_ts=screenshot_ts,
        source_file=source_file,
        project_root=project_root,
    )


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


def _kt_create_response(code: int, message: str, data: Any = None, error: str | None = None) -> Dict[str, Any]:
    resp: Dict[str, Any] = {
        "code": code,
        "message": message,
        "timestamp": datetime.utcnow().isoformat() + "Z",
    }
    if data is not None:
        resp["data"] = data
    if error is not None:
        resp["error"] = error
    return resp


# ===== Knowledge Tree (RAG QA) 会话缓存 =====
_KT_SESSION_LOCK = threading.Lock()
_KT_QA_SESSIONS: "OrderedDict[tuple, Any]" = OrderedDict()


def _kt_get_max_sessions() -> int:
    try:
        v = int(str(os.getenv("KNOWLEDGE_TREE_MAX_SESSIONS", "128")).strip() or "128")
        return max(1, v)
    except Exception:
        return 128


def _kt_get_chroma_path() -> str:
    # 默认与 knowledge_tree/chroma_search.py 一致：./chroma_db（相对当前进程 cwd）
    return str(os.getenv("KNOWLEDGE_TREE_CHROMA_PATH", "./chroma_db")).strip() or "./chroma_db"


def _kt_normalize_node_path(path: Any) -> str:
    if isinstance(path, (list, tuple)):
        return " > ".join(str(item).strip() for item in path if str(item).strip())
    return str(path or "").strip()


def _kt_get_or_create_session(session_id: str, user_id=None, tree_id=None, map_id=None):
    session_id = (session_id or "").strip()
    if not session_id:
        raise ValueError("sessionId 不能为空")

    key = (user_id, str(tree_id or "").strip(), map_id, session_id)
    with _KT_SESSION_LOCK:
        existing = _KT_QA_SESSIONS.get(key)
        if existing is not None:
            _KT_QA_SESSIONS.move_to_end(key)
            return existing

        try:
            from learning_qa import create_qa_system  # type: ignore
        except Exception as e:
            raise RuntimeError(f"导入 knowledge_tree 失败: {e}")

        qa_system = create_qa_system(chroma_path=_kt_get_chroma_path(), owned=user_id is not None)
        if os.getenv("KNOWLEDGE_TREE_HYDRATE_TRAJECTORY", "1") == "1":
            try:
                previous_questions = _load_recent_knowledge_questions(session_id, limit=10, user_id=user_id, tree_id=tree_id, map_id=map_id, store=QUESTION_JOBS)
                if previous_questions:
                    qa_system.restore_conversation_history(previous_questions)
            except Exception:
                # 轨迹库不可用时继续使用热会话和当前知识树，不阻断问答。
                pass
        _KT_QA_SESSIONS[key] = qa_system
        _KT_QA_SESSIONS.move_to_end(key)

        # LRU 淘汰
        max_sessions = _kt_get_max_sessions()
        while len(_KT_QA_SESSIONS) > max_sessions:
            _KT_QA_SESSIONS.popitem(last=False)

        return qa_system


class KnowledgeTreeQARequest(BaseModel):
    session_id: str = Field(..., alias="sessionId")
    query: str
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




# Elite Ideas 落盘目录（使用绝对路径，避免启动 cwd 不同导致读写不一致）
ELITE_IDEAS_DIR = os.path.join(project_root, "data", "elite_ideas")
ELITE_IDEAS_IMAGE_DIR = os.path.join(ELITE_IDEAS_DIR, "images")
os.makedirs(ELITE_IDEAS_IMAGE_DIR, exist_ok=True)

# 对前端暴露 Elite Ideas 图片静态访问路径：/elite_ideas/images/{filename}
app.mount("/elite_ideas/images", StaticFiles(directory=ELITE_IDEAS_IMAGE_DIR), name="elite_ideas_images")


def _elite_ideas_image_url(image_path: Any) -> str:
    """将落盘 image_path 转为可访问的 URL 路径。

    约束：只允许访问 data/elite_ideas/images 目录下的文件，防止路径穿越。
    返回值为相对 URL（以 / 开头），前端可用当前 origin 拼接。
    """

    if not isinstance(image_path, str):
        return ""

    raw = image_path.strip()
    if not raw:
        return ""

    # 将落盘路径解析为绝对路径（兼容：相对/绝对/不同分隔符）
    if os.path.isabs(raw):
        abs_path = os.path.abspath(raw)
    else:
        abs_path = os.path.abspath(os.path.join(project_root, raw.replace("/", os.sep)))

    base_dir = os.path.abspath(ELITE_IDEAS_IMAGE_DIR)
    try:
        # commonpath 可抵御 ../ 路径穿越
        if os.path.commonpath([base_dir, abs_path]) != base_dir:
            # 兼容：历史缓存可能只存了文件名或其它目录前缀
            filename = os.path.basename(raw)
            if not filename:
                return ""
            abs_path = os.path.abspath(os.path.join(base_dir, filename))
            if os.path.commonpath([base_dir, abs_path]) != base_dir:
                return ""
    except Exception:
        return ""

    if not os.path.isfile(abs_path):
        return ""

    filename = os.path.basename(abs_path)
    return f"/elite_ideas/images/{filename}"


def _guess_image_mime_from_path(path: str) -> str:
    ext = os.path.splitext(path or "")[1].lower().strip(".")
    if ext in {"jpg", "jpeg"}:
        return "image/jpeg"
    if ext == "webp":
        return "image/webp"
    return "image/png"


def _elite_ideas_image_data_url(image_path: Any) -> str:
    """将落盘 image_path 对应的图片内容转为 data URL（base64）。

    - 只允许读取 data/elite_ideas/images 目录下的文件（防路径穿越）
    - 通过环境变量限制最大读取大小（默认 15MB）：ELITE_IDEAS_IMAGE_MAX_BYTES
    """

    if not isinstance(image_path, str):
        return ""

    raw = image_path.strip()
    if not raw:
        return ""

    if os.path.isabs(raw):
        abs_path = os.path.abspath(raw)
    else:
        abs_path = os.path.abspath(os.path.join(project_root, raw.replace("/", os.sep)))

    base_dir = os.path.abspath(ELITE_IDEAS_IMAGE_DIR)
    try:
        if os.path.commonpath([base_dir, abs_path]) != base_dir:
            # 兼容：历史缓存可能只存了文件名或其它目录前缀
            filename = os.path.basename(raw)
            if not filename:
                return ""
            abs_path = os.path.abspath(os.path.join(base_dir, filename))
            if os.path.commonpath([base_dir, abs_path]) != base_dir:
                return ""
    except Exception:
        return ""

    if not os.path.isfile(abs_path):
        return ""

    # 默认 15MB，上限可配置（图片以 data URL 返回，过小会导致前端偶发拿不到图）
    try:
        max_bytes = int(str(os.getenv("ELITE_IDEAS_IMAGE_MAX_BYTES", "15728640")).strip() or "15728640")
    except Exception:
        max_bytes = 15728640

    try:
        size = os.path.getsize(abs_path)
    except Exception:
        return ""

    if max_bytes > 0 and size > max_bytes:
        return ""

    try:
        with open(abs_path, "rb") as f:
            data = f.read()
    except Exception:
        return ""

    if not data:
        return ""

    mime = _guess_image_mime_from_path(abs_path)
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _persist_owned_elite_file(path: str, user_id: int) -> None:
    try:
        persist_owned_file(path, user_id, _elite_ideas_image_data_url, _elite_ideas_image_url)
    except Exception as error:
        print("[elite_history] retained pending archive", os.path.basename(path), type(error).__name__)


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
                # Rotate priorities so a sustained tree backlog cannot starve accepted derivatives.
                kinds = ("tree", "handout", "brief")
                priorities = kinds[recovery_round % 3:] + kinds[:recovery_round % 3]
                recovery_round += 1
                for kind, job_id in sorted(pending, key=lambda item: priorities.index(item[0])):
                    if kind == "tree":
                        if job_id not in pdf_tasks and len(pdf_tasks) + len(derivative_tasks) < 2:
                            pdf_tasks[job_id] = asyncio.create_task(asyncio.to_thread(_run_knowledge_tree_job, job_id))
                        continue
                    key = (kind, job_id)
                    if key not in derivative_tasks and len(pdf_tasks) + len(derivative_tasks) < 2:
                        run_job = _run_handout_job if kind == "handout" else _run_pdf_brief_job
                        derivative_tasks[key] = asyncio.create_task(asyncio.to_thread(run_job, job_id))
                results = await asyncio.gather(
                    asyncio.to_thread(replay_owned_files, ELITE_IDEAS_DIR, _elite_ideas_image_data_url, _elite_ideas_image_url),
                    asyncio.to_thread(replay_link_archives, project_root),
                    asyncio.to_thread(replay_photo_archives, project_root),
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


def _bg_generate_elite_ideas_from_handout(handout_path: str):
    """后台任务：handout 落盘后自动生成 Elite Ideas。"""
    try:
        result = process_handout_to_elite_ideas(
            handout_filename=handout_path,
            save_to_file=True,
            force_regen=False,
        )
        try:
            out_json_path = result.get("output_json_path") if isinstance(result, dict) else None
            if isinstance(out_json_path, str) and out_json_path.strip():
                _try_persist_elite_ideas_file_to_learning_db(elite_ideas_json_path=out_json_path)
        except Exception:
            # best-effort：落库失败不阻断 Elite Ideas 生成
            pass
        try:
            print(
                "[auto_elite_ideas] stage=", result.get("stage"),
                "handout=", result.get("handout_path"),
                "out_json=", result.get("output_json_path"),
            )
        except Exception:
            pass
    except Exception as e:
        print("[auto_elite_ideas] error=", str(e), "handout=", handout_path)


# ===== 知识树异步 Job 持久存储 =====
PDF_JOBS = PdfJobStore(os.path.join(project_root, "data", "pdf_jobs"))
PDF_DERIVATIVES = PdfDerivativeStore(os.path.join(project_root, "data"))


def _run_handout_job(job_id):
    return PDF_DERIVATIVES.run_handout(job_id, process_pdf_to_handout, handout_to_markdown)


def _run_pdf_brief_job(job_id):
    response = PDF_DERIVATIVES.run_brief(job_id, process_handout_to_daily_brief_for_db, to_minimal_daily_brief_response)
    PDF_DERIVATIVES.try_deliver_brief(job_id, _build_daily_brief_create_payload)
    return response


class JobCreateResp(BaseModel):
    jobId: str


class JobStatusResp(BaseModel):
    jobId: str
    status: str
    progress: float
    error: Optional[str] = None


def _run_knowledge_tree_job(job_id: str):
    """Run the existing tree generator from a durable, verified input."""
    try:
        PDF_JOBS.run(job_id, process_bytes_to_knowledge_tree)
    except Exception as e:
        print("[pdf_jobs] retained input for retry", job_id, type(e).__name__)
    try_deliver_pdf_tree(PDF_JOBS, job_id)


# ===== 数据模型定义 =====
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


@app.post("/process_pdf")
async def process_pdf(file: UploadFile = File(...)):
    """上传 PDF 文件 -> 返回 卡片 JSON（逻辑委托给 skill.ai_handlers）"""
    start_time = time.time()

    try:
        file_path = save_upload(file.file, file.filename, UPLOAD_DIR)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"文件上传失败: {e}")

    try:
        result = process_pdf_file(file_path, filename=file.filename)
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
        except Exception as error:
            raise HTTPException(500, str(error))

    try:
        filename = f"user{user_id}_{request_id or uuid.uuid4().hex}.pdf" if user_id is not None else file.filename
        file_path = save_upload(file.file, filename, UPLOAD_DIR)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"文件上传失败: {e}")

    try:
        handout_result = process_pdf_to_handout(file_path, filename=filename)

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
        full_payload = process_handout_to_daily_brief_for_db(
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
            try:
                owned_filename(handout_filename, user_id, "_handout.json")
            except ValueError as error:
                raise HTTPException(422, str(error))
            source_file = None
        result = process_handout_to_elite_ideas(
            source_file=source_file,
            handout_filename=handout_filename,
            save_to_file=True,
            force_regen=force_regen,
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

        # 可选：把 daily_brief_id 写入落盘 JSON，便于后续直接入库
        if daily_brief_id is not None:
            if out_json_path and os.path.exists(out_json_path):
                try:
                    with open(out_json_path, "r", encoding="utf-8") as f:
                        payload = json.load(f)
                    if isinstance(payload, dict) and isinstance(payload.get("elite_idea_cards"), list):
                        for c in payload["elite_idea_cards"]:
                            if isinstance(c, dict):
                                c["daily_brief_id"] = daily_brief_id
                        with open(out_json_path, "w", encoding="utf-8") as f:
                            json.dump(payload, f, ensure_ascii=False, indent=2)
                except Exception:
                    # 写入失败不阻断主流程
                    pass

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
    """返回已落盘的最新一条 Elite Ideas（list 形式，长度为 0 或 1）。

    直接读取 data/elite_ideas 下最新修改的 *_elite_ideas_db.json。
    """

    if not os.path.isdir(ELITE_IDEAS_DIR):
        return []

    if filename is not None:
        if user_id is None:
            raise HTTPException(422, "user_id is required for a scoped filename")
        try:
            owned_filename(filename, user_id, "_elite_ideas_db.json")
        except ValueError as error:
            raise HTTPException(422, str(error))
    candidates = [
        os.path.join(ELITE_IDEAS_DIR, fn)
        for fn in os.listdir(ELITE_IDEAS_DIR)
        if fn.endswith("_elite_ideas_db.json")
        and (user_id is None or fn.startswith(f"user{user_id}_"))
        and (filename is None or fn == filename)
    ]
    if not candidates:
        return []

    # 按修改时间倒序：优先返回“图片齐全”的最新一条
    candidates.sort(key=os.path.getmtime, reverse=True)

    def _extract_created_at(payload: dict, *, file_mtime: float | None = None) -> str:
        """提取 Elite Ideas 的创建时间（给前端用）。

        优先读取落盘内容中的 card 字段（历史上叫 create_at）；若没有则回退到文件 mtime。
        """

        try:
            cards = payload.get("elite_idea_cards") if isinstance(payload, dict) else None
        except Exception:
            cards = None

        if isinstance(cards, list) and cards:
            for c in cards:
                if not isinstance(c, dict):
                    continue
                for k in ("created_at", "create_at"):
                    v = c.get(k)
                    if isinstance(v, str) and v.strip():
                        return v.strip()

        if file_mtime is None:
            return ""

        try:
            return datetime.fromtimestamp(float(file_mtime)).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""

    def _hydrate_images(p: dict) -> tuple[dict, bool]:
        cards = p.get("elite_idea_cards")
        cases = p.get("elite_idea_cases")

        # 需求：前端主要展示 cases，因此强制 cases 必须带图；cards 不强制。
        # 注意：为了保证“每个 case 对应自己的一张图”，默认不再用 card 的图片回填 case。
        # 若你希望兼容旧缓存（case 无 image_path 时也能展示），可设置：ELITE_IDEAS_CASE_FALLBACK_TO_CARD=1

        card_image_by_index: dict[int, Any] = {}
        if isinstance(cards, list) and cards:
            for card in cards:
                if not isinstance(card, dict):
                    continue
                img_path = card.get("image_path")

                try:
                    idx = int(card.get("card_index"))
                except Exception:
                    idx = None
                if idx is not None and idx not in card_image_by_index:
                    if str(img_path or "").strip():
                        card_image_by_index[idx] = img_path

        # 你的目标结构：2 个 ideas（cards）× 每个 2 个 cases；并且每个 case 必须有图。
        # 这里用 cases[*].card_index 做分组，并只返回 card_index=0/1 的前 2 个 case。

        complete = True

        if isinstance(cards, list):
            norm_cards: list[dict] = [c for c in cards if isinstance(c, dict)]
        else:
            norm_cards = []

        # 固定只展示 2 条 idea
        norm_cards.sort(key=lambda c: int(c.get("card_index")) if str(c.get("card_index", "")).strip().isdigit() else 10**9)
        norm_cards = norm_cards[:2]
        p["elite_idea_cards"] = norm_cards

        card_indices: list[int] = []
        for c in norm_cards:
            try:
                card_indices.append(int(c.get("card_index")))
            except Exception:
                continue

        if len(card_indices) < 2:
            complete = False

        if not isinstance(cases, list) or not cases:
            complete = False
            p["elite_idea_cases"] = []
            return p, complete

        cases_by_card_index: dict[int, list[dict]] = {}
        for case in cases:
            if not isinstance(case, dict):
                continue
            try:
                cidx = int(case.get("card_index"))
            except Exception:
                continue
            cases_by_card_index.setdefault(cidx, []).append(case)

        selected_cases: list[dict] = []
        for cidx in card_indices[:2]:
            group = cases_by_card_index.get(cidx) or []
            group = [c for c in group if isinstance(c, dict)]
            group = group[:2]
            if len(group) < 2:
                complete = False
            selected_cases.extend(group)

        # 最终只返回 4 个 cases（2*2）
        p["elite_idea_cases"] = selected_cases

        for case in selected_cases:
            img_path = case.get("image_path")
            if (
                not str(img_path or "").strip()
                and str(os.getenv("ELITE_IDEAS_CASE_FALLBACK_TO_CARD", "")).strip() == "1"
            ):
                try:
                    cidx = int(case.get("card_index"))
                except Exception:
                    cidx = None
                if cidx is not None and cidx in card_image_by_index:
                    img_path = card_image_by_index[cidx]
                    case["image_path"] = img_path

            case["image_url"] = _elite_ideas_image_url(img_path)
            case["image_data_url"] = _elite_ideas_image_data_url(img_path)
            if not case.get("image_data_url"):
                complete = False

        return p, complete

    def scoped_response(payload, path):
        if user_id is not None:
            payload = scope_payload(payload, user_id, os.path.basename(path), os.path.getmtime(path))
        return {"archived_at": path, "saved_mtime": os.path.getmtime(path), **payload}

    for idx, path in enumerate(candidates):
        # 最新文件可能在后台任务中“先落 JSON 后落图片”，这里做一个很短的等待重试
        retries = 3 if idx == 0 else 1
        sleep_s = 0.6
        last_payload: dict | None = None
        last_complete = False

        for attempt in range(retries):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception:
                payload = {}

            if not isinstance(payload, dict):
                payload = {}

            hydrated, complete = _hydrate_images(payload)
            last_payload, last_complete = hydrated, complete
            if complete:
                created_at = _extract_created_at(hydrated, file_mtime=os.path.getmtime(path))
                hydrated.setdefault("created_at", created_at)
                return [scoped_response(hydrated, path)]

            if attempt < retries - 1:
                time.sleep(sleep_s)

        # 若这个文件不完整，继续尝试下一个更旧的缓存（保证前端拿到带图的完整结果）
        continue

    # 没有任何一份完整结果时：返回最新一份（尽量多带字段），而不是空
    try:
        with open(candidates[0], "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            payload = {}
        hydrated, _ = _hydrate_images(payload)
        created_at = _extract_created_at(hydrated, file_mtime=os.path.getmtime(candidates[0]))
        hydrated.setdefault("created_at", created_at)
        return [scoped_response(hydrated, candidates[0])]
    except Exception:
        return []


@app.post("/analyze_screenshot")
async def analyze_screenshot(file: UploadFile = File(...), user_id: Optional[int] = Form(None)):
    """上传截图 -> 与本地笔记库对比，截图保存到 images/，分析结果保存到 analysis/"""
    try:
        image_bytes = await file.read()
        return await asyncio.to_thread(process_screenshot,
            image_bytes,
            filename=file.filename,
            user_id=user_id,
            analyzer=analyze_screenshot_bytes,
            archive_suffix="analysis",
            persist_callback=_try_persist_user_screenshot_to_learning_db,
            project_root=project_root,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/extract_screenshot_info")
async def extract_screenshot_info(file: UploadFile = File(...), user_id: Optional[int] = Form(None),
                                  client_request_id: Optional[str] = Form(None), created_at: Optional[str] = Form(None)):
    """上传截图 -> 提取截图中的全部可识别信息，结果保存到 analysis/"""
    try:
        image_bytes = await file.read()
        if client_request_id is not None:
            if not created_at: raise HTTPException(422, "Photo timestamp required")
            try:
                result, archive = await asyncio.to_thread(generate_owned_photo, image_bytes,
                    filename=file.filename, user_id=user_id, identity=client_request_id, created_at=created_at,
                    analyzer=extract_all_info_from_screenshot_bytes, project_root=project_root)
            except ValueError as error:
                raise HTTPException(409 if "reused" in str(error) else 422, str(error))
            receipt = await asyncio.to_thread(try_persist_photo_archive, archive)
            return {**result, "photo_receipt": receipt, "client_request_id": client_request_id}
        return await asyncio.to_thread(process_screenshot,
            image_bytes,
            filename=file.filename,
            user_id=user_id,
            analyzer=extract_all_info_from_screenshot_bytes,
            archive_suffix="full_info",
            persist_callback=_try_persist_user_screenshot_to_learning_db,
            project_root=project_root,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/analyze_screenshot_brief_association")
async def analyze_screenshot_brief_association_api(request: ScreenshotBriefAssociationRequest):
    """读取已保存的截图提取结果，与每日简报做关联分析（不重复图片识别）"""
    try:
        data_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data", "data_screenshot"))
        analysis_dir = os.path.join(data_root, "analysis")
        os.makedirs(analysis_dir, exist_ok=True)

        # 1) 解析要使用的截图提取文件
        if request.analysis_file:
            if os.path.isabs(request.analysis_file):
                source_analysis_path = request.analysis_file
            else:
                source_analysis_path = os.path.join(analysis_dir, request.analysis_file)
        else:
            candidates = glob.glob(os.path.join(analysis_dir, "*_full_info.json"))
            if not candidates:
                raise HTTPException(status_code=404, detail="未找到截图提取结果，请先调用 /extract_screenshot_info")
            source_analysis_path = max(candidates, key=os.path.getmtime)

        if not os.path.exists(source_analysis_path):
            raise HTTPException(status_code=404, detail=f"截图提取文件不存在: {source_analysis_path}")

        with open(source_analysis_path, "r", encoding="utf-8") as f:
            screenshot_saved = json.load(f)

        extracted_info = screenshot_saved.get("data", screenshot_saved)

        # 2) 读取对应日期的每日简报
        brief = load_daily_briefing(user_id=request.user_id, target_date=request.target_date)

        # 3) 做关联分析
        result = analyze_screenshot_brief_association(extracted_info=extracted_info, daily_brief=brief)

        # 4) 持久化关联结果
        ts = int(time.time())
        assoc_save_path = os.path.join(
            analysis_dir,
            f"{ts}_brief_assoc_user{request.user_id}_{brief.get('target_date', 'unknown')}.json",
        )
        with open(assoc_save_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "source_analysis_file": source_analysis_path,
                    "screenshot_timestamp": screenshot_saved.get("screenshot_timestamp"),
                    "screenshot_datetime": screenshot_saved.get("screenshot_datetime"),
                    "brief_target_date": brief.get("target_date"),
                    **result,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )

        result["source_analysis_file"] = source_analysis_path
        result["association_archived_at"] = assoc_save_path
        result["screenshot_timestamp"] = screenshot_saved.get("screenshot_timestamp")
        result["screenshot_datetime"] = screenshot_saved.get("screenshot_datetime")
        result["brief_target_date"] = brief.get("target_date")
        return result
    except HTTPException:
        raise
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/analyze_profile")
async def analyze_profile(request: UserProfileRequest):
    """分析用户行为数据，生成用户画像"""
    try:
        user_history = [item.dict() for item in request.user_history]
        result = analyze_user_profile(user_history)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/recommend")
async def recommend_content(request: RecommendRequest):
    """基于用户历史生成推荐内容（艾宾浩斯曲线）"""
    try:
        # 提取用户历史
        user_history = request.user_history
        
        # 调用改进版艾宾浩斯推荐算法
        recommend_ids = recommend_ebbinghaus_brief(
            user_history=user_history, 
            total_briefs=request.total_briefs, 
            top_k=request.limit
        )
        
        return {
            "recommend_brief_ids": recommend_ids,
            "success": True
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/recommend")
async def recommend_content_get(user_id: int = 3, limit: int = 1):
    """基于本地简报文件生成推荐内容（艾宾浩斯曲线）。

    你希望的测试方式：curl 一下就能跑算法，不用每次手动拼 user_history。
    - user_id 默认 3
    - limit 默认 1

    当前实现用 data/daily_briefs 下的文件 mtime 作为 last_view_time 的近似。

    返回：
    - limit=1 时：直接返回 1 篇简报（posterior_insight/key_concepts/prompt_questions/created_at）。
    - limit>1 时：直接返回简报数组，每个元素同样这 4 个字段。

    说明：此接口不返回 updated_at（更新简报接口会返回）。
    """
    try:
        user_history, total_briefs, paths = _build_user_history_from_daily_briefs(user_id=user_id)
        if total_briefs <= 0:
            empty = to_minimal_daily_brief_response(payload={})
            empty.pop("updated_at", None)
            return empty if (limit or 1) <= 1 else []

        recommend_ids = recommend_ebbinghaus_brief(
            user_history=user_history,
            total_briefs=total_briefs,
            top_k=limit,
        )

        briefs: list[dict] = []
        for brief_id in recommend_ids:
            if not isinstance(brief_id, int) or brief_id < 0 or brief_id >= len(paths):
                continue
            path = paths[brief_id]
            try:
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}

            minimal = to_minimal_daily_brief_response(payload=payload)
            minimal.pop("updated_at", None)
            # 兜底：部分旧简报文件可能没有 created_at，这里回退到文件 mtime
            try:
                if not isinstance(minimal.get("created_at"), str) or not minimal.get("created_at").strip():
                    minimal["created_at"] = datetime.utcfromtimestamp(os.path.getmtime(path)).isoformat() + "Z"
            except Exception:
                minimal["created_at"] = minimal.get("created_at") or ""
            # 兼容部分简报 key_concepts 为 dict 的情况：接口统一返回 string，便于前端直接展示
            kc = minimal.get("key_concepts")
            if not isinstance(kc, str):
                minimal["key_concepts"] = json.dumps(kc, ensure_ascii=False, indent=2) if kc is not None else ""
            pi = minimal.get("posterior_insight")
            if not isinstance(pi, str):
                minimal["posterior_insight"] = str(pi) if pi is not None else ""

            briefs.append(minimal)

        if (limit or 1) <= 1:
            return briefs[0] if briefs else to_minimal_daily_brief_response(payload={})
        return briefs
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/meeting_transcribe")
async def meeting_transcribe(file: UploadFile = File(...)):
    """接收音频文件，转发到转录服务器，返回会议纪要"""
    # 临时保存上传的音频文件
    temp_audio_path = os.path.join(UPLOAD_DIR, f"temp_audio_{int(time.time())}_{file.filename}")
    
    try:
        # 保存上传的音频文件
        with open(temp_audio_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
        
        # 调用 skill 模块处理转录
        result = transcribe_audio_file(temp_audio_path)
        return result
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        # 清理临时文件
        if os.path.exists(temp_audio_path):
            try:
                os.remove(temp_audio_path)
            except:
                pass


@app.post("/query_rewrite")
async def query_rewrite(request: QueryRewriteRequest):
    """对用户查询进行语义重写，融合上下文信息"""
    try:
        rewritten_query = semantic_rewrite(request.history, request.current_query)
        return {
            "original_query": request.current_query,
            "rewritten_query": rewritten_query,
            "success": True
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/generate_daily_briefing")
async def api_generate_daily_briefing(request: DailyBriefingRequest):
    """
    基于当天已处理的 PDF 讲义，生成每日简报。

    返回字段与 DB schema 完全对齐，可直接写入 daily_briefs 表：
    - posterior_insight : 约150字封面摘要（封面页展示）
    - key_concepts      : 简报全文（详情页展示）
    - target_date       : 简报所属日期
    - next_review_date  : Ebbinghaus 首次复习日期（明天）
    - review_stage      : 0（刚生成）
    - user_reflect      : 空字符串（用户后续填写）
    - source_handouts   : 当天参与合成的讲义标题列表
    """
    try:
        result = generate_daily_briefing(
            user_id=request.user_id,
            target_date=request.target_date,
        )
        return result
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/get_daily_briefing")
async def api_get_daily_briefing(user_id: int, target_date: str = None):
    """获取指定日期的每日简报（直接读本地文件，不重新生成）"""
    try:
        result = load_daily_briefing(user_id=user_id, target_date=target_date)
        return result
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/update_daily_briefing", response_model=DailyBriefMinimalResponse)
async def api_update_daily_briefing(request: UpdateBriefingRequest):
    """
    融合用户补充内容，更新今日简报。

        流程：读取原简报 → AI 融合用户反思 → 更新 posterior_insight / key_concepts
            → 写入 user_reflect → 覆盖保存文件 → 返回最小三字段（posterior_insight/key_concepts/prompt_questions）

    说明：完整更新后的简报会覆盖写回本地文件（含 User_reflect 等字段）；
    本接口响应体仅返回最小三字段。
    """
    try:
        result = update_daily_briefing(
            user_id=request.user_id,
            user_reflect=request.user_reflect,
            target_date=request.target_date,
        )
        return to_minimal_daily_brief_response(payload=result)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/generate_sparklink_brief")
async def api_generate_sparklink_brief(request: SparkLinkBriefRequest, background_tasks: BackgroundTasks):
    """SparkLink：用 date_a 的课外截图信息关联 date_b 的课内简报，生成融合简报并可选落盘。"""
    try:
        if request.client_request_id is not None:
            try:
                payload, path = await asyncio.to_thread(generate_owned_link, request.model_dump(), project_root, process_sparklink_brief)
            except ValueError as error:
                raise HTTPException(409, str(error)) from error
            background_tasks.add_task(try_persist_link_archive, path)
            return {"posterior_insight": payload["insight"], "key_concepts": payload["concepts"],
                "id": payload["id"], "created_at": payload["created_at"]}
        result = await asyncio.to_thread(process_sparklink_brief,
            date_a=request.date_a,
            date_b=request.date_b,
            user_id=request.user_id,
            force_regen=bool(request.force_regen),
            save_to_file=bool(request.save_to_file),
            use_mock=bool(request.mock),
        )

        briefing = result.get("briefing") if isinstance(result, dict) else None
        if not isinstance(briefing, dict):
            raise HTTPException(status_code=500, detail="SparkLink 生成失败：返回结构异常")

        # 接口对前端只返回最小两字段（落盘路径/缓存命中等信息仅用于服务端内部）
        return {
            "posterior_insight": briefing.get("posterior_insight", ""),
            "key_concepts": briefing.get("key_concepts", ""),
        }
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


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


@app.get("/knowledge_tree/health")
def knowledge_tree_health():
    with _KT_SESSION_LOCK:
        sessions = len(_KT_QA_SESSIONS)
    return _kt_create_response(200, "healthy", {"sessions": sessions})


@app.post("/api/v1/documents/add")
def knowledge_tree_documents_add(request: KnowledgeTreeDocumentsAddRequest):
    """把旧的批量文档入库请求接到统一 8001 RAG 网关。"""
    try:
        from knowledge_tree.api_server import get_search_instance

        search = get_search_instance(request.collection)
        ids = search.add_documents(
            documents=request.documents,
            metadatas=request.metadatas,
            ids=request.ids,
        )
        return _kt_create_response(
            200,
            "success",
            {
                "ids": ids,
                "count": search.get_document_count(),
                "collection": request.collection,
            },
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=_kt_create_response(400, str(exc), error="INVALID_PARAM"),
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=_kt_create_response(500, f"文档入库失败: {exc}", error="DATABASE_ERROR"),
        )


def _answer_knowledge_question(payload):
    request = KnowledgeTreeQARequest(**payload)
    qa = _kt_get_or_create_session(request.session_id, request.user_id, request.tree_id, request.map_id)
    context = {key: getattr(request, key) for key in ("user_id", "map_id", "tree_id", "source", "node_id", "node_path", "node_title")}
    with qa.request_lock:
        prior, _ = QUESTION_JOBS.local_questions(request.session_id, request.user_id, request.tree_id, request.map_id,
            before=payload.get("_accepted_at"), include_pending=True)
        entries = {}
        for row in list(getattr(qa, "trajectory_history", [])) + prior:
            created = row.get("created_at")
            if created and payload.get("_accepted_at") and _question_time(created) >= _question_time(payload["_accepted_at"]): continue
            entries[(_question_time(created) if created else None, row.get("query"), row.get("node_id"))] = row
        previous = sorted(entries.values(), key=lambda row: _question_time(row.get("created_at") or "0001-01-01T00:00:00+00:00"))[-qa.conversation_history.max_turns:]
        qa.restore_conversation_history(previous)
        result = qa.answer(query=request.query, n_learning_results=request.n_learning_results, n_qa_results=request.n_qa_results,
            save_analysis=bool(request.save_analysis) and not request.defer_analysis,
            node_context=context, trajectory=previous, generate_analysis=not request.defer_analysis)
        if str(result.get("answer") or "").startswith(("生成回答失败:", "LLM 客户端未初始化")):
            qa.restore_conversation_history(previous)
            raise QuestionAnswerPending(result)
        if qa.trajectory_history: qa.trajectory_history[-1]["created_at"] = payload.get("_accepted_at")
        return result


def _complete_knowledge_question_analysis(identity):
    _, job = QUESTION_JOBS._read(identity)
    payload = job["request"]
    if not payload.get("save_analysis", True) or not payload.get("defer_analysis", True): return
    qa = _kt_get_or_create_session(payload["session_id"], payload.get("user_id"), payload.get("tree_id"), payload.get("map_id"))
    def generate(result):
        return qa.generate_learning_analysis(query=result["query"], answer=result["answer"],
            learning_context=list(result.get("learning_context") or []), qa_context=list(result.get("qa_context") or []))
    return QUESTION_JOBS.analyze(identity, generate, qa.save_learning_analysis)


def _complete_knowledge_question(identity):
    QUESTION_JOBS.try_deliver(identity)
    try:
        _complete_knowledge_question_analysis(identity)
    except QuestionCleared:
        pass
    except Exception as error:
        print("[knowledge_questions] analysis retained", identity, type(error).__name__)


@app.on_event("startup")
async def _start_knowledge_question_replay():
    async def replay_loop():
        while True:
            try:
                await asyncio.to_thread(QUESTION_JOBS.replay, _answer_knowledge_question, _complete_knowledge_question_analysis)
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


@app.post("/api/v1/qa/ask")
def knowledge_tree_qa_ask(request: KnowledgeTreeQARequest, background_tasks: BackgroundTasks, response: Response):
    """兼容 knowledge_tree/api_server.py 的 RAG 问答接口（同端口 8001）。"""

    query = (request.query or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail=_kt_create_response(400, "query 不能为空", error="INVALID_PARAM"))

    try:
        identity = QUESTION_JOBS.accept(request.model_dump())
        completed = True
        try:
            result = QUESTION_JOBS.run(identity, _answer_knowledge_question)
        except QuestionAnswerPending as pending:
            result, completed = pending.result, False
        # The answer and optional analysis inputs are durable before the HTTP response is sent.
        if completed: background_tasks.add_task(_complete_knowledge_question, identity)
        response.headers["X-Knowledge-Question-Version"] = "1"
        response.headers["X-Knowledge-Question-Completed"] = "1" if completed else "0"
        acknowledgement = QUESTION_JOBS.acknowledgement(identity)
        qa = _kt_get_or_create_session(request.session_id, request.user_id, request.tree_id, request.map_id)
        with qa.request_lock:
            data: Dict[str, Any] = {
                "sessionId": request.session_id,
                "query": result.get("query", query),
                "answer": result.get("answer", ""),
                "learningAnalysis": result.get("learning_analysis"),
                "analysisDeferred": bool(request.defer_analysis and request.save_analysis),
                "analysisId": result.get("analysis_id"),
                "learningContext": result.get("learning_context"),
                "qaContext": result.get("qa_context"),
                "rewrittenQuery": result.get("rewritten_query"),
                "retrievedNodeIds": result.get("retrieved_node_ids", []),
                "retrievalLatencyMs": result.get("retrieval_latency_ms"),
                "nodeId": request.node_id,
                **acknowledgement,
                "acknowledgedRequest": {**request.model_dump(by_alias=True), "requestId": acknowledgement["requestId"], "query": query},
            }

            if bool(request.include_history):
                try:
                    data["conversationHistory"] = qa.get_conversation_history()
                    data["questionTrajectory"] = list(getattr(qa, "trajectory_history", []))
                except Exception:
                    data["conversationHistory"] = []
                    data["questionTrajectory"] = []

        return _kt_create_response(200, "success", data)
    except QuestionCleared as e:
        raise HTTPException(status_code=410, detail=_kt_create_response(410, str(e), error="HISTORY_CLEARED"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=_kt_create_response(400, str(e), error="INVALID_PARAM"))
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=_kt_create_response(500, str(e), error="IMPORT_ERROR"))
    except Exception as e:
        if bool(getattr(request, "debug", False)):
            msg = f"问答失败: {type(e).__name__}: {e}"
            raise HTTPException(status_code=500, detail=_kt_create_response(500, msg, error="MODEL_ERROR"))
        raise HTTPException(status_code=500, detail=_kt_create_response(500, "问答失败", error="MODEL_ERROR"))


@app.post("/knowledge_tree/history")
def knowledge_tree_history(request: KnowledgeTreeHistoryRequest):
    """获取某个 sessionId 的对话历史；当前会话优先使用内存，轨迹由 Learning_DB 持久化。"""
    try:
        qa = _kt_get_or_create_session(request.session_id, request.user_id, request.tree_id, request.map_id)
        return _kt_create_response(
            200,
            "success",
            {
                "sessionId": request.session_id,
                "conversationHistory": qa.get_conversation_history(),
                "questionTrajectory": list(getattr(qa, "trajectory_history", [])),
            },
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=_kt_create_response(500, "获取历史失败", error="SERVER_ERROR"))


@app.post("/knowledge_tree/chat/history")
def knowledge_tree_chat_history(request: KnowledgeTreeChatHistoryRequest, response: Response):
    """Restore completed primary questions for one owned node without creating a model session."""
    try:
        page = QUESTION_JOBS.chat_history(request.session_id, request.user_id, request.tree_id,
            request.map_id, request.node_id, request.limit, request.before)
        response.headers["X-Knowledge-Chat-History-Version"] = "1"
        return _kt_create_response(200, "success", {"version": 1, "sessionId": request.session_id,
            "userId": request.user_id, "treeId": request.tree_id, "mapId": request.map_id,
            "nodeId": request.node_id, **page})
    except Exception:
        # Never acknowledge an empty complete history when an archive is damaged/unavailable.
        raise HTTPException(status_code=503, detail=_kt_create_response(503, "聊天历史暂不可用", error="HISTORY_UNAVAILABLE"))


@app.post("/knowledge_tree/chat/clear")
def knowledge_tree_chat_clear(request: KnowledgeTreeChatClearRequest, response: Response):
    try:
        QUESTION_JOBS.hide_chat(request.session_id, request.user_id, request.tree_id, request.map_id,
            request.node_id, request.clear_id, request.request_ids)
        response.headers["X-Knowledge-Chat-Clear-Version"] = "1"
        return _kt_create_response(200, "success", {"sessionId": request.session_id, "userId": request.user_id,
            "treeId": request.tree_id, "mapId": request.map_id, "nodeId": request.node_id,
            "clearId": request.clear_id, "requestIds": request.request_ids})
    except Exception:
        raise HTTPException(status_code=503, detail=_kt_create_response(503, "节点清空暂未完成", error="CLEAR_UNAVAILABLE"))


@app.post("/knowledge_tree/history/clear")
def knowledge_tree_clear_history(request: KnowledgeTreeHistoryRequest):
    """清空某个 sessionId 的对话历史。"""
    try:
        qa = _kt_get_or_create_session(request.session_id, request.user_id, request.tree_id, request.map_id)
        def clear_hot_history():
            with qa.request_lock: qa.clear_history()
        QUESTION_JOBS.clear(request.session_id, request.user_id, request.tree_id, request.map_id,
            clear_history=clear_hot_history)
        return _kt_create_response(200, "success", {"sessionId": request.session_id})
    except Exception as e:
        raise HTTPException(status_code=500, detail=_kt_create_response(500, "清空历史失败", error="SERVER_ERROR"))


@app.post("/knowledge_tree/ingest/tree")
def knowledge_tree_ingest_tree(request: KnowledgeTreeIngestTreeRequest):
    """把“知识树 JSON”写入 ChromaDB（用于 /api/v1/qa/ask 的检索增强）。

    - 你可以直接传 tree（TreeRoot dict）
    - 或者传 jobId：从持久 PDF 作业里取对应结果（有归属作业必须带原 userId）
    """

    collection = (request.collection or "concepts").strip() or "concepts"
    source = (request.source or "knowledge_tree").strip() or "knowledge_tree"

    tree: Optional[Dict[str, Any]] = request.tree
    if tree is None:
        job_id = (request.job_id or "").strip()
        if not job_id:
            raise HTTPException(status_code=400, detail=_kt_create_response(400, "必须提供 tree 或 jobId", error="INVALID_PARAM"))
        try:
            tree = PDF_JOBS.result(job_id, request.user_id)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail="job not found")
        if tree is None:
            raise HTTPException(status_code=409, detail=_kt_create_response(409, "job 未完成或不存在", error="JOB_NOT_READY"))

    debug = bool(getattr(request, "debug", False))

    try:
        documents, metadatas, id_suffixes = _kt_flatten_tree_to_docs(tree)
        if not documents:
            raise HTTPException(status_code=400, detail=_kt_create_response(400, "tree 中未提取到可入库节点", error="INVALID_TREE"))

        # 注入 source 元数据
        def _sanitize_metadata(meta: dict) -> dict:
            cleaned: dict = {}
            for k, v in (meta or {}).items():
                if v is None:
                    continue
                if isinstance(v, (str, int, float, bool)):
                    cleaned[str(k)] = v
                else:
                    # chromadb metadata 仅允许标量；其余类型转字符串
                    cleaned[str(k)] = str(v)
            return cleaned

        metadatas = [
            _sanitize_metadata({**m, "source": source}) if isinstance(m, dict) else {"source": source}
            for m in metadatas
        ]

        batch_id = str(uuid.uuid4())
        ids = [f"{batch_id}:{suf}" for suf in id_suffixes]

        try:
            from chroma_search import ContextualCompressionSearch  # type: ignore
        except Exception as e:
            raise HTTPException(status_code=500, detail=_kt_create_response(500, f"导入 chroma_search 失败: {e}", error="IMPORT_ERROR"))

        search = ContextualCompressionSearch(collection_name=collection, chroma_path=_kt_get_chroma_path())

        try:
            search.add_documents(documents=documents, metadatas=metadatas, ids=ids)
        except Exception as e:
            if debug:
                msg = f"入库失败: {type(e).__name__}: {e}"
                raise HTTPException(
                    status_code=500,
                    detail=_kt_create_response(
                        500,
                        msg,
                        data={"collection": collection, "chromaPath": _kt_get_chroma_path(), "docCount": len(documents)},
                        error="DATABASE_ERROR",
                    ),
                )
            raise HTTPException(status_code=500, detail=_kt_create_response(500, "入库失败", error="DATABASE_ERROR"))

        try:
            count = int(search.get_document_count())
        except Exception:
            count = None

        return _kt_create_response(
            200,
            "success",
            {
                "batchId": batch_id,
                "collection": collection,
                "ingested": len(ids),
                "count": count,
            },
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=_kt_create_response(400, str(e), error="INVALID_PARAM"))
    except Exception as e:
        if debug:
            msg = f"入库失败: {type(e).__name__}: {e}"
            raise HTTPException(status_code=500, detail=_kt_create_response(500, msg, error="DATABASE_ERROR"))
        raise HTTPException(status_code=500, detail=_kt_create_response(500, "入库失败", error="DATABASE_ERROR"))


# 启动命令提示
if __name__ == "__main__":
    print("启动服务中... 请在浏览器访问 http://127.0.0.1:8001/docs 查看接口文档")
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)

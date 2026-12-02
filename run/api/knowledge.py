"""Knowledge-tree routes and question orchestration behind the common gateway."""
from fastapi import APIRouter, Query
import threading
from collections import OrderedDict
from run.services.job_stores import QUESTION_JOBS, PDF_JOBS
import os
import uuid
from datetime import datetime
from fastapi import HTTPException, BackgroundTasks, Response
from typing import Dict, Any, Optional
from run.api.gateway_schemas import KnowledgeTreeQARequest, KnowledgeTreeHistoryRequest, KnowledgeTreeChatHistoryRequest, KnowledgeTreeChatClearRequest, KnowledgeTreeIngestTreeRequest, KnowledgeTreeDocumentsAddRequest
from run.api.gateway_schemas import KnowledgeTreeQuestionStatusRequest
from run.services.knowledge_trajectory import load_recent_questions as _load_recent_knowledge_questions
from run.services.knowledge_index import flatten_tree_to_docs as _kt_flatten_tree_to_docs
from run.services.knowledge_questions import QuestionCleared, QuestionAnswerPending, _time as _question_time
from knowledge_tree.personalization import ClassroomProfileSnapshot, ClassroomProfileWrite, ClassroomPersonalization

router = APIRouter()
PDF_WORKFLOW_VERSION = 1
_KT_SESSION_LOCK = threading.Lock()
_KT_QA_SESSIONS = OrderedDict()


@router.get("/knowledge_tree/profile", response_model=ClassroomProfileSnapshot)
def knowledge_tree_profile(user_id: int = Query(..., ge=1)):
    from run.services.classroom_personalization import read_profile
    return read_profile(user_id)


@router.put("/knowledge_tree/profile", response_model=ClassroomProfileSnapshot)
def knowledge_tree_update_profile(body: ClassroomProfileWrite):
    from run.services.classroom_personalization import write_profile
    return write_profile(body)


@router.get("/knowledge_tree/personalization", response_model=ClassroomPersonalization)
def knowledge_tree_personalization(user_id: int = Query(..., ge=1)):
    from run.services.classroom_personalization import prepare_personalization
    return prepare_personalization(user_id)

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


@router.get("/knowledge_tree/health")
def knowledge_tree_health():
    with _KT_SESSION_LOCK:
        sessions = len(_KT_QA_SESSIONS)
    return _kt_create_response(200, "healthy", {"sessions": sessions, "cardReflectionVersion": 1, "pdfWorkflowVersion": PDF_WORKFLOW_VERSION, "classroomAgentVersion": 4})


@router.post("/api/v1/documents/add")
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
    context = {key: getattr(request, key) for key in ("user_id", "map_id", "tree_id", "source", "node_id", "node_path", "node_title", "node_content", "parent_turn_id")}
    from run.services.question_scopes import scope_snapshot
    linked = scope_snapshot(QUESTION_JOBS, QUESTION_JOBS.scope(payload))
    if linked.get("map_id"): context["map_id"] = linked["map_id"]
    with qa.request_lock:
        prior, cutoff = QUESTION_JOBS.local_questions(request.session_id, request.user_id, request.tree_id, request.map_id,
            before=payload.get("_accepted_at"), include_pending=True, limit=50)
        parent = None
        if request.parent_turn_id and payload.get("_accepted_at"):
            parent = QUESTION_JOBS.parent_question(payload, request.parent_turn_id, before=payload["_accepted_at"])
            if parent is not None: prior.append(parent)
        entries = {}
        for row in list(getattr(qa, "trajectory_history", [])) + prior:
            created = row.get("created_at")
            if cutoff and (not created or _question_time(created) <= _question_time(cutoff)): continue
            if created and payload.get("_accepted_at") and _question_time(created) >= _question_time(payload["_accepted_at"]): continue
            entries[(_question_time(created) if created else None, row.get("query"), row.get("node_id"))] = row
        previous = sorted(entries.values(), key=lambda row: _question_time(row.get("created_at") or "0001-01-01T00:00:00+00:00"))[-50:]
        if parent is not None and parent not in previous:
            previous.insert(0, parent)
        qa.restore_conversation_history(previous)
        if payload.get("_job_id") and request.user_id and request.node_id:
            from run.services.classroom_context import prepare_scene
            from run.services.learning_episode_store import retrieve_episodes
            from knowledge_tree.learning_memory import learning_packet
            path, job = QUESTION_JOBS._read(payload["_job_id"])
            context = prepare_scene(path, job, context)
            related_ids = [row["id"] for row in context.get("topology", {}).get("related", [])]
            semantic_ids = []
            try:
                filters = [{"userId": request.user_id}, {"treeId": request.tree_id}]
                if context.get("map_id"): filters.append({"mapId": context["map_id"]})
                semantic = qa.retrieve_learning_context(request.query, 8,
                    context.get("node_title") or "", where={"$and": filters})
                semantic_ids = [row["jobIdentity"] for row in semantic.get("metadatas", [])
                    if row.get("episodeVersion") == 2 and row.get("jobIdentity")]
            except Exception:
                pass  # A missing vector index does not hide durable episode evidence.
            import sqlite3
            memory_available = True
            try:
                episodes = retrieve_episodes(QUESTION_JOBS, job["request"], before=job["accepted_at"],
                    query=request.query + " " + (context.get("node_title") or ""), node_id=request.node_id,
                    tree_revision=context.get("tree_revision"), related_ids=related_ids, semantic_identities=semantic_ids)
            except (sqlite3.DatabaseError, OSError):
                episodes, memory_available = [], False
            context["learning_packet"] = learning_packet(previous, episodes, query=request.query,
                node_id=request.node_id, related_ids=related_ids, parent_turn_id=request.parent_turn_id)
            context["learning_packet"]["analysis_catalogue_available"] = memory_available
        agent, extra = None, {}
        if request.answer_mode == "callback":
            if not request.user_id or not request.tree_id or not request.node_id or not payload.get("_job_id"):
                raise ValueError("Callback requires an owned classroom question")
            from run.services.classroom_agent import ClassroomAgent
            path, job = QUESTION_JOBS._read(payload["_job_id"])
            agent = ClassroomAgent(path, job, payload["_job_id"], qa)
            extra["answer_generator"] = agent.answer
        result = qa.answer(query=request.query, n_learning_results=request.n_learning_results, n_qa_results=request.n_qa_results,
            save_analysis=bool(request.save_analysis) and not request.defer_analysis and context.get("learning_packet") is None,
            node_context=context, trajectory=previous, generate_analysis=not request.defer_analysis and context.get("learning_packet") is None, **extra)
        if context.get("learning_packet") is not None:
            from knowledge_tree.learning_memory import turn_ref
            packet = context["learning_packet"]
            wanted = {row["turn_ref"] for row in packet["raw_turns"]}
            evidence = [{**row, "turn_ref": turn_ref(row)} for row in previous if turn_ref(row) in wanted]
            evidence.append({"turn_ref": QUESTION_JOBS.acknowledgement(payload["_job_id"])["receiptId"],
                "job_identity": payload["_job_id"], "created_at": payload["_accepted_at"],
                "node_id": request.node_id, "query": request.query, "answer": result["answer"]})
            result["analysis_inputs"] = {"scene": {k: v for k, v in context.items() if k != "learning_packet"},
                "tree_revision": context.get("tree_revision"), "evidence": evidence,
                "previous_episodes": packet["episodes"], "knowledge": result.get("qa_context", []),
                "concept_states": packet["concept_states"],
                "previous_claim_refs": [claim["claim_ref"] for episode in packet["episodes"] for claim in episode["claims"]]}
            result["learning_memory"] = {"version": 1, "topology_status": context["topology_status"],
                "analysis_catalogue_available": packet["analysis_catalogue_available"],
                "tree_revision": context.get("tree_revision"), "episode_refs": [row["episode_ref"] for row in packet["episodes"]],
                "raw_turn_refs": [row["turn_ref"] for row in packet["raw_turns"]],
                "unprocessed_turn_refs": packet["unprocessed_turn_refs"], "parent_available": packet["parent_available"],
                "omitted_turn_count": packet["omitted_turn_count"], "budget_exceeded": packet["budget_exceeded"]}
            if request.save_analysis and not request.defer_analysis:
                from knowledge_tree.learning_memory import episode_text
                result["inline_learning_episode"] = qa.generate_learning_episode(result["analysis_inputs"])
                result["learning_analysis"] = episode_text(result["inline_learning_episode"])
        if agent: result.update(agent.metadata())
        if str(result.get("answer") or "").startswith(("生成回答失败:", "LLM 客户端未初始化")):
            qa.restore_conversation_history(previous)
            raise QuestionAnswerPending(result)
        if qa.trajectory_history: qa.trajectory_history[-1]["created_at"] = payload.get("_accepted_at")
        return result


def _complete_knowledge_question_analysis(identity):
    _, job = QUESTION_JOBS._read(identity)
    payload = job["request"]
    if not payload.get("save_analysis", True): return
    if not payload.get("defer_analysis", True) and not (QUESTION_JOBS.result(identity) or {}).get("inline_learning_episode"): return
    qa = _kt_get_or_create_session(payload["session_id"], payload.get("user_id"), payload.get("tree_id"), payload.get("map_id"))
    def generate(result):
        if result.get("inline_learning_episode"):
            return result["inline_learning_episode"]
        if result.get("analysis_inputs"):
            return qa.generate_learning_episode(result["analysis_inputs"])
        return qa.generate_learning_analysis(query=result["query"], answer=result["answer"],
            learning_context=list(result.get("learning_context") or []), qa_context=list(result.get("qa_context") or []))
    return QUESTION_JOBS.analyze(identity, generate, qa.save_learning_analysis)


def _complete_knowledge_question(identity):
    QUESTION_JOBS.try_deliver_brief(identity)
    QUESTION_JOBS.try_deliver(identity)
    try:
        _complete_knowledge_question_analysis(identity)
    except QuestionCleared:
        pass
    except Exception as error:
        print("[knowledge_questions] analysis retained", identity, type(error).__name__)


@router.post("/api/v1/qa/ask")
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
        if completed and result.get("inline_learning_episode"):
            try: _complete_knowledge_question_analysis(identity)
            except Exception as error:
                print("[knowledge_questions] inline analysis commit retained", identity, type(error).__name__)
        if completed: background_tasks.add_task(_complete_knowledge_question, identity)
        response.headers["X-Knowledge-Question-Version"] = "1"
        response.headers["X-Knowledge-Question-Completed"] = "1" if completed else "0"
        acknowledgement = QUESTION_JOBS.acknowledgement(identity)
        brief_status = "not_ready"
        if completed:
            try: brief_status = QUESTION_JOBS.brief_status(identity)
            except Exception as error:
                # Optional recap state must not hide the already-durable primary answer.
                brief_status = "unavailable"
                print("[knowledge_questions] recap status unavailable", identity, type(error).__name__)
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
                "answerMode": result.get("answer_mode", "fast"),
                "agentTrace": result.get("agent_trace", []),
                "memorySources": result.get("memory_sources", []),
                "briefSaved": brief_status == "saved",
                "briefStatus": brief_status,
                "answerStatus": "saved" if completed else "pending",
                "executionPolicy": result.get("execution_policy", "deterministic_io"),
                "runtime": result.get("runtime", "rag"),
                "teachingAction": result.get("teaching_action"),
                "learningMemory": result.get("learning_memory"),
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


@router.post("/knowledge_tree/question/status")
def knowledge_tree_question_status(request: KnowledgeTreeQuestionStatusRequest):
    """Read the existing owned operation; never accept new work, retrieve, or call a model."""
    try:
        return _kt_create_response(200, "success", QUESTION_JOBS.status(**request.model_dump()))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=_kt_create_response(404, "问题请求不存在", error="QUESTION_NOT_FOUND"))
    except QuestionCleared:
        raise HTTPException(status_code=410, detail=_kt_create_response(410, "问题记录已清空", error="HISTORY_CLEARED"))
    except Exception:
        raise HTTPException(status_code=503, detail=_kt_create_response(503, "问题状态暂不可用", error="STATUS_UNAVAILABLE"))


@router.post("/knowledge_tree/history")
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


@router.post("/knowledge_tree/chat/history")
def knowledge_tree_chat_history(request: KnowledgeTreeChatHistoryRequest, response: Response):
    """Restore completed primary questions for one owned node without creating a model session."""
    try:
        page = QUESTION_JOBS.chat_history(request.session_id, request.user_id, request.tree_id,
            request.map_id, request.node_id, request.limit, request.before,
            restore_sql=os.getenv("LEARNING_DB_DISABLE") != "1")
        response.headers["X-Knowledge-Chat-History-Version"] = "1"
        return _kt_create_response(200, "success", {"version": 1, "sessionId": request.session_id,
            "userId": request.user_id, "treeId": request.tree_id, "mapId": request.map_id,
            "nodeId": request.node_id, **page})
    except Exception:
        # Never acknowledge an empty complete history when an archive is damaged/unavailable.
        raise HTTPException(status_code=503, detail=_kt_create_response(503, "聊天历史暂不可用", error="HISTORY_UNAVAILABLE"))


@router.post("/knowledge_tree/chat/clear")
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


@router.post("/knowledge_tree/history/clear")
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


@router.post("/knowledge_tree/ingest/tree")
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
            from knowledge_tree.chroma_search import ContextualCompressionSearch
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

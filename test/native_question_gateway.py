"""Disposable real RAG routes for Android acceptance; only model generation is substituted."""
import asyncio
import json
import os
from pathlib import Path
import sys
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
directory = Path(sys.argv[1]).resolve()
workflow = sys.argv[2] if len(sys.argv) > 2 else "question"
resume = "--resume" in sys.argv[3:]
marker = directory / "native-fixture.json"
proof = {"version": 1, "workflow": workflow}
if workflow not in {"question", "classroom", "pdf", "pdf_dag", "photo", "recommendation", "meeting"} or directory.drive.upper() != "D:" or not directory.is_relative_to((ROOT / "data/test").resolve()):
    raise RuntimeError("Use a fresh gateway fixture under D: project test storage")
if resume:
    if not marker.is_file() or json.loads(marker.read_text()) != proof: raise RuntimeError("Cannot resume an unproved native fixture")
else:
    directory.mkdir(parents=True)
    marker.write_text(json.dumps(proof))
os.environ.update(KNOWLEDGE_QUESTION_DIR=str(directory / "questions"), KNOWLEDGE_TREE_CHROMA_PATH=str(directory / "vectors"),
    KNOWLEDGE_TREE_EMBEDDING_MODE="hash", HF_HUB_OFFLINE="1", HF_HOME=str(directory / "hf"),
    LEARNING_DB_API_BASE_URL="http://127.0.0.1:18000/api/v1",
    JWT_SECRET_KEY="native-acceptance-only-jwt-signing-key-no-business-accounts",
    LEARNING_DB_INTERNAL_TOKEN="native-acceptance-only-service-key")
if workflow == "recommendation": os.environ["LEARNING_DB_DISABLE"] = "0"
sys.path[:0] = [str(ROOT), str(ROOT / "knowledge_tree"), str(ROOT / "test")]

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from DB.auth import secure_routes
from run.services.principal_validation import validate_principal, close_principal_client
from run.services.elite_ideas_persistence import _atomic_write_json
import learning_qa
from run.api import knowledge
import uvicorn

app = FastAPI()
audit = json.loads((directory / "audit.json").read_text()) if resume else {"calls": [], "lost_receipts": 0}
audit_lock = threading.Lock()
original_factory = learning_qa.create_qa_system


def native_qa(**kwargs):
    with patch.object(learning_qa.LearningQASystem, "_init_llm_client"):
        qa = original_factory(**kwargs)
    original_answer = qa.answer
    def answer(**values):
        result = original_answer(**values)
        with audit_lock:
            audit["calls"].append({"query": values["query"], "context": values.get("node_context"), "trajectory": values.get("trajectory")})
            _atomic_write_json(str(directory / "audit.json"), audit)
        return result
    qa.answer = answer
    qa.generate_answer = lambda **values: "Verified classroom answer: " + values["query"]
    qa.generate_learning_analysis = lambda **values: "Verified saved learning analysis"
    qa.generate_learning_episode = lambda inputs: {"summary": "Native offline learning event",
        "focus": "Native classroom question", "claims": [], "explanation_attempts": [], "unresolved_items": []}
    if workflow == "classroom":
        from types import SimpleNamespace
        from responses_fixture import response_fixture
        def create(**values):
            messages = values["input"]
            count = sum(message.get("type") == "function_call_output" for message in messages)
            def tool(name, args):
                return SimpleNamespace(id=f"native-{count}", function=SimpleNamespace(name=name, arguments=json.dumps(args)))
            tools = []
            if count == 0:
                tools = [tool("recall_learning_memory", {"query": "贝叶斯", "kinds": ["elite"]})]
            elif count == 1:
                tools = [tool("search_web", {"query": "贝叶斯定理", "reason": "missing_evidence"})]
            else:
                recall = json.loads(next(message["output"] for message in messages if message.get("type") == "function_call_output"))
                source = recall["items"][0]["source_id"]
                text = "Verified callback answer: " + source
                if values.get("text"):
                    text = json.dumps({"answer": text, "teaching_action": "explain", "recap": {"summary": "Native classroom knowledge connection: prior to posterior",
                        "source_ids": [source]}}, ensure_ascii=False)
                return response_fixture(text)
            return response_fixture(calls=tools)
        qa.llm_client = SimpleNamespace(responses=SimpleNamespace(create=create))
    return qa


learning_qa.create_qa_system = native_qa
if workflow == "classroom":
    import run.services.classroom_agent as classroom_runtime
    classroom_runtime.search_public_web = lambda args: {"items": [{"source_id": "https://example.org/bayes", "url": "https://example.org/bayes",
        "title": "Native public search fixture", "text": "Bayes combines prior and likelihood."}], "unavailable": []}
knowledge.PDF_WORKFLOW_VERSION = 1 if workflow == "pdf_dag" else 0
app.include_router(knowledge.router)


@app.get("/native/health")
def health(): return {"fixture": "disposable-native-question-gateway"}


@app.get("/native/connectivity")
def connectivity(): return Response(status_code=204)


@app.get("/native/audit")
def snapshot():
    with audit_lock: return json.loads(json.dumps(audit))


@app.middleware("http")
async def lose_first_committed_answer(request: Request, call_next):
    body = await request.json() if request.method == "POST" and request.url.path == "/api/v1/qa/ask" else {}
    response = await call_next(request)
    if workflow == "pdf_dag" and request.url.path == "/v1/pdf/workflows" and response.status_code == 202:
        with audit_lock:
            audit["workflow_uploads"] += 1
            lose = audit["lost_workflow_receipts"] == 0
            if lose: audit["lost_workflow_receipts"] += 1
            _atomic_write_json(str(directory / "audit.json"), audit)
        if lose:
            async for _ in response.body_iterator: pass
            return JSONResponse({"detail": "Disposable fixture lost the accepted workflow response"}, status_code=503)
    if body.get("requestId") == "native-offline-original" and response.status_code == 200:
        with audit_lock:
            lose = audit["lost_receipts"] == 0
            if lose:
                audit["lost_receipts"] += 1
                _atomic_write_json(str(directory / "audit.json"), audit)
        if lose:
            async for _ in response.body_iterator: pass
            return JSONResponse({"detail": "Disposable fixture lost a committed answer receipt"}, status_code=503)
    if workflow == "pdf" and request.url.path == "/generate_handout" and response.status_code == 204:
        with audit_lock:
            lose = audit["lost_handout"] == 0
            if lose:
                audit["lost_handout"] += 1
                _atomic_write_json(str(directory / "audit.json"), audit)
        if lose:
            async for _ in response.body_iterator: pass
            return JSONResponse({"detail": "Disposable fixture lost a committed handout receipt"}, status_code=503)
    if workflow == "photo" and request.url.path == "/extract_screenshot_info" and response.status_code == 200:
        with audit_lock:
            audit["photo_requests"] += 1
            lose = audit["lost_photo_receipts"] == 0
            if lose: audit["lost_photo_receipts"] += 1
            _atomic_write_json(str(directory / "audit.json"), audit)
        if lose:
            async for _ in response.body_iterator: pass
            return JSONResponse({"detail": "Disposable fixture lost a committed photo receipt"}, status_code=503)
    if workflow == "meeting" and request.url.path == "/meeting_transcribe" and response.status_code in {200, 503}:
        with audit_lock:
            audit["meeting_requests"] += 1
            lose = audit["lost_meeting_receipts"] == 0
            if lose: audit["lost_meeting_receipts"] += 1
            _atomic_write_json(str(directory / "audit.json"), audit)
        if lose:
            async for _ in response.body_iterator: pass
            return JSONResponse({"detail": "Disposable fixture lost a committed audio receipt"}, status_code=503)
    return response


if workflow in {"pdf", "pdf_dag"}:
    from native_pdf_routes import attach_pdf_routes
    attach_pdf_routes(app, directory, audit, audit_lock, workflow_mode=workflow == "pdf_dag")
elif workflow == "photo":
    from native_photo_routes import attach_photo_routes
    attach_photo_routes(app, directory, audit, audit_lock)
elif workflow == "recommendation":
    from native_recommendation_routes import attach_recommendation_routes
    attach_recommendation_routes(app, directory, audit, audit_lock)
elif workflow == "meeting":
    from native_meeting_routes import attach_native_meeting_routes
    attach_native_meeting_routes(app, directory, audit, audit_lock)
secure_routes(app, public={"/native/health", "/native/connectivity"}, gateway=True,
    service_only={"/native/recommendation-control"}, principal_validator=validate_principal)
app.add_event_handler("shutdown", close_principal_client)


@app.on_event("startup")
async def start_recovery():
    # Reuse the actual gateway startup/shutdown recovery bodies without importing unrelated generators.
    import ast
    from gateway_route_source import parse_gateway
    names = {"_start_knowledge_question_replay", "_stop_knowledge_question_replay"}
    namespace = {**vars(knowledge), "app": app, "asyncio": asyncio}
    source = parse_gateway(ROOT)
    selected = [node for node in source.body if getattr(node, "name", None) in names]
    for node in selected: node.decorator_list = []
    exec(compile(ast.Module(body=selected, type_ignores=[]),
        str(ROOT / "run/server.py"), "exec"), namespace)
    await namespace["_start_knowledge_question_replay"]()
    app.add_event_handler("shutdown", namespace["_stop_knowledge_question_replay"])


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=18001, access_log=False, log_level="warning")

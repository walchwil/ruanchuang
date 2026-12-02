"""Real SQL/Chroma scope and gateway checks. No model downloads or cloud calls."""
import ast
import asyncio
from collections import OrderedDict
from datetime import datetime
import os
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any, Dict, List, Optional
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "knowledge_tree", ROOT / "Learning_DB-master"):
    sys.path.insert(0, str(path))


class KnowledgeScopeCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tempfile.TemporaryDirectory(prefix="knowledge-scope-", dir=ROOT / "data/test")
        os.environ["DATABASE_URL"] = "sqlite:///" + (Path(cls.files.name) / "scope.sqlite").as_posix()
        os.environ["KNOWLEDGE_QUESTION_DIR"] = str(Path(cls.files.name) / "questions")
        os.environ["KNOWLEDGE_TREE_EMBEDDING_MODE"] = "hash"
        os.environ["HF_HUB_OFFLINE"] = "1"
        from trusted_client import TestClient
        from main import app
        from database import engine, SessionLocal, UserInformation
        cls.engine = engine
        cls.client_context = TestClient(app)
        cls.client = cls.client_context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=i, email=f"scope-{i}", name=str(i)) for i in (1, 2)])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        from chromadb.api.client import SharedSystemClient
        for system in list(SharedSystemClient._identifier_to_system.values()): system.stop()
        SharedSystemClient.clear_system_cache()
        cls.client_context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def gateway_transport(self, url):
        client = self.client
        class Transport:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def request(self, method, url, **kwargs):
                kwargs.pop("timeout", None)
                params = {key: value for key, value in kwargs.pop("params", {}).items() if value is not None}
                response = client.request(method, "/api/v1/" + url.split("/api/v1/")[1], params=params, **kwargs)
                response.ok = response.is_success
                return response
            def get(self, url, **kwargs): return self.request("GET", url, **kwargs)
            def post(self, url, **kwargs): return self.request("POST", url, **kwargs)
            def delete(self, url, **kwargs): return self.request("DELETE", url, **kwargs)
        return Transport()

    def test_missing_semantic_runtime_is_service_failure_and_never_hash_fallback(self):
        from knowledge_tree import chroma_search as module
        with patch.dict(os.environ, {"KNOWLEDGE_TREE_EMBEDDING_MODE": "semantic"}), \
                patch.object(module, "_owned_embedding_function", None), \
                patch.object(module.embedding_functions, "SentenceTransformerEmbeddingFunction", side_effect=ValueError("missing fixture package")):
            with self.assertRaisesRegex(RuntimeError, "Knowledge retrieval is not ready"):
                module.get_owned_embedding_function()
            self.assertIsNone(module._owned_embedding_function)

    def test_embedding_device_prefers_gpu_and_explicit_cuda_never_uses_cpu(self):
        import torch
        from knowledge_tree.chroma_search import embedding_device
        with patch.dict(os.environ, {"KNOWLEDGE_TREE_EMBEDDING_DEVICE": "auto"}), \
                patch.object(torch.cuda, "is_available", return_value=True):
            self.assertEqual(embedding_device(), "cuda")
        with patch.dict(os.environ, {"KNOWLEDGE_TREE_EMBEDDING_DEVICE": "auto"}), \
                patch.object(torch.cuda, "is_available", return_value=False):
            self.assertEqual(embedding_device(), "cpu")
        with patch.dict(os.environ, {"KNOWLEDGE_TREE_EMBEDDING_DEVICE": "cuda"}), \
                patch.object(torch.cuda, "is_available", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "GPU runtime is unavailable"):
                embedding_device()

    def test_concurrent_cold_requests_share_one_encoder_with_qa_and_index(self):
        from concurrent.futures import ThreadPoolExecutor
        import time
        from knowledge_tree import chroma_search as module
        from learning_qa import get_owned_embedding_function as qa_encoder
        self.assertIs(qa_encoder, module.get_owned_embedding_function)
        encoder = object()
        def slow_load(**kwargs):
            time.sleep(0.05)
            return encoder
        with patch.dict(os.environ, {"KNOWLEDGE_TREE_EMBEDDING_MODE": "semantic"}), \
                patch.object(module, "_owned_embedding_function", None), \
                patch.object(module, "embedding_device", return_value="cuda"), \
                patch.object(module.embedding_functions, "SentenceTransformerEmbeddingFunction", side_effect=slow_load) as factory:
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: module.get_owned_embedding_function(), range(4)))
            self.assertTrue(all(result is encoder for result in results))
            factory.assert_called_once_with(model_name=module.EMBEDDING_MODEL, device="cuda")
        def slow_client(**kwargs):
            time.sleep(0.05)
            return encoder
        with patch.object(module, "_chroma_clients", {}), \
                patch.object(module.chromadb, "PersistentClient", side_effect=slow_client) as client_factory:
            with ThreadPoolExecutor(max_workers=4) as pool:
                clients = list(pool.map(lambda _: module.get_chroma_client(str(ROOT / "chroma_db")), range(4)))
            self.assertTrue(all(client is encoder for client in clients))
            client_factory.assert_called_once()

    def test_persisted_session_scope_unknown_ownership_and_legacy_restoration(self):
        from run.services import knowledge_trajectory as trajectory
        legacy = {"session_id": "legacy", "user_id": 1, "tree_id": "root", "query": "earlier", "answer": "answer"}
        response = self.client.post("/api/v1/knowledge-tree/questions", json=legacy)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.client.post("/api/v1/knowledge-tree/questions", json={**legacy, "user_id": 2}).status_code, 409)
        self.assertEqual(self.client.post("/api/v1/knowledge-tree/questions", json={**legacy, "tree_id": "other"}).status_code, 409)
        self.client.post("/api/v1/knowledge-tree/questions", json={"session_id": "unknown", "query": "unique unowned"})
        self.assertEqual(self.client.post("/api/v1/knowledge-tree/questions", json={"session_id": "unknown", "user_id": 1, "query": "claim"}).status_code, 409)
        self.assertEqual(self.client.get("/api/v1/knowledge-tree/sessions/legacy/questions").json(), [])
        with patch.object(trajectory, "requests_session_for_url", self.gateway_transport):
            self.assertEqual(trajectory.load_recent_questions("legacy", user_id=2, tree_id="root"), [])
            self.assertEqual(trajectory.load_recent_questions("legacy", user_id=1, tree_id="other"), [])
            self.assertEqual(trajectory.load_recent_questions("legacy", user_id=1, tree_id="root")[0]["query"], "earlier")
            for owner, tree in ((1, "root"), (2, "root"), (1, "other")):
                saved = trajectory.record_question({"session_id": "same-client-session", "user_id": owner,
                    "tree_id": tree, "query": f"owner{owner}-{tree}"})
                self.assertIsNotNone(saved)
            self.assertEqual(trajectory.load_recent_questions("same-client-session", user_id=2, tree_id="root")[0]["query"], "owner2-root")
            self.assertTrue(trajectory.clear_session("same-client-session", user_id=1, tree_id="root"))
            self.assertEqual(trajectory.load_recent_questions("same-client-session", user_id=1, tree_id="root"), [])
            self.assertEqual(trajectory.load_recent_questions("same-client-session", user_id=2, tree_id="root")[0]["query"], "owner2-root")
            self.assertEqual(trajectory.load_recent_questions("unknown", user_id=1), [])

    def test_gateway_rejects_foreign_rows_and_checks_delete_protocol_before_mutation(self):
        from run.services import knowledge_trajectory as trajectory
        class Response:
            ok = True
            status_code = 200
            headers = {}
            def json(self): return [{"user_id": 2, "tree_id": "root", "query": "foreign secret"}]
        class OldServer:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def get(self, *args, **kwargs): return Response()
            def delete(self, *args, **kwargs): raise AssertionError("must not delete on an old unscoped server")
        with patch.object(trajectory, "requests_session_for_url", return_value=OldServer()):
            self.assertEqual(trajectory.load_recent_questions("supplied-id", user_id=1, tree_id="root"), [])
            self.assertFalse(trajectory.clear_session("supplied-id", user_id=1, tree_id="root"))

    def test_real_scoped_vector_and_exact_node_queries_never_broaden(self):
        from learning_qa import LearningQASystem
        from knowledge_tree.chroma_search import ContextualCompressionSearch
        folder = str(Path(self.files.name) / "vectors")
        with patch.object(LearningQASystem, "_init_llm_client"):
            qa = LearningQASystem(chroma_path=folder, owned=True)
        documents = ["本课堂的节点内容", "另一账号的私密节点", "另一棵同根ID知识树", "另一个根节点"]
        metadata = [{"userId": owner, "mapId": map_id, "rootId": root, "nodeId": "current", "path": "课程 > 当前"}
            for owner, map_id, root in ((1, 10, "root"), (2, 11, "root"), (1, 12, "root"), (1, 13, "other"))]
        qa.qa_search.add_documents(documents, metadata, ["mine", "foreign", "different-map", "other-tree"])
        for index, meta in enumerate(metadata):
            qa.save_learning_analysis("why", f"analysis{index}", {**meta, "treeId": meta["rootId"]})
        qa.generate_answer = lambda **kwargs: "substitute answer"
        result = qa.answer("模糊提问", generate_analysis=False, save_analysis=False,
            node_context={"user_id": 1, "tree_id": "root", "map_id": 10, "node_id": "current"})
        self.assertEqual(result["retrieved_node_ids"], ["mine"])
        self.assertTrue(all("analysis0" in text for text in result["learning_context"]))
        self.assertEqual(len(result["learning_context"]), 1)
        empty = qa.answer("继续问", generate_analysis=False, save_analysis=False,
            node_context={"user_id": 9, "tree_id": "root", "node_id": "current"})
        self.assertEqual(empty["retrieved_node_ids"], [])
        self.assertEqual(empty["learning_context"], [])
        with patch.object(ContextualCompressionSearch, "search_with_context", side_effect=OSError("index unavailable")) as search:
            with self.assertRaises(OSError): qa.retrieve_qa_context("why", where={"userId": 1})
            self.assertEqual(search.call_count, 1)
        qa.generate_learning_analysis = lambda **kwargs: "deferred analysis"
        qa.complete_learning_analysis(result, {"user_id": 1, "tree_id": "root", "map_id": 10})
        row = qa.learning_search.collection.get(where={"$and": [{"userId": 1}, {"mapId": 10}]}, include=["metadatas"])
        self.assertEqual(len(row["ids"]), 2)
        legacy = ContextualCompressionSearch(chroma_path=folder)
        self.assertEqual(legacy.get_document_count(), 0)

    def routes(self):
        from fastapi import BackgroundTasks, FastAPI, HTTPException, Response
        from trusted_client import TestClient
        from pydantic import BaseModel, Field
        from learning_qa import LearningQASystem
        from run.services.knowledge_questions import KnowledgeQuestionStore, QuestionCleared, QuestionAnswerPending, _time
        app = FastAPI()
        namespace = dict(app=app, router=app, Optional=Optional, BaseModel=BaseModel, Field=Field, Dict=Dict,
            List=List, Any=Any, HTTPException=HTTPException, BackgroundTasks=BackgroundTasks, Response=Response, asyncio=asyncio, datetime=datetime,
            QUESTION_JOBS=KnowledgeQuestionStore(Path(self.files.name) / self._testMethodName / "routes-questions"), QuestionCleared=QuestionCleared,
            QuestionAnswerPending=QuestionAnswerPending, _question_time=_time,
            _KT_SESSION_LOCK=threading.Lock(), _KT_QA_SESSIONS=OrderedDict(), os=os,
            _load_recent_knowledge_questions=lambda *args, **kwargs: [],
            _record_knowledge_question=lambda payload: None, _clear_knowledge_session=lambda *args: True)
        names = {"_kt_get_or_create_session", "_kt_get_chroma_path", "_kt_get_max_sessions", "_kt_create_response",
            "KnowledgeTreeQARequest", "KnowledgeTreeHistoryRequest", "KnowledgeTreeChatHistoryRequest", "KnowledgeTreeChatClearRequest", "_kt_normalize_node_path",
            "knowledge_tree_qa_ask", "knowledge_tree_history", "knowledge_tree_clear_history", "knowledge_tree_chat_history", "knowledge_tree_chat_clear",
            "_answer_knowledge_question", "_complete_knowledge_question", "_complete_knowledge_question_analysis",
            "_start_knowledge_index_replay", "_stop_knowledge_index_replay",
            "_start_knowledge_question_replay", "_stop_knowledge_question_replay"}
        source = __import__("gateway_route_source").parse_gateway(ROOT)
        namespace["KnowledgeIndexConsumer"] = type("Consumer", (), {"__init__": lambda self, path: None, "run_once": lambda self: None})
        from run.api import gateway_schemas
        namespace.update({name: getattr(gateway_schemas, name) for name in names if hasattr(gateway_schemas, name)})
        namespace.setdefault("router", namespace["app"])
        exec(compile(ast.Module(body=[node for node in source.body if getattr(node, "name", None) in names], type_ignores=[]), str(ROOT / "run/server.py"), "exec"), namespace)
        def create(**kwargs):
            with patch.object(LearningQASystem, "_init_llm_client"):
                qa = LearningQASystem(chroma_path=str(Path(self.files.name) / self._testMethodName / "routes"), owned=kwargs["owned"])
            qa.generate_answer = lambda **kwargs: "route answer"
            return qa
        import learning_qa
        self.factory = patch.object(learning_qa, "create_qa_system", side_effect=create)
        self.factory.start()
        self.addCleanup(self.factory.stop)
        from run.services import knowledge_questions, knowledge_trajectory
        from run.services import question_history, question_scopes, learning_db, classroom_personalization
        for module in (knowledge_questions, knowledge_trajectory, question_history, question_scopes, learning_db, classroom_personalization):
            transport = patch.object(module, "requests_session_for_url", self.gateway_transport)
            transport.start()
            self.addCleanup(transport.stop)
        return TestClient(app), namespace

    def test_actual_gateway_routes_scope_hot_sessions_and_preserve_response_shape(self):
        client, namespace = self.routes()
        with client:
            payload = {"sessionId": "shared-session", "query": "why", "userId": 1, "treeId": "root", "mapId": 10,
                "saveAnalysis": False, "includeHistory": True}
            response = client.post("/api/v1/qa/ask", json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["data"]["answer"], "route answer")
            for changes in ({"userId": 2}, {"treeId": "other"}, {"mapId": 11}):
                self.assertEqual(client.post("/api/v1/qa/ask", json={**payload, **changes}).status_code, 200)
            self.assertEqual(len(namespace["_KT_QA_SESSIONS"]), 4)
            history = client.post("/knowledge_tree/history", json=payload).json()["data"]
            self.assertEqual(len(history["questionTrajectory"]), 1)
            self.assertEqual(client.post("/knowledge_tree/history/clear", json={**payload, "userId": 2}).status_code, 200)
            self.assertEqual(len(client.post("/knowledge_tree/history", json=payload).json()["data"]["questionTrajectory"]), 1)
            self.assertEqual(client.post("/api/v1/qa/ask", json={**payload, "userId": 0}).status_code, 422)

    def test_actual_answer_uses_verified_uploaded_map_and_clears_other_hot_scope_context(self):
        import hashlib
        from run.services.knowledge_trajectory import load_recent_questions
        client, namespace = self.routes()
        namespace["_load_recent_knowledge_questions"] = load_recent_questions
        local_id = "scope-route-local"
        local_session = f"tree_chat_{local_id}_1"
        uploaded = self.client.post("/api/v1/knowledge-maps", json={"user_id": 1,
            "client_request_id": hashlib.sha256(local_id.encode()).hexdigest(), "map_json": {"id": "root",
                "title": "课堂", "children": [{"id": "node", "title": "当前概念", "content": "课程说明"}]}})
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        map_id = uploaded.json()["id"]
        raw = {"sessionId": local_session, "query": "original before new identity", "userId": 1, "treeId": "root",
            "nodeId": "node", "requestId": "mobile-local", "saveAnalysis": False}
        canonical = {**raw, "sessionId": f"tree_chat_server_{map_id}_1", "mapId": map_id,
            "query": "follow up", "requestId": "mobile-uploaded"}
        with client:
            qa = namespace["_kt_get_or_create_session"](local_session, 1, "root", None)
            seen = []
            original_answer = qa.answer
            def record(**kwargs):
                seen.append(kwargs)
                return original_answer(**kwargs)
            qa.answer = record
            first = client.post("/api/v1/qa/ask", json=raw)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(seen[-1]["node_context"]["map_id"], map_id)
            second = client.post("/api/v1/qa/ask", json=canonical)
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(namespace["_kt_get_or_create_session"](canonical["sessionId"], 1, "root", map_id).trajectory_history[0]["query"], raw["query"])
            self.assertEqual(client.post("/knowledge_tree/history/clear", json=canonical).status_code, 200)
            later = client.post("/api/v1/qa/ask", json={**raw, "query": "new input after clear", "requestId": "new-mobile-local"})
            self.assertEqual(later.status_code, 200, later.text)
            self.assertEqual(seen[-1]["trajectory"], [])
            # The immutable wire request remains local/mapless; only proven retrieval scope changes.
            self.assertIsNone(first.json()["data"]["acknowledgedRequest"]["mapId"])

    def test_actual_startup_recovers_accepted_question_and_stable_retry_uses_checkpoint(self):
        import time
        client, namespace = self.routes()
        store = namespace["QUESTION_JOBS"]
        payload = {"sessionId": "recover-session", "query": "accepted before restart", "userId": 1,
            "treeId": "root", "mapId": 10, "requestId": "original-phone-request", "saveAnalysis": False}
        request = namespace["KnowledgeTreeQARequest"](**payload)
        identity = store.accept(request.model_dump())
        with client:
            deadline = time.monotonic() + 3
            while store.result(identity) is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(store.result(identity))
            with patch.dict(namespace, _answer_knowledge_question=lambda request: self.fail("durable answer must not call model again")):
                first = client.post("/api/v1/qa/ask", json=payload)
                second = client.post("/api/v1/qa/ask", json=payload)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(first.json()["data"], second.json()["data"])
            self.assertEqual(first.headers["X-Knowledge-Question-Version"], "1")
            ack = first.json()["data"]
            self.assertEqual(ack["requestId"], payload["requestId"])
            self.assertEqual(ack["acknowledgedRequest"], request.model_dump(by_alias=True))
            self.assertEqual(ack["receiptId"], store.question(identity)["client_request_id"])
            self.assertEqual(client.post("/knowledge_tree/history/clear", json=payload).status_code, 200)
            self.assertEqual(client.post("/api/v1/qa/ask", json=payload).status_code, 410)

    def test_node_history_route_does_not_initialize_model_and_requires_owned_node_scope(self):
        client, namespace = self.routes()
        store = namespace["QUESTION_JOBS"]
        request = namespace["KnowledgeTreeQARequest"](sessionId="history-page", requestId="phone-question", query="why",
            userId=1, treeId="root", mapId=10, nodeId="old-node", saveAnalysis=False)
        identity = store.accept(request.model_dump())
        store.run(identity, lambda r: {"query": r["query"], "answer": "saved answer"})
        payload = {"sessionId": "history-page", "userId": 1, "treeId": "root", "mapId": 10, "nodeId": "old-node"}
        with patch.dict(namespace, _kt_get_or_create_session=lambda *args: self.fail("history must not initialize model")):
            response = client.post("/knowledge_tree/chat/history", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["X-Knowledge-Chat-History-Version"], "1")
        self.assertEqual(response.json()["data"]["items"][0]["requestId"], "phone-question")
        self.assertEqual(client.post("/knowledge_tree/chat/history", json={**payload, "userId": 2}).json()["data"]["items"], [])
        self.assertEqual(client.post("/knowledge_tree/chat/history", json={**payload, "nodeId": "other"}).json()["data"]["items"], [])
        self.assertEqual(client.post("/knowledge_tree/chat/history", json={**payload, "userId": None}).status_code, 422)
        clear = {**payload, "clearId": "clear-original", "requestIds": ["phone-question"]}
        cleared = client.post("/knowledge_tree/chat/clear", json=clear)
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertEqual(cleared.headers["X-Knowledge-Chat-Clear-Version"], "1")
        self.assertEqual(cleared.json()["data"], clear)
        self.assertEqual(client.post("/knowledge_tree/chat/history", json=payload).json()["data"]["items"], [])
        # The view clear keeps the original learning trajectory/checkpoint available.
        self.assertIsNotNone(store.result(identity))
        identity = store.accept(namespace["KnowledgeTreeQARequest"](**{**request.model_dump(by_alias=True), "requestId": "later-question"}).model_dump())
        store.run(identity, lambda r: {"query": r["query"], "answer": "later answer"})
        path, _ = store._read(identity)
        (path / "result.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(client.post("/knowledge_tree/chat/history", json=payload).status_code, 503)

    def test_model_failure_keeps_original_display_text_and_remains_recoverable(self):
        client, namespace = self.routes()
        payload = {"sessionId": "model-retry-session", "query": "original question", "userId": 1,
            "treeId": "root", "mapId": 10, "requestId": "retry-original-request", "saveAnalysis": False}
        with client:
            qa = namespace["_kt_get_or_create_session"](payload["sessionId"], 1, "root", 10)
            qa.generate_answer = lambda **kwargs: "生成回答失败: temporary outage"
            failed = client.post("/api/v1/qa/ask", json=payload)
            self.assertEqual(failed.status_code, 200, failed.text)
            self.assertEqual(failed.json()["data"]["answer"], "生成回答失败: temporary outage")
            self.assertEqual(failed.headers["X-Knowledge-Question-Completed"], "0")
            store = namespace["QUESTION_JOBS"]
            identity = store.accept(namespace["KnowledgeTreeQARequest"](**payload).model_dump())
            self.assertIsNone(store.result(identity))
            qa.generate_answer = lambda **kwargs: "recovered answer"
            recovered = client.post("/api/v1/qa/ask", json=payload)
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(recovered.headers["X-Knowledge-Question-Completed"], "1")
            self.assertEqual(recovered.json()["data"]["answer"], "recovered answer")
            self.assertEqual(store.result(identity)["answer"], "recovered answer")


if __name__ == "__main__": unittest.main()

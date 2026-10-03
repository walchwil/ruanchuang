"""Question durability checks with real files, SQL routes and offline Chroma on D."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "knowledge_tree", ROOT / "Learning_DB-master"):
    sys.path.insert(0, str(path))


class KnowledgeQuestionCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tempfile.TemporaryDirectory(prefix="knowledge-questions-", dir=ROOT / "data/test")
        os.environ["DATABASE_URL"] = "sqlite:///" + (Path(cls.files.name) / "questions.sqlite").as_posix()
        os.environ["KNOWLEDGE_QUESTION_DIR"] = str(Path(cls.files.name) / "default-questions")
        os.environ["KNOWLEDGE_TREE_EMBEDDING_MODE"] = "hash"
        os.environ["HF_HUB_OFFLINE"] = "1"
        from fastapi.testclient import TestClient
        from main import app
        from database import engine, SessionLocal, UserInformation
        cls.engine = engine
        cls.client_context = TestClient(app)
        cls.client = cls.client_context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=i, email=f"questions-{i}", name=str(i)) for i in (1, 2)])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        from chromadb.api.client import SharedSystemClient
        for system in list(SharedSystemClient._identifier_to_system.values()): system.stop()
        SharedSystemClient.clear_system_cache()
        cls.client_context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def setUp(self):
        from database import SessionLocal, KnowledgeTreeQuestion, KnowledgeTreeQuestionRequest, KnowledgeTreeSession
        with SessionLocal() as db:
            db.query(KnowledgeTreeQuestionRequest).delete()
            db.query(KnowledgeTreeQuestion).delete()
            db.query(KnowledgeTreeSession).delete()
            db.commit()
        from run.services.knowledge_questions import KnowledgeQuestionStore
        self.folder = Path(tempfile.mkdtemp(dir=self.files.name))
        self.store = KnowledgeQuestionStore(self.folder / "questions")
        self.transport_patch = patch("run.services.knowledge_questions.requests_session_for_url", self.transport)
        self.transport_patch.start()
        self.addCleanup(self.transport_patch.stop)
        self.clear_patch = patch("run.services.knowledge_trajectory.requests_session_for_url", self.transport)
        self.clear_patch.start()
        self.addCleanup(self.clear_patch.stop)

    def transport(self, url):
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

    def request(self, identity="request-one", **changes):
        return {"session_id": "classroom", "user_id": 1, "tree_id": "root", "map_id": 10,
            "node_id": "current", "node_path": ["课堂", "当前节点"], "node_title": "当前节点", "source": "lesson.pdf",
            "query": "神志模糊的提问", "save_analysis": False, "defer_analysis": True, "client_request_id": identity, **changes}

    def answer(self, request):
        return {"query": request["query"], "answer": "substitute answer", "learning_context": [], "qa_context": [],
            "retrieved_node_ids": [], "retrieval_latency_ms": 3, "rewritten_query": request["query"]}

    def test_explicit_node_history_paginates_beyond_recent_window_and_validates_archives(self):
        expected = []
        for index in range(55):
            request = self.request(f"history-{index}", node_id="old-node" if index < 5 else "other-node", query="same text")
            identity = self.store.accept(request)
            self.store.run(identity, self.answer)
            if index < 5: expected.append(self.store.acknowledgement(identity)["receiptId"])
        self.store.run(self.store.accept(self.request("foreign", user_id=2, node_id="old-node")), self.answer)
        self.store.accept(self.request("unanswered", node_id="old-node"))
        self.assertFalse(any(row.get("node_id") == "old-node" for row in self.store.local_questions("classroom", 1, "root", 10)[0]))
        seen, cursor = [], None
        while True:
            page = self.store.chat_history("classroom", 1, "root", 10, "old-node", limit=2, before=cursor)
            seen.extend(row["receiptId"] for row in page["items"])
            cursor = page["nextCursor"]
            if cursor is None: break
        self.assertEqual(set(seen), set(expected))
        self.assertEqual(len(seen), 5)  # Repeated wording is still five separate original requests.
        with self.assertRaises(ValueError): self.store.chat_history("classroom", 1, "root", 10, "old-node", before="bad cursor")
        first = self.store.accept(self.request("history-0", node_id="old-node", query="same text"))
        self.assertEqual(self.store.acknowledgement(first)["receiptId"], self.store.question(first)["client_request_id"])
        path, _ = self.store._read(first)
        saved = (path / "result.json").read_text(encoding="utf-8")
        (path / "result.json").write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError): self.store.chat_history("classroom", 1, "root", 10, "old-node")
        (path / "result.json").write_text(saved, encoding="utf-8")
        self.store.clear("classroom", 1, "root", 10)
        self.assertEqual(self.store.chat_history("classroom", 1, "root", 10, "old-node")["items"], [])
        self.assertEqual(len(self.store.chat_history("classroom", 2, "root", 10, "old-node")["items"]), 1)

    def test_node_display_clear_hides_exact_ids_including_delayed_inputs_without_erasing_context(self):
        first = self.store.accept(self.request("first"))
        self.store.run(first, self.answer)
        self.store.hide_chat("classroom", 1, "root", 10, "current", "clear-one", ["first", "offline"])
        offline = self.store.accept(self.request("offline"))
        self.store.run(offline, self.answer)
        later = self.store.accept(self.request("later"))
        self.store.run(later, self.answer)
        self.store.hide_chat("classroom", 1, "root", 10, "current", "clear-one", ["first", "offline"])
        visible = self.store.chat_history("classroom", 1, "root", 10, "current")["items"]
        self.assertEqual([row["requestId"] for row in visible], ["later"])
        self.assertEqual(len(self.store.local_questions("classroom", 1, "root", 10)[0]), 3)
        self.assertIsNotNone(self.store.result(first))
        self.assertIsNotNone(self.store.result(offline))
        with self.assertRaises(ValueError): self.store.hide_chat("classroom", 1, "root", 10, "current", "clear-one", ["later"])
        # A cutoff on another node/account must not hide this node's new question.
        self.store.hide_chat("classroom", 2, "root", 10, "current", "clear-two", ["later"])
        self.store.hide_chat("classroom", 1, "root", 10, "other", "clear-three", ["later"])
        self.assertEqual(len(self.store.chat_history("classroom", 1, "root", 10, "current")["items"]), 1)

    def counts(self):
        from database import SessionLocal, KnowledgeTreeQuestion, KnowledgeTreeQuestionRequest
        with SessionLocal() as db:
            return db.query(KnowledgeTreeQuestion).count(), db.query(KnowledgeTreeQuestionRequest).count()

    def test_accept_copy_gap_and_answer_commit_gap_recover_without_repeating_committed_model(self):
        from run.services import knowledge_questions as module
        atomic = module._atomic_write_json
        def fail_job_copy(path, body):
            if str(path).endswith("request.json"): raise OSError("interrupted after durable acceptance")
            atomic(path, body)
        with patch.object(module, "_atomic_write_json", fail_job_copy):
            with self.assertRaises(OSError): self.store.accept(self.request())
        self.assertEqual(len(list((self.store.directory / "pending").glob("*/*.json"))), 1)
        identity = self.store.accept(self.request())
        calls = []
        def generate(request):
            calls.append(request["query"])
            return self.answer(request)
        def fail_index(path, body):
            if body.get("recent"): raise OSError("interrupted after durable answer")
            atomic(path, body)
        with patch.object(module, "_atomic_write_json", fail_index):
            with self.assertRaises(OSError): self.store.run(identity, generate)
        rebuilt = module.KnowledgeQuestionStore(self.store.directory)
        self.assertEqual(rebuilt.run(identity, generate)["answer"], "substitute answer")
        self.assertEqual(len(calls), 1)
        self.assertFalse(rebuilt._pending_path(identity).exists())
        with self.assertRaises(ValueError): rebuilt.accept(self.request(query="different question"))

    def test_offline_delivery_restart_and_lost_commit_response_keep_one_sql_question(self):
        from run.services import knowledge_questions as module, knowledge_trajectory as trajectory
        identity = self.store.accept(self.request())
        self.store.run(identity, self.answer)
        with patch.object(module, "requests_session_for_url", side_effect=OSError("database unavailable")):
            self.assertFalse(self.store.try_deliver(identity))
        with patch.object(trajectory, "requests_session_for_url", side_effect=OSError("database unavailable")):
            history = trajectory.load_recent_questions("classroom", user_id=1, tree_id="root", map_id=10, store=self.store)
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]["query"], self.request()["query"])
        transport = self.transport
        def lose_response(url):
            session = transport(url)
            post = session.post
            def lose(*args, **kwargs):
                post(*args, **kwargs)
                raise OSError("response lost after SQL committed")
            session.post = lose
            return session
        with patch.object(module, "requests_session_for_url", lose_response):
            self.assertFalse(self.store.try_deliver(identity))
        self.assertEqual(self.counts(), (1, 1))
        rebuilt = module.KnowledgeQuestionStore(self.store.directory)
        self.assertTrue(rebuilt.deliver(identity))
        self.assertTrue(rebuilt.deliver(identity))
        self.assertEqual(self.counts(), (1, 1))
        merged = trajectory.load_recent_questions("classroom", user_id=1, tree_id="root", map_id=10, store=rebuilt)
        self.assertEqual(len(merged), 1)
        self.assertEqual(trajectory.load_recent_questions("classroom", user_id=2, tree_id="root", map_id=10, store=rebuilt), [])

    def test_earlier_accepted_questions_run_first_and_accounts_use_separate_jobs(self):
        first = self.store.accept(self.request("first", query="question one"))
        second = self.store.accept(self.request("second", query="question two"))
        calls = []
        def generate(request):
            previous, _ = self.store.local_questions("classroom", 1, "root", 10)
            calls.append((request["query"], [row["query"] for row in previous]))
            return self.answer(request)
        self.store.run(second, generate)
        self.assertEqual(calls, [("question one", []), ("question two", ["question one"])])
        self.store.run(first, lambda request: self.fail("committed answer must not regenerate"))
        another = self.store.accept(self.request("first", user_id=2))
        self.assertNotEqual(first, another)
        self.store.run(another, self.answer)
        for identity in (first, second, another): self.assertTrue(self.store.deliver(identity))
        self.assertEqual(self.counts(), (3, 3))

    def test_offline_clear_is_durable_rejects_old_retry_and_delayed_clear_keeps_new_questions(self):
        from run.services import knowledge_questions as module, knowledge_trajectory as trajectory
        from run.services.knowledge_questions import QuestionCleared, _time
        old = self.store.accept(self.request("old"))
        self.store.run(old, self.answer)
        self.store.deliver(old)
        with patch.object(trajectory, "requests_session_for_url", side_effect=OSError("offline clear")):
            self.assertFalse(self.store.clear("classroom", 1, "root", 10))
        rebuilt = module.KnowledgeQuestionStore(self.store.directory)
        self.assertEqual(trajectory.load_recent_questions("classroom", user_id=1, tree_id="root", map_id=10, store=rebuilt), [])
        with self.assertRaises(QuestionCleared): rebuilt.accept(self.request("old"))
        new = rebuilt.accept(self.request("new", query="after clear"))
        rebuilt.run(new, self.answer)
        rebuilt.deliver(new)
        cutoff = rebuilt._state(self.request())["cleared_before"]
        self.assertTrue(rebuilt.try_clear(rebuilt.scope(self.request())))
        self.assertTrue(rebuilt.try_clear(rebuilt.scope(self.request())))
        self.assertEqual(self.counts(), (1, 2))
        history = trajectory.load_recent_questions("classroom", user_id=1, tree_id="root", map_id=10, store=rebuilt)
        self.assertEqual([row["query"] for row in history], ["after clear"])
        payload = self.store.question(new)
        payload.update(client_request_id="late-preclear", accepted_at=(_time(cutoff) - timedelta(microseconds=1)).isoformat())
        response = self.client.post("/api/v1/knowledge-tree/questions", json=payload)
        self.assertEqual(response.status_code, 410, response.text)
        self.assertEqual(response.headers["X-Knowledge-Question-Receipt"], "1")
        payload["accepted_at"] = (_time(cutoff) + timedelta(microseconds=1)).isoformat()
        self.assertEqual(self.client.post("/api/v1/knowledge-tree/questions", json=payload).status_code, 200)

    def test_sql_clear_tombstone_and_old_unproven_protocol_do_not_resurrect_or_release(self):
        from run.services import knowledge_questions as module
        from run.services.knowledge_questions import QuestionCleared
        identity = self.store.accept(self.request())
        self.store.run(identity, self.answer)
        payload = self.store.question(identity)
        first = self.client.post("/api/v1/knowledge-tree/questions", json=payload)
        self.assertEqual(first.status_code, 200, first.text)
        clear = self.client.delete(f"/api/v1/knowledge-tree/sessions/{payload['session_id']}", params={"user_id": 1, "tree_id": "root"})
        self.assertEqual(clear.status_code, 200)
        self.assertTrue(self.store.deliver(identity))
        with self.assertRaises(QuestionCleared): self.store.result(identity)
        self.assertEqual(self.counts(), (0, 1))
        other = self.store.accept(self.request("other", session_id="another class"))
        self.store.run(other, self.answer)
        class Response:
            status_code = 410
            headers = {}
        class OldServer:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, *args, **kwargs): return Response()
        with patch.object(module, "requests_session_for_url", return_value=OldServer()):
            self.assertFalse(self.store.try_deliver(other))
        self.assertIsNotNone(self.store.result(other))
        self.assertTrue(self.store._pending_path(other, "delivery_pending").exists())

    def test_analysis_checkpoint_retries_real_chroma_write_without_another_model_call(self):
        from learning_qa import LearningQASystem
        with patch.object(LearningQASystem, "_init_llm_client"):
            qa = LearningQASystem(chroma_path=str(self.folder / "vectors"), owned=True)
        identity = self.store.accept(self.request(save_analysis=True))
        self.store.run(identity, self.answer)
        calls = []
        def generate(result):
            calls.append(result["query"])
            return "persistent analysis"
        def lose_index_ack(**kwargs):
            qa.save_learning_analysis(**kwargs)
            raise OSError("index response lost after upsert")
        with self.assertRaises(OSError): self.store.analyze(identity, generate, lose_index_ack)
        from run.services.knowledge_questions import KnowledgeQuestionStore
        rebuilt = KnowledgeQuestionStore(self.store.directory)
        analysis_id = rebuilt.analyze(identity, generate, qa.save_learning_analysis)
        self.assertEqual(len(calls), 1)
        self.assertEqual(qa.learning_search.collection.count(), 1)
        row = qa.learning_search.collection.get(ids=[analysis_id], include=["documents", "metadatas"])
        self.assertEqual(row["documents"], ["persistent analysis"])
        self.assertEqual((row["metadatas"][0]["userId"], row["metadatas"][0]["mapId"]), (1, 10))
        self.assertFalse(rebuilt._pending_path(identity, "analysis_pending").exists())

    def test_slow_optional_analysis_does_not_hold_classroom_lock_and_clear_prevents_late_save(self):
        from run.services.knowledge_questions import QuestionCleared
        identity = self.store.accept(self.request("analysis", save_analysis=True))
        self.store.run(identity, self.answer)
        started, release = threading.Event(), threading.Event()
        outcome = []
        def generate(result):
            started.set()
            if not release.wait(5): raise TimeoutError("test release not received")
            return "late analysis"
        def background():
            try: self.store.analyze(identity, generate, lambda **kwargs: self.fail("cleared analysis must not save"))
            except Exception as error: outcome.append(error)
        worker = threading.Thread(target=background)
        worker.start()
        try:
            self.assertTrue(started.wait(3))
            next_job = self.store.accept(self.request("next", query="next question"))
            self.assertEqual(self.store.run(next_job, self.answer)["query"], "next question")
            self.store.clear("classroom", 1, "root", 10)
        finally:
            release.set()
            worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcome), 1)
        self.assertIsInstance(outcome[0], QuestionCleared)

    def test_real_two_process_lock_uses_one_committed_answer(self):
        identity = self.store.accept(self.request())
        log = self.folder / "model-calls.txt"
        script = '''import sys,time
from pathlib import Path
from run.services.knowledge_questions import KnowledgeQuestionStore
store=KnowledgeQuestionStore(sys.argv[1])
def answer(request):
 with Path(sys.argv[3]).open('a',encoding='utf-8') as handle: handle.write('called\\n')
 time.sleep(0.15)
 return {'query':request['query'],'answer':'process answer'}
store.run(sys.argv[2],answer)
'''
        environment = {**os.environ, "PYTHONPATH": str(ROOT)}
        workers = [subprocess.Popen([sys.executable, "-c", script, str(self.store.directory), identity, str(log)],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        try:
            for worker in workers:
                output, error = worker.communicate(timeout=10)
                self.assertEqual(worker.returncode, 0, error + output)
        finally:
            for worker in workers:
                if worker.poll() is None: worker.kill(); worker.wait(timeout=5)
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["called"])
        self.assertEqual(self.store.result(identity)["answer"], "process answer")

    def test_slow_sql_delivery_does_not_delay_next_question_acceptance_or_generation(self):
        from run.services import knowledge_questions as module
        identity = self.store.accept(self.request("slow-delivery"))
        self.store.run(identity, self.answer)
        started, release = threading.Event(), threading.Event()
        transport = self.transport
        def slow_transport(url):
            session = transport(url)
            post = session.post
            def slow(*args, **kwargs):
                started.set()
                if not release.wait(5): raise TimeoutError("test release not received")
                return post(*args, **kwargs)
            session.post = slow
            return session
        result = []
        with patch.object(module, "requests_session_for_url", slow_transport):
            worker = threading.Thread(target=lambda: result.append(self.store.try_deliver(identity)))
            worker.start()
            try:
                self.assertTrue(started.wait(3))
                next_job = self.store.accept(self.request("after-slow-delivery", query="next question"))
                self.assertEqual(self.store.run(next_job, self.answer)["query"], "next question")
            finally:
                release.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, [True])

    def test_failed_question_keeps_its_input_and_context_without_blocking_next_question(self):
        from run.services.knowledge_questions import QuestionAnswerPending
        failed = self.store.accept(self.request("failed", query="earlier confusion"))
        def unavailable(request):
            raise QuestionAnswerPending({"query": request["query"], "answer": "生成回答失败: unavailable"})
        with self.assertRaises(QuestionAnswerPending): self.store.run(failed, unavailable)
        later = self.store.accept(self.request("later", query="follow-up question"))
        def next_answer(request):
            self.assertEqual(request["query"], "follow-up question")
            history, _ = self.store.local_questions("classroom", 1, "root", 10,
                before=request["_accepted_at"], include_pending=True)
            self.assertEqual([row["query"] for row in history], ["earlier confusion"])
            self.assertIsNone(history[0]["answer"])
            return self.answer(request)
        self.assertEqual(self.store.run(later, next_answer)["answer"], "substitute answer")
        self.assertIsNone(self.store.result(failed))
        self.assertTrue(self.store._pending_path(failed).exists())
        # An explicit retry/recovery of the original ID may still finish it.
        self.assertEqual(self.store.run(failed, self.answer)["answer"], "substitute answer")

    def test_sql_schema_upgrade_and_question_receipt_rollback(self):
        from database import engine, ensure_schema_compatibility, KnowledgeTreeSession, KnowledgeTreeQuestion, KnowledgeTreeQuestionRequest
        from sqlalchemy import text, inspect
        from sqlalchemy.schema import CreateTable
        from sqlalchemy.dialects import mysql
        from sqlalchemy.orm import Session
        # Real SQLite ALTER on a legacy copy without the two new columns.
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE knowledge_tree_sessions DROP COLUMN cleared_at"))
            connection.execute(text("ALTER TABLE knowledge_tree_questions DROP COLUMN source"))
        ensure_schema_compatibility()
        ensure_schema_compatibility()
        self.assertIn("cleared_at", {column["name"] for column in inspect(engine).get_columns("knowledge_tree_sessions")})
        self.assertIn("source", {column["name"] for column in inspect(engine).get_columns("knowledge_tree_questions")})
        identity = self.store.accept(self.request())
        self.store.run(identity, self.answer)
        with patch.object(Session, "commit", side_effect=OSError("transaction commit failed")):
            self.assertFalse(self.store.try_deliver(identity))
        self.assertEqual(self.counts(), (0, 0))
        self.assertTrue(self.store.deliver(identity))
        self.assertEqual(self.counts(), (1, 1))
        for model in (KnowledgeTreeSession, KnowledgeTreeQuestion):
            self.assertIn("DATETIME(6)", str(CreateTable(model.__table__).compile(dialect=mysql.dialect())))
        self.assertIn("PRIMARY KEY (user_id, client_request_id)", str(CreateTable(KnowledgeTreeQuestionRequest.__table__).compile(dialect=mysql.dialect())))


if __name__ == "__main__": unittest.main()

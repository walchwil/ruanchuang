"""SQL-only node history and analysis-index recovery without cloud calls."""
from datetime import datetime, timedelta
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Learning_DB-master"), str(ROOT / "knowledge_tree"), str(ROOT)]


class LegacyRecoveryCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tempfile.TemporaryDirectory(prefix="legacy-recovery-", dir=ROOT / "data/test")
        os.environ.update(DATABASE_URL="sqlite:///" + (Path(cls.files.name) / "legacy.db").as_posix(),
            KNOWLEDGE_TREE_EMBEDDING_MODE="hash", HF_HUB_OFFLINE="1")
        from trusted_client import TestClient
        from main import app
        from database import SessionLocal, UserInformation, engine
        cls.engine = engine
        cls.context = TestClient(app)
        cls.client = cls.context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=i, email=f"legacy-{i}") for i in (1, 2)])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        from chromadb.api.client import SharedSystemClient
        for system in list(SharedSystemClient._identifier_to_system.values()): system.stop()
        SharedSystemClient.clear_system_cache()
        cls.context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def setUp(self):
        from database import SessionLocal, KnowledgeTreeQuestionRequest, KnowledgeTreeQuestion, KnowledgeTreeSession
        with SessionLocal() as db:
            for model in (KnowledgeTreeQuestionRequest, KnowledgeTreeQuestion, KnowledgeTreeSession): db.query(model).delete()
            db.commit()
        from run.services.knowledge_questions import KnowledgeQuestionStore
        self.store = KnowledgeQuestionStore(Path(self.files.name) / self._testMethodName)

    def transport(self):
        client = self.client
        class Connection:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def get(self, url, **kwargs):
                return client.get("/api/v1" + url.split("/api/v1", 1)[1], params=kwargs.get("params"))
        return patch("run.services.question_history.requests_session_for_url", return_value=Connection())

    def seed(self, count=1, owner=1, node="node", session="classroom"):
        from database import SessionLocal, KnowledgeTreeSession, KnowledgeTreeQuestion
        with SessionLocal() as db:
            classroom = KnowledgeTreeSession(session_id=session, user_id=owner, tree_id="root")
            db.add(classroom)
            db.flush()
            rows = [KnowledgeTreeQuestion(session_id=classroom.id, user_id=owner, tree_id="root", node_id=node,
                turn_index=i + 1, query=f"question {i}", answer=f"answer {i}", created_at=datetime(2026, 10, 1) + timedelta(seconds=i)) for i in range(count)]
            db.add_all(rows)
            db.commit()

    def test_sql_only_full_pagination_account_node_isolation_and_display_clear(self):
        self.seed(205)
        self.seed(1, 2, session="other-account")
        with self.transport():
            collected, cursor = [], None
            while True:
                page = self.store.chat_history("classroom", 1, "root", 10, "node", 50, cursor, restore_sql=True)
                collected += page["items"]
                cursor = page["nextCursor"]
                if cursor is None: break
            self.assertEqual(len(collected), 205)
            self.assertEqual(len({row["requestId"] for row in collected}), 205)
            self.assertEqual(self.store.chat_history("classroom", 2, "root", 10, "node", restore_sql=True)["items"], [])
            self.assertEqual(self.store.chat_history("classroom", 1, "root", 10, "other-node", restore_sql=True)["items"], [])
            latest = self.store.chat_history("classroom", 1, "root", 10, "node", 1, restore_sql=True)["items"][0]
            self.store.hide_chat("classroom", 1, "root", 10, "node", "clear-legacy", [latest["requestId"]])
            self.assertNotEqual(self.store.chat_history("classroom", 1, "root", 10, "node", 1, restore_sql=True)["items"][0]["requestId"], latest["requestId"])

    def test_sql_clear_cutoff_applies_to_already_restored_archives(self):
        self.seed(2)
        with self.transport():
            self.assertEqual(len(self.store.chat_history("classroom", 1, "root", 10, "node", restore_sql=True)["items"]), 2)
            from database import SessionLocal, KnowledgeTreeSession
            with SessionLocal() as db:
                db.query(KnowledgeTreeSession).first().cleared_at = datetime(2026, 10, 2)
                db.commit()
            self.assertEqual(self.store.chat_history("classroom", 1, "root", 10, "node", restore_sql=True)["items"], [])

    def test_sql_outage_does_not_acknowledge_complete_history(self):
        with patch("run.services.question_history.requests_session_for_url", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                self.store.chat_history("classroom", 1, "root", 10, "node", restore_sql=True)

    def test_analysis_collection_loss_and_embedding_collection_change_rebuild_without_llm(self):
        from learning_qa import LearningQASystem
        request = {"session_id": "classroom", "user_id": 1, "tree_id": "root", "map_id": 10,
            "node_id": "node", "query": "question", "client_request_id": "stable", "save_analysis": True, "defer_analysis": True}
        identity = self.store.accept(request)
        self.store.run(identity, lambda request: {"query": request["query"], "answer": "answer"})
        qa = LearningQASystem(chroma_path=str(Path(self.files.name) / "vectors"), owned=True)
        analysis_id = self.store.analyze(identity, lambda result: "stored analysis", qa.save_learning_analysis)
        self.assertEqual(self.store.rebuild_analysis_index(lambda request: qa), 0)
        qa.learning_search.collection.delete(ids=[analysis_id])
        self.assertEqual(self.store.rebuild_analysis_index(lambda request: qa), 1)
        self.assertEqual(qa.learning_search.collection.get(ids=[analysis_id])["documents"], ["stored analysis"])
        other = LearningQASystem(chroma_path=str(Path(self.files.name) / "rebuilt-vectors"), owned=True)
        self.assertEqual(self.store.rebuild_analysis_index(lambda request: other), 1)
        self.assertEqual(other.learning_search.collection.get(ids=[analysis_id])["metadatas"][0]["userId"], 1)


if __name__ == "__main__": unittest.main()

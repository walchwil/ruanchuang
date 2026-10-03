"""Transactional RAG desired-state checks against real temporary FastAPI/SQLite on D."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "Learning_DB-master"))


class KnowledgeIndexApiCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tempfile.TemporaryDirectory(prefix="knowledge-index-", dir=ROOT / "data/test")
        os.environ["DATABASE_URL"] = "sqlite:///" + (Path(cls.files.name) / "index.sqlite").as_posix()
        from fastapi.testclient import TestClient
        from main import app
        from database import engine, SessionLocal, UserInformation
        cls.engine = engine
        cls.client_context = TestClient(app)
        cls.client = cls.client_context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=1, email="index-one", name="one"), UserInformation(id=2, email="index-two", name="two")])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def setUp(self):
        from database import SessionLocal, KnowledgeMap, KnowledgeMapRequest, KnowledgeMapIndexState
        with SessionLocal() as db:
            db.query(KnowledgeMapRequest).delete()
            db.query(KnowledgeMapIndexState).delete()
            db.query(KnowledgeMap).delete()
            db.commit()
        self.token = patch.dict(os.environ, {"LEARNING_DB_INTERNAL_TOKEN": "isolated-index-test-secret"})
        self.token.start()
        self.addCleanup(self.token.stop)
        self.headers = {"X-Internal-Token": "isolated-index-test-secret"}

    def create(self, owner=1, identity="creation"):
        response = self.client.post("/api/v1/knowledge-maps", json={"user_id": owner,
            "client_request_id": identity, "map_json": {"id": "same-root", "title": "原课堂", "content": "content", "children": []}})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def pending(self, **params):
        response = self.client.get("/api/v1/knowledge-map-index/pending", headers=self.headers, params=params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def ack(self, job):
        return self.client.post(f"/api/v1/knowledge-map-index/{job['map_id']}/ack", headers=self.headers,
            json={"user_id": job["user_id"], "revision": job["revision"], "deleted": job["deleted"]})

    def test_create_edit_delete_and_stale_ack_preserve_current_desired_state(self):
        original = self.create()
        first = self.pending()[0]
        self.assertEqual(first["tree"], original["map_json"])
        self.assertEqual(first["revision"], original["server_revision"])
        self.assertEqual(first["protocol_version"], 1)
        self.assertEqual(self.ack(first).status_code, 200)
        self.assertEqual(self.pending(), [])
        revised = {"id": "same-root", "title": "用户改过的节点", "content": "later edit", "children": []}
        edited = self.client.put(f"/api/v1/knowledge-maps/{original['id']}", json={"map_json": revised})
        self.assertEqual(edited.status_code, 200, edited.text)
        second = self.pending()[0]
        self.assertNotEqual(first["revision"], second["revision"])
        self.assertEqual(self.ack(first).status_code, 409)
        self.assertEqual(self.pending()[0]["tree"], revised)
        self.assertEqual(self.create()["map_json"], revised)  # Creation retry cannot reset the index source.
        self.assertEqual(self.ack(second).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/v1/knowledge-maps/{original['id']}").status_code, 200)
        deletion = self.pending()[0]
        self.assertTrue(deletion["deleted"])
        self.assertIsNone(deletion["tree"])
        self.assertEqual(self.ack(second).status_code, 409)
        self.assertEqual(self.ack(deletion).status_code, 200)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.client.post("/api/v1/knowledge-maps", json={"user_id": 1, "client_request_id": "creation", "map_json": revised}).status_code, 410)

    def test_internal_auth_and_same_root_across_accounts_and_owner_transition(self):
        self.assertEqual(self.client.get("/api/v1/knowledge-map-index/pending").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/knowledge-map-index/pending", headers={"X-Internal-Token": "wrong"}).status_code, 401)
        with patch.dict(os.environ, {"LEARNING_DB_INTERNAL_TOKEN": ""}):
            self.assertEqual(self.client.get("/api/v1/knowledge-map-index/pending", headers=self.headers).status_code, 503)
        first = self.create(1)
        other = self.create(2)
        self.assertNotEqual(first["id"], other["id"])
        jobs = self.pending()
        self.assertEqual({row["user_id"] for row in jobs}, {1, 2})
        for job in jobs: self.assertEqual(self.ack(job).status_code, 200)
        moved = self.client.put(f"/api/v1/knowledge-maps/{first['id']}", json={"user_id": 2})
        self.assertEqual(moved.status_code, 200, moved.text)
        old_owner = self.pending(limit=1)[0]
        self.assertEqual((old_owner["map_id"], old_owner["user_id"], old_owner["deleted"]), (first["id"], 1, True))
        new_owner = self.pending(after_id=old_owner["map_id"], after_user_id=old_owner["user_id"], limit=1)[0]
        self.assertEqual((new_owner["map_id"], new_owner["user_id"], new_owner["deleted"]), (first["id"], 2, False))
        self.assertEqual(self.client.post(f"/api/v1/knowledge-map-index/{first['id']}/ack", headers=self.headers,
            json={"user_id": 99, "revision": new_owner["revision"], "deleted": False}).status_code, 404)
        self.assertEqual(self.client.post(f"/api/v1/knowledge-map-index/{first['id']}/ack",
            json={"user_id": 2, "revision": new_owner["revision"], "deleted": False}).status_code, 401)

    def test_domain_transaction_failure_does_not_leave_index_side_effects(self):
        from database import SessionLocal, KnowledgeMap, KnowledgeMapIndexState
        payload = {"user_id": 1, "client_request_id": "rollback", "map_json": {"title": "before"}}
        with patch("routers.enqueue_map_index", side_effect=OSError("index state cannot persist")):
            with self.assertRaises(OSError): self.client.post("/api/v1/knowledge-maps", json=payload)
        with SessionLocal() as db:
            self.assertEqual(db.query(KnowledgeMap).count(), 0)
            self.assertEqual(db.query(KnowledgeMapIndexState).count(), 0)
        original = self.create()
        job = self.pending()[0]
        for method, changes in (("put", {"map_json": {"title": "new"}}), ("delete", None)):
            with patch("routers.enqueue_map_index", side_effect=OSError("index state cannot persist")):
                with self.assertRaises(OSError):
                    if method == "put": self.client.put(f"/api/v1/knowledge-maps/{original['id']}", json=changes)
                    else: self.client.delete(f"/api/v1/knowledge-maps/{original['id']}")
            self.assertEqual(self.client.get(f"/api/v1/knowledge-maps/{original['id']}", params={"user_id": 1}).json()["map_json"], original["map_json"])
            self.assertEqual(self.pending()[0], job)

    def test_old_owned_maps_backfill_pages_and_unproven_sources_remain_pending(self):
        from database import SessionLocal, KnowledgeMap, KnowledgeMapIndexState
        from sqlalchemy.schema import CreateTable
        from sqlalchemy.dialects import mysql
        with SessionLocal() as db:
            db.add_all([KnowledgeMap(user_id=1, map_json={"id": f"old-{i}", "title": f"旧课堂{i}"}) for i in range(205)])
            unknown = KnowledgeMap(user_id=None, map_json={"title": "unknown legacy"})
            db.add(unknown)
            db.commit()
            unknown_id = unknown.id
        after_id = after_user = 0
        seen = set()
        while True:
            jobs = self.pending(after_id=after_id, after_user_id=after_user, limit=20)
            if not jobs: break
            for job in jobs:
                self.assertEqual(job["user_id"], 1)
                self.assertNotIn(job["map_id"], seen)
                seen.add(job["map_id"])
                self.assertEqual(self.ack(job).status_code, 200)
            after_id, after_user = jobs[-1]["map_id"], jobs[-1]["user_id"]
        self.assertEqual(len(seen), 205)
        with SessionLocal() as db:
            self.assertEqual(db.query(KnowledgeMapIndexState).count(), 205)
            self.assertIsNone(db.get(KnowledgeMapIndexState, (unknown_id, 1)))
            first = db.query(KnowledgeMapIndexState).order_by(KnowledgeMapIndexState.map_id).first()
            first.desired_revision = "0" * 64
            first.acknowledged_revision = None
            db.commit()
        malformed = self.pending()[0]
        self.assertFalse(malformed["deleted"])
        self.assertIsNone(malformed["tree"])
        self.assertEqual(self.ack(malformed).status_code, 409)
        with SessionLocal() as db:
            self.assertIsNone(db.get(KnowledgeMapIndexState, (malformed["map_id"], 1)).acknowledged_revision)
        ddl = str(CreateTable(KnowledgeMapIndexState.__table__).compile(dialect=mysql.dialect()))
        self.assertIn("PRIMARY KEY (map_id, user_id)", ddl)

    def consumer(self):
        from run.services.knowledge_index import KnowledgeIndexConsumer
        from knowledge_tree.chroma_search import get_chroma_client, _chroma_clients
        environment = patch.dict(os.environ, {"KNOWLEDGE_TREE_EMBEDDING_MODE": "hash",
            "HF_HUB_OFFLINE": "1", "HF_HOME": str(ROOT / ".cache/huggingface")})
        environment.start()
        self.addCleanup(environment.stop)
        directory = tempfile.mkdtemp(prefix="vectors-", dir=self.files.name)
        consumer = KnowledgeIndexConsumer(directory)
        def transport(method, path, **kwargs):
            response = self.client.request(method, "/api/v1/knowledge-map-index" + path,
                headers=self.headers, **kwargs)
            response.raise_for_status()
            return response.json()
        consumer._request = transport
        client = get_chroma_client(directory)
        def stop():
            from chromadb.api.client import SharedSystemClient
            client._system.stop()
            _chroma_clients.pop(str(Path(directory).resolve()), None)
            SharedSystemClient.clear_system_cache()
        self.addCleanup(stop)
        return consumer, client

    def indexed(self, client):
        from knowledge_tree.chroma_search import owned_collection_name, get_owned_embedding_function
        return client.get_or_create_collection(name=owned_collection_name(), embedding_function=get_owned_embedding_function())

    def test_real_chroma_replay_edits_removes_nodes_and_skips_unchanged_embeddings(self):
        original = self.create()
        consumer, client = self.consumer()
        tree = {**original["map_json"], "children": [{"id": "child", "title": "后续知识", "content": "later"}]}
        self.assertEqual(self.client.put(f"/api/v1/knowledge-maps/{original['id']}", json={"map_json": tree}).status_code, 200)
        self.assertEqual(consumer.run_once(), {"processed": 1, "failed": 0})
        self.assertEqual(self.pending(), [])
        collection = self.indexed(client)
        self.assertEqual(collection.count(), 2)
        from chromadb.api.models.Collection import Collection
        with patch.object(Collection, "upsert", side_effect=AssertionError("unchanged audit must not embed")):
            self.assertEqual(consumer.run_once(), {"processed": 1, "failed": 0})
        tree["children"] = []
        tree["content"] = "用户后续修改"
        self.client.put(f"/api/v1/knowledge-maps/{original['id']}", json={"map_json": tree})
        self.assertEqual(consumer.run_once()["failed"], 0)
        self.assertEqual(collection.count(), 1)
        self.assertIn("用户后续修改", collection.get(include=["documents"])["documents"][0])
        self.assertEqual(self.client.delete(f"/api/v1/knowledge-maps/{original['id']}").status_code, 200)
        self.assertEqual(consumer.run_once()["failed"], 0)
        self.assertEqual(collection.count(), 0)
        self.assertEqual(self.pending(), [])

    def test_real_chroma_same_ids_are_isolated_and_owner_transition_is_recoverable(self):
        first, second = self.create(1), self.create(2)
        consumer, client = self.consumer()
        self.assertEqual(consumer.run_once(), {"processed": 2, "failed": 0})
        collection = self.indexed(client)
        rows = collection.get(include=["metadatas"])
        self.assertEqual(len(set(rows["ids"])), 2)
        self.assertEqual({meta["userId"] for meta in rows["metadatas"]}, {1, 2})
        self.client.put(f"/api/v1/knowledge-maps/{first['id']}", json={"user_id": 2})
        self.assertEqual(consumer.run_once()["failed"], 0)
        self.assertEqual(collection.get(where={"userId": 1})["ids"], [])
        self.assertEqual(len(collection.get(where={"userId": 2})["ids"]), 2)
        self.client.delete(f"/api/v1/knowledge-maps/{first['id']}")
        consumer.run_once()
        self.assertEqual(collection.get(include=["metadatas"])["metadatas"][0]["mapId"], second["id"])

    def test_lost_ack_and_partial_index_write_retry_without_duplicates(self):
        self.create()
        consumer, client = self.consumer()
        transport = consumer._request
        def lose_ack(method, path, **kwargs):
            result = transport(method, path, **kwargs)
            if method == "POST": raise OSError("connection lost after DB committed acknowledgement")
            return result
        consumer._request = lose_ack
        self.assertEqual(consumer.run_once(), {"processed": 0, "failed": 1})
        self.assertEqual(self.pending(), [])
        consumer._request = transport
        self.assertEqual(consumer.run_once(), {"processed": 1, "failed": 0})
        self.assertEqual(self.indexed(client).count(), 1)
        other = self.create(identity="next")
        from chromadb.api.models.Collection import Collection
        upsert = Collection.upsert
        def interrupted(collection, **kwargs):
            upsert(collection, **kwargs)
            raise OSError("process interrupted after vector write")
        with patch.object(Collection, "upsert", interrupted):
            self.assertGreaterEqual(consumer.run_once()["failed"], 1)
        self.assertEqual(self.pending()[0]["map_id"], other["id"])
        self.assertEqual(consumer.run_once()["failed"], 0)
        self.assertEqual(self.indexed(client).count(), 2)
        self.assertEqual(self.pending(), [])

    def test_stale_list_and_concurrent_source_edit_never_ack_old_revision(self):
        original = self.create()
        listed = self.pending()[0]
        consumer, client = self.consumer()
        edited = {**original["map_json"], "content": "newest"}
        self.client.put(f"/api/v1/knowledge-maps/{original['id']}", json={"map_json": edited})
        consumer.reconcile(listed)  # Must reload after acquiring the map lock.
        self.assertIn("newest", self.indexed(client).get(include=["documents"])["documents"][0])
        transport = consumer._request
        def concurrent_edit(method, path, **kwargs):
            if method == "POST":
                edited["content"] = "concurrent latest"
                self.client.put(f"/api/v1/knowledge-maps/{original['id']}", json={"map_json": edited})
            return transport(method, path, **kwargs)
        consumer._request = concurrent_edit
        self.assertEqual(consumer.run_once()["failed"], 1)
        self.assertEqual(self.pending()[0]["tree"]["content"], "concurrent latest")
        consumer._request = transport
        consumer.run_once()
        self.assertEqual(self.pending(), [])
        self.assertIn("concurrent latest", self.indexed(client).get(include=["documents"])["documents"][0])

    def test_restart_audit_rebuilds_lost_index_and_rotates_past_invalid_source(self):
        original = self.create()
        consumer, client = self.consumer()
        consumer.run_once()
        collection = self.indexed(client)
        collection.delete(ids=collection.get()["ids"])
        self.assertEqual(self.pending(), [])  # SQL acknowledged; only auditing can find the loss.
        from run.services.knowledge_index import KnowledgeIndexConsumer
        restarted = KnowledgeIndexConsumer(consumer.chroma_path)
        restarted._request = consumer._request
        self.assertEqual(restarted.run_once(), {"processed": 1, "failed": 0})
        self.assertEqual(collection.count(), 1)
        self.client.put(f"/api/v1/knowledge-maps/{original['id']}", json={"map_json": {"id": "same-root"}})
        for index in range(3): self.create(identity=f"later-{index}")
        for _ in range(5): restarted.run_once(limit=1)
        self.assertEqual(collection.count(), 4)  # Unique previous source retained; later maps processed.
        pending = self.pending()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["map_id"], original["id"])

    def test_internal_exact_state_and_audit_endpoints_remain_protected(self):
        created = self.create()
        job = self.pending()[0]
        self.ack(job)
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.pending(audit=True), [job])
        path = f"/api/v1/knowledge-map-index/{created['id']}"
        self.assertEqual(self.client.get(path, params={"user_id": 1}).status_code, 401)
        self.assertEqual(self.client.get(path, params={"user_id": 2}, headers=self.headers).status_code, 404)
        self.assertEqual(self.client.get(path, params={"user_id": 1}, headers=self.headers).json(), job)

    def test_model_unavailable_retains_index_work_but_does_not_block_deletion(self):
        created = self.create()
        consumer, client = self.consumer()
        with patch("knowledge_tree.chroma_search.get_owned_embedding_function", side_effect=OSError("configured model unavailable")):
            self.assertEqual(consumer.run_once()["failed"], 1)
        self.assertEqual(len(self.pending()), 1)
        self.assertEqual(consumer.run_once()["failed"], 0)
        self.assertEqual(self.indexed(client).count(), 1)
        self.client.delete(f"/api/v1/knowledge-maps/{created['id']}")
        with patch("knowledge_tree.chroma_search.get_owned_embedding_function", side_effect=AssertionError("deletion must not need a model")):
            self.assertEqual(consumer.run_once()["failed"], 0)
        self.assertEqual(self.indexed(client).count(), 0)
        self.assertEqual(self.pending(), [])


if __name__ == "__main__": unittest.main()

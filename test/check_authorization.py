"""Real request/JWT/ORM isolation checks using temporary SQLite on D."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "Learning_DB-master"), str(ROOT)]


class AuthorizationCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tempfile.TemporaryDirectory(prefix="authorization-", dir=ROOT / "data/test")
        os.environ.update(DATABASE_URL="sqlite:///" + (Path(cls.files.name) / "auth.db").as_posix(),
            JWT_SECRET_KEY="isolated-authorization-test-key", LEARNING_DB_INTERNAL_TOKEN="isolated-auth-service")
        from fastapi.testclient import TestClient
        from main import app
        from database import engine, SessionLocal, UserInformation, SourceDocument, DailyBrief, EliteIdeaCard, EliteIdeaCase, KnowledgeMap
        cls.engine = engine
        cls.context = TestClient(app)
        cls.client = cls.context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=i, email=f"user{i}@test", name=f"user{i}") for i in (1, 2)])
            db.add_all([SourceDocument(id=i, user_id=owner, upload_date=date.today(), processed_status="Done") for i, owner in ((1, 1), (2, 2), (3, None))])
            db.add_all([DailyBrief(id=i, user_id=i) for i in (1, 2)])
            db.flush()
            db.add_all([EliteIdeaCard(id=i, daily_brief_id=i) for i in (1, 2)])
            db.flush()
            db.add_all([EliteIdeaCase(id=i, meta_id=i) for i in (1, 2)])
            db.add_all([KnowledgeMap(id=i, user_id=i, source_doc_id=i, map_json={"title": str(i)}) for i in (1, 2)])
            db.commit()
        cls.headers = {"Authorization": "Bearer " + cls.token()}

    @staticmethod
    def token(owner=1, key=None, expired=False):
        from jose import jwt
        return jwt.encode({"sub": f"user{owner}@test", "user_id": owner,
            "exp": datetime.utcnow() + timedelta(days=-1 if expired else 1)},
            key or os.environ["JWT_SECRET_KEY"], algorithm="HS256")

    @classmethod
    def tearDownClass(cls):
        cls.context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def test_missing_forged_expired_and_invalid_service_credentials(self):
        for headers in ({}, {"Authorization": "Bearer bad"},
            {"Authorization": "Bearer " + self.token(key="attacker")},
            {"Authorization": "Bearer " + self.token(expired=True)},
            {"X-Internal-Token": "wrong"}):
            self.assertEqual(self.client.get("/api/v1/source-documents", headers=headers).status_code, 401)

    def test_default_lists_and_indirect_ownership(self):
        for path in ("source-documents", "elite-idea-cards", "elite-idea-cases", "users"):
            result = self.client.get("/api/v1/" + path, headers=self.headers)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual([item["id"] for item in result.json()], [1])

    def test_foreign_and_unknown_owner_detail_update_delete(self):
        for path in ("source-documents/2", "source-documents/3", "elite-idea-cards/2", "elite-idea-cases/2"):
            for method in ("get", "put", "delete"):
                response = self.client.request(method, "/api/v1/" + path, headers=self.headers,
                    **({"json": {}} if method == "put" else {}))
                self.assertEqual(response.status_code, 404, response.text)

    def test_owner_spoofing_and_duplicate_query_parameters(self):
        for params in ({"user_id": 2}, [("user_id", "1"), ("user_id", "2")]):
            self.assertEqual(self.client.get("/api/v1/source-documents", params=params, headers=self.headers).status_code, 403)
        response = self.client.post("/api/v1/source-documents", headers=self.headers,
            json={"user_id": 2, "upload_date": "2026-10-03", "processed_status": "Done"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.put("/api/v1/source-documents/1", headers=self.headers, json={"user_id": None}).status_code, 403)

    def test_cross_account_foreign_keys(self):
        for path, body in (("elite-idea-cards", {"daily_brief_id": 2}),
            ("elite-idea-cases", {"meta_id": 2}), ("external-resources", {"card_id": 2}),
            ("scholar-notes", {"user_id": 1, "daily_brief_id": 2}),
            ("map-interaction-logs", {"user_id": 1, "source_doc_id": 2})):
            response = self.client.post("/api/v1/" + path, headers=self.headers, json=body)
            self.assertEqual(response.status_code, 403, response.text)
        response = self.client.put("/api/v1/elite-idea-cards/1", headers=self.headers, json={"daily_brief_id": 2})
        self.assertEqual(response.status_code, 403, response.text)

    def test_new_record_inherits_verified_owner_and_existing_orphans_stay_orphans(self):
        response = self.client.post("/api/v1/source-documents", headers=self.headers,
            json={"file_name": "new.pdf", "upload_date": "2026-10-03", "processed_status": "Done"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["user_id"], 1)
        from database import SessionLocal, SourceDocument
        with SessionLocal() as db:
            self.assertIsNone(db.get(SourceDocument, 3).user_id)
        self.client.delete(f"/api/v1/source-documents/{response.json()['id']}", headers=self.headers)

    def test_service_access_and_account_admin_boundary(self):
        response = self.client.get("/api/v1/source-documents", headers={"X-Internal-Token": "isolated-auth-service"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 3)
        self.assertEqual(self.client.post("/api/v1/users", headers=self.headers, json={"email": "x", "password": "123456"}).status_code, 403)

    def test_bulk_mutations_counts_and_relationship_loads(self):
        from database import SessionLocal, SourceDocument, EliteIdeaCard
        from ownership import scope_session
        with SessionLocal() as db:
            scope_session(db, 1)
            self.assertEqual(db.query(SourceDocument).count(), 1)
            self.assertEqual(db.query(SourceDocument).update({"file_name": "scoped"}), 1)
            card = db.query(EliteIdeaCard).first()
            self.assertEqual([item.id for item in card.elite_idea_cases], [1])
            self.assertEqual(db.query(SourceDocument).delete(), 1)
            db.rollback()

    def test_gateway_form_and_json_injection_and_resource_owner(self):
        from fastapi import FastAPI, Form, Request, Query
        from DB.auth import secure_routes
        from fastapi.testclient import TestClient
        app = FastAPI()
        @app.post("/form")
        def form(user_id: int = Form(...)):
            return {"owner": user_id}
        @app.post("/json")
        async def body(request: Request, user_id: int = Query(...)):
            return {"owner": user_id, "body": await request.json()}
        secure_routes(app, gateway=True)
        with TestClient(app) as client:
            self.assertEqual(client.post("/form", headers=self.headers, data={"x": "y"}).json()["owner"], 1)
            response = client.post("/json", headers=self.headers, json={"message": "question"})
            self.assertEqual(response.json()["body"]["userId"], 1)
            self.assertEqual(response.json()["owner"], 1)
            self.assertEqual(client.post("/json", headers=self.headers, json={"userId": 2}).status_code, 403)

    def test_actual_gateway_and_legacy_listener_cannot_bypass_auth(self):
        sys.path.insert(0, str(ROOT / "knowledge_tree"))
        from run.server import app as gateway
        from knowledge_tree.api_server import app as legacy
        from fastapi.testclient import TestClient
        # No lifespan: these checks must not replay the workspace's production inputs.
        with_credentials = {"sessionId": "classroom", "userId": 2, "treeId": "root", "nodeId": "node", "query": "why"}
        for app in (gateway, legacy):
            client = TestClient(app)
            self.assertEqual(client.post("/api/v1/qa/ask", json=with_credentials).status_code, 401)
            self.assertEqual(client.post("/api/v1/qa/ask", headers=self.headers, json=with_credentials).status_code, 403)
        client = TestClient(gateway)
        self.assertEqual(client.get("/elite_ideas/images/other.png").status_code, 401)
        from unittest.mock import AsyncMock, patch
        with patch("run.services.principal_validation.lookup_account", new=AsyncMock(return_value={"id": 1, "email": "user1@test"})):
            self.assertEqual(client.get("/elite_ideas/images/other.png", headers=self.headers).status_code, 404)
        self.assertEqual(client.post("/api/v1/documents/add", headers=self.headers, json={"documents": ["private"]}).status_code, 403)
        self.assertEqual(client.post("/knowledge_tree/ingest/tree", headers=self.headers, json={"tree": {}}).status_code, 403)

    def test_deleted_or_changed_account_subject_is_rejected(self):
        from jose import jwt
        forged_subject = jwt.encode({"sub": "previous-owner@test", "user_id": 1,
            "exp": datetime.utcnow() + timedelta(days=1)}, os.environ["JWT_SECRET_KEY"], algorithm="HS256")
        response = self.client.get("/api/v1/source-documents", headers={"Authorization": "Bearer " + forged_subject})
        self.assertEqual(response.status_code, 401)

    def test_service_credential_is_origin_scoped_and_get_cannot_follow_redirects(self):
        from unittest.mock import patch
        from run.services.learning_db import api_base_url, requests_session_for_url
        import requests
        with requests_session_for_url(api_base_url()) as service:
            self.assertTrue(service.headers.get("X-Internal-Token"))
            with patch.object(requests.Session, "request", return_value=object()) as transport:
                service.get(api_base_url() + "/users/1", allow_redirects=True)
                self.assertFalse(transport.call_args.kwargs["allow_redirects"])
        with requests_session_for_url("https://external.example.com") as external:
            self.assertNotIn("X-Internal-Token", external.headers)


if __name__ == "__main__":
    unittest.main()

"""Current SQL/API inputs, date boundaries, owned diagnostics, and unchanged mobile response."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "test"), str(ROOT / "Learning_DB-master"), str(ROOT)]
import check_sparky_brief_inputs as input_fixture
from run.services.sparky_search import LearningSources


class SourcesCheck(unittest.TestCase):
    setUpClass = input_fixture.ClassroomInputsCheck.__dict__["setUpClass"]
    tearDownClass = input_fixture.ClassroomInputsCheck.__dict__["tearDownClass"]
    seed = input_fixture.ClassroomInputsCheck.seed

    def setUp(self):
        input_fixture.ClassroomInputsCheck.setUp(self)
        self.enterContext(patch.dict(os.environ, {"SPARKY_PREWARM_SEARCH": "0"}))
        from database import SessionLocal, EliteIdeaSnapshot
        with SessionLocal() as db:
            db.query(EliteIdeaSnapshot).delete()
            db.commit()

    def elite(self, identity="idea", owner=1, created="2026-09-30T17:00:00"):
        from database import SessionLocal, EliteIdeaSnapshot
        from datetime import datetime
        with SessionLocal() as db:
            db.add(EliteIdeaSnapshot(id=identity, user_id=owner, created_at=datetime.fromisoformat(created),
                category="门控思想", title="选择性控制信息", description="可学习的门调节信息通过，帮助理解LSTM。",
                instances=[{"title": "案例", "description": "只有部分信息需要保留", "image_data_url": "UNNEEDED_IMAGE_BODY" * 1000}]))
            db.commit()

    def test_brief_is_latest_and_elite_day_matches_mobile_timezone_without_image_bodies(self):
        row = self.seed()
        self.elite()
        self.elite("foreign", 2)
        brief = self.client.get("/api/v1/sparky/sources", params={"user_id": 1, "kind": "brief", "target_date": "2026-10-01"}).json()
        self.assertEqual(brief["items"][0]["source_id"], f"daily-brief:{row['id']}")
        self.assertIn("latest reflection", brief["items"][0]["text"])
        elite = self.client.get("/api/v1/sparky/sources", params={"user_id": 1, "kind": "elite", "target_date": "2026-10-01"}).json()
        self.assertEqual([item["source_id"] for item in elite["items"]], ["elite:idea"])
        self.assertNotIn("UNNEEDED_IMAGE_BODY", json.dumps(elite))
        self.assertEqual(self.client.get("/api/v1/sparky/sources", params={"user_id": 1, "kind": "elite", "target_date": "2026-09-30"}).json()["items"], [])

    def test_complete_cursor_paging_and_source_delete_update_are_current(self):
        from database import SessionLocal, EliteIdeaSnapshot
        for index in range(5): self.elite(f"e{index}")
        provider = LearningSources(1, self.root, session_factory=lambda url: self.connection)
        self.assertEqual(len(provider.selected_extras("2026-10-01")), 5)
        a = self.client.get("/api/v1/sparky/sources", params={"user_id": 1, "kind": "elite", "limit": 2}).json()
        b = self.client.get("/api/v1/sparky/sources", params={"user_id": 1, "kind": "elite", "limit": 2, "after_id": a["next_cursor"]}).json()
        self.assertFalse(set(r["source_id"] for r in a["items"]) & set(r["source_id"] for r in b["items"]))
        old_revision = a["items"][0]["revision"]
        with SessionLocal() as db:
            db.query(EliteIdeaSnapshot).filter_by(id="e0").update({"description": "新思想解释"})
            db.query(EliteIdeaSnapshot).filter_by(id="e1").delete()
            db.commit()
        updated = LearningSources(1, self.root, session_factory=lambda url: self.connection).selected_extras("2026-10-01")
        self.assertEqual(len(updated), 4)
        self.assertNotEqual(next(r for r in updated if r["source_id"] == "elite:e0")["revision"], old_revision)

    def test_new_generation_ignores_legacy_date_cache_and_uses_updated_brief(self):
        from skill import sparklink_brief_generator as generator
        from run.services.sparky_agent import SparkyAgent
        from database import SessionLocal, KnowledgeCardSnapshot
        self.seed()
        self.elite()
        seen = []
        original = SparkyAgent._call
        def capture(agent, stage, prompt, payload, state):
            if stage == "worker": seen.append(payload)
            return original(agent, stage, prompt, payload, state)
        kwargs = dict(date_a="2026-09-07", date_b="2026-10-01", user_id=1,
            analysis_dir=str(self.root), daily_briefs_dir=str(self.root / "briefs"), use_mock=True, save_to_file=True)
        with patch.object(generator, "_owned_remote_screenshots", return_value=([{"extracted": {"summary": "Gated Attention"}}], ["photo:1"])), \
                patch.object(SparkyAgent, "_call", capture), patch("fitz.open", side_effect=AssertionError("No PDF rereading")):
            first = generator.process_sparklink_brief(**kwargs, agent_run_id="fresh-1")
            with SessionLocal() as db:
                db.query(KnowledgeCardSnapshot).filter_by(id="request_card").update({"raw_json": {"key_concepts": "updated LSTM gate explanation"}})
                db.commit()
            second = generator.process_sparklink_brief(**kwargs, agent_run_id="fresh-2")
        self.assertEqual(len(seen), 2)
        self.assertTrue(any("updated LSTM gate explanation" in row["text"] for row in seen[1]["classroom_sources"]))
        self.assertNotEqual(first["agent"]["actual_sources"][0]["revision"], second["agent"]["actual_sources"][0]["revision"])
        self.assertEqual(second["agent"]["model_calls"], 2)

    def test_gateway_response_history_and_owned_diagnostics_keep_old_schema(self):
        from fastapi import FastAPI
        from trusted_client import TestClient
        from run.api import briefs
        from run.services import sparky_history
        from skill import sparklink_brief_generator as generator
        from DB.auth import secure_routes
        self.seed()
        self.elite()
        app = FastAPI()
        app.include_router(briefs.router)
        secure_routes(app, gateway=True)
        request = {"date_a": "2026-09-07", "date_b": "2026-10-01", "user_id": 1,
            "client_request_id": "agent-case", "mock": True, "save_to_file": False}
        self.connection.post = lambda url, **kwargs: self.client.post("/api/v1" + url.split("/api/v1", 1)[1], **kwargs)
        with patch.object(briefs, "project_root", str(self.root)), \
                patch.object(sparky_history, "requests_session_for_url", return_value=self.connection), \
                patch.object(generator, "_owned_remote_screenshots", return_value=([{"extracted": {"summary": "Gated Attention"}}], ["photo:1"])), \
                TestClient(app) as client:
            result = client.post("/generate_sparklink_brief", json=request)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(set(result.json()), {"posterior_insight", "key_concepts", "id", "created_at"})
            detail = client.get("/sparky-link-agent/agent-case", params={"user_id": 1})
            self.assertEqual(detail.status_code, 200, detail.text)
            self.assertEqual(detail.json()["agent"]["engine"], "langgraph")
            self.assertEqual(detail.json()["agent"]["model_calls"], 2)
            self.assertEqual(client.get("/sparky-link-agent/agent-case", params={"user_id": 2}).status_code, 404)
            self.assertEqual(client.post("/generate_sparklink_brief", json=request).json(), result.json())
        from fastapi.testclient import TestClient as PublicClient
        from utils import create_access_token
        token = create_access_token({"sub": "input-1@test", "user_id": 1})
        with patch.object(briefs, "project_root", str(self.root)), PublicClient(app, headers={"Authorization": "Bearer " + token}) as client:
            self.assertEqual(client.get("/sparky-link-agent/agent-case", params={"user_id": 2}).status_code, 403)


if __name__ == "__main__": unittest.main()

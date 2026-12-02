"""Real SQL/cache/leases plus scripted graph and nightly delivery, without cloud inference."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import partial
import json
import asyncio
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "test"), str(ROOT / "Learning_DB-master"), str(ROOT)]
import check_sparky_brief_inputs as fixtures
import check_sparky_agent as graph_examples
from run.services.sparky_protocol import compact_screenshots, screenshot_signature, pipeline_revision, digest
from run.services.sparky_cache import SparkyCache
from run.services.sparky_agent import SparkyAgent, SparkyModelError
from run.services.sparky_search import LearningSources, HybridSearch
from run.services.sparky_discovery import NightlySparky, scheduled_slot


class DiscoveryCheck(unittest.TestCase):
    setUpClass = fixtures.ClassroomInputsCheck.__dict__["setUpClass"]
    tearDownClass = fixtures.ClassroomInputsCheck.__dict__["tearDownClass"]
    seed = fixtures.ClassroomInputsCheck.seed

    def setUp(self):
        fixtures.ClassroomInputsCheck.setUp(self)
        self.enterContext(patch.dict(os.environ, {"SPARKY_DISCOVERY_ENABLED": "0", "SPARKY_PREWARM_SEARCH": "0"}))
        from database import SessionLocal, SparkyDiscoveryCache, SparkyDiscoveryJob, PhotoSnapshot, EliteIdeaSnapshot
        with SessionLocal() as db:
            for model in (SparkyDiscoveryCache, SparkyDiscoveryJob, PhotoSnapshot, EliteIdeaSnapshot): db.query(model).delete()
            db.commit()
        self.connection.post = lambda url, **kwargs: self.client.post("/api/v1" + url.split("/api/v1", 1)[1], **kwargs)
        self.row = self.seed(linked=False)
        from database import DailyBrief
        with SessionLocal() as db:
            db.query(DailyBrief).filter_by(id=self.row["id"]).update({"key_concepts": "LSTM用遗忘门和输入门选择性调节记忆和信息流。"})
            db.commit()
        self.photo()
        self.images = self.inputs()
        self.revision = pipeline_revision()
        self.cache = self.cache_client()
        self.calls = []

    def cache_client(self, owner=1): return SparkyCache(owner, session_factory=lambda url: self.connection)

    def inputs(self, day="2026-10-02", owner=1):
        return self.client.get("/api/v1/sparky/discovery/inputs", params={"user_id": owner, "external_date": day}).json()["items"]

    def photo(self, identity="p1", day="2026-10-02", owner=1, content="Gated Attention用可学习的门调节信息通过量"):
        from database import SessionLocal, PhotoSnapshot
        with SessionLocal() as db:
            db.add(PhotoSnapshot(id=identity, user_id=owner, created_at=datetime.fromisoformat(day),
                file_name="synthetic.png", mime_type="image/png", sha256="0" * 64, byte_size=10,
                body=b"unused image", analysis_json=json.dumps({"data": {"summary": "Gated Attention", "ocr_text": content}})))
            db.commit()

    def provider(self): return LearningSources(1, self.root, session_factory=lambda url: self.connection)

    def model(self, stage, prompt, payload):
        self.calls.append(stage)
        if stage == "worker": return {"associations": [graph_examples.candidate(classroom=payload["classroom_sources"][0]["source_id"])]}
        if stage == "critic": return {"assessments": [graph_examples.judgment()]}
        if stage == "cache_route": return {"action": "reuse_cached", "cache_ids": [payload["cached_links"][0]["id"]], "reason": "所选日期无门控知识，复用已有自然关联"}
        return {"action": "search", "queries": ["LSTM 门控"], "source_ids": [], "focus": "门控 信息流", "reason": "查找门控的课堂解释"}

    def run_graph(self, folder="graph", day="2026-10-01", callback=None, rows=None, cache=None):
        provider = self.provider()
        if rows is None: rows = provider.all()
        return SparkyAgent(provider, self.root / folder, model_call=callback or self.model,
            cache=cache or self.cache_client(), search_factory=partial(HybridSearch, semantic=False)).run(
                date_a="2026-10-02", date_b=day, screenshots=self.images, sources=rows)

    def create_cache(self):
        result = self.run_graph(cache=self.cache_client())
        self.assertEqual(self.calls, ["worker", "critic"])
        published = self.cache.publish(result)
        self.assertEqual(len(published["cache_ids"]), 1)
        return result

    def test_same_ocr_same_classroom_returns_without_inference_or_corpus_fetch(self):
        original = self.create_cache()
        provider = self.provider()
        provider.all = lambda: self.fail("Cache hit must not enumerate history")
        began = time.perf_counter()
        result = SparkyAgent(provider, self.root / "cached", cache=self.cache_client(),
            model_call=lambda *args: self.fail("Exact cache hit must not infer")).run(
                date_a="2026-10-02", date_b="2026-10-01", screenshots=self.images, sources=[])
        self.assertEqual(result["model_calls"], 0)
        self.assertEqual(result["stop_reason"], "cache_hit")
        self.assertTrue(result["cache_ids"])
        self.assertEqual(result["posterior_insight"], original["posterior_insight"])
        print("CACHE_SQL_GRAPH_MS", round((time.perf_counter() - began) * 1000, 2))

    def test_unrelated_selected_date_uses_one_routing_call_and_actual_dates(self):
        self.create_cache()
        self.calls.clear()
        wrong = graph_examples.source("local-brief:optics", "2026-08-09", "双缝干涉条纹光程差")
        result = self.run_graph("routed", day="2026-08-09", rows=[wrong])
        self.assertEqual(self.calls, ["cache_route"])
        self.assertEqual(result["actual_dates"], ["2026-10-01"])
        self.assertIn("2026-10-01", result["key_concepts"])
        self.assertEqual(result["tool_calls"], 1)

    def test_router_can_preserve_selected_materials_and_reject_unknown_cache_ids(self):
        self.create_cache()
        self.calls.clear()
        def preserve(stage, prompt, payload):
            if stage == "cache_route": return {"action": "selected", "cache_ids": [], "reason": "所选日期也有自然关联"}
            return self.model(stage, prompt, payload)
        result = self.run_graph("preserved", day="2026-08-09", callback=preserve)
        self.assertEqual(result["model_calls"], 3)
        self.assertFalse(result["cache_ids"])
        with self.assertRaises(SparkyModelError):
            self.run_graph("bad-id", day="2026-08-09", callback=lambda *args:
                {"action": "reuse_cached", "cache_ids": ["nonexistent"], "reason": "bad"})

    def test_agent_search_prioritizes_cache_without_enumerating_raw_history(self):
        self.create_cache()
        self.calls.clear()
        provider = self.provider()
        provider.all = lambda: self.fail("Cached search should skip the raw corpus")
        wrong = graph_examples.source("local-brief:optics", "2026-08-09", "双缝干涉光程差")
        def model(stage, prompt, payload):
            self.calls.append(stage)
            if stage == "cache_route": return {"action": "selected", "cache_ids": [], "reason": "先看所选课内知识"}
            if stage == "worker": return {"associations": [graph_examples.candidate(classroom=wrong["source_id"])]}
            if stage == "critic": return {"assessments": [graph_examples.judgment(score=30)]}
            return {"action": "search", "queries": ["LSTM 门控"], "source_ids": [], "focus": "信息流", "reason": "扩展日期"}
        result = SparkyAgent(provider, self.root / "cache-search", cache=self.cache_client(), model_call=model).run(
            date_a="2026-10-02", date_b="2026-08-09", screenshots=self.images, sources=[wrong])
        self.assertEqual(self.calls, ["cache_route", "worker", "critic", "plan"])
        self.assertTrue(result["cache_ids"])
        self.assertEqual(result["actual_dates"], ["2026-10-01"])

    def test_concurrent_edit_after_routing_falls_back_instead_of_reusing_stale_result(self):
        self.create_cache()
        def model(stage, prompt, payload):
            if stage == "cache_route":
                from database import SessionLocal, DailyBrief
                with SessionLocal() as db:
                    db.query(DailyBrief).delete()
                    db.commit()
                return {"action": "reuse_cached", "cache_ids": [payload["cached_links"][0]["id"]], "reason": "取缓存"}
            return graph_examples.stop_plan()
        result = self.run_graph("changed-mid-route", day="2026-08-09", callback=model)
        self.assertFalse(result["cache_ids"])
        self.assertFalse(result["associations"])
        self.assertTrue(any(event.get("status") == "cache_changed" for event in result["trace"]))

    def test_cache_stale_on_brief_reflection_delete_ocr_change_and_pipeline_change(self):
        self.create_cache()
        from database import SessionLocal, DailyBrief, PhotoSnapshot
        images = compact_screenshots(self.images)
        self.assertTrue(self.cache_client().lookup(images=images, day="2026-10-02")["items"])
        changed_version = self.cache_client()
        changed_version.revision = "e" * 64
        self.assertFalse(changed_version.lookup(images=images, day="2026-10-02")["items"])
        with SessionLocal() as db:
            db.query(DailyBrief).filter_by(id=self.row["id"]).update({"key_concepts": "课程内容已变更"})
            db.commit()
        result = self.cache_client().lookup(images=images, day="2026-10-02")
        self.assertFalse(result["items"])
        self.assertEqual(result["stale_count"], 1)
        with SessionLocal() as db:
            db.query(DailyBrief).delete()
            db.query(PhotoSnapshot).delete()
            db.commit()
        self.assertFalse(self.cache_client().lookup(images=images, day="2026-10-02")["items"])

    def test_added_screenshot_prevents_direct_reuse_and_publication_of_old_set(self):
        original = self.create_cache()
        self.photo("new", content="另一条全新的课外思想")
        self.assertFalse(self.cache_client().lookup(images=compact_screenshots(self.images), day="2026-10-02")["items"])
        with self.assertRaises(Exception): self.cache.publish(original)

    def test_replacing_a_photo_with_identical_ocr_still_invalidates_identity(self):
        self.create_cache()
        from database import SessionLocal, PhotoSnapshot
        with SessionLocal() as db:
            db.query(PhotoSnapshot).delete()
            db.commit()
        self.photo("replacement")
        replaced = compact_screenshots(self.inputs())
        self.assertFalse(self.cache_client().lookup(images=replaced, day="2026-10-02")["items"])

    def test_linked_card_reflection_and_cache_expiration_invalidate_old_approval(self):
        from database import SessionLocal, DailyBrief, KnowledgeCardSnapshot, SparkyDiscoveryCache
        with SessionLocal() as db:
            db.query(DailyBrief).delete()
            db.commit()
        self.row = self.seed("linked-current", linked=True)
        self.create_cache()
        with SessionLocal() as db:
            db.query(KnowledgeCardSnapshot).filter_by(id="linked-current_card").update(
                {"raw_json": {"key_concepts": "updated reflection content"}})
            db.commit()
        self.assertFalse(self.cache_client().lookup(images=compact_screenshots(self.images), day="2026-10-02")["items"])
        self.calls.clear()
        updated = self.run_graph("reflected-new")
        self.cache.publish(updated)
        with SessionLocal() as db:
            db.query(SparkyDiscoveryCache).update({"expires_at": datetime.utcnow() - timedelta(seconds=1)})
            db.commit()
        self.assertFalse(self.cache_client().lookup(images=compact_screenshots(self.images), day="2026-10-02")["items"])

    def test_elite_case_text_changes_invalidate_cache_without_image_content_in_payload(self):
        from database import SessionLocal, EliteIdeaSnapshot
        with SessionLocal() as db:
            db.add(EliteIdeaSnapshot(id="gate", user_id=1, created_at=datetime(2026, 10, 1), title="门控",
                category="信息流", description="可学习的门控制信息流", instances=[
                    {"title": "门控案例", "description": "选择性放行信息", "image_data_url": "NEVER_TRANSFER_IMAGE" * 100}]))
            db.commit()
        provider = self.provider()
        elite = next(row for row in provider.all() if row["source_id"] == "elite:gate")
        expanded = provider.read_details(elite, "门控")
        produced = self.run_graph("elite-case", rows=[expanded])
        payload = self.cache.publication(produced)
        self.assertNotIn("NEVER_TRANSFER_IMAGE", json.dumps(payload))
        self.cache.publish(produced)
        self.assertTrue(self.cache_client().lookup(images=compact_screenshots(self.images), day="2026-10-02")["items"])
        with SessionLocal() as db:
            db.query(EliteIdeaSnapshot).filter_by(id="gate").update({"instances": [
                {"title": "门控案例", "description": "新的案例文本"}]})
            db.commit()
        self.assertFalse(self.cache_client().lookup(images=compact_screenshots(self.images), day="2026-10-02")["items"])

    def test_bad_scores_and_foreign_sources_are_not_cacheable(self):
        original = self.run_graph()
        payload = self.cache.publication(original)
        payload["entries"][0]["assessment"].update(naturalness=90, transfer_value=90, reasonableness=90)
        self.assertEqual(self.client.post("/api/v1/sparky/discovery/cache", json=payload).status_code, 422)
        payload["entries"][0]["assessment"].update(naturalness=95, transfer_value=95, reasonableness=95)
        payload["entries"][0]["sources"][0]["source_id"] = "daily-brief:999999"
        payload["entries"][0]["association"]["classroom_source_ids"] = ["daily-brief:999999"]
        self.assertEqual(self.client.post("/api/v1/sparky/discovery/cache", json=payload).status_code, 409)

    def test_nightly_enqueues_five_dates_per_owner_once_without_old_days(self):
        for index in range(1, 6): self.photo("day" + str(index), day=f"2026-10-0{index}")
        self.photo("old", day="2026-09-30")
        self.photo("foreign", day="2026-10-04", owner=2)
        body = {"scheduled_date": "2026-10-05", "pipeline_revision": self.revision, "limit": 1}
        a = self.client.post("/api/v1/sparky/discovery/enqueue", json=body).json()
        self.assertEqual(a["enqueued"], 5)
        self.assertTrue(a["has_more"])
        b = self.client.post("/api/v1/sparky/discovery/enqueue", json={**body, "after_user": a["next_user"]}).json()
        self.assertEqual(b["enqueued"], 1)
        self.assertEqual(self.client.post("/api/v1/sparky/discovery/enqueue", json=body).json()["enqueued"], 0)

    def enqueue_one(self):
        self.client.post("/api/v1/sparky/discovery/enqueue", json={"scheduled_date": "2026-10-02", "pipeline_revision": self.revision})

    def claim(self): return self.client.post("/api/v1/sparky/discovery/claim", json={"pipeline_revision": self.revision}).json()["job"]

    def test_concurrent_claim_and_expired_lease_fence_and_retry_limits(self):
        self.enqueue_one()
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = list(pool.map(lambda _: self.claim(), range(2)))
        self.assertEqual(sum(row is not None for row in jobs), 1)
        first = next(row for row in jobs if row)
        from database import SessionLocal, SparkyDiscoveryJob
        with SessionLocal() as db:
            db.query(SparkyDiscoveryJob).filter_by(id=first["id"]).update({"lease_until": datetime.utcnow() - timedelta(seconds=1)})
            db.commit()
        second = self.claim()
        self.assertNotEqual(first["lease_token"], second["lease_token"])
        old = self.client.post(f"/api/v1/sparky/discovery/jobs/{first['id']}/finish", json={
            "lease_token": first["lease_token"], "input_signature": "1" * 64, "result": {}})
        self.assertEqual(old.status_code, 409)
        self.assertEqual(self.client.post(f"/api/v1/sparky/discovery/jobs/{second['id']}/renew", json={"lease_token": second["lease_token"]}).status_code, 200)
        for attempt in (2, 3):
            job = second if attempt == 2 else self.claim()
            result = self.client.post(f"/api/v1/sparky/discovery/jobs/{job['id']}/finish", json={
                "lease_token": job["lease_token"], "input_signature": "1" * 64, "result": {"error": "temporary"}, "retry": True})
            self.assertEqual(result.status_code, 200, result.text)
            with SessionLocal() as db:
                db.query(SparkyDiscoveryJob).filter_by(id=job["id"]).update({"next_attempt_at": datetime.utcnow() - timedelta(seconds=1)})
                db.commit()
        self.assertIsNone(self.claim())
        self.assertEqual(result.json()["status"], "failed")

    def test_nightly_unanchored_discovery_then_next_night_skips_unchanged_inputs(self):
        service = NightlySparky(self.root, client=self.cache_client(),
            provider_factory=lambda owner, root: LearningSources(owner, root, session_factory=lambda url: self.connection),
            agent_factory=lambda provider, runtime, **kwargs: SparkyAgent(provider, runtime,
                model_call=self.model, search_factory=partial(HybridSearch, semantic=False)))
        self.assertEqual(service.enqueue("2026-10-02"), 1)
        self.assertTrue(service.process_one())
        self.assertEqual(self.calls, ["plan", "worker", "critic"])
        self.assertEqual(service.status["failed"], 0)
        found = self.cache_client().lookup(images=compact_screenshots(self.images), day="2026-10-02")
        self.assertTrue(found["items"])
        self.calls.clear()
        self.assertEqual(service.enqueue("2026-10-03"), 1)
        self.assertTrue(service.process_one())
        self.assertEqual(self.calls, [])
        from database import SessionLocal, SparkyDiscoveryJob
        with SessionLocal() as db:
            jobs = db.query(SparkyDiscoveryJob).order_by(SparkyDiscoveryJob.scheduled_date).all()
            self.assertEqual([row.status for row in jobs], ["completed", "completed"])
            self.assertEqual(jobs[-1].result["status"], "unchanged")
        from database import DailyBrief
        with SessionLocal() as db:
            db.query(DailyBrief).filter_by(id=self.row["id"]).update({"key_concepts": "更新：LSTM的输出门用可学习的门控调节信息和记忆读取"})
            db.commit()
        service.enqueue("2026-10-04")
        service.process_one()
        self.assertEqual(self.calls, ["plan", "worker", "critic"])

    def test_nightly_failure_is_durable_retry_and_mock_cannot_claim_real_jobs(self):
        self.enqueue_one()
        mock = NightlySparky(self.root, client=self.cache_client(), mock=True)
        self.assertFalse(mock.process_one())
        service = NightlySparky(self.root, client=self.cache_client(), provider_factory=lambda *args:
            (_ for _ in ()).throw(OSError("offline")))
        self.assertTrue(service.process_one())
        from database import SessionLocal, SparkyDiscoveryJob
        with SessionLocal() as db:
            row = db.query(SparkyDiscoveryJob).one()
            self.assertEqual(row.status, "retry")
            self.assertIsNone(row.lease_token)

    def test_no_classroom_library_has_no_inference_and_completes_empty_receipt(self):
        from database import SessionLocal, DailyBrief, SparkyDiscoveryJob
        with SessionLocal() as db:
            db.query(DailyBrief).delete()
            db.commit()
        service = NightlySparky(self.root, client=self.cache_client(),
            provider_factory=lambda owner, root: LearningSources(owner, root, session_factory=lambda url: self.connection),
            agent_factory=lambda *args, **kwargs: self.fail("No classroom material should not create a model run"))
        service.enqueue("2026-10-02")
        service.process_one()
        with SessionLocal() as db:
            job = db.query(SparkyDiscoveryJob).one()
            self.assertEqual(job.status, "completed")
            self.assertEqual(job.result["status"], "empty_inputs")

    def test_gateway_cache_hit_preserves_existing_response_and_diagnostics(self):
        self.create_cache()
        from fastapi import FastAPI
        from trusted_client import TestClient
        from DB.auth import secure_routes
        from run.api import briefs
        from run.services import sparky_history
        app = FastAPI()
        app.include_router(briefs.router)
        secure_routes(app, gateway=True)
        with patch.object(briefs, "project_root", str(self.root)), \
                patch.object(sparky_history, "requests_session_for_url", return_value=self.connection), \
                patch("skill.text_models.create_text_client", side_effect=AssertionError("Cached gateway should not infer")), \
                TestClient(app) as client:
            result = client.post("/generate_sparklink_brief", json={"user_id": 1, "client_request_id": "cached-gateway",
                "date_a": "2026-10-02", "date_b": "2026-10-01", "mock": False, "save_to_file": False})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(set(result.json()), {"posterior_insight", "key_concepts", "id", "created_at"})
            detail = client.get("/sparky-link-agent/cached-gateway", params={"user_id": 1}).json()["agent"]
            self.assertEqual(detail["model_calls"], 0)
            self.assertTrue(detail["cache_ids"])

    def test_failed_online_cache_publication_replays_without_regeneration(self):
        produced = self.run_graph()
        produced["cache_publication"] = "pending"
        from run.services import sparky_history
        folder = self.root / "data/sparky_history"
        folder.mkdir(parents=True)
        path = folder / "user1_pending-cache.json"
        payload = {"id": "pending-cache", "user_id": 1, "date_a": "2026-10-02", "date_b": "2026-10-01",
            "created_at": "2026-10-03T00:00:00Z", "insight": produced["posterior_insight"], "concepts": produced["key_concepts"]}
        path.write_text(json.dumps({"payload": payload, "agent": produced}), encoding="utf-8")
        with patch.object(sparky_history, "requests_session_for_url", return_value=self.connection):
            self.assertTrue(sparky_history.persist_link_archive(path))
        self.assertEqual(json.loads(path.with_suffix(".cache_receipt").read_text())["status"], "stored")
        self.assertTrue(self.cache_client().lookup(images=compact_screenshots(self.images), day="2026-10-02")["items"])

    def test_service_routes_reject_user_credentials_and_cache_does_not_cross_owners(self):
        self.create_cache()
        foreign = self.cache_client(2).lookup(images=compact_screenshots(self.images), day="2026-10-02")
        self.assertFalse(foreign["items"])
        from main import app
        from fastapi.testclient import TestClient
        from utils import create_access_token
        token = create_access_token({"sub": "input-1@test", "user_id": 1})
        with TestClient(app, headers={"Authorization": "Bearer " + token}) as user:
            self.assertEqual(user.post("/api/v1/sparky/discovery/claim", json={}).status_code, 403)
            self.assertEqual(user.get("/api/v1/sparky/discovery/inputs", params={"user_id": 1, "external_date": "2026-10-02"}).status_code, 403)

    def test_night_clock_and_restart_catchup_use_last_due_slot(self):
        self.assertEqual(scheduled_slot(datetime(2026, 10, 5, 22, 59)), "2026-10-04")
        self.assertEqual(scheduled_slot(datetime(2026, 10, 5, 23, 0)), "2026-10-05")
        self.assertEqual(scheduled_slot(datetime(2026, 10, 6, 0, 10)), "2026-10-05")

    def test_backend_startup_registers_and_shutdown_cancels_scheduler(self):
        from fastapi import FastAPI
        from trusted_client import TestClient
        from run.api import briefs
        tracked = []
        async def fake_loop(service):
            tracked.append("start")
            try: await asyncio.sleep(3600)
            except asyncio.CancelledError:
                tracked.append("stop")
                raise
        app = FastAPI()
        app.include_router(briefs.router)
        with patch.dict(os.environ, {"SPARKY_DISCOVERY_ENABLED": "1"}), \
                patch("run.services.sparky_discovery.discovery_loop", fake_loop), TestClient(app) as client:
            health = client.get("/sparky-discovery/health").json()
            self.assertTrue(health["enabled"])
            self.assertEqual(health["lookback_days"], 5)
        self.assertEqual(tracked, ["start", "stop"])

    @unittest.skipUnless(os.getenv("SPARKY_LIVE_EVAL") == "1", "explicit live synthetic evaluation only")
    def test_live_unanchored_creation_exact_hit_and_cached_route(self):
        provider = self.provider()
        began = time.perf_counter()
        produced = SparkyAgent(provider, self.root / "live-night", search_factory=partial(HybridSearch, semantic=False)).run(
            date_a="2026-10-02", date_b="", screenshots=self.images, sources=[])
        cold_ms = round((time.perf_counter() - began) * 1000, 2)
        self.assertEqual(produced["discovery_status"], "found")
        self.cache.publish(produced)
        measured = []
        for index in range(10):
            began = time.perf_counter()
            exact = SparkyAgent(self.provider(), self.root / f"hit{index}", cache=self.cache_client(),
                model_call=lambda *args: self.fail("Cached exact hit should not infer")).run(
                    date_a="2026-10-02", date_b="2026-10-01", screenshots=self.images, sources=[])
            measured.append(round((time.perf_counter() - began) * 1000, 2))
            self.assertEqual(exact["model_calls"], 0)
        wrong = graph_examples.source("local-brief:optics", "2026-08-09", "双缝干涉的光程差和条纹间距，学习波的叠加")
        began = time.perf_counter()
        routed = SparkyAgent(self.provider(), self.root / "live-route", cache=self.cache_client()).run(
            date_a="2026-10-02", date_b="2026-08-09", screenshots=self.images, sources=[wrong])
        routed_ms = round((time.perf_counter() - began) * 1000, 2)
        report = {"scope": "synthetic OCR and real isolated SQLite/TestClient HTTP; live text model; not production latency",
            "cold_unanchored_ms": cold_ms, "cold_result": produced, "exact_cache_ms": measured,
            "exact_model_calls": 0, "routed_ms": routed_ms, "routed_result": routed}
        path = ROOT / "outputs/sparky-agent-validation/cache-live.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({"cold_ms": cold_ms, "exact_cache_ms": measured, "routed_ms": routed_ms,
            "routed_calls": routed["model_calls"]}, ensure_ascii=False))
        self.assertTrue(routed["cache_ids"])
        self.assertEqual(routed["model_calls"], 1)


if __name__ == "__main__": unittest.main()

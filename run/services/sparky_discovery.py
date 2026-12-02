"""Nightly five-day discovery; SQL admission/leases, no browser or client required."""
import asyncio
from datetime import datetime, timedelta
import os
from pathlib import Path
import threading
import time
from zoneinfo import ZoneInfo

from run.services.sparky_cache import SparkyCache
from run.services.sparky_protocol import compact_screenshots, screenshot_signature, pipeline_revision, digest
from run.services.sparky_search import LearningSources


def scheduled_slot(now, hour=23):
    """A restart before today's slot catches up the most recent due night."""
    if not 0 <= hour <= 23: raise ValueError("SPARKY_DISCOVERY_HOUR must be 0..23")
    return (now if now.hour >= hour else now - timedelta(days=1)).date().isoformat()


class NightlySparky:
    def __init__(self, root, *, client=None, provider_factory=None, agent_factory=None, mock=False):
        self.root, self.mock = Path(root), mock
        self.client = client or SparkyCache(1)
        self.provider_factory = provider_factory or LearningSources
        if agent_factory is None:
            from run.services.sparky_agent import SparkyAgent
            agent_factory = SparkyAgent
        self.agent_factory = agent_factory
        self.revision = pipeline_revision() if not mock else digest([pipeline_revision(), "mock"])
        self.last_slot = None
        self.status = {"state": "idle", "last_error": None, "completed": 0, "failed": 0}

    def enqueue(self, slot):
        after, total = 0, 0
        while True:
            page = self.client.request("POST", "/sparky/discovery/enqueue", body={
                "scheduled_date": slot, "pipeline_revision": self.revision, "after_user": after})
            total += page["enqueued"]
            if not page["has_more"]: break
            if page["next_user"] <= after: raise ValueError("Discovery owner cursor did not advance")
            after = page["next_user"]
        self.last_slot = slot
        self.status.update(last_scheduled_date=slot, last_enqueued=total)
        return total

    def process_one(self):
        claimed = self.client.request("POST", "/sparky/discovery/claim", body={"pipeline_revision": self.revision})["job"]
        if not claimed: return False
        self.status.update(state="running", current_job=claimed["id"])
        stop = threading.Event()
        lease = {"lost": False}
        def heartbeat():
            while not stop.wait(45):
                try:
                    self.client.request("POST", f"/sparky/discovery/jobs/{claimed['id']}/renew",
                        body={"lease_token": claimed["lease_token"]})
                except Exception:
                    lease["lost"] = True
                    return
        pulse = threading.Thread(target=heartbeat, name="sparky-night-lease", daemon=True)
        pulse.start()
        signature = digest([claimed["id"], "unread"])
        body = {"lease_token": claimed["lease_token"], "input_signature": signature, "result": {}}
        try:
            if claimed["pipeline_revision"] != self.revision:
                body["result"] = {"status": "superseded", "reason": "pipeline_changed"}
            else:
                from run.services.sparky_agent import Budgets
                deadline = time.monotonic() + Budgets.from_env().seconds
                owner, day = claimed["user_id"], claimed["external_date"]
                loaded = self.client.request("GET", "/sparky/discovery/inputs",
                    params={"user_id": owner, "external_date": day})
                if loaded.get("user_id") != owner or loaded.get("external_date") != day:
                    raise ValueError("Nightly OCR account/date differs")
                images = loaded["items"]
                compact = compact_screenshots(images)
                fingerprint, _ = screenshot_signature(compact)
                provider = self.provider_factory(owner, self.root)
                provider.deadline = deadline
                corpus = provider.all()
                signature = digest([fingerprint, sorted((s["source_id"], s["revision"]) for s in corpus), self.revision])
                body["input_signature"] = signature
                cache = SparkyCache(owner, session_factory=self.client.session_factory)
                cache.revision = self.revision
                previous = self.client.request("GET", "/sparky/discovery/jobs/previous", params={
                    "user_id": owner, "external_date": day, "pipeline_revision": self.revision,
                    "before": claimed["scheduled_date"]})["job"]
                unchanged = previous and previous["input_signature"] == signature
                approved = cache.lookup(images=compact, day=day)["items"] if unchanged and not self.mock else []
                if unchanged and approved:
                    body["result"] = {"status": "unchanged", "cache_ids": [s["cache_id"] for s in approved]}
                elif not images or not corpus:
                    body["result"] = {"status": "empty_inputs", "model_calls": 0}
                else:
                    # No classroom anchor. Planner searches mechanisms across all owned current materials.
                    runtime = self.root / "data/sparky_agents/nightly" / (claimed["id"] + "_" + signature[:16])
                    agent = self.agent_factory(provider, runtime, mock=self.mock, deadline=deadline)
                    result = agent.run(date_a=day, date_b="", screenshots=images, sources=[])
                    body["result"] = {"status": result["discovery_status"], "model_calls": result["model_calls"],
                        "tool_calls": result["tool_calls"], "actual_dates": result["actual_dates"]}
                    body["retry"] = result["discovery_status"] == "undetermined"
                    body["cache"] = cache.publication(result)
            if lease["lost"]: raise RuntimeError("Discovery heartbeat lost")
            try:
                acknowledged = self.client.request("POST", f"/sparky/discovery/jobs/{claimed['id']}/finish", body=body)
            except Exception:
                # No stale cache is published. A changed source can be regenerated on a fresh attempt.
                if body.get("cache"):
                    body.update(cache=None, retry=True, result={"status": "retry", "error": "publication_not_confirmed"})
                    acknowledged = self.client.request("POST", f"/sparky/discovery/jobs/{claimed['id']}/finish", body=body)
                else: raise
            if acknowledged["status"] == "completed": self.status["completed"] += 1
            else: self.status["failed"] += 1
        except Exception as error:
            self.status.update(last_error=type(error).__name__)
            self.status["failed"] += 1
            if not lease["lost"]:
                try:
                    self.client.request("POST", f"/sparky/discovery/jobs/{claimed['id']}/finish", body={
                        "lease_token": claimed["lease_token"], "input_signature": signature,
                        "result": {"status": "retry", "error": type(error).__name__}, "retry": True})
                except Exception: pass  # Lease expiry makes an unacknowledged attempt recoverable.
        finally:
            stop.set()
            pulse.join(timeout=5)
            self.status.update(state="idle", current_job=None)
        return True


async def discovery_loop(service):
    while True:
        try:
            now = datetime.now(ZoneInfo(os.getenv("SPARKY_CALENDAR_TIMEZONE", "Asia/Shanghai")))
            slot = scheduled_slot(now, int(os.getenv("SPARKY_DISCOVERY_HOUR", "23")))
            if service.last_slot != slot: await asyncio.to_thread(service.enqueue, slot)
            running = asyncio.create_task(asyncio.to_thread(service.process_one))
            try: worked = await asyncio.shield(running)
            except asyncio.CancelledError:
                await running  # Finish/acknowledge the bounded job before a graceful shutdown.
                raise
            if worked: continue
            service.status["last_error"] = None
        except asyncio.CancelledError: raise
        except Exception as error: service.status.update(last_error=type(error).__name__)
        await asyncio.sleep(30)

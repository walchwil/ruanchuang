"""Validated association cache and SQL-fenced nightly work; writes require service credentials."""
from datetime import date, datetime, time, timedelta, timezone
import json
import os
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field
from sqlalchemy import and_, or_, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, defer

from database import (get_db, PhotoSnapshot, EliteIdeaSnapshot, SparkyDiscoveryCache, SparkyDiscoveryJob)
from sparky_sources_api import list_sparky_sources
from run.services.sparky_protocol import (StrictModel, Association, Assessment, compact_screenshots,
    screenshot_signature, digest, CacheEntry)

router = APIRouter()


def utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def current_sources(db, owner, identities):
    result = {}
    for prefix, kind in (("daily-brief:", "brief"), ("elite:", "elite"), ("recap:", "recap")):
        ids = [key[len(prefix):] for key in identities if key.startswith(prefix)]
        for offset in range(0, len(ids), 100):
            rows = list_sparky_sources(user_id=owner, kind=kind, source_ids=",".join(ids[offset:offset + 100]),
                limit=100, timezone_name=os.getenv("SPARKY_CALENDAR_TIMEZONE", "Asia/Shanghai"), db=db)["items"]
            result.update({row["source_id"]: row for row in rows})
    return result


def photos_for_day(db, owner, day):
    start = datetime.combine(day, time.min)
    rows = db.query(PhotoSnapshot).options(defer(PhotoSnapshot.body)).filter(
        PhotoSnapshot.user_id == owner, PhotoSnapshot.created_at >= start,
        PhotoSnapshot.created_at < start + timedelta(days=1), PhotoSnapshot.analysis_json.isnot(None)).order_by(
            PhotoSnapshot.created_at.desc(), PhotoSnapshot.id.desc()).limit(1001).all()
    if len(rows) > 1000: raise HTTPException(413, "Too many screenshot inputs for one discovery day")
    return [{"meta": {"photo_id": f"user{owner}_{row.id}", "source_file": row.file_name},
        "extracted": (lambda value: value.get("data", value))(json.loads(row.analysis_json))} for row in rows]


class CacheWrite(StrictModel):
    user_id: int = Field(gt=0)
    external_date: date
    screenshot_fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    pipeline_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    entries: list[CacheEntry] = Field(max_length=3)


def fresh_entry(entry, sources, db, owner):
    ids = set(entry.association.classroom_source_ids)
    if ids != {s.get("source_id") for s in entry.sources}: return False
    for old in entry.sources:
        row = sources.get(old["source_id"])
        if row is None or row["revision"] != old.get("revision") or row["target_date"] != old.get("target_date"):
            return False
        if old.get("detail_revision"):
            elite = db.query(EliteIdeaSnapshot).filter_by(id=old["source_id"].removeprefix("elite:"), user_id=owner).first()
            if elite is None: return False
            cases = [{"title": str(c.get("title") or ""), "description": str(c.get("description") or "")}
                for c in elite.instances or [] if isinstance(c, dict)]
            if digest(cases) != old["detail_revision"]: return False
    return True


def store_entries(payload, db):
    now = utc_now()
    # Current OCR is checked in SQL at publication, preventing stale late-night writes.
    images = compact_screenshots(photos_for_day(db, payload.user_id, payload.external_date))
    fingerprint, current_anchors = screenshot_signature(images)
    if not images or fingerprint != payload.screenshot_fingerprint:
        raise HTTPException(409, "Screenshot inputs changed before cache publication")
    sources = current_sources(db, payload.user_id,
        {key for entry in payload.entries for key in entry.association.classroom_source_ids})
    ids = []
    for entry in payload.entries:
        if not entry.assessment.passed or entry.assessment.candidate_id != entry.association.candidate_id:
            raise HTTPException(422, "Cache only accepts independently approved associations")
        if (digest(sorted(entry.anchors.values())) != fingerprint or
            not set(entry.association.screenshot_ids) <= set(entry.anchors)):
            raise HTTPException(422, "Cached screenshot anchors differ")
        if not fresh_entry(entry, sources, db, payload.user_id):
            raise HTTPException(409, "Classroom inputs changed before cache publication")
        identity = digest([payload.user_id, str(payload.external_date), fingerprint, payload.pipeline_revision,
            entry.association.shared_idea, entry.association.mapping, entry.sources])
        values = {"user_id": payload.user_id, "external_date": payload.external_date,
            "screenshot_fingerprint": fingerprint, "pipeline_revision": payload.pipeline_revision,
            "association": entry.association.model_dump(), "assessment": entry.assessment.model_dump(),
            "anchors": entry.anchors, "sources": entry.sources, "created_at": now,
            "expires_at": now + timedelta(days=30)}
        old = db.get(SparkyDiscoveryCache, identity)
        if old is None: db.add(SparkyDiscoveryCache(id=identity, **values))
        else:
            for key, value in values.items(): setattr(old, key, value)
        ids.append(identity)
    return ids


@router.post("/sparky/discovery/cache")
def write_cache(payload: CacheWrite, db: Session = Depends(get_db)):
    ids = store_entries(payload, db)
    try: db.commit()
    except IntegrityError:
        db.rollback()
        ids = store_entries(payload, db)
        db.commit()
    return {"user_id": payload.user_id, "cache_ids": ids}


@router.get("/sparky/discovery/cache")
def lookup_cache(user_id: int, external_date: date, screenshot_fingerprint: str, pipeline_revision: str,
    classroom_date: date | None = None, db: Session = Depends(get_db)):
    if screenshot_signature(compact_screenshots(photos_for_day(db, user_id, external_date)))[0] != screenshot_fingerprint:
        return {"user_id": user_id, "items": [], "stale_count": 0, "inputs_changed": True}
    rows = db.query(SparkyDiscoveryCache).filter_by(user_id=user_id, external_date=external_date,
        screenshot_fingerprint=screenshot_fingerprint, pipeline_revision=pipeline_revision).filter(
            SparkyDiscoveryCache.expires_at > utc_now()).order_by(SparkyDiscoveryCache.created_at.desc()).limit(30).all()
    sources = current_sources(db, user_id, {s["source_id"] for row in rows for s in row.sources})
    items, stale = [], 0
    for row in rows:
        entry = CacheEntry(association=row.association, assessment=row.assessment, sources=row.sources, anchors=row.anchors)
        if not entry.assessment.passed or not fresh_entry(entry, sources, db, user_id):
            stale += 1
            continue
        # Preserve a manual anchor on the initial fast path. Expansion may use any valid classroom day.
        if classroom_date and {s["target_date"] for s in entry.sources} != {classroom_date.isoformat()}: continue
        items.append({"id": row.id, **entry.model_dump(), "weighted_score": entry.assessment.total})
    return {"user_id": user_id, "items": items, "stale_count": stale}


@router.get("/sparky/discovery/inputs")
def discovery_inputs(user_id: int, external_date: date, db: Session = Depends(get_db)):
    return {"user_id": user_id, "external_date": external_date, "items": photos_for_day(db, user_id, external_date)}


class Enqueue(StrictModel):
    scheduled_date: date
    pipeline_revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    after_user: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=100)


@router.post("/sparky/discovery/enqueue")
def enqueue(payload: Enqueue, db: Session = Depends(get_db)):
    start = datetime.combine(payload.scheduled_date - timedelta(days=4), time.min)
    end = datetime.combine(payload.scheduled_date + timedelta(days=1), time.min)
    owners = [row[0] for row in db.query(PhotoSnapshot.user_id).filter(PhotoSnapshot.created_at >= start,
        PhotoSnapshot.created_at < end, PhotoSnapshot.analysis_json.isnot(None),
        PhotoSnapshot.user_id > payload.after_user).distinct().order_by(PhotoSnapshot.user_id).limit(payload.limit).all()]
    now, added = utc_now(), 0
    for owner in owners:
        days = db.query(func.date(PhotoSnapshot.created_at)).filter(PhotoSnapshot.user_id == owner,
            PhotoSnapshot.created_at >= start, PhotoSnapshot.created_at < end,
            PhotoSnapshot.analysis_json.isnot(None)).distinct().all()
        for value, in days:
            day = date.fromisoformat(str(value))
            identity = digest([owner, day.isoformat(), payload.scheduled_date.isoformat(), payload.pipeline_revision])
            if db.get(SparkyDiscoveryJob, identity) is not None: continue
            # Savepoint lets concurrent schedulers converge without losing other queued dates.
            try:
                with db.begin_nested():
                    db.add(SparkyDiscoveryJob(id=identity, user_id=owner, external_date=day,
                        scheduled_date=payload.scheduled_date, pipeline_revision=payload.pipeline_revision,
                        status="pending", attempts=0, next_attempt_at=now, updated_at=now))
                    db.flush()
                    added += 1
            except IntegrityError: pass
    db.commit()
    return {"enqueued": added, "next_user": owners[-1] if owners else payload.after_user,
        "has_more": len(owners) == payload.limit}


class Claim(StrictModel):
    lease_seconds: int = Field(default=180, ge=30, le=600)
    pipeline_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


def job_reply(row):
    return {key: getattr(row, key) for key in ("id", "user_id", "external_date", "scheduled_date",
        "pipeline_revision", "status", "attempts", "lease_token", "input_signature", "result")}


@router.post("/sparky/discovery/claim")
def claim(payload: Claim, db: Session = Depends(get_db)):
    now = utc_now()
    # Fence exhausted crashed leases, rather than leaving immortal 'running' jobs.
    db.query(SparkyDiscoveryJob).filter(SparkyDiscoveryJob.status == "running",
        SparkyDiscoveryJob.lease_until < now, SparkyDiscoveryJob.attempts >= 3).update(
            {"status": "failed", "updated_at": now}, synchronize_session=False)
    eligible = and_(SparkyDiscoveryJob.attempts < 3, SparkyDiscoveryJob.next_attempt_at <= now,
        or_(SparkyDiscoveryJob.status.in_(["pending", "retry"]),
            and_(SparkyDiscoveryJob.status == "running", SparkyDiscoveryJob.lease_until < now)))
    if payload.pipeline_revision is not None:
        eligible = and_(eligible, SparkyDiscoveryJob.pipeline_revision == payload.pipeline_revision)
    ids = [value for value, in db.query(SparkyDiscoveryJob.id).filter(eligible).order_by(
        SparkyDiscoveryJob.scheduled_date, SparkyDiscoveryJob.external_date.desc()).limit(20).all()]
    for identity in ids:
        token = uuid.uuid4().hex
        changed = db.query(SparkyDiscoveryJob).filter(SparkyDiscoveryJob.id == identity, eligible).update(
            {"status": "running", "lease_token": token, "lease_until": now + timedelta(seconds=payload.lease_seconds),
             "attempts": SparkyDiscoveryJob.attempts + 1, "updated_at": now}, synchronize_session=False)
        if not changed: continue
        db.commit()
        return {"job": job_reply(db.get(SparkyDiscoveryJob, identity))}
    db.commit()
    return {"job": None}


class Finish(StrictModel):
    lease_token: str = Field(min_length=1, max_length=64)
    input_signature: str = Field(pattern=r"^[a-f0-9]{64}$")
    result: dict
    cache: CacheWrite | None = None
    retry: bool = False


class Renew(StrictModel):
    lease_token: str = Field(min_length=1, max_length=64)


@router.post("/sparky/discovery/jobs/{job_id}/renew")
def renew_job(job_id: str, payload: Renew, db: Session = Depends(get_db)):
    now = utc_now()
    changed = db.query(SparkyDiscoveryJob).filter_by(id=job_id, status="running", lease_token=payload.lease_token).filter(
        SparkyDiscoveryJob.lease_until > now).update({"lease_until": now + timedelta(seconds=180), "updated_at": now}, synchronize_session=False)
    db.commit()
    if not changed: raise HTTPException(409, "Discovery job lease lost")
    return {"renewed": True}


@router.post("/sparky/discovery/jobs/{job_id}/finish")
def finish_job(job_id: str, payload: Finish, db: Session = Depends(get_db)):
    now = utc_now()
    # Conditional UPDATE is also a write fence on SQLite, where FOR UPDATE is ignored.
    changed = db.query(SparkyDiscoveryJob).filter_by(id=job_id, status="running", lease_token=payload.lease_token).filter(
        SparkyDiscoveryJob.lease_until > now).update({"status": "publishing"}, synchronize_session=False)
    if not changed: raise HTTPException(409, "Discovery job lease lost")
    row = db.get(SparkyDiscoveryJob, job_id)
    if payload.cache and (payload.cache.user_id != row.user_id or payload.cache.external_date != row.external_date
        or payload.cache.pipeline_revision != row.pipeline_revision): raise HTTPException(422, "Job cache scope differs")
    cache_ids = store_entries(payload.cache, db) if payload.cache and payload.cache.entries else []
    row.input_signature = payload.input_signature
    row.result = {**payload.result, "cache_ids": cache_ids}
    row.status = "retry" if payload.retry and row.attempts < 3 else "failed" if payload.retry else "completed"
    row.next_attempt_at = now + timedelta(seconds=min(300, 30 * 2 ** row.attempts))
    row.lease_token, row.lease_until, row.updated_at = None, None, now
    db.commit()
    return job_reply(row)


@router.get("/sparky/discovery/jobs/previous")
def previous_job(user_id: int, external_date: date, pipeline_revision: str, before: date,
    db: Session = Depends(get_db)):
    row = db.query(SparkyDiscoveryJob).filter_by(user_id=user_id, external_date=external_date,
        pipeline_revision=pipeline_revision, status="completed").filter(SparkyDiscoveryJob.scheduled_date < before).order_by(
            SparkyDiscoveryJob.scheduled_date.desc()).first()
    return {"job": job_reply(row) if row else None}

"""Small, current, account-owned inputs for Sparky; no PDF or image bodies."""
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
from typing import Literal, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, defer

from database import EliteIdeaSnapshot, KnowledgeCardSnapshot, get_db
from api.briefs import learning_inputs

router = APIRouter()


def source_record(identity, kind, day, title, text, payload):
    revision = hashlib.sha256(json.dumps([title, text, payload], ensure_ascii=False,
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"source_id": identity, "kind": kind, "target_date": day, "title": title,
        "text": text, "revision": revision, "payload": payload}


@router.get("/sparky/sources")
def list_sparky_sources(user_id: int = Query(..., ge=1),
    kind: Literal["brief", "elite", "recap"] = "brief", target_date: Optional[date] = None,
    after_id: str = "", limit: int = Query(100, ge=1, le=100),
    timezone_name: str = "Asia/Shanghai", source_ids: Optional[str] = None, db: Session = Depends(get_db)):
    """Brief archive days retain the existing calendar; Elite days match the mobile local calendar."""
    items = []
    if kind == "brief":
        if after_id and (not after_id.isdecimal() or len(after_id) > 18):
            raise HTTPException(422, "Invalid brief cursor")
        rows = learning_inputs(target_date=target_date, user_id=user_id, after_id=int(after_id or 0),
            limit=limit, include_body=True, ids=source_ids, db=db)
        for row in rows:
            brief = row["brief"]
            payload = {key: brief.get(key) for key in ("posterior_insight", "key_concepts", "source_handouts")}
            if isinstance(payload["source_handouts"], str): payload["source_handouts"] = payload["source_handouts"].split("、")
            payload["source_handouts"] = [v for v in payload["source_handouts"] if isinstance(v, str) and v] if isinstance(payload["source_handouts"], list) else []
            items.append(source_record(f"daily-brief:{row['daily_brief_id']}", "brief", row["target_date"],
                ("、".join(payload["source_handouts"]) or "每日简报") if isinstance(payload["source_handouts"], list)
                    else str(payload["source_handouts"] or payload["posterior_insight"] or "每日简报"),
                str(payload["posterior_insight"] or "") + "\n" + str(payload["key_concepts"] or ""), payload))
        cursor = str(rows[-1]["daily_brief_id"]) if rows else after_id
    else:
        if len(after_id) > 64: raise HTTPException(422, "Invalid source cursor")
        try: zone = ZoneInfo(timezone_name)
        except (KeyError, ValueError): raise HTTPException(422, "Unknown calendar timezone")
        model = EliteIdeaSnapshot if kind == "elite" else KnowledgeCardSnapshot
        query = db.query(model).filter(model.user_id == user_id, model.id > after_id)
        if source_ids is not None:
            values = source_ids.split(",")
            if len(values) > 100 or any(not v or len(v) > 64 for v in values):
                raise HTTPException(422, "Invalid source identities")
            query = query.filter(model.id.in_(values))
        if kind == "elite":
            query = query.options(defer(EliteIdeaSnapshot.instances))
        else:
            # Only dedicated classroom recaps; never feed past Sparky results back as classroom knowledge.
            query = query.filter(KnowledgeCardSnapshot.id.startswith("classroom_"),
                KnowledgeCardSnapshot.category == "课堂回顾")
        if target_date:
            start = datetime.combine(target_date, time.min, tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)
            end = datetime.combine(target_date + timedelta(days=1), time.min, tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)
            query = query.filter(model.created_at >= start, model.created_at < end)
        rows = query.order_by(model.id).limit(limit).all()
        for row in rows:
            day = row.created_at.replace(tzinfo=timezone.utc).astimezone(zone).date().isoformat()
            if kind == "elite":
                payload = {"title": row.title, "description": row.description, "category": row.category}
                items.append(source_record("elite:" + row.id, "elite", day, row.title,
                    row.category + "\n" + row.description, payload))
            else:
                raw = row.raw_json
                node = raw.get("data") if isinstance(raw.get("data"), dict) else raw
                payload = {key: node.get(key) for key in ("posterior_insight", "key_concepts", "source_handouts")}
                items.append(source_record("recap:" + row.id, "brief", day, row.header_title or "课堂回顾",
                    str(payload["posterior_insight"] or "") + "\n" + str(payload["key_concepts"] or ""), payload))
        cursor = rows[-1].id if rows else after_id
    return {"version": 1, "user_id": user_id, "items": items, "next_cursor": cursor,
        "has_more": len(rows) == limit}

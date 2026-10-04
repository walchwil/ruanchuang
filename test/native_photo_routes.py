"""Real photo HTTP/archive/replay for disposable Android acceptance; only vision is substituted."""
import ast
import asyncio
import hashlib
from io import BytesIO
import json
from pathlib import Path
from typing import Optional

from fastapi import File, Form, HTTPException, UploadFile
from PIL import Image
from gateway_route_source import parse_gateway
from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.pdf_derivatives import PdfDerivativeStore
from run.services.pdf_jobs import PdfJobStore
from run.services.photo_history import generate_owned_photo, try_persist_photo_archive, replay_photo_archives
from run.services.screenshot_service import process_screenshot


def attach_photo_routes(app, directory, audit, audit_lock):
    root = Path(__file__).resolve().parents[1]
    data = directory / "photo-data"
    with audit_lock:
        audit["photo_starts"] = audit.get("photo_starts", 0) + 1
        audit.setdefault("photo_calls", [])
        audit.setdefault("photo_requests", 0)
        audit.setdefault("lost_photo_receipts", 0)
        _atomic_write_json(str(directory / "audit.json"), audit)

    def analyze(body):
        with Image.open(BytesIO(body)) as decoded:
            decoded.verify()
        with Image.open(BytesIO(body)) as decoded:
            decoded.load()
        with audit_lock:
            audit["photo_calls"].append(hashlib.sha256(body).hexdigest())
            _atomic_write_json(str(directory / "audit.json"), audit)
        return {"data": {"knowledge": "Native stored photo insight"}}

    def noop(*args, **kwargs): pass
    derivatives = PdfDerivativeStore(data / "unused-pdf")
    # Actual shared startup loop, including its real photo outbox; unrelated workflows are omitted.
    namespace = dict(pending_meeting_transcriptions=lambda *args: [], app=app, router=app, asyncio=asyncio, Optional=Optional,
        UploadFile=UploadFile, File=File, Form=Form, HTTPException=HTTPException,
        generate_owned_photo=generate_owned_photo, try_persist_photo_archive=try_persist_photo_archive,
        process_screenshot=process_screenshot, extract_all_info_from_screenshot_bytes=analyze,
        _try_persist_user_screenshot_to_learning_db=noop, project_root=str(data),
        PDF_JOBS=PdfJobStore(data / "unused-trees"), PDF_DERIVATIVES=derivatives,
        pending_elite_generations=lambda _: [], ELITE_IDEAS_DIR=str(data / "unused-elite"),
        replay_owned_files=noop, _elite_ideas_image_data_url=noop, _elite_ideas_image_url=noop,
        replay_link_archives=noop, replay_photo_archives=replay_photo_archives,
        replay_legacy_archives=noop, replay_card_reflections=noop, _update_briefing_via_llm=noop,
        generate_prompt_questions=noop, replay_pdf_history=noop,
        _build_daily_brief_create_payload=noop, handout_to_markdown=noop)
    names = {"extract_screenshot_info", "_start_elite_history_replay", "_stop_elite_history_replay"}
    selected = [node for node in parse_gateway(root).body if getattr(node, "name", None) in names]
    if {node.name for node in selected} != names: raise RuntimeError("Actual photo route inventory changed")
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(root / "run/server.py"), "exec"), namespace)

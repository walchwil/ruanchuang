"""Attach real PDF routes/recovery; substitute only cloud generation on disposable files."""
import ast
import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time
from typing import Optional

from fastapi import BackgroundTasks, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from gateway_route_source import parse_gateway
from run.api.gateway_schemas import DailyBriefMinimalResponse, JobCreateResp, JobStatusResp
from run.services.elite_history import owned_filename, persist_owned_file, replay_owned_files
from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.elite_generation import EliteGenerationCheckpoint, pending_elite_generations, resume_elite_generation
from run.services.elite_presentation import read_elite_ideas
from run.services.pdf_derivatives import PdfDerivativeStore
from run.services.pdf_history import replay_pdf_history, try_deliver_pdf_tree
from run.services.pdf_jobs import PdfJobConflict, PdfJobStore
from run.services.pdf_workflows import PdfWorkflowStore
from run.services.sparky_history import _generation_lock, _archive_lock
from run.services.screenshot_service import atomic_write_bytes
from skill.briefing_storage import atomic_write_text, build_daily_brief_create_payload, load_latest_handout, to_minimal_daily_brief_response


def attach_pdf_routes(app, directory, audit, audit_lock, *, workflow_mode=False):
    root = Path(__file__).resolve().parents[1]
    data = directory / "pdf-data"
    ideas = data / "elite_ideas"
    ideas.mkdir(parents=True, exist_ok=True)
    derivatives = PdfDerivativeStore(data)
    with audit_lock:
        audit["pdf_starts"] = audit.get("pdf_starts", 0) + 1
        audit.setdefault("pdf_calls", {"tree": [], "handout": [], "brief": 0, "elite": 0})
        audit.setdefault("lost_handout", 0)
        audit.setdefault("elite_interrupts", 0)
        audit.setdefault("elite_structure_calls", 0)
        audit.setdefault("elite_image_calls", [])
        audit.setdefault("brief_blocks", 0)
        audit.setdefault("workflow_uploads", 0)
        audit.setdefault("lost_workflow_receipts", 0)
        _atomic_write_json(str(directory / "audit.json"), audit)

    def record(kind, digest=None):
        with audit_lock:
            if digest is None: audit["pdf_calls"][kind] += 1
            else: audit["pdf_calls"][kind].append(digest)
            _atomic_write_json(str(directory / "audit.json"), audit)

    def pdf_digest(body):
        # Verify an actual Android PdfDocument can be parsed; only interpretation uses a fixed substitute.
        import fitz
        with fitz.open(stream=body, filetype="pdf") as document:
            if "Native PDF lecture" not in document[0].get_text():
                raise ValueError("Unexpected native lecture original")
        return hashlib.sha256(body).hexdigest()

    def tree(body, **kwargs):
        record("tree", pdf_digest(body))
        return {"tree": {"id": "root", "title": "Native generated lecture", "content": "Native PDF lecture", "children": [
            {"id": "native-concept", "title": "Native PDF concept", "content": "Original lecture concept", "children": []}]}}

    def handout(path, *, commit_result, **kwargs):
        record("handout", pdf_digest(Path(path).read_bytes()))
        commit_result({"meta": {"title": "Native PDF lecture"}, "sections": [], "created_at": datetime.now(timezone.utc).isoformat()})

    def brief(**kwargs):
        record("brief")
        if workflow_mode:
            with audit_lock:
                block = audit["brief_blocks"] == 0
                if block:
                    audit["brief_blocks"] += 1
                    _atomic_write_json(str(directory / "audit.json"), audit)
            if block:
                # Kill this first process after verifying other modules are already visible.
                while True: time.sleep(.1)
        return {"user_id": kwargs["user_id"], "created_at": datetime.now(timezone.utc).isoformat(),
            "posterior_insight": "Native generated summary", "key_concepts": "Native PDF card body",
            "prompt_questions": ["Native review question"], "origin": "PDF"}

    images = ideas / "images"
    images.mkdir(exist_ok=True)

    def image_data(path):
        image = Path(str(path))
        image = (image if image.is_absolute() else data / image).resolve()
        if not image.is_relative_to(images.resolve()) or not image.is_file(): return ""
        return "data:image/png;base64," + base64.b64encode(image.read_bytes()).decode()

    def extract_elite(text, **kwargs):
        record("elite")
        return "Native generated ideas"

    def build_elite(text):
        with audit_lock:
            audit["elite_structure_calls"] += 1
            _atomic_write_json(str(directory / "audit.json"), audit)
        return {"elite_idea_cards": [{"card_index": i,
                "meta_idea_name": f"Native generated idea {i}", "meta_explanation": "Native PDF idea body",
                "origin_concept": "Native lecture", "created_at": datetime.now(timezone.utc).isoformat()} for i in range(2)],
                "elite_idea_cases": [{"card_index": i, "case_title": f"Native case {i}-{j}",
                    "case_content": "Native generated case body"} for i in range(2) for j in range(2)]}

    def generated_image(*, prompt, model):
        kind = "case" if "案例标题" in prompt else "card"
        with audit_lock:
            case_count = sum(call["kind"] == "case" for call in audit["elite_image_calls"])
            interrupt = not workflow_mode and kind == "case" and case_count == 1 and audit["elite_interrupts"] == 0
            if interrupt:
                audit["elite_interrupts"] += 1
            else:
                audit["elite_image_calls"].append({"kind": kind, "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()})
            _atomic_write_json(str(directory / "audit.json"), audit)
        if interrupt:
            # Kill during the second case call, after the first image and its path have committed.
            while True: time.sleep(.1)
        from io import BytesIO
        from PIL import Image
        stream = BytesIO()
        Image.new("RGB", (2, 2), "blue").save(stream, format="PNG")
        return stream.getvalue(), "image/png"

    # Exercise the actual shared Elite cache, locks and writes; only cloud work is substituted.
    os.environ.update(ELITE_IDEAS_DISABLE_SG="1", ELITE_IDEAS_DISABLE_LLM="0", ELITE_IDEAS_T2I_OUT_SIZE="2x2")
    elite_names = {"process_handout_to_elite_ideas", "_process_handout_to_elite_ideas",
        "_resolve_handout_path", "_base_name_from_handout_path", "_handout_to_text", "_is_valid_elite_image",
        "_maybe_generate_images_for_cards", "_maybe_generate_images_for_cases", "_safe_image_basename",
        "_parse_target_size", "_mime_to_ext", "_resize_cover_center_png", "_fallback_pattern_png"}
    elite_source = ast.parse((root / "skill/elite_ideas_extractor.py").read_text(encoding="utf-8"))
    elite_namespace = dict(os=os, time=time, json=json, Path=Path, hashlib=hashlib,
        HANDOUT_DIR=str(derivatives.handouts), PROJECT_ROOT=str(data), ELITE_IDEAS_OUTPUT_DIR=str(ideas),
        ELITE_IDEAS_IMAGE_DIR=str(images), atomic_write_bytes=atomic_write_bytes,
        _generation_lock=_generation_lock, _archive_lock=_archive_lock, _atomic_write_json=_atomic_write_json,
        EliteGenerationCheckpoint=EliteGenerationCheckpoint, owned_filename=owned_filename,
        atomic_write_text=atomic_write_text, extract_elite_ideas=extract_elite, build_db_aligned_payload=build_elite,
        _should_generate_elite_ideas_images=lambda: True, _generate_elite_idea_image=generated_image)
    selected_elite = [node for node in elite_source.body if getattr(node, "name", None) in elite_names]
    if {node.name for node in selected_elite} != elite_names: raise RuntimeError("Actual Elite generator inventory changed")
    exec(compile(ast.Module(body=selected_elite, type_ignores=[]), str(root / "skill/elite_ideas_extractor.py"), "exec"), elite_namespace)
    elite = elite_namespace["process_handout_to_elite_ideas"]

    def noop(*args, **kwargs): pass

    namespace = dict(pending_meeting_transcriptions=lambda *args: [], app=app, asyncio=asyncio, os=os, time=time, json=json, Optional=Optional, Path=Path,
        BackgroundTasks=BackgroundTasks, UploadFile=UploadFile, File=File, Form=Form, Query=Query,
        HTTPException=HTTPException, Response=Response, JSONResponse=JSONResponse,
        JobCreateResp=JobCreateResp, JobStatusResp=JobStatusResp, DailyBriefMinimalResponse=DailyBriefMinimalResponse,
        PDF_JOBS=PdfJobStore(data / "trees"), PDF_DERIVATIVES=derivatives, PdfJobConflict=PdfJobConflict,
        process_bytes_to_knowledge_tree=tree, process_pdf_to_handout=handout,
        process_handout_to_daily_brief_for_db=brief, process_handout_to_elite_ideas=elite,
        handout_to_markdown=lambda body: "# Native PDF lecture", to_minimal_daily_brief_response=to_minimal_daily_brief_response,
        load_latest_handout_from_storage=lambda **kwargs: load_latest_handout(handout_dir=str(derivatives.handouts), **kwargs),
        _build_daily_brief_create_payload=build_daily_brief_create_payload, owned_filename=owned_filename,
        _persist_owned_elite_file=lambda path, owner: persist_owned_file(path, owner, image_data, lambda _: ""),
        read_elite_ideas=read_elite_ideas, _elite_ideas_image_data_url=image_data, _elite_ideas_image_url=lambda _: "",
        ELITE_IDEAS_DIR=str(ideas), project_root=str(data), _bg_generate_elite_ideas_from_handout=noop,
        pending_elite_generations=pending_elite_generations, resume_elite_generation=resume_elite_generation,
        try_deliver_pdf_tree=try_deliver_pdf_tree, replay_pdf_history=replay_pdf_history, replay_owned_files=replay_owned_files,
        replay_link_archives=noop, replay_photo_archives=noop, replay_legacy_archives=noop,
        replay_card_reflections=noop, _update_briefing_via_llm=noop, generate_prompt_questions=noop)
    namespace["PDF_WORKFLOWS"] = PdfWorkflowStore(namespace["PDF_JOBS"])
    names = {"create_pdf_job", "get_pdf_job", "get_pdf_job_result", "_run_knowledge_tree_job",
        "generate_handout", "_run_handout_job", "upload_pdf_generate_daily_brief", "_run_pdf_brief_job",
        "extract_elite_ideas", "api_get_elite_ideas", "_run_elite_generation_job", "_start_elite_history_replay", "_stop_elite_history_replay"}
    selected = [node for node in parse_gateway(root).body if getattr(node, "name", None) in names]
    if {node.name for node in selected} != names: raise RuntimeError("Actual PDF route inventory changed")
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(root / "run/server.py"), "exec"), namespace)
    if workflow_mode:
        from run.api import pdf_workflows as workflows
        # Same production stage runner; only the imported cloud domain functions use the substitutes above.
        source = ast.parse((root / "run/api/pdf_workflows.py").read_text(encoding="utf-8"))
        runner = next(node for node in source.body if getattr(node, "name", None) == "_run_pdf_workflow_stage")
        class SubstituteCloudImports(ast.NodeTransformer):
            def visit_ImportFrom(self, node): return None
        runner = SubstituteCloudImports().visit(runner)
        exec(compile(ast.fix_missing_locations(ast.Module(body=[runner], type_ignores=[])),
            str(root / "run/api/pdf_workflows.py"), "exec"), namespace)
        workflows.PDF_WORKFLOWS = namespace["PDF_WORKFLOWS"]
        workflows._run_pdf_workflow_stage = namespace["_run_pdf_workflow_stage"]
        app.include_router(workflows.router)

"""Short HTTP requests for durable PDF work; no model calls on the event loop."""
import asyncio
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from run.services.job_stores import PDF_JOBS, PDF_DERIVATIVES, PDF_WORKFLOWS
from run.services.pdf_jobs import PdfJobConflict
from run.services.pdf_workflows import PdfWorkflowDispatcher

router = APIRouter()


def _run_pdf_workflow_stage(job, stage, request):
    # Existing domain functions and model prompts retain their product semantics.
    if stage == "tree":
        from skill.knowledge_tree_generator import process_bytes_to_knowledge_tree
        PDF_JOBS.run(job, process_bytes_to_knowledge_tree)
        return PDF_JOBS.result(job, request["user_id"])
    if stage == "handout":
        from skill.lecture_handout_generator import process_pdf_to_handout, handout_to_markdown
        path, _ = PDF_JOBS._request(job, internal=True)
        original = path / "input.pdf"
        if original.stat().st_size != request["byte_size"] or PDF_JOBS._hash(original) != request["sha256"]:
            raise ValueError("PDF original changed; retained")
        with original.open("rb") as stream:
            accepted = PDF_DERIVATIVES.submit_handout(stream, request["filename"], request["user_id"],
                request["request_id"], request.get("source_metadata"))
        filename = PDF_DERIVATIVES.run_handout(accepted, process_pdf_to_handout, handout_to_markdown)
        return {"filename": filename}
    filename = PDF_WORKFLOWS.result(job, request["user_id"], "handout")["filename"]
    if stage == "brief":
        from skill.daily_briefing_generator import (load_latest_handout_from_storage,
            process_handout_to_daily_brief_for_db, to_minimal_daily_brief_response)
        accepted = PDF_DERIVATIVES.submit_brief(request["user_id"], request["request_id"], filename,
            load_latest_handout_from_storage)
        # SQL delivery has its own durable replay; it cannot delay the generated body.
        return PDF_DERIVATIVES.run_brief(accepted, process_handout_to_daily_brief_for_db, to_minimal_daily_brief_response)
    if stage == "elite":
        from skill.elite_ideas_extractor import process_handout_to_elite_ideas
        result = process_handout_to_elite_ideas(handout_filename=filename, user_id=request["user_id"],
            output_dir=str(PDF_DERIVATIVES.handouts.parent / "elite_ideas"), save_to_file=True, force_regen=False)
        if not isinstance(result, dict) or not result.get("success") or not result.get("output_json_path"):
            raise RuntimeError("Elite generation remains pending")
        output = Path(result["output_json_path"])
        if not output.is_file():
            raise ValueError("Elite output missing")
        return {"filename": output.name}
    raise ValueError("Unknown PDF stage")


@router.on_event("startup")
async def start_pdf_workflows():
    global _dispatcher, _wake, _loop
    _dispatcher = PdfWorkflowDispatcher(PDF_WORKFLOWS, _run_pdf_workflow_stage)
    _wake = asyncio.Event()
    async def dispatch():
        while True:
            _wake.clear()
            try:
                await asyncio.to_thread(_dispatcher.tick)
            except Exception as error:
                print("[pdf_workflow] admission will retry", type(error).__name__)
            try:
                await asyncio.wait_for(_wake.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass
    _loop = asyncio.create_task(dispatch())


@router.on_event("shutdown")
async def stop_pdf_workflows():
    _loop.cancel()
    try:
        await _loop
    except asyncio.CancelledError:
        pass
    _dispatcher.close()


@router.post("/v1/pdf/workflows", status_code=202)
async def create_pdf_workflow(file: UploadFile = File(...), user_id: int = Form(..., ge=1),
        request_id: str = Form(..., pattern=r"^[A-Za-z0-9_-]{1,59}$"),
        source_file_name: str = Form(...), source_file_path: str = Form(...), source_upload_date: str = Form(...)):
    if file.content_type != "application/pdf":
        raise HTTPException(400, "Only PDF supported (application/pdf)")
    try:
        metadata = dict(file_name=source_file_name, file_path=source_file_path, upload_date=source_upload_date)
        job = await asyncio.to_thread(PDF_WORKFLOWS.submit, file.file, file.filename or "upload.pdf", user_id, request_id, metadata)
    except PdfJobConflict as error:
        raise HTTPException(409, str(error))
    except ValueError as error:
        raise HTTPException(422, str(error))
    _wake.set()
    return {"version": 1, "jobId": job, "userId": user_id, "requestId": request_id}


@router.get("/v1/pdf/workflows/{job_id}")
def get_pdf_workflow(job_id: str, user_id: int = Query(..., ge=1)):
    try:
        return PDF_WORKFLOWS.status(job_id, user_id)
    except FileNotFoundError:
        raise HTTPException(404, "workflow not found")


@router.get("/v1/pdf/workflows/{job_id}/results/{stage}")
def get_pdf_workflow_result(job_id: str, stage: str, user_id: int = Query(..., ge=1)):
    try:
        result = PDF_WORKFLOWS.result(job_id, user_id, stage)
    except FileNotFoundError:
        raise HTTPException(404, "workflow or stage not found")
    if result is None:
        raise HTTPException(409, "stage not done")
    return result

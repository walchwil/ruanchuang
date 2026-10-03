"""Run actual generation route bodies with temporary files and LLM substitutes.

This checks document/account selection and headers, not the cloud models or full
run.server startup. AST loading avoids importing model clients or touching live data.
"""

import ast
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Optional, List
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import FastAPI, UploadFile, File, Form, Query, BackgroundTasks, HTTPException, Response
from trusted_client import TestClient
from pydantic import BaseModel
from run.services.upload_service import save_upload
from run.services.elite_history import owned_filename, scope_payload, replay_owned_files
from run.services.pdf_derivatives import PdfDerivativeStore
from run.services.pdf_jobs import PdfJobConflict


class EliteGenerationScopeCheck(unittest.TestCase):
    def test_route_headers_and_exact_document_selection(self):
        test_root = ROOT / "data/test"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="elite-generation-", dir=test_root) as temporary:
            directory = Path(temporary)
            persisted = []
            requested_handouts = []
            app = FastAPI()

            def process_handout(path, filename, *, archive_directory=None, commit_result=None):
                if commit_result is not None:
                    commit_result({})
                output = directory / (Path(filename).stem + "_handout.json")
                output.write_text("{}", encoding="utf-8")
                return {"archived_at": str(output)}

            def extract(**kwargs):
                requested_handouts.append(kwargs["handout_filename"])
                stem = kwargs["handout_filename"].removesuffix("_handout.json")
                output = directory / (stem + "_elite_ideas_db.json")
                output.write_text(json.dumps({
                    "elite_idea_cards": [{"card_index": i, "meta_idea_name": f"idea-{i}", "meta_explanation": "description", "create_at": "2026-09-01 09:00:00"} for i in range(2)],
                    "elite_idea_cases": [{"card_index": i, "case_title": f"case-{i}-{j}", "image_path": "image.png"} for i in range(2) for j in range(2)],
                }), encoding="utf-8")
                return {"success": True, "output_json_path": str(output)}

            def load_handout(**kwargs):
                self.assertIsNone(kwargs["source_file"])
                requested_handouts.append(kwargs["handout_filename"])
                return {}

            from run.services.elite_presentation import read_elite_ideas
            namespace = {
                "app": app, "read_elite_ideas": read_elite_ideas, "Optional": Optional, "List": List, "UploadFile": UploadFile, "File": File,
                "Form": Form, "Query": Query, "BackgroundTasks": BackgroundTasks,
                "HTTPException": HTTPException, "Response": Response, "BaseModel": BaseModel,
                "os": os, "time": time, "json": json, "uuid": uuid, "datetime": datetime,
                "UPLOAD_DIR": str(directory), "ELITE_IDEAS_DIR": str(directory),
                "save_upload": save_upload, "process_pdf_to_handout": process_handout,
                "process_handout_to_elite_ideas": extract, "owned_filename": owned_filename,
                "scope_payload": scope_payload, "_elite_ideas_image_data_url": lambda value: "data:image/png;base64,ready",
                "_elite_ideas_image_url": lambda value: "/image.png", "_bg_generate_elite_ideas_from_handout": lambda value: None,
                "_try_persist_elite_ideas_file_to_learning_db": lambda **kwargs: None,
                "_persist_owned_elite_file": lambda path, user: persisted.append((Path(path).name, user)),
                "load_latest_handout_from_storage": load_handout,
                "process_handout_to_daily_brief_for_db": lambda **kwargs: {"posterior_insight": "idea", "key_concepts": "lesson", "prompt_questions": ["why"]},
                "save_daily_brief_payload": lambda **kwargs: str(directory / "brief.json"),
                "to_minimal_daily_brief_response": lambda **kwargs: kwargs["payload"],
                "asyncio": asyncio, "PDF_DERIVATIVES": PdfDerivativeStore(directory),
                "PdfJobConflict": PdfJobConflict, "handout_to_markdown": lambda body: "",
            }
            names = {"DailyBriefMinimalResponse", "generate_handout", "extract_elite_ideas", "api_get_elite_ideas", "upload_pdf_generate_daily_brief", "_run_handout_job"}
            source = __import__("gateway_route_source").parse_gateway(ROOT)
            extracted = ast.Module(body=[node for node in source.body if getattr(node, "name", None) in names], type_ignores=[])
            from run.api import gateway_schemas
            namespace.update({name: getattr(gateway_schemas, name) for name in names if hasattr(gateway_schemas, name)})
            namespace.setdefault("router", namespace["app"])
            exec(compile(extracted, str(ROOT / "run/server.py"), "exec"), namespace)
            with TestClient(app) as client:
                headers = []
                for user in (1, 2):
                    response = client.post("/generate_handout", data={"user_id": user, "request_id": "same-request"}, files={"file": ("upload.pdf", b"pdf", "application/pdf")})
                    self.assertEqual(response.status_code, 204, response.text)
                    headers.append(response.headers["X-Handout-Filename"])
                self.assertNotEqual(headers[0], headers[1])
                result = client.post("/extract_elite_ideas", data={"user_id": 1, "handout_filename": headers[0]})
                self.assertEqual(result.status_code, 204, result.text)
                elite_filename = result.headers["X-Elite-Filename"]
                self.assertEqual(requested_handouts, [headers[0]])
                self.assertEqual(persisted, [(elite_filename, 1)])
                # A newer document from another account cannot replace the explicitly requested result.
                client.post("/extract_elite_ideas", data={"user_id": 2, "handout_filename": headers[1]})
                detail = client.get("/get_elite_ideas", params={"user_id": 1, "filename": elite_filename})
                self.assertEqual(detail.status_code, 200, detail.text)
                payload = detail.json()[0]
                self.assertEqual(payload["user_id"], 1)
                self.assertEqual(payload["source_key"], elite_filename)
                self.assertEqual(len(payload["elite_idea_cases"]), 4)
                self.assertEqual(len(payload["elite_idea_cards"][0]["snapshot_id"]), 64)
                self.assertTrue(payload["elite_idea_cards"][0]["created_at"].endswith("+00:00"))
                self.assertEqual(client.get("/get_elite_ideas", params={"user_id": 2, "filename": elite_filename}).status_code, 422)
                self.assertEqual(client.get("/get_elite_ideas", params={"user_id": 1, "filename": "../bad.json"}).status_code, 422)
                self.assertEqual(client.post("/extract_elite_ideas", data={"user_id": 2, "handout_filename": headers[0]}).status_code, 422)
                brief = client.post("/upload_pdf_generate_daily_brief", data={"user_id": 1, "handout_filename": headers[0], "source_file": "another-user-file"})
                self.assertEqual(brief.status_code, 200, brief.text)
                self.assertEqual(requested_handouts[-1], headers[0])
                self.assertEqual(client.post("/upload_pdf_generate_daily_brief", data={"user_id": 2, "handout_filename": headers[0]}).status_code, 422)

    def test_replay_rotates_past_failed_archives(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory(prefix="elite-replay-", dir=ROOT / "data/test") as temporary:
            directory = Path(temporary)
            for index in range(13):
                (directory / f"user1_doc{index}_elite_ideas_db.json").write_text("{}", encoding="utf-8")
            attempted = set()
            def failed(path, user, *callbacks):
                attempted.add(path.name)
                raise OSError("offline")
            with patch("run.services.elite_history.persist_owned_file", failed):
                replay_owned_files(directory, lambda value: "", lambda value: "")
                replay_owned_files(directory, lambda value: "", lambda value: "")
            self.assertEqual(len(attempted), 13)


if __name__ == "__main__":
    unittest.main()

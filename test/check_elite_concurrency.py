"""Real route/generator bodies, isolated files; cloud calls replaced, no live clients."""
import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import hashlib
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import time
from typing import Optional
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import FastAPI, BackgroundTasks, Form, HTTPException, Response
from trusted_client import TestClient
from run.services.elite_history import owned_filename
from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.elite_generation import EliteGenerationCheckpoint, pending_elite_generations, resume_elite_generation
from run.services.sparky_history import _generation_lock, _archive_lock
from run.services.screenshot_service import atomic_write_bytes
from skill.briefing_storage import atomic_write_text


def generator_namespace(directory, extract):
    names = {"process_handout_to_elite_ideas", "_process_handout_to_elite_ideas",
             "_resolve_handout_path", "_base_name_from_handout_path", "_handout_to_text", "_is_valid_elite_image"}
    source = ast.parse((ROOT / "skill/elite_ideas_extractor.py").read_text(encoding="utf-8"))
    namespace = dict(os=os, time=time, json=json, Path=Path, HANDOUT_DIR=str(directory),
        PROJECT_ROOT=str(directory), ELITE_IDEAS_OUTPUT_DIR=str(directory), ELITE_IDEAS_IMAGE_DIR=str(directory),
        _generation_lock=_generation_lock, _archive_lock=_archive_lock, EliteGenerationCheckpoint=EliteGenerationCheckpoint,
        owned_filename=owned_filename,
        _atomic_write_json=_atomic_write_json, atomic_write_text=atomic_write_text,
        extract_elite_ideas=extract, build_db_aligned_payload=lambda text: {
            "elite_idea_cards": [{"card_index": i, "meta_idea_name": text} for i in range(2)],
            "elite_idea_cases": [], "external_resources": []},
        _should_generate_elite_ideas_images=lambda: False,
        _maybe_generate_images_for_cards=lambda **kwargs: None,
        _maybe_generate_images_for_cases=lambda **kwargs: None)
    exec(compile(ast.Module(body=[node for node in source.body if getattr(node, "name", None) in names],
        type_ignores=[]), str(ROOT / "skill/elite_ideas_extractor.py"), "exec"), namespace)
    return namespace


class EliteConcurrencyCheck(unittest.TestCase):
    def setUp(self):
        (ROOT / "data/test").mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(prefix="elite-concurrency-", dir=ROOT / "data/test")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.environment = patch.dict(os.environ, {"ELITE_IDEAS_DISABLE_SG": "1", "ELITE_IDEAS_DISABLE_LLM": "0"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        for name in ("user1_first", "user1_second"):
            (self.directory / f"{name}_handout.json").write_text(json.dumps({"meta": {"title": name}}), encoding="utf-8")

    def test_slow_generation_leaves_event_loop_available(self):
        entered, release = threading.Event(), threading.Event()
        output = self.directory / "user1_first_elite_ideas_db.json"
        def slow(**kwargs):
            entered.set()
            if not release.wait(5): raise TimeoutError("test generation release")
            _atomic_write_json(str(output), {"elite_idea_cards": []})
            return {"success": True, "output_json_path": str(output)}
        app = FastAPI()
        @app.get("/probe")
        async def probe(): return {"ready": True}
        namespace = dict(app=app, asyncio=asyncio, Optional=Optional, BackgroundTasks=BackgroundTasks,
            Form=Form, HTTPException=HTTPException, Response=Response, os=os, json=json,
            process_handout_to_elite_ideas=slow, owned_filename=owned_filename,
            _persist_owned_elite_file=lambda *args: None)
        source = ast.parse((ROOT / "run/server.py").read_text(encoding="utf-8"))
        exec(compile(ast.Module(body=[node for node in source.body if getattr(node, "name", None) == "extract_elite_ideas"],
            type_ignores=[]), str(ROOT / "run/server.py"), "exec"), namespace)
        with TestClient(app) as client, ThreadPoolExecutor(2) as pool:
            generation = pool.submit(client.post, "/extract_elite_ideas", data={"user_id": 1, "handout_filename": "user1_first_handout.json"})
            try:
                self.assertTrue(entered.wait(3))
                probe_result = pool.submit(client.get, "/probe")
                self.assertEqual(probe_result.result(timeout=1).status_code, 200)
            finally:
                release.set()
            self.assertEqual(generation.result(timeout=3).status_code, 204)

    def test_same_output_retries_share_generation_other_outputs_proceed(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        def extract(text, **kwargs):
            calls.append(text)
            if "user1_first" in text:
                entered.set()
                if not release.wait(5): raise TimeoutError("test generation release")
            return text
        generate = generator_namespace(self.directory, extract)["process_handout_to_elite_ideas"]
        def run(name): return generate(handout_filename=f"{name}_handout.json", output_dir=str(self.directory))
        with ThreadPoolExecutor(3) as pool:
            first = pool.submit(run, "user1_first")
            try:
                self.assertTrue(entered.wait(3))
                retry = pool.submit(run, "user1_first")
                self.assertTrue(pool.submit(run, "user1_second").result(timeout=2)["success"])
                # Give the retry a chance to enter the same real generator, then release the first.
                time.sleep(.15)
            finally:
                release.set()
            results = [first.result(timeout=3), retry.result(timeout=3)]
        self.assertEqual(len(calls), 2)
        self.assertEqual(sorted(result["stage"] for result in results), ["cache_hit", "generated"])
        self.assertTrue(generate(handout_filename="user1_first_handout.json", output_dir=str(self.directory), force_regen=True)["success"])
        self.assertEqual(len(calls), 3)

    def test_failed_replacement_preserves_previous_json(self):
        generate = generator_namespace(self.directory, lambda *args, **kwargs: "original")["process_handout_to_elite_ideas"]
        result = generate(handout_filename="user1_first_handout.json", output_dir=str(self.directory))
        output = Path(result["output_json_path"])
        before = output.read_bytes()
        replace = os.replace
        def fail_json(source, target):
            if Path(target) == output: raise OSError("simulated full disk during replacement")
            return replace(source, target)
        with patch("os.replace", fail_json):
            result = generate(handout_filename="user1_first_handout.json", output_dir=str(self.directory), force_regen=True)
        self.assertFalse(result["success"])
        self.assertEqual(output.read_bytes(), before)
        self.assertEqual(len(json.loads(output.read_text(encoding="utf-8"))["elite_idea_cards"]), 2)
        self.assertFalse(list(self.directory.glob(".tmp_*")))

    def test_interrupted_serialization_and_cache_backfill_preserve_json(self):
        namespace = generator_namespace(self.directory, lambda *args, **kwargs: "original")
        generate = namespace["process_handout_to_elite_ideas"]
        result = generate(handout_filename="user1_first_handout.json", output_dir=str(self.directory))
        output = Path(result["output_json_path"])
        before = output.read_bytes()
        def interrupted_dump(obj, handle, **kwargs):
            handle.write('{"elite_idea_cards": [')
            raise OSError("simulated interrupted serialization")
        with patch("json.dump", interrupted_dump):
            result = generate(handout_filename="user1_first_handout.json", output_dir=str(self.directory), force_regen=True)
        self.assertFalse(result["success"])
        self.assertEqual(output.read_bytes(), before)
        namespace["_should_generate_elite_ideas_images"] = lambda: True
        def backfill(**kwargs):
            for card in kwargs["cards"]: card["image_path"] = "backfilled.png"
        namespace["_maybe_generate_images_for_cards"] = backfill
        with patch("json.dump", interrupted_dump):
            result = generate(handout_filename="user1_first_handout.json", output_dir=str(self.directory))
        self.assertEqual(result["stage"], "cache_hit")
        self.assertEqual(output.read_bytes(), before)
        self.assertFalse(list(self.directory.glob(".tmp_*")))

    def test_cache_association_newer_handout_and_unsaved_generation(self):
        calls = []
        def extract(text, **kwargs):
            calls.append(text)
            return text
        generate = generator_namespace(self.directory, extract)["process_handout_to_elite_ideas"]
        kwargs = dict(handout_filename="user1_first_handout.json", output_dir=str(self.directory))
        first = generate(**kwargs, daily_brief_id=42)
        output = Path(first["output_json_path"])
        self.assertTrue(all(card["daily_brief_id"] == 42 for card in json.loads(output.read_text(encoding="utf-8"))["elite_idea_cards"]))
        cached = generate(**kwargs, daily_brief_id=43)
        self.assertEqual(cached["stage"], "cache_hit")
        self.assertTrue(all(card["daily_brief_id"] == 43 for card in json.loads(output.read_text(encoding="utf-8"))["elite_idea_cards"]))
        handout = self.directory / kwargs["handout_filename"]
        handout.write_text('{"meta": {"title": "updated lesson"}}', encoding="utf-8")
        # Ensure the original mtime cache invalidation rule fires on coarse filesystem clocks too.
        os.utime(handout, (time.time() + 2, time.time() + 2))
        self.assertEqual(generate(**kwargs)["stage"], "generated")
        self.assertEqual(len(calls), 2)
        result = generate(handout_filename="user1_second_handout.json", output_dir=str(self.directory), save_to_file=False)
        self.assertTrue(result["success"])
        self.assertFalse(Path(result["output_json_path"]).exists())

    def test_two_processes_share_original_output(self):
        processes = []
        def wait_file(name):
            deadline = time.monotonic() + 8
            while not (self.directory / name).exists():
                if time.monotonic() > deadline: self.fail(f"Worker did not write {name}")
                time.sleep(.025)
        try:
            for identity in ("first", "retry"):
                processes.append(subprocess.Popen([sys.executable, __file__, "--worker", str(self.directory), identity],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
                wait_file(identity + ".ready")
                if identity == "first": wait_file("entered")
            time.sleep(.3)
        finally:
            (self.directory / "release").touch()
            for process in processes:
                try:
                    stdout, stderr = process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                    raise
                self.assertEqual(process.returncode, 0, stdout + stderr)
        self.assertEqual((self.directory / "calls").read_text().splitlines(), ["generated"])
        results = [json.loads((self.directory / (identity + ".result")).read_text()) for identity in ("first", "retry")]
        self.assertEqual([result["stage"] for result in results], ["generated", "cache_hit"])

    def test_killed_worker_resumes_committed_text_and_payload_without_source_export(self):
        for stage in ("structure", "media"):
            with self.subTest(stage=stage):
                output = self.directory / "user1_first_elite_ideas_db.json"
                checkpoint = EliteGenerationCheckpoint(output)
                # Separate accepted inputs for each interruption stage.
                (self.directory / "user1_first_handout.json").write_text('{"meta": {"title": "Original lecture"}}', encoding="utf-8")
                for path in (output, checkpoint.path, self.directory / "crash.ready"):
                    path.unlink(missing_ok=True)
                process = subprocess.Popen([sys.executable, __file__, "--crash-worker", str(self.directory), stage],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 8
                    while not (self.directory / "crash.ready").exists():
                        if process.poll() is not None: self.fail("Crash worker exited before interruption")
                        if time.monotonic() > deadline: self.fail("Crash worker did not reach checkpoint")
                        time.sleep(.025)
                    self.assertFalse(output.exists())
                    state = checkpoint.read()
                    self.assertEqual(state["text"], "Durable original model output")
                    self.assertEqual(state["payload"] is not None, stage == "media")
                finally:
                    process.kill()
                    process.communicate(timeout=5)
                # There is no old process memory or processing export to fall back to.
                if stage == "structure":
                    (self.directory / "user1_first_handout.json").unlink()
                else:
                    (self.directory / "user1_first_handout.json").write_text('{"meta": {"title": "Changed processing export"}}', encoding="utf-8")
                def forbidden(*args, **kwargs): raise AssertionError("Primary model was called again")
                namespace = generator_namespace(self.directory, forbidden)
                if stage == "media": namespace["build_db_aligned_payload"] = forbidden
                pending = pending_elite_generations(self.directory)
                self.assertEqual(pending, [checkpoint.path.name])
                restored = resume_elite_generation(pending[0], self.directory, namespace["process_handout_to_elite_ideas"])
                self.assertTrue(restored["success"], restored)
                self.assertEqual(restored["elite_ideas"], "Durable original model output")
                self.assertTrue(checkpoint.read()["complete"])
                self.assertEqual(checkpoint.read()["handout"]["meta"]["title"], "Original lecture")
                self.assertEqual(pending_elite_generations(self.directory), [])
                self.assertEqual(len(json.loads(output.read_text(encoding="utf-8"))["elite_idea_cards"]), 2)

    def test_corrupt_checkpoint_is_retained_and_replay_rotates_valid_requests(self):
        generate = generator_namespace(self.directory, lambda *args, **kwargs: "original")["process_handout_to_elite_ideas"]
        result = generate(handout_filename="user1_first_handout.json", output_dir=str(self.directory))
        checkpoint = EliteGenerationCheckpoint(result["output_json_path"])
        state = checkpoint.read()
        state["payload"]["elite_idea_cards"][0]["meta_idea_name"] = "damaged"
        checkpoint.path.write_text(json.dumps(state), encoding="utf-8")
        damaged = checkpoint.path.read_bytes()
        with self.assertRaises(ValueError):
            generate(handout_filename="user1_first_handout.json", output_dir=str(self.directory))
        self.assertEqual(checkpoint.path.read_bytes(), damaged)
        self.assertEqual(pending_elite_generations(self.directory), [])
        for index in range(5):
            job = EliteGenerationCheckpoint(self.directory / f"user2_job{index}_elite_ideas_db.json")
            job.begin(filename=f"user2_job{index}_handout.json", handout={"meta": {"title": "accepted"}},
                max_tokens=4096, temperature=.7, offline=False, force_regen=False, daily_brief_id=None, user_id=2)
        admitted = set()
        for _ in range(3): admitted.update(pending_elite_generations(self.directory)[:2])
        self.assertEqual(len(admitted), 5)
        self.assertEqual(checkpoint.path.read_bytes(), damaged)

    def test_ownerless_or_altered_requests_do_not_gain_account_history(self):
        job = EliteGenerationCheckpoint(self.directory / "user1_first_elite_ideas_db.json")
        state = job.begin(filename="user1_first_handout.json", handout={"meta": {"title": "unowned"}},
            max_tokens=4096, temperature=.7, offline=False, force_regen=False, daily_brief_id=None)
        self.assertEqual(pending_elite_generations(self.directory), [])
        with self.assertRaises(ValueError): resume_elite_generation(job.path.name, self.directory, lambda **kwargs: self.fail("Unowned job generated"))
        state["request"]["user_id"] = 1
        job.path.write_text(json.dumps(state), encoding="utf-8")
        with self.assertRaises(ValueError): job.read()
        self.assertEqual(pending_elite_generations(self.directory), [])
        # Even a checksum-consistent request cannot attribute user1's document to user2.
        state["request"]["user_id"] = 2
        job.save(state)
        with self.assertRaises(ValueError): job.read()

    def test_missing_case_media_remains_pending_without_repeating_models(self):
        calls = []
        namespace = generator_namespace(self.directory, lambda *args, **kwargs: calls.append("model") or "original")
        builder = namespace["build_db_aligned_payload"]
        def payload(text):
            result = builder(text)
            result["elite_idea_cases"] = [{"card_index": 0, "case_title": "original case"}]
            return result
        namespace["build_db_aligned_payload"] = payload
        namespace["_should_generate_elite_ideas_images"] = lambda: True
        generate = namespace["process_handout_to_elite_ideas"]
        result = generate(handout_filename="user1_first_handout.json", output_dir=str(self.directory), user_id=1)
        self.assertTrue(result["success"])
        pending = pending_elite_generations(self.directory)
        self.assertEqual(len(pending), 1)
        def repaired(**kwargs):
            image = self.directory / "case.png"
            from PIL import Image
            Image.new("RGB", (2, 2), "blue").save(image)
            for case in kwargs["cases"]: case["image_path"] = str(image)
        namespace["_maybe_generate_images_for_cases"] = repaired
        self.assertTrue(resume_elite_generation(pending[0], self.directory, generate)["success"])
        self.assertEqual(pending_elite_generations(self.directory), [])
        self.assertEqual(calls, ["model"])

    def test_actual_card_image_helper_repairs_missing_file_then_reuses_it(self):
        from io import BytesIO
        from PIL import Image
        stream = BytesIO()
        Image.new("RGB", (2, 2), "blue").save(stream, format="PNG")
        calls = []
        def image(**kwargs):
            calls.append(kwargs)
            return stream.getvalue(), "image/png"
        namespace = dict(os=os, hashlib=hashlib, Path=Path, atomic_write_bytes=atomic_write_bytes,
            PROJECT_ROOT=str(self.directory), ELITE_IDEAS_IMAGE_DIR=str(self.directory),
            _should_generate_elite_ideas_images=lambda: True, _parse_target_size=lambda *args, **kwargs: (2, 2),
            _safe_image_basename=lambda name: name, _generate_elite_idea_image=image,
            _resize_cover_center_png=lambda body, **kwargs: body, _mime_to_ext=lambda mime: ".png")
        source = ast.parse((ROOT / "skill/elite_ideas_extractor.py").read_text(encoding="utf-8"))
        exec(compile(ast.Module(body=[node for node in source.body if getattr(node, "name", None) in {"_maybe_generate_images_for_cards", "_is_valid_elite_image"}],
            type_ignores=[]), str(ROOT / "skill/elite_ideas_extractor.py"), "exec"), namespace)
        cards = [{"meta_idea_name": "original idea", "image_path": "missing.png"}]
        generate = namespace["_maybe_generate_images_for_cards"]
        generate(base_name="user1_first", cards=cards)
        self.assertEqual(len(calls), 1)
        with Image.open(self.directory / cards[0]["image_path"]) as decoded: self.assertEqual(decoded.size, (2, 2))
        generate(base_name="user1_first", cards=cards)
        self.assertEqual(len(calls), 1)


def worker(directory, identity):
    directory = Path(directory)
    os.environ.update(ELITE_IDEAS_DISABLE_SG="1", ELITE_IDEAS_DISABLE_LLM="0")
    def extract(text, **kwargs):
        with (directory / "calls").open("a") as handle: handle.write("generated\n")
        (directory / "entered").touch()
        deadline = time.monotonic() + 10
        while not (directory / "release").exists():
            if time.monotonic() > deadline: raise TimeoutError("parent did not release worker")
            time.sleep(.025)
        return text
    generate = generator_namespace(directory, extract)["process_handout_to_elite_ideas"]
    (directory / (identity + ".ready")).touch()
    result = generate(handout_filename="user1_first_handout.json", output_dir=str(directory))
    (directory / (identity + ".result")).write_text(json.dumps(result))


def crash_worker(directory, stage):
    directory = Path(directory)
    os.environ.update(ELITE_IDEAS_DISABLE_SG="1", ELITE_IDEAS_DISABLE_LLM="0")
    namespace = generator_namespace(directory, lambda *args, **kwargs: "Durable original model output")
    def interrupted(*args, **kwargs):
        (directory / "crash.ready").touch()
        while True: time.sleep(.1)
    namespace["build_db_aligned_payload" if stage == "structure" else "_maybe_generate_images_for_cards"] = interrupted
    namespace["process_handout_to_elite_ideas"](handout_filename="user1_first_handout.json", output_dir=str(directory), user_id=1)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker": worker(sys.argv[2], sys.argv[3])
    elif len(sys.argv) == 4 and sys.argv[1] == "--crash-worker": crash_worker(sys.argv[2], sys.argv[3])
    else: unittest.main()

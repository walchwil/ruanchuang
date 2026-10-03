"""Real route/generator bodies, isolated files; cloud calls replaced, no live clients."""
import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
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
from run.services.sparky_history import _generation_lock, _archive_lock
from skill.briefing_storage import atomic_write_text


def generator_namespace(directory, extract):
    names = {"process_handout_to_elite_ideas", "_process_handout_to_elite_ideas",
             "_resolve_handout_path", "_base_name_from_handout_path", "_handout_to_text"}
    source = ast.parse((ROOT / "skill/elite_ideas_extractor.py").read_text(encoding="utf-8"))
    namespace = dict(os=os, time=time, json=json, Path=Path, HANDOUT_DIR=str(directory),
        PROJECT_ROOT=str(directory), ELITE_IDEAS_OUTPUT_DIR=str(directory),
        _generation_lock=_generation_lock, _archive_lock=_archive_lock,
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


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker": worker(sys.argv[2], sys.argv[3])
    else: unittest.main()

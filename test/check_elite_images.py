"""Actual media helpers and checkpoint recovery; valid PNG substitutes, no cloud clients."""
import ast
from concurrent.futures import ThreadPoolExecutor
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "test")]
from PIL import Image
from check_elite_concurrency import generator_namespace
from run.services.elite_generation import EliteGenerationCheckpoint, resume_elite_generation
from run.services.screenshot_service import atomic_write_bytes


def image_namespace(directory, cloud):
    namespace = generator_namespace(directory, lambda *args, **kwargs: "Original Elite text")
    images = directory / "images"
    images.mkdir(exist_ok=True)
    namespace.update(hashlib=hashlib, ELITE_IDEAS_IMAGE_DIR=str(images), atomic_write_bytes=atomic_write_bytes,
        _should_generate_elite_ideas_images=lambda: True, _generate_elite_idea_image=cloud)
    names = {"_maybe_generate_images_for_cards", "_maybe_generate_images_for_cases", "_is_valid_elite_image",
        "_safe_image_basename", "_parse_target_size", "_mime_to_ext", "_resize_cover_center_png", "_fallback_pattern_png"}
    source = ast.parse((ROOT / "skill/elite_ideas_extractor.py").read_text(encoding="utf-8"))
    exec(compile(ast.Module(body=[node for node in source.body if getattr(node, "name", None) in names], type_ignores=[]),
        str(ROOT / "skill/elite_ideas_extractor.py"), "exec"), namespace)
    def payload(text):
        return {"elite_idea_cards": [{"card_index": i, "meta_idea_name": f"idea-{i}"} for i in range(2)],
            "elite_idea_cases": [{"card_index": i, "case_title": f"case-{i}-{j}", "case_content": "Original case"}
                for i in range(2) for j in range(2)], "external_resources": []}
    namespace["build_db_aligned_payload"] = payload
    return namespace


def png(color="blue"):
    stream = BytesIO()
    Image.new("RGB", (2, 2), color).save(stream, format="PNG")
    return stream.getvalue()


def recorded_cloud(directory, interrupt=False):
    calls = directory / "image-calls.jsonl"
    def cloud(*, prompt, model):
        recorded = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
        kind = "case" if "案例标题" in prompt else "card"
        if interrupt and kind == "case" and sum(row["kind"] == "case" for row in recorded) == 1:
            (directory / "image.ready").touch()
            while True: time.sleep(.1)
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        duplicate = any(row["prompt"] == digest for row in recorded)
        with calls.open("a", encoding="utf-8") as handle: handle.write(json.dumps({"kind": kind, "prompt": digest}) + "\n")
        return png("red" if duplicate else "blue"), "image/png"
    return cloud


class EliteImagesCheck(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="elite-images-", dir=ROOT / "data/test")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        environment = patch.dict(os.environ, {"ELITE_IDEAS_T2I_OUT_SIZE": "2x2", "ELITE_IDEAS_DISABLE_LLM": "0", "ELITE_IDEAS_DISABLE_SG": "1"})
        environment.start()
        self.addCleanup(environment.stop)

    def test_failed_binary_flush_preserves_previous_image_and_cleans_temporary(self):
        path = self.directory / "original.png"
        original = png()
        path.write_bytes(original)
        with patch("os.fsync", side_effect=OSError("interrupted flush")), self.assertRaises(OSError):
            atomic_write_bytes(path, png("red"))
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()), ["original.png"])

    def test_concurrent_binary_commits_never_share_a_temporary_file(self):
        path = self.directory / "shared.png"
        blue, red = png(), png("red")
        barrier = threading.Barrier(2)
        replace = os.replace
        temporaries = []
        def overlap(source, target):
            if str(source) not in temporaries:
                temporaries.append(str(source))
                barrier.wait(timeout=3)
            return replace(source, target)
        with patch("os.replace", overlap), ThreadPoolExecutor(2) as pool:
            writes = [pool.submit(atomic_write_bytes, path, body) for body in (blue, red)]
            for write in writes: write.result(timeout=5)
        self.assertIn(path.read_bytes(), (blue, red))
        self.assertEqual(len(set(temporaries)), 2)
        with Image.open(path) as decoded: decoded.load()
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()), ["shared.png"])

    def test_permanent_binary_replacement_denial_preserves_original(self):
        path = self.directory / "original.png"
        original = png()
        path.write_bytes(original)
        with patch("os.replace", side_effect=PermissionError("persistent denial")), self.assertRaises(PermissionError):
            atomic_write_bytes(path, png("red"))
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()), ["original.png"])

    def test_corrupt_card_and_case_images_are_repaired_then_reused(self):
        calls = []
        def cloud(**kwargs):
            calls.append(kwargs)
            return png(), "image/png"
        namespace = image_namespace(self.directory, cloud)
        for kind in ("cards", "cases"):
            broken = self.directory / "images" / f"broken-{kind}.png"
            broken.write_bytes(b"\x89PNG\r\n\x1a\ntruncated")
            item = {"image_path": str(broken), "meta_idea_name": "Original idea", "case_title": "Original case", "case_content": "Original text"}
            generate = namespace[f"_maybe_generate_images_for_{kind}"]
            generate(base_name="user1_original", **{kind: [item]})
            with Image.open(self.directory / item["image_path"]) as image: image.load()
            generate(base_name="user1_original", **{kind: [item]})
        self.assertEqual(len(calls), 2)

    def test_killed_image_batch_reuses_first_committed_case_and_preserves_pixels(self):
        (self.directory / "user1_first_handout.json").write_text('{"meta": {"title": "Original lecture"}}', encoding="utf-8")
        process = subprocess.Popen([sys.executable, __file__, "--image-worker", str(self.directory)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 8
            while not (self.directory / "image.ready").exists():
                if process.poll() is not None: self.fail("Image worker exited before interruption")
                if time.monotonic() > deadline: self.fail("Image worker did not reach second case")
                time.sleep(.025)
        finally:
            process.kill()
            process.communicate(timeout=5)
        checkpoint = EliteGenerationCheckpoint(self.directory / "user1_first_elite_ideas_db.json")
        self.assertFalse(checkpoint.output.exists())
        namespace = image_namespace(self.directory, recorded_cloud(self.directory))
        def forbidden(*args, **kwargs): raise AssertionError("Primary/structure model repeated")
        namespace.update(extract_elite_ideas=forbidden, build_db_aligned_payload=forbidden)
        result = resume_elite_generation(checkpoint.path.name, self.directory, namespace["process_handout_to_elite_ideas"])
        self.assertTrue(result["success"], result)
        calls = [json.loads(line) for line in (self.directory / "image-calls.jsonl").read_text().splitlines()]
        self.assertEqual(len(calls), 6)
        self.assertEqual(len({row["prompt"] for row in calls}), 6)
        self.assertTrue(checkpoint.read()["complete"])
        for item in result["db_aligned_payload"]["elite_idea_cards"] + result["db_aligned_payload"]["elite_idea_cases"]:
            with Image.open(self.directory / item["image_path"]) as image:
                image.load()
                self.assertEqual(image.getpixel((0, 0)), (0, 0, 255, 255))

    def test_invalid_cloud_case_bytes_use_the_existing_valid_fallback(self):
        namespace = image_namespace(self.directory, lambda **kwargs: (b"not an image", "image/png"))
        case = {"case_title": "Original case", "case_content": "Original body"}
        namespace["_maybe_generate_images_for_cases"](base_name="user1_first", cases=[case])
        with Image.open(self.directory / case["image_path"]) as image:
            image.verify()
        with Image.open(self.directory / case["image_path"]) as image:
            image.load()
            self.assertEqual(image.size, (2, 2))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--image-worker":
        directory = Path(sys.argv[2])
        os.environ.update(ELITE_IDEAS_T2I_OUT_SIZE="2x2", ELITE_IDEAS_DISABLE_LLM="0", ELITE_IDEAS_DISABLE_SG="1")
        image_namespace(directory, recorded_cloud(directory, interrupt=True))["process_handout_to_elite_ideas"](
            handout_filename="user1_first_handout.json", output_dir=str(directory), user_id=1)
    else: unittest.main()

"""Backup restore, object verification and safe retention using real files on D."""
from datetime import datetime, timedelta
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from DB.backup import create_backup, verify_backup, restore_backup, sqlite_snapshot, paused_compose
from DB.object_archive import ObjectArchive
from DB.storage_maintenance import retention_plan, rotate_backups


class StorageCheck(unittest.TestCase):
    def setUp(self):
        self.files = tempfile.TemporaryDirectory(prefix="server-storage-", dir=ROOT / "data/test")
        self.addCleanup(self.files.cleanup)
        self.root = Path(self.files.name)
        (self.root / "data/jobs").mkdir(parents=True)
        (self.root / "data/jobs/request.json").write_text('{"owner":1,"question":"why"}')
        (self.root / "data/jobs/input.pending").write_bytes(b"unique interrupted input")
        (self.root / "data/test").mkdir()
        (self.root / "data/test/ignored").write_bytes(b"scratch")
        (self.root / ".env").write_text("private-key-never-in-backup")
        self.database = self.root / "data/learning.db"
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE facts(id INTEGER PRIMARY KEY, answer TEXT)")
            db.execute("INSERT INTO facts VALUES (1, 'preserved answer')")
            db.commit()

    def backup(self, stamp=datetime(2026, 10, 4)):
        path = self.root / "backups" / ("learning-backup-" + stamp.strftime("%Y%m%dT%H%M%S%fZ") + ".tar.gz")
        return create_backup(self.root, path, lambda target: sqlite_snapshot(self.database, target), "sqlite")

    def test_restore_recovers_database_files_and_unique_pending_without_keys_or_scratch(self):
        backup = self.backup()
        manifest = verify_backup(backup)
        self.assertEqual({record["path"] for record in manifest["files"]},
            {"database/database.sqlite", "data/jobs/request.json", "data/jobs/input.pending"})
        restored = restore_backup(backup, self.root / "restored")
        with closing(sqlite3.connect(restored / "database/database.sqlite")) as db:
            self.assertEqual(db.execute("SELECT answer FROM facts").fetchone()[0], "preserved answer")
        self.assertEqual((restored / "data/jobs/input.pending").read_bytes(), b"unique interrupted input")
        with self.assertRaises(ValueError): restore_backup(backup, restored)

    def test_corrupt_member_rejected_before_any_restore(self):
        original = self.backup()
        corrupted = self.root / "corrupted.tar.gz"
        with tarfile.open(original) as source, tarfile.open(corrupted, "w:gz") as target:
            for member in source.getmembers():
                body = source.extractfile(member).read()
                if member.name == "data/jobs/request.json": body = b"changed"
                member.size = len(body)
                target.addfile(member, io.BytesIO(body))
        with self.assertRaises(ValueError): restore_backup(corrupted, self.root / "never-created")
        self.assertFalse((self.root / "never-created").exists())

    def test_unsafe_archive_member_rejected(self):
        path = self.root / "unsafe.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            for name in ("manifest.json", "../escape"):
                item = tarfile.TarInfo(name)
                item.size = 2
                archive.addfile(item, io.BytesIO(b"{}"))
        with self.assertRaises(ValueError): verify_backup(path)

    def test_local_content_addressed_object_round_trip_and_corruption(self):
        archive = ObjectArchive(directory=self.root / "objects")
        backup = self.backup()
        receipt = archive.put_verified(backup)
        target = self.root / "object-restored.tar.gz"
        archive.restore(receipt, target)
        verify_backup(target)
        (self.root / "objects" / receipt["key"]).write_bytes(b"broken")
        with self.assertRaises(ValueError): archive.restore(receipt, self.root / "not-committed")
        self.assertFalse((self.root / "not-committed").exists())
        self.assertTrue(backup.exists())

    def test_s3_version_receipt_and_readback_are_verified(self):
        class S3:
            def upload_file(self, path, bucket, key, **kwargs): self.body = Path(path).read_bytes()
            def head_object(self, **kwargs): return {"VersionId": "immutable-version"}
            def download_file(self, bucket, key, path, ExtraArgs):
                self.version = ExtraArgs["VersionId"]
                Path(path).write_bytes(self.body)
        client = S3()
        archive = ObjectArchive(client=client, bucket="test")
        receipt = archive.put_verified(self.backup())
        self.assertEqual(receipt["object_version"], "immutable-version")
        self.assertEqual(client.version, "immutable-version")

    def test_retention_keeps_daily_weekly_and_unknown_archives_and_all_user_facts(self):
        backups = [self.backup(datetime(2026, 10, 4) - timedelta(days=i)) for i in range(20)]
        unknown = self.root / "backups/learning-backup-unknown.tar.gz"
        unknown.write_bytes(b"retain for repair")
        plan = retention_plan(self.root / "backups", 3, 2)
        self.assertGreater(len(plan), 0)
        rotate_backups(self.root / "backups", daily=3, weekly=2)
        self.assertTrue(backups[0].exists())
        self.assertTrue(unknown.exists())
        self.assertTrue((self.root / "data/jobs/input.pending").exists())
        for path in (self.root / "backups").glob("*.tar.gz"):
            if path != unknown: verify_backup(path)

    def test_compose_resume_uses_only_previously_running_writers_after_failure(self):
        calls = []
        with patch("DB.backup.subprocess.check_output", return_value="learning_db\nlearning_api\n"), \
            patch("DB.backup.subprocess.run", side_effect=lambda args, **kwargs: calls.append(args)):
            with self.assertRaises(OSError):
                with paused_compose(self.root): raise OSError("snapshot failed")
        self.assertEqual(calls[-2][-2:], ["stop", "learning_api"])
        self.assertEqual(calls[-1][-2:], ["start", "learning_api"])
        self.assertNotIn("oppo_edu_app", calls[-1])

    def test_upload_paths_never_overwrite_same_named_inputs_and_low_disk_is_retryable(self):
        from concurrent.futures import ThreadPoolExecutor
        from fastapi import HTTPException
        from run.services.upload_service import save_upload
        uploads = self.root / "data/uploads"
        def upload(body): return Path(save_upload(io.BytesIO(body), "../../lesson.pdf", uploads))
        with ThreadPoolExecutor(max_workers=2) as pool:
            paths = list(pool.map(upload, (b"first owner", b"second owner")))
        self.assertNotEqual(paths[0], paths[1])
        self.assertEqual([p.read_bytes() for p in paths], [b"first owner", b"second owner"])
        self.assertTrue(all(p.resolve().is_relative_to(uploads.resolve()) and p.name == "lesson.pdf" for p in paths))
        with patch("run.services.storage_capacity.shutil.disk_usage") as disk:
            disk.return_value.free = 0
            with self.assertRaises(HTTPException) as raised: upload(b"pending phone input")
        self.assertEqual(raised.exception.status_code, 507)
        self.assertEqual(paths[0].read_bytes(), b"first owner")


if __name__ == "__main__": unittest.main()

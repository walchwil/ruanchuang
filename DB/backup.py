"""Self-contained relational/file backups; verify and restore into an empty directory.

Compose mode pauses the two writers and always resumes only previously running
services. Local mode requires writers to be stopped explicitly (--quiesced).
"""
import argparse
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import io
import json
from pathlib import Path, PurePosixPath
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from DB.object_archive import ObjectArchive, file_digest


def sqlite_snapshot(source, target):
    with closing(sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(target)) as snapshot:
            original.backup(snapshot)
            if snapshot.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("SQLite snapshot failed integrity verification")


@contextmanager
def paused_compose(root):
    base = ["docker", "compose", "--project-directory", str(root), "-f", str(Path(root) / "compose.yaml")]
    running = subprocess.check_output(base + ["ps", "--status", "running", "--services"], text=True).splitlines()
    writers = [service for service in ("oppo_edu_app", "learning_api") if service in running]
    if "learning_db" not in running: raise RuntimeError("MySQL Compose service is not running")
    try:
        if writers: subprocess.run(base + ["stop", *writers], check=True)
        yield base
    finally:
        if writers: subprocess.run(base + ["start", *writers], check=True)


def mysql_snapshot(compose, target):
    command = 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -uroot --single-transaction --routines --events --triggers --hex-blob --set-gtid-purged=OFF --no-tablespaces "$MYSQL_DATABASE"'
    with Path(target).open("wb") as stream:
        subprocess.run(compose + ["exec", "-T", "learning_db", "sh", "-c", command], stdout=stream, check=True)
    if Path(target).stat().st_size == 0: raise ValueError("Empty MySQL dump")


def create_backup(root, destination, snapshot, database_kind):
    root, destination = Path(root).resolve(), Path(destination).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists(): raise FileExistsError("Backup destination already exists")
    pending = destination.with_suffix(destination.suffix + ".pending")
    records = []
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix="snapshot-") as temporary:
        database = Path(temporary) / ("database.sqlite" if database_kind == "sqlite" else "database.sql")
        snapshot(database)
        with tarfile.open(pending, "w:gz") as archive:
            paths = [(database, f"database/{database.name}")]
            for path in sorted((root / "data").rglob("*")):
                relative = path.relative_to(root)
                if relative.parts[1:2] == ("test",) or path.suffix == ".lock" or relative.as_posix() in {
                    "data/learning.db", "data/learning.db-wal", "data/learning.db-shm"}:
                    continue
                if relative.as_posix() == "data/development-jwt.key": continue
                if path.is_symlink(): raise ValueError("Backup refuses symlinked data")
                if path.is_file(): paths.append((path, relative.as_posix()))
            for path, name in paths:
                record = {"path": name, "size": path.stat().st_size, "sha256": file_digest(path)}
                archive.add(path, arcname=name, recursive=False)
                if file_digest(path) != record["sha256"]: raise ValueError("Writers changed data during backup")
                records.append(record)
            manifest = json.dumps({"version": 1, "database": database_kind, "files": records}, sort_keys=True).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(manifest)
            archive.addfile(info, io.BytesIO(manifest))
    verify_backup(pending)
    pending.replace(destination)
    return destination


def verify_backup(path):
    import hashlib
    with tarfile.open(path, "r:gz") as archive:
        members = archive.getmembers()
        names = [item.name for item in members]
        if len(set(names)) != len(names) or "manifest.json" not in names:
            raise ValueError("Invalid backup member catalogue")
        for item in members:
            name = PurePosixPath(item.name)
            if not item.isfile() or name.is_absolute() or ".." in name.parts or "\\" in item.name or ":" in item.name:
                raise ValueError("Unsafe backup member")
        manifest = json.load(archive.extractfile("manifest.json"))
        if manifest.get("version") != 1 or manifest.get("database") not in {"sqlite", "mysql"}:
            raise ValueError("Unknown backup protocol")
        if set(names) != {"manifest.json", *(record["path"] for record in manifest["files"])}:
            raise ValueError("Backup manifest does not cover all files")
        for record in manifest["files"]:
            member = archive.getmember(record["path"])
            digest = hashlib.sha256()
            with archive.extractfile(member) as stream:
                while chunk := stream.read(1024 * 1024): digest.update(chunk)
            if member.size != record["size"] or digest.hexdigest() != record["sha256"]:
                raise ValueError("Backup content hash mismatch")
        return manifest


def restore_backup(path, destination):
    manifest = verify_backup(path)
    destination = Path(destination).resolve()
    if destination.exists() and any(destination.iterdir()):
        raise ValueError("Restore requires an empty directory; running data is never overwritten")
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, "r:gz") as archive:
        archive.extractall(destination, filter="data")
    if manifest["database"] == "sqlite":
        with closing(sqlite3.connect(destination / "database/database.sqlite")) as db:
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Restored database integrity failed")
    return destination


def main():
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["compose", "local"], default="local")
    parser.add_argument("--directory", type=Path, default=ROOT / "backups")
    parser.add_argument("--sqlite", type=Path, default=ROOT / "data/learning.db")
    parser.add_argument("--quiesced", action="store_true")
    parser.add_argument("--verify", type=Path)
    parser.add_argument("--restore", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--upload", action="store_true")
    args = parser.parse_args()
    if args.verify:
        result = verify_backup(args.verify)
        print(f"Verified {len(result['files'])} files")
        return
    if args.restore:
        if not args.output: parser.error("--restore requires --output")
        print(restore_backup(args.restore, args.output))
        return
    destination = args.directory / ("learning-backup-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + ".tar.gz")
    import os
    if os.getenv("SERVER_WORKER_MODE", "local") == "shared" and not args.quiesced:
        parser.error("Stop writers on every host first; --quiesced confirms that shared-volume requirement")
    if args.mode == "compose":
        with paused_compose(ROOT) as compose:
            create_backup(ROOT, destination, lambda path: mysql_snapshot(compose, path), "mysql")
    else:
        if not args.quiesced: parser.error("Stop local writers first, then pass --quiesced")
        create_backup(ROOT, destination, lambda path: sqlite_snapshot(args.sqlite, path), "sqlite")
    if args.upload:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        receipt = ObjectArchive().put_verified(destination)
        destination.with_suffix(".receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    print(f"Verified backup: {destination}")


if __name__ == "__main__": main()

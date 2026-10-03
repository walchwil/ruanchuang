"""Inspect storage and rotate verified self-contained backups; never delete user facts."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from DB.backup import verify_backup
from DB.object_archive import file_digest, ObjectArchive


def inventory(root):
    root = Path(root).resolve()
    volumes = {}
    for name in ("data", "chroma_db", "backups", "archive_objects"):
        directory = root / name
        count = size = 0
        for path in directory.rglob("*"):
            if path.is_file() and not path.is_symlink() and "test" not in path.relative_to(directory).parts[:1]:
                count += 1
                size += path.stat().st_size
        volumes[name] = {"files": count, "bytes": size}
    disk = shutil.disk_usage(root)
    return {"volumes": volumes, "disk_free_bytes": disk.free, "disk_total_bytes": disk.total}


def retention_plan(directory, daily=14, weekly=12):
    if daily < 1 or weekly < 1: raise ValueError("At least one daily and weekly backup must be retained")
    directory = Path(directory).resolve()
    backups = sorted((p for p in directory.glob("learning-backup-*.tar.gz") if p.is_file() and not p.is_symlink()),
        key=lambda path: path.name, reverse=True)
    valid = []
    for path in backups:
        try:
            timestamp = datetime.strptime(path.name.removeprefix("learning-backup-").removesuffix(".tar.gz"), "%Y%m%dT%H%M%S%fZ")
            verify_backup(path)
            valid.append((path, timestamp))
        except (ValueError, OSError, KeyError):
            continue  # Unrecognized/damaged archives require investigation, never automatic deletion.
    keep = {path for path, _ in valid[:daily]}
    weeks = set()
    for path, timestamp in valid:
        week = timestamp.isocalendar()[:2]
        if week not in weeks and len(weeks) < weekly:
            keep.add(path)
            weeks.add(week)
    return [path for path, _ in valid if path not in keep]


def rotate_backups(directory, *, daily=14, weekly=12, remote=None):
    directory = Path(directory).resolve()
    plan = retention_plan(directory, daily, weekly)
    if remote:
        eligible = []
        for path in sorted(directory.glob("learning-backup-*.tar.gz"), reverse=True):
            receipt_path = path.with_suffix(".receipt.json")
            if not receipt_path.exists(): continue
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            digest = file_digest(path)
            if receipt.get("sha256") != digest or receipt.get("key") != f"sha256/{digest[:2]}/{digest}": continue
            eligible.append((path, receipt))
        # Local backups that have never reached S3 cannot replace the last remote backups.
        anchors = eligible[:daily]
        weeks = set()
        for path, receipt in eligible:
            stamp = datetime.strptime(path.name.removeprefix("learning-backup-").removesuffix(".tar.gz"), "%Y%m%dT%H%M%S%fZ")
            week = stamp.isocalendar()[:2]
            if week not in weeks and len(weeks) < weekly:
                anchors.append((path, receipt))
                weeks.add(week)
        if not anchors: return []
        with tempfile.TemporaryDirectory(dir=directory, prefix="retention-verify-") as temporary:
            restored = Path(temporary) / "latest.tar.gz"
            remote.restore(anchors[0][1], restored)
            verify_backup(restored)
        anchor_paths = {path for path, _ in anchors}
        anchor_keys = {receipt["key"] for _, receipt in anchors}
        eligible_paths = {path for path, _ in eligible}
        plan = [path for path in plan if path in eligible_paths and path not in anchor_paths]
    for path in plan:
        if path.resolve().parent != directory: raise ValueError("Backup path escapes its directory")
        receipt_path = path.with_suffix(".receipt.json")
        if remote:
            if not receipt_path.exists(): continue
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            if receipt.get("sha256") != file_digest(path): continue
            if not receipt.get("object_version") and receipt["key"] in anchor_keys: continue
            # Retiring a backup deletes only its exact recorded object version.
            kwargs = {"Bucket": remote.bucket, "Key": receipt["key"]}
            if receipt.get("object_version"): kwargs["VersionId"] = receipt["object_version"]
            remote.client.delete_object(**kwargs)
        path.unlink()
        receipt_path.unlink(missing_ok=True)
    return plan


def configure_bucket(archive):
    from botocore.exceptions import ClientError
    try:
        archive.client.head_bucket(Bucket=archive.bucket)
    except ClientError as error:
        if str(error.response["Error"]["Code"]) not in {"404", "NoSuchBucket"}: raise
        region = archive.client.meta.region_name
        kwargs = {"Bucket": archive.bucket}
        if region != "us-east-1": kwargs["CreateBucketConfiguration"] = {"LocationConstraint": region}
        archive.client.create_bucket(**kwargs)
    archive.client.put_bucket_versioning(Bucket=archive.bucket, VersioningConfiguration={"Status": "Enabled"})
    archive.client.put_bucket_encryption(Bucket=archive.bucket, ServerSideEncryptionConfiguration={"Rules": [{
        "ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]})
    archive.client.put_bucket_lifecycle_configuration(Bucket=archive.bucket, LifecycleConfiguration={"Rules": [{
        "ID": "retired-versions-and-interrupted-uploads", "Status": "Enabled", "Filter": {"Prefix": "sha256/"},
        "NoncurrentVersionExpiration": {"NoncurrentDays": 30}, "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}}]})


def main():
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=ROOT / "backups")
    parser.add_argument("--keep-daily", type=int, default=14)
    parser.add_argument("--keep-weekly", type=int, default=12)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--remote", action="store_true")
    parser.add_argument("--configure-bucket", action="store_true")
    args = parser.parse_args()
    if args.configure_bucket:
        configure_bucket(ObjectArchive())
        print("Archive bucket versioning/encryption/lifecycle configured")
        return
    plan = retention_plan(args.directory, args.keep_daily, args.keep_weekly)
    if args.apply:
        rotate_backups(args.directory, daily=args.keep_daily, weekly=args.keep_weekly,
            remote=ObjectArchive() if args.remote else None)
    print(json.dumps({**inventory(ROOT), "retired_backups": [path.name for path in plan], "applied": args.apply}))


if __name__ == "__main__": main()

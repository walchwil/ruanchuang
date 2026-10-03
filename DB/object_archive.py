"""Content-addressed, verified backup objects in S3/MinIO or a local D: directory."""
import hashlib
import os
from pathlib import Path
import shutil
import tempfile


def file_digest(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while chunk := stream.read(1024 * 1024): digest.update(chunk)
    return digest.hexdigest()


class ObjectArchive:
    def __init__(self, *, directory=None, client=None, bucket=None):
        self.directory = Path(directory).resolve() if directory else None
        self.bucket = bucket or os.getenv("ARCHIVE_S3_BUCKET")
        self.client = client
        if self.directory is None and client is None:
            if not self.bucket: raise ValueError("ARCHIVE_S3_BUCKET is required")
            import boto3
            from botocore.config import Config
            self.client = boto3.client("s3", endpoint_url=os.getenv("ARCHIVE_S3_ENDPOINT"),
                region_name=os.getenv("ARCHIVE_S3_REGION", "us-east-1"),
                aws_access_key_id=os.getenv("ARCHIVE_S3_ACCESS_KEY"),
                aws_secret_access_key=os.getenv("ARCHIVE_S3_SECRET_KEY"),
                config=Config(connect_timeout=3, read_timeout=60, retries={"max_attempts": 3},
                    s3={"addressing_style": "path"}))

    def put_verified(self, path):
        path = Path(path)
        digest = file_digest(path)
        key = f"sha256/{digest[:2]}/{digest}"
        if self.directory:
            target = self.directory / key
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
                pending = Path(temporary.name)
                with path.open("rb") as source: shutil.copyfileobj(source, temporary)
                temporary.flush()
                os.fsync(temporary.fileno())
            try:
                if file_digest(pending) != digest: raise ValueError("Archive input changed during upload")
                os.replace(pending, target)
            finally: pending.unlink(missing_ok=True)
            version = None
        else:
            self.client.upload_file(str(path), self.bucket, key, ExtraArgs={"Metadata": {"sha256": digest}})
            version = self.client.head_object(Bucket=self.bucket, Key=key).get("VersionId")
        receipt = {"version": 1, "key": key, "sha256": digest, "size": path.stat().st_size,
            "object_version": version}
        # Read back the bytes. ETag cannot prove multipart-upload content integrity.
        with tempfile.TemporaryDirectory(dir=path.parent, prefix="archive-verify-") as temporary:
            self.restore(receipt, Path(temporary) / "verified")
        return receipt

    def restore(self, receipt, destination):
        digest = receipt.get("sha256", "")
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest) or receipt.get("key") != f"sha256/{digest[:2]}/{digest}" or receipt.get("version") != 1:
            raise ValueError("Invalid object receipt")
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
            pending = Path(temporary.name)
        try:
            if self.directory:
                shutil.copyfile(self.directory / receipt["key"], pending)
            else:
                extra = {"VersionId": receipt["object_version"]} if receipt.get("object_version") else {}
                self.client.download_file(self.bucket, receipt["key"], str(pending), ExtraArgs=extra)
            if pending.stat().st_size != receipt["size"] or file_digest(pending) != digest:
                raise ValueError("Object content verification failed; original retained")
            os.replace(pending, destination)
        finally: pending.unlink(missing_ok=True)

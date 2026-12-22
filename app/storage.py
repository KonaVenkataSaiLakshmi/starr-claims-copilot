"""Object storage for everything that is not a row: originals, page images, OCR cache, analysis documents.

The database keeps keys and hashes only. Two backends share one interface:
  LocalStore  a directory (single host / on-prem pilot)
  S3Store     any S3-compatible service in India (MinIO on-prem, AWS ap-south-1, Azure Blob via S3 gateway)

Key layout (content-addressed where it matters, so identical bytes are stored once):
  originals/<sha256><ext>   the uploaded file, immutable, kept for the regulatory retention period
  pages/<sha256>.jpg        derived JPEG of a rendered page, regenerable from the original -> short TTL
  ocr/<key>.json            derived OCR result, regenerable                                  -> short TTL
  analysis/<claim_id>.json.gz   extracted fields, evidence and page text: the claim's evidence record
"""
from __future__ import annotations

import gzip
import io
import hashlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Iterator, Protocol

BLOB_PREFIX = "blob:"


class BlobStore(Protocol):
    def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None: ...
    def put_file(self, key: str, path: Path) -> None: ...
    def get_bytes(self, key: str) -> bytes: ...
    def get_to_file(self, key: str, path: Path) -> None: ...
    def exists(self, key: str) -> bool: ...
    def delete(self, key: str) -> bool: ...
    def iter(self, prefix: str) -> Iterator[tuple[str, float, int]]: ...        # (key, mtime, size)


def _check_key(key: str) -> str:
    if not key or key.startswith("/") or ".." in key.split("/") or "\\" in key or "\x00" in key:
        raise ValueError(f"unsafe blob key: {key!r}")
    return key


class BlobNotFound(KeyError):
    pass


class LocalStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _p(self, key: str) -> Path:
        return self.root / _check_key(key)

    def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        p = self._p(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".part-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, p)                                   # atomic: readers never see a half-written object
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def put_file(self, key: str, path: Path) -> None:
        p = self._p(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".part-")
        os.close(fd)
        try:
            shutil.copyfile(path, tmp)
            os.replace(tmp, p)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def get_bytes(self, key: str) -> bytes:
        try:
            return self._p(key).read_bytes()
        except FileNotFoundError:
            raise BlobNotFound(key) from None

    def get_to_file(self, key: str, path: Path) -> None:
        if not self._p(key).exists():
            raise BlobNotFound(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self._p(key), path)

    def exists(self, key: str) -> bool:
        return self._p(key).is_file()

    def delete(self, key: str) -> bool:
        try:
            self._p(key).unlink()
            return True
        except FileNotFoundError:
            return False

    def iter(self, prefix: str) -> Iterator[tuple[str, float, int]]:
        base = self.root / prefix
        if not base.exists():
            return
        for p in base.rglob("*"):
            if p.is_file() and not p.name.startswith(".part-"):
                st = p.stat()
                yield str(p.relative_to(self.root)), st.st_mtime, st.st_size


class S3Store:
    def __init__(self, bucket: str, endpoint: str | None = None, region: str | None = None,
                 access_key: str | None = None, secret_key: str | None = None, sse: str | None = None, client=None):
        import boto3
        from botocore.config import Config
        self.bucket, self.sse = bucket, sse
        self.c = client or boto3.client(
            "s3", endpoint_url=endpoint or None, region_name=region or None,
            aws_access_key_id=access_key or None, aws_secret_access_key=secret_key or None,
            config=Config(retries={"max_attempts": 5, "mode": "standard"}, max_pool_connections=32,
                          s3={"addressing_style": "path" if endpoint else "auto"}))

    def _extra(self) -> dict:
        return {"ServerSideEncryption": self.sse} if self.sse else {}

    def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        kw = {"ContentType": content_type} if content_type else {}
        self.c.put_object(Bucket=self.bucket, Key=_check_key(key), Body=data, **kw, **self._extra())

    def put_file(self, key: str, path: Path) -> None:
        self.c.upload_file(str(path), self.bucket, _check_key(key), ExtraArgs=self._extra() or None)

    def get_bytes(self, key: str) -> bytes:
        try:
            return self.c.get_object(Bucket=self.bucket, Key=_check_key(key))["Body"].read()
        except self.c.exceptions.NoSuchKey:
            raise BlobNotFound(key) from None

    def get_to_file(self, key: str, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.c.download_file(self.bucket, _check_key(key), str(path))
        except Exception as e:
            if "404" in str(e) or "Not Found" in str(e):
                raise BlobNotFound(key) from None
            raise

    def exists(self, key: str) -> bool:
        try:
            self.c.head_object(Bucket=self.bucket, Key=_check_key(key))
            return True
        except Exception as e:
            if "404" in str(e) or "Not Found" in str(e):
                return False
            raise

    def delete(self, key: str) -> bool:
        self.c.delete_object(Bucket=self.bucket, Key=_check_key(key))
        return True

    def iter(self, prefix: str) -> Iterator[tuple[str, float, int]]:
        for page in self.c.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
            for o in page.get("Contents", []):
                yield o["Key"], o["LastModified"].timestamp(), o["Size"]


class DbStore:
    """Objects kept in the application database (table `blobs`). For hosts with no shared disk and no bucket (Vercel):
    one connection string is all the deployment needs. Bound to the Repo after it is created (`bind`)."""
    def __init__(self):
        self.repo = None

    def bind(self, repo) -> None:
        self.repo = repo

    def put_bytes(self, key: str, data: bytes, content_type: str | None = None) -> None:
        self.repo.blob_put(_check_key(key), data, content_type or "")

    def put_file(self, key: str, path: Path) -> None:
        self.put_bytes(key, Path(path).read_bytes())

    def get_bytes(self, key: str) -> bytes:
        d = self.repo.blob_get(_check_key(key))
        if d is None:
            raise BlobNotFound(key)
        return d

    def get_to_file(self, key: str, path: Path) -> None:
        data = self.get_bytes(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def exists(self, key: str) -> bool:
        return self.repo.blob_exists(_check_key(key))

    def delete(self, key: str) -> bool:
        return self.repo.blob_delete(_check_key(key))

    def iter(self, prefix: str) -> Iterator[tuple[str, float, int]]:
        yield from self.repo.blob_iter(prefix)


def make_store(settings) -> BlobStore:
    if settings.blob_backend == "db":
        return DbStore()
    if settings.blob_backend == "s3":
        if not settings.s3_bucket:
            raise ValueError("BLOB_BACKEND=s3 needs S3_BUCKET")
        return S3Store(settings.s3_bucket, settings.s3_endpoint, settings.s3_region, settings.s3_access_key,
                       settings.s3_secret_key, settings.s3_sse)
    return LocalStore(settings.blob_dir)


# ------------------------------------------------------------------------------ helpers
def sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ingest_original(store: BlobStore, path: Path) -> str:
    """Store an uploaded file by content hash and return its reference. Identical bytes are stored once."""
    ext = path.suffix.lower() if path.suffix.lower() in {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff"} else ".bin"
    key = f"originals/{sha256_path(path)}{ext}"
    if not store.exists(key):
        store.put_file(key, path)
    return BLOB_PREFIX + key


def materialize(store: BlobStore, ref: str, scratch: Path, n: int = 0) -> Path:
    """A file reference is either `blob:<key>` (fetched into scratch) or a plain local path (CLI evals)."""
    if not ref.startswith(BLOB_PREFIX):
        return Path(ref)
    key = ref[len(BLOB_PREFIX):]
    dest = scratch / "in" / f"{n:03d}-{Path(key).name}"
    store.get_to_file(key, dest)
    return dest


def put_json_gz(store: BlobStore, key: str, obj) -> int:
    data = gzip.compress(json.dumps(obj, default=str, separators=(",", ":")).encode(), compresslevel=5)
    store.put_bytes(key, data, "application/gzip")
    return len(data)


def get_json_gz(store: BlobStore, key: str):
    return json.loads(gzip.decompress(store.get_bytes(key)))


# ------------------------------------------------------------------------------ OCR cache
class DirCache:
    """OCR cache on a directory (the default for single-host installs and for reproducible evals)."""
    def __init__(self, path: Path):
        self.path = Path(path)

    def get(self, key: str) -> str | None:
        f = self.path / f"{key}.json"
        return f.read_text() if f.exists() else None

    def put(self, key: str, text: str) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        tmp = self.path / f".{key}.{os.getpid()}.tmp"
        tmp.write_text(text)
        os.replace(tmp, self.path / f"{key}.json")


class BlobCache:
    """OCR cache in the object store (shared by every worker replica; expires by TTL in retention)."""
    def __init__(self, store: BlobStore, prefix: str = "ocr/"):
        self.store, self.prefix = store, prefix

    def get(self, key: str) -> str | None:
        try:
            return self.store.get_bytes(f"{self.prefix}{key}.json").decode()
        except BlobNotFound:
            return None

    def put(self, key: str, text: str) -> None:
        self.store.put_bytes(f"{self.prefix}{key}.json", text.encode(), "application/json")


def jpeg_of(png_path: Path, quality: int = 80) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    with Image.open(png_path) as im:
        im.convert("RGB").save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def now() -> float:
    return time.time()

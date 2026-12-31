"""Object storage for raw source documents, addressed by SHA-256 (TRD 8.2 step 2)."""

from __future__ import annotations

import asyncio
import os
import re
import tempfile
import uuid
from pathlib import Path
from typing import Any, Protocol

from aegis_kb.errors import DependencyUnavailable, NotFound

_SHA = re.compile(r"^[0-9a-f]{64}$")
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*$")  # no leading dot, slash, drive letter or colon


def raw_key(product_id: uuid.UUID, sha256: str) -> str:
    """raw/<product>/<aa>/<sha256>: content-addressed, so identical files are stored once per product."""
    if not _SHA.match(sha256):
        raise ValueError("not a sha-256 hex digest")
    return f"raw/{product_id}/{sha256[:2]}/{sha256}"


class ObjectStore(Protocol):
    async def put(self, key: str, data: bytes) -> None: ...

    async def get(self, key: str) -> bytes: ...

    async def exists(self, key: str) -> bool: ...

    async def delete(self, key: str) -> None: ...

    async def health(self) -> bool: ...


class LocalObjectStore:
    """Filesystem store with atomic writes. Keys are validated so nothing can escape the root."""

    def __init__(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self._root = root.resolve()  # after mkdir, so Windows 8.3 short names are expanded consistently

    def _path(self, key: str) -> Path:
        # Validated lexically, never by resolving against the filesystem: resolve() races with
        # concurrent directory creation (seen on Windows) and follows symlinks.
        segments = key.split("/")
        if not segments or not all(_SEGMENT.match(s) and s not in (".", "..") for s in segments):
            raise ValueError("object key escapes the storage root")
        return self._root.joinpath(*segments)

    async def put(self, key: str, data: bytes) -> None:
        await asyncio.to_thread(self._put, key, data)

    def _put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        if path.exists():
            return  # content-addressed: same key means same bytes
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            Path(tmp).replace(path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    async def get(self, key: str) -> bytes:
        try:
            return await asyncio.to_thread(self._path(key).read_bytes)
        except FileNotFoundError as exc:
            raise NotFound(f"object {key} not found") from exc

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._path(key).is_file)

    async def delete(self, key: str) -> None:
        await asyncio.to_thread(self._path(key).unlink, True)

    async def health(self) -> bool:
        return self._root.is_dir()


class S3ObjectStore:
    """S3-compatible store (OCI Object Storage or MinIO). boto3 is synchronous, so calls run in threads."""

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str | None,
        access_key: str | None,
        secret_key: str | None,
        region: str = "us-east-1",
        client: Any = None,
    ) -> None:
        import boto3
        from botocore.config import Config

        self._bucket = bucket
        self._s3 = client or boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
            config=Config(
                retries={"max_attempts": 3, "mode": "standard"},
                s3={"addressing_style": "path"},
                connect_timeout=5,  # boto's default is 60 s: a dead store must not stall ingestion for minutes
                read_timeout=30,
            ),
        )

    async def ensure_bucket(self) -> None:
        def run() -> None:
            try:
                self._s3.head_bucket(Bucket=self._bucket)
            except Exception:
                self._s3.create_bucket(Bucket=self._bucket)

        await asyncio.to_thread(run)

    async def put(self, key: str, data: bytes) -> None:
        await self._call(self._s3.put_object, Bucket=self._bucket, Key=key, Body=data)

    async def get(self, key: str) -> bytes:
        from botocore.exceptions import ClientError

        def run() -> bytes:
            try:
                return bytes(self._s3.get_object(Bucket=self._bucket, Key=key)["Body"].read())
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                    raise NotFound(f"object {key} not found") from exc
                raise

        try:
            return await asyncio.to_thread(run)
        except NotFound:
            raise
        except Exception as exc:
            raise DependencyUnavailable(f"object store read failed: {type(exc).__name__}") from exc

    async def exists(self, key: str) -> bool:
        from botocore.exceptions import ClientError

        def run() -> bool:
            try:
                self._s3.head_object(Bucket=self._bucket, Key=key)
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                    return False
                raise
            return True

        try:
            return await asyncio.to_thread(run)
        except Exception as exc:
            raise DependencyUnavailable(f"object store read failed: {type(exc).__name__}") from exc

    async def delete(self, key: str) -> None:
        await self._call(self._s3.delete_object, Bucket=self._bucket, Key=key)

    async def health(self) -> bool:
        try:
            await asyncio.to_thread(self._s3.head_bucket, Bucket=self._bucket)
        except Exception:
            return False
        return True

    @staticmethod
    async def _call(fn: Any, **kw: Any) -> Any:
        try:
            return await asyncio.to_thread(fn, **kw)
        except Exception as exc:
            raise DependencyUnavailable(f"object store write failed: {type(exc).__name__}") from exc


class MemoryObjectStore:
    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}

    async def put(self, key: str, data: bytes) -> None:
        self.data.setdefault(key, data)

    async def get(self, key: str) -> bytes:
        try:
            return self.data[key]
        except KeyError as exc:
            raise NotFound(f"object {key} not found") from exc

    async def exists(self, key: str) -> bool:
        return key in self.data

    async def delete(self, key: str) -> None:
        self.data.pop(key, None)

    async def health(self) -> bool:
        return True

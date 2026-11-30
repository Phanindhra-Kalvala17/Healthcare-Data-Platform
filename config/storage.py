"""Storage for the data lake: a local folder or an S3 prefix, behind one small interface.

`open_store("data")` or `open_store(Path(...))` -> LocalStore (Phase 1 behaviour, used by tests).
`open_store("s3://bucket/prefix")`           -> S3Store, using clients from config.aws (real AWS or MiniStack).

Keys are always '/'-separated and relative to the store root, e.g. "bronze/patients/abc.parquet".
"""
import io
import json
import os
from pathlib import Path

import pandas as pd


class LocalStore:
    def __init__(self, root):
        self.root = Path(root)

    @property
    def uri(self) -> str:
        return str(self.root)

    def child(self, name: str) -> "LocalStore":
        return LocalStore(self.root / name)

    def exists(self, key: str) -> bool:
        return (self.root / key).is_file()

    def read_bytes(self, key: str) -> bytes:
        return (self.root / key).read_bytes()

    def write_bytes(self, key: str, data: bytes) -> None:
        """Write via temp file + rename so a crash never leaves a half-written file behind."""
        target = self.root / key
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)

    def list(self, prefix: str = "", suffix: str = "") -> list[str]:
        base = self.root / prefix
        if not base.is_dir():
            return []
        keys = (p.relative_to(self.root).as_posix() for p in base.rglob("*") if p.is_file())
        return sorted(k for k in keys if k.endswith(suffix) and not k.endswith(".tmp"))


class S3Store:
    """S3 PutObject is atomic, so no temp-file dance is needed. Encryption is the bucket default (SSE-KMS)."""

    def __init__(self, uri: str, client=None):
        bucket, _, prefix = uri.removeprefix("s3://").partition("/")
        self.bucket, self.prefix = bucket, prefix.strip("/")
        if client is None:
            from config import aws
            client = aws.client("s3")
        self.s3 = client

    @property
    def uri(self) -> str:
        return f"s3://{self.bucket}/{self.prefix}".rstrip("/")

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def child(self, name: str) -> "S3Store":
        return S3Store(f"{self.uri}/{name}", client=self.s3)

    def exists(self, key: str) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=self._key(key))
            return True
        except self.s3.exceptions.ClientError as exc:
            if exc.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def read_bytes(self, key: str) -> bytes:
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=self._key(key))["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            raise FileNotFoundError(f"{self.uri}/{key}") from None

    def write_bytes(self, key: str, data: bytes) -> None:
        self.s3.put_object(Bucket=self.bucket, Key=self._key(key), Body=data)

    def list(self, prefix: str = "", suffix: str = "") -> list[str]:
        root = f"{self.prefix}/" if self.prefix else ""
        keys = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=root + prefix):
            keys += [o["Key"][len(root):] for o in page.get("Contents", [])]
        return sorted(k for k in keys if k.endswith(suffix))


def open_store(location):
    if isinstance(location, (LocalStore, S3Store)):
        return location
    if str(location).startswith("s3://"):
        return S3Store(str(location))
    return LocalStore(location)


def read_json(store, key: str, default=None):
    return json.loads(store.read_bytes(key)) if store.exists(key) else default


def write_json(store, key: str, obj, indent=1) -> None:
    store.write_bytes(key, json.dumps(obj, indent=indent, default=str).encode())


def read_parquet(store, key: str) -> pd.DataFrame:
    return pd.read_parquet(io.BytesIO(store.read_bytes(key)))


def write_parquet(df: pd.DataFrame, store, key: str) -> None:
    buf = io.BytesIO()
    df.to_parquet(buf, index=False)
    store.write_bytes(key, buf.getvalue())


def append_line(store, key: str, line: str) -> None:
    # S3 has no append: read-modify-write. Safe because runs are serialized (Lambda reserved concurrency = 1).
    existing = store.read_bytes(key) if store.exists(key) else b""
    store.write_bytes(key, existing + line.encode() + b"\n")

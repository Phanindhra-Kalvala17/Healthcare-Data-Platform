"""Bronze: land source files as-is (all values kept as raw strings) plus lineage columns.

Idempotent: a file whose content hash is already in the manifest is skipped, so re-running is safe.
Works on a local folder or an S3 prefix (config/storage.py).
"""
import hashlib
import io
import json
import logging

import pandas as pd

from config.storage import open_store, read_json, read_parquet, write_json, write_parquet
from healthcare_models.schemas import SOURCE_FILES

log = logging.getLogger(__name__)

READERS = {
    ".csv": lambda b: pd.read_csv(io.BytesIO(b), dtype=str, keep_default_na=False),
    ".json": lambda b: pd.DataFrame(json.loads(b)),
    ".parquet": lambda b: pd.read_parquet(io.BytesIO(b)),
}
MANIFEST = "bronze/_manifest.json"


def read_bronze(data_dir, table: str) -> pd.DataFrame:
    store = open_store(data_dir)
    files = store.list(f"bronze/{table}/", ".parquet")
    return pd.concat([read_parquet(store, k) for k in files], ignore_index=True) if files else pd.DataFrame()


def _source_files(landing, table: str) -> list[str]:
    stem = SOURCE_FILES[table].rsplit(".", 1)[0]
    return [k for k in landing.list() if k.rsplit("/", 1)[-1].rsplit(".", 1)[0] == stem
            and "." + k.rsplit(".", 1)[-1] in READERS]


def ingest(landing_dir, data_dir, source_system: str = "synthetic") -> dict[str, int]:
    landing, store = open_store(landing_dir), open_store(data_dir)
    manifest = read_json(store, MANIFEST, {})
    new_rows = {table: 0 for table in SOURCE_FILES}

    for table in SOURCE_FILES:
        for key in _source_files(landing, table):
            raw = landing.read_bytes(key)
            digest = hashlib.sha256(raw).hexdigest()
            if digest in manifest:
                log.info("skip already ingested file", extra={"ctx": {"file": key, "table": table}})
                continue
            df = READERS["." + key.rsplit(".", 1)[-1]](raw)
            df["_source_file"] = key
            df["_source_system"] = source_system
            df["_batch_id"] = digest[:16]
            df["_ingested_at"] = pd.Timestamp.now(tz="UTC")
            write_parquet(df, store, f"bronze/{table}/{digest[:16]}.parquet")
            manifest[digest] = {"table": table, "file": key, "rows": len(df), "ingested_at": str(df["_ingested_at"].iloc[0])}
            write_json(store, MANIFEST, manifest)
            new_rows[table] += len(df)
            log.info("ingested file", extra={"ctx": {"file": key, "table": table, "rows": len(df)}})
    return new_rows

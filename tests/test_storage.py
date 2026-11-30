"""config.storage: the same pipeline on a local folder and on an S3 prefix (in-memory fake S3, no network)."""
import io

import boto3
import pytest

from config import storage
from config.storage import LocalStore, S3Store, open_store, read_parquet
from orchestration import pipeline


class FakeS3:
    """Just the S3 calls S3Store makes, with botocore's real exception classes."""

    def __init__(self):
        self.objects = {}
        self.exceptions = boto3.client("s3", region_name="us-east-1", aws_access_key_id="x",
                                       aws_secret_access_key="x").exceptions

    def _missing(self, op):
        return self.exceptions.NoSuchKey({"Error": {"Code": "NoSuchKey"}}, op)

    def put_object(self, Bucket, Key, Body):
        self.objects[(Bucket, Key)] = bytes(Body)

    def get_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise self._missing("GetObject")
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def head_object(self, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise self.exceptions.ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {}

    def get_paginator(self, name):
        objects = self.objects

        class Pager:
            def paginate(self, Bucket, Prefix):
                keys = sorted(k for b, k in objects if b == Bucket and k.startswith(Prefix))
                return [{"Contents": [{"Key": k} for k in keys]}] if keys else [{}]
        return Pager()


@pytest.fixture
def fake_s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr("config.aws.client", lambda service: fake)
    return fake


def test_open_store_picks_backend(tmp_path, fake_s3):
    assert isinstance(open_store(tmp_path), LocalStore)
    s3 = open_store("s3://bucket/lake/")
    assert isinstance(s3, S3Store) and (s3.bucket, s3.prefix, s3.uri) == ("bucket", "lake", "s3://bucket/lake")
    assert s3.child("landing").uri == "s3://bucket/lake/landing"


@pytest.mark.parametrize("kind", ["local", "s3"])
def test_store_round_trip(kind, tmp_path, fake_s3):
    store = open_store(tmp_path if kind == "local" else "s3://bucket/root")
    assert not store.exists("a/b.json") and store.list() == []
    storage.write_json(store, "a/b.json", {"x": 1})
    storage.append_line(store, "alerts.jsonl", "one")
    storage.append_line(store, "alerts.jsonl", "two")
    assert storage.read_json(store, "a/b.json") == {"x": 1}
    assert store.read_bytes("alerts.jsonl") == b"one\ntwo\n"
    assert store.list() == ["a/b.json", "alerts.jsonl"] and store.list("a/", ".json") == ["a/b.json"]
    with pytest.raises(FileNotFoundError):
        store.read_bytes("missing")


def test_full_pipeline_runs_on_s3_paths(fake_s3):
    from ingestion.sources import synthetic
    synthetic.generate("s3://lake-bucket/landing", n_patients=60)
    record = pipeline.run("s3://lake-bucket")
    assert record["status"] == "succeeded"
    store = open_store("s3://lake-bucket")
    assert len(read_parquet(store, "gold/patient_features/data.parquet")) > 0
    assert store.list("runs/") == [f"runs/{record['run_id']}.json"]
    assert {k for _, k in fake_s3.objects} >= {"bronze/_manifest.json", "silver/patients.parquet",
                                               "gold/cohort_summary/data.parquet", "reports/quality_latest.json"}
    again = pipeline.run("s3://lake-bucket")  # idempotent: nothing new in landing
    assert next(s for s in again["steps"] if s["step"] == "bronze")["result"] == {"patients": 0, "encounters": 0, "observations": 0}

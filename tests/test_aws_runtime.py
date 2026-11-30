"""AWS runtime wiring that can be checked without an AWS account: config sources, PHI-safe errors, Lambda handler."""
import json

import pytest

from config import aws, settings
from config.errors import DataError, describe
from orchestration import lambda_handler, pipeline


class FakeClient:
    def __init__(self, **responses):
        self.responses, self.calls = responses, []

    def get_secret_value(self, SecretId):
        self.calls.append(("get_secret_value", SecretId))
        return {"SecretString": self.responses["secret"]}

    def publish(self, **kwargs):
        self.calls.append(("publish", kwargs))

    def get_paginator(self, name):
        params = self.responses["params"]

        class Pager:
            def paginate(self, **kwargs):
                return [{"Parameters": params}]
        return Pager()


def test_key_comes_from_secrets_manager_when_env_key_is_absent(monkeypatch):
    fake = FakeClient(secret="s" * 64)
    monkeypatch.setattr(aws, "client", lambda service: fake)
    monkeypatch.delenv("HDP_PSEUDONYMIZATION_KEY")
    monkeypatch.setenv("HDP_PSEUDONYMIZATION_KEY_SECRET_ID", "arn:aws:secretsmanager:ap-south-1:111122223333:secret:test-key")
    settings._secret_value.cache_clear()
    assert settings.pseudonymization_key() == b"s" * 64
    assert fake.calls == [("get_secret_value", "arn:aws:secretsmanager:ap-south-1:111122223333:secret:test-key")]
    settings._secret_value.cache_clear()


def test_ssm_parameters_fill_unset_env_vars_only(monkeypatch):
    fake = FakeClient(params=[{"Name": "/hdp-dev/HDP_QUALITY_THRESHOLD", "Value": "0.9"},
                              {"Name": "/hdp-dev/HDP_ALREADY_SET", "Value": "from-ssm"}])
    monkeypatch.setattr(aws, "client", lambda service: fake)
    monkeypatch.delenv("HDP_QUALITY_THRESHOLD", raising=False)
    monkeypatch.setenv("HDP_ALREADY_SET", "from-env")
    settings._load_ssm_parameters("/hdp-dev/")
    import os
    assert os.environ["HDP_QUALITY_THRESHOLD"] == "0.9"
    assert os.environ["HDP_ALREADY_SET"] == "from-env"
    monkeypatch.delenv("HDP_QUALITY_THRESHOLD")


def test_error_messages_with_record_values_are_withheld():
    assert "Asha" not in describe(ValueError("could not parse 'Asha Reddy 1961-02-03'"))
    assert describe(DataError("Bronze is missing data for: ['patients']")).endswith("['patients']")


def test_failed_run_never_records_raw_exception_text(tmp_path, monkeypatch):
    def boom(_):
        raise ValueError("bad value in row: Asha Reddy, 1961-02-03")
    monkeypatch.setattr(pipeline.silver, "build", boom)
    with pytest.raises(ValueError):
        pipeline.run(tmp_path, generate_patients=20)
    (run_file,) = (tmp_path / "runs").glob("*.json")
    written = run_file.read_text() + (tmp_path / "alerts.jsonl").read_text()
    assert "Asha" not in written and "1961" not in written
    assert "ValueError (message withheld" in written


def test_alerts_are_published_to_sns_when_configured(tmp_path, monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(aws, "client", lambda service: fake)
    monkeypatch.setattr(settings, "ALERT_TOPIC_ARN", "arn:aws:sns:ap-south-1:111122223333:hdp-dev-alerts")
    pipeline.alert(pipeline.open_store(tmp_path), "run-1", "pipeline run failed", "DataError: x")
    ((name, kwargs),) = fake.calls
    assert name == "publish" and kwargs["TopicArn"].endswith("hdp-dev-alerts")
    assert json.loads(kwargs["Message"])["run_id"] == "run-1"


def test_lambda_handler_runs_pipeline_on_configured_store(tmp_path, monkeypatch):
    from ingestion.sources import synthetic
    synthetic.generate(tmp_path / "landing", n_patients=50)
    assert (tmp_path / "landing" / "batch_seed42" / "_SUCCESS").exists()
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    result = lambda_handler.handler({"detail-type": "Scheduled Event"}, None)
    assert result["status"] == "succeeded"
    assert (tmp_path / "gold" / "cohort_summary" / "data.parquet").exists()


def test_lambda_handler_raises_sanitized_error(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)  # empty landing: Silver fails with a safe DataError
    with pytest.raises(lambda_handler.PipelineFailed) as info:
        lambda_handler.handler({}, None)
    assert "Bronze is missing data" in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__

"""AWS Lambda entry point (container image built from Dockerfile.lambda).

Triggered by EventBridge: a daily schedule, and S3 "Object Created" for landing/*/_SUCCESS markers.
The event body is not needed: each run ingests every landing file not yet in the Bronze manifest.
Configuration comes from env vars set by Terraform (HDP_DATA_DIR=s3://..., secret id, SSM prefix, SNS topic).
"""
import json
import logging
import sys

from config import settings
from config.errors import SafeError, describe
from orchestration import pipeline


class PipelineFailed(SafeError):
    pass


def _configure_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in root.handlers:  # Lambda's default handler prints plain text; use the pipeline's JSON format
        h.setFormatter(pipeline.JsonFormatter())
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(pipeline.JsonFormatter())
        root.addHandler(handler)


def handler(event, context):
    _configure_logging()
    try:
        record = pipeline.run(settings.DATA_DIR)
    except Exception as exc:
        # Re-raise without the original exception so its message (possibly record values) never reaches
        # Lambda's error log. The run record and alert already hold the sanitized description.
        raise PipelineFailed(f"pipeline run failed: {describe(exc)}") from None
    result = {"run_id": record["run_id"], "status": record["status"], "seconds": record["duration_seconds"]}
    print(json.dumps(result))
    return result

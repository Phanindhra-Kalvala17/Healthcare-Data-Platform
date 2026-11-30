"""Local orchestrator: landing -> Bronze -> Silver -> Gold, with retries, run records and alerts.

Runs locally (CLI) and on AWS Lambda (orchestration/lambda_handler.py). --data-dir / HDP_DATA_DIR may be a
folder or s3://bucket[/prefix]. Errors are recorded through config.errors.describe, so record values never
reach logs, run records or alerts.
Usage: python -m orchestration.pipeline [--generate N] [--seed S] [--data-dir PATH_OR_S3_URI]
"""
import argparse
import json
import logging
import sys
import time
import uuid
import pandas as pd

from config import settings
from config.errors import describe
from config.storage import append_line, open_store, write_json
from ingestion import batch
from ingestion.sources import synthetic
from processing import gold, silver

log = logging.getLogger("orchestration")


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "ts": pd.Timestamp.now(tz="UTC").isoformat(), "level": record.levelname,
            "logger": record.name, "msg": record.getMessage(), **getattr(record, "ctx", {}),
        }, default=str)


def with_retry(name, fn, attempts: int = 3, base_delay: float = 1.0):
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except OSError as exc:  # transient I/O (locked file, network FS); anything else is a bug: fail fast
            if attempt == attempts:
                raise
            log.warning("step failed, retrying", extra={"ctx": {"step": name, "attempt": attempt, "error": describe(exc)}})
            time.sleep(base_delay * 2 ** (attempt - 1))


def alert(store, run_id: str, message: str, details=None) -> None:
    """Append to alerts.jsonl (read by the dashboard) and, on AWS, publish to the SNS alert topic."""
    entry = {"ts": pd.Timestamp.now(tz="UTC").isoformat(), "run_id": run_id, "message": message, "details": details}
    append_line(store, "alerts.jsonl", json.dumps(entry, default=str))
    log.error(message, extra={"ctx": {"run_id": run_id, "details": details}})
    if settings.ALERT_TOPIC_ARN:
        try:
            from config import aws
            aws.client("sns").publish(TopicArn=settings.ALERT_TOPIC_ARN, Subject=f"[HDP] {message}"[:100],
                                      Message=json.dumps(entry, indent=1, default=str))
        except Exception as exc:  # an alerting outage must not hide the original failure
            log.warning("could not publish alert to SNS", extra={"ctx": {"error": describe(exc)}})


def run(data_dir=None, generate_patients: int | None = None, seed: int = 42) -> dict:
    store = open_store(data_dir or settings.DATA_DIR)
    landing = store.child("landing")
    run_id = pd.Timestamp.now(tz="UTC").strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    record = {"run_id": run_id, "started_at": pd.Timestamp.now(tz="UTC").isoformat(), "status": "running", "steps": []}

    steps = []
    if generate_patients:
        steps.append(("generate", lambda: synthetic.generate(landing, generate_patients, seed)))
    steps += [
        ("bronze", lambda: batch.ingest(landing, store)),
        ("silver", lambda: silver.build(store)),
        ("gold", lambda: gold.build(store, settings.pseudonymization_key())),
    ]
    t_run = time.perf_counter()
    try:
        for name, fn in steps:
            t0 = time.perf_counter()
            try:
                result = with_retry(name, fn)
            except Exception as exc:
                record["steps"].append({"step": name, "status": "failed", "seconds": round(time.perf_counter() - t0, 3), "error": describe(exc)})
                raise
            record["steps"].append({"step": name, "status": "succeeded", "seconds": round(time.perf_counter() - t0, 3), "result": result})
            log.info("step succeeded", extra={"ctx": {"run_id": run_id, "step": name}})

        reports = next(s["result"] for s in record["steps"] if s["step"] == "silver")
        breaches = {t: r["quality_score"] for t, r in reports.items() if r["quality_score"] < settings.QUALITY_THRESHOLD}
        record["status"] = "succeeded_with_quality_alerts" if breaches else "succeeded"
        if breaches:
            alert(store, run_id, "data quality below threshold", {"threshold": settings.QUALITY_THRESHOLD, "scores": breaches})
    except Exception as exc:
        record["status"] = "failed"
        record["error"] = describe(exc)
        alert(store, run_id, "pipeline run failed", record["error"])
        raise
    finally:
        record["finished_at"] = pd.Timestamp.now(tz="UTC").isoformat()
        record["duration_seconds"] = round(time.perf_counter() - t_run, 3)
        write_json(store, f"runs/{run_id}.json", record)
    return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run the local healthcare data pipeline")
    parser.add_argument("--generate", type=int, metavar="N", help="generate N synthetic patients into landing first")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--data-dir", help="folder or s3://bucket[/prefix]; default HDP_DATA_DIR")
    args = parser.parse_args(argv)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    try:
        record = run(args.data_dir, args.generate, args.seed)
    except Exception:
        return 1
    print(json.dumps({"run_id": record["run_id"], "status": record["status"], "seconds": record["duration_seconds"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())

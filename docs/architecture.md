# Architecture

## Phase 1 (local MVP, implemented)

```mermaid
flowchart LR
    subgraph Sources["Sources (synthetic)"]
        EHR[EHR patients CSV]
        HMS[Hospital encounters JSON]
        LIS[Lab observations CSV]
    end
    Sources --> L[(landing/)]
    L -->|ingestion/batch.py<br/>hash manifest, lineage cols| B[(bronze/<br/>raw strings, Parquet)]
    B -->|processing/silver.py<br/>validate, normalize, dedupe| S[(silver/)]
    B -.->|invalid rows + reason| Q[(quarantine/)]
    S -->|processing/gold.py<br/>HMAC pseudonyms, features| G[(gold/)]
    S --> R[reports/quality_latest.json]
    O[orchestration/pipeline.py] -. runs, retries, alerts .-> B & S & G
    O --> RUNS[(runs/*.json, alerts.jsonl)]
    G & RUNS & R --> D[dashboard/app.py<br/>aggregates only]
```

### Module responsibilities

| Module | Responsibility |
|---|---|
| `ingestion/sources/synthetic.py` | Generates patients, encounters and LOINC lab/vital observations with injected defects (duplicates, missing fields, bad dates, mixed units/timezones, orphans). |
| `ingestion/batch.py` | Bronze. Reads CSV/JSON/Parquet as raw strings, adds `_source_file`, `_source_system`, `_batch_id`, `_ingested_at`. SHA-256 manifest makes re-runs no-ops. Atomic writes. |
| `data_quality/checks.py` | Rule evaluation, quarantine split (first failing reason per row), latest-version dedupe, per-table quality report. |
| `processing/silver.py` | Typed, validated, normalized tables: `patients`, `encounters`, `diagnoses`, `observations`. Rejects go to `quarantine/` (dead-letter). |
| `processing/gold.py` | Pseudonymized `patient_features` and small-cell-suppressed `cohort_summary`. Refuses to write if a direct identifier would leak. |
| `orchestration/pipeline.py` | Runs steps in order, retries transient I/O with backoff, writes a run record per run, raises alerts on failure or quality below threshold. |
| `dashboard/app.py` | Streamlit monitor: run status, freshness, quality, rejections, missing values, throughput, cohort aggregates, alerts. |
| `healthcare_models/schemas.py` | Source files, required fields, code systems, unit conversions, PII column list. |

## Key design decisions

1. **Bronze keeps raw strings.** Typing happens in Silver so a malformed value is quarantined with a reason instead of failing the load or being silently coerced.
2. **Silver is a full rebuild from Bronze** each run. Deterministic and idempotent, which is simple and correct at MVP scale. Phase 4 replaces it with incremental MERGE on Iceberg tables.
3. **Corrections win by ingestion time.** Dedupe keeps the latest *valid* version of each business key, so a corrected record in a later batch replaces the old one, and a broken correction does not erase a good record.
4. **Validate, then dedupe.** Each rejected row keeps the first failing rule, so reasons are unambiguous and countable.
5. **No cross-system identity assumption.** Records link only on the source `patient_id`. Rows whose patient is not in Silver are quarantined as `patient_not_in_silver`. Probabilistic matching (MPI) is future work and needs validation before use.
6. **Gold contains no direct identifiers.** Patient IDs become HMAC-SHA256 pseudonyms (key from env/Secrets Manager), birth date becomes age capped at 90, and names, phone and postal code are dropped. Aggregates below 5 are suppressed. This is pseudonymization, not certified de-identification.
7. **Units are canonicalized to UCUM** (glucose mmol/L to mg/dL), and plausibility ranges are applied in canonical units.

## Data model and FHIR mapping

| Silver table | Key | FHIR R4 resource | Notes |
|---|---|---|---|
| patients | patient_id | Patient | `sex` maps to `gender` (M/F/U to male/female/unknown) |
| encounters | encounter_id | Encounter | `start_time` (UTC) maps to `period.start`; `encounter_type` maps to `class` |
| diagnoses | encounter_id + code | Condition | ICD-10 in `code.coding`, `recorded_at` maps to `recordedDate` |
| observations | observation_id | Observation | LOINC `code`, `valueQuantity` in UCUM, `effective_time` maps to `effectiveDateTime` |

Every Silver row carries provenance (`_source_file`, `_source_system`, `_batch_id`, `_ingested_at`).
Not yet modeled: procedures, medications, allergies, providers, facilities (only `facility_id` is carried).

## AWS deployment (Phase 2, implemented)

The same modules run on AWS. Only storage, configuration and the entry point change:

| Local | AWS | Code |
|---|---|---|
| `data/` folders | One S3 bucket with the same prefixes, SSE-KMS, versioned, TLS-only | `config/storage.py` (`HDP_DATA_DIR=s3://...`) |
| `python -m orchestration.pipeline` | Lambda container image, triggered by EventBridge (`landing/*/_SUCCESS` + daily schedule), reserved concurrency 1 | `orchestration/lambda_handler.py`, `Dockerfile.lambda` |
| `HDP_PSEUDONYMIZATION_KEY` in `.env` | Secrets Manager (`HDP_PSEUDONYMIZATION_KEY_SECRET_ID`) | `config/settings.py` |
| `.env` tunables | SSM Parameter Store under `HDP_SSM_PREFIX` | `config/settings.py` |
| `alerts.jsonl` | `alerts.jsonl` in S3 + SNS topic + CloudWatch alarm on Lambda errors | `orchestration/pipeline.py` |
| `runs/*.json` | Same JSON in `runs/` on S3 | |
| Dashboard on localhost | Same dashboard reading S3 with the analyst's SSO role (`analyst-read` policy) | `dashboard/app.py` |
| — | Athena workgroup + Glue catalog over `gold/` only; CloudTrail S3 data events | `infrastructure/terraform/` |

**PHI-safe errors.** Exception text from pandas or parsers may quote cell values. `config/errors.describe` keeps only the exception type, unless the error is a `SafeError` raised by this code with a known-safe message. Run records, alerts, logs and the Lambda error response all go through it.

**Why Lambda and not Glue (yet).** At the current volume a run is seconds of pandas. Lambda runs the existing code unchanged, costs nothing at rest and needs no VPC. Move to Glue PySpark (Phase 4) when Silver no longer fits in 10 GB of memory or 15 minutes; the per-table `clean_*` functions are already plain DataFrame functions, so they can be ported.

## Later phases (not implemented)

| Now | Later |
|---|---|
| Silver full rebuild in pandas | Glue PySpark jobs with Iceberg incremental MERGE |
| Single Lambda run | Step Functions state machine if steps need different compute |
| Batch files | Kinesis streaming, FHIR API connector |
| Dashboard run locally | Streamlit on ECS Fargate behind ALB + Cognito, or QuickSight over Athena |

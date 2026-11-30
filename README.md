# Healthcare Data Platform

A healthcare data pipeline that turns messy extracts from three hospital systems (EHR patients, hospital encounters, lab results) into validated, pseudonymized, analysis-ready data. It uses a **Bronze → Silver → Gold** data lake with validation, quarantine, quality reports, alerts and a monitoring dashboard. The same code runs on your laptop, in Docker, on **AWS** (Lambda + S3, the main deployment) and on GCP (Cloud Run).

> **Synthetic data only.** Do not load real patient data without a signed AWS Business Associate Addendum (BAA), a privacy and security assessment, and your organization's approval. The controls here support HIPAA safeguards but do not by themselves make a deployment HIPAA compliant.

Design decisions and data model: [docs/architecture.md](docs/architecture.md) · Local AWS emulator: [LOCAL_AWS.md](LOCAL_AWS.md)

## What it does

1. **Landing → Bronze** ([ingestion/batch.py](ingestion/batch.py)). Source files are stored as raw strings, with lineage columns (source file, system, batch, ingestion time). A SHA-256 manifest skips files already loaded, so re-runs are safe.
2. **Bronze → Silver** ([processing/silver.py](processing/silver.py)). Rows are validated, typed and deduplicated. Units are converted to UCUM and timestamps to UTC. Bad rows go to `quarantine/` with the reason they failed.
3. **Silver → Gold** ([processing/gold.py](processing/gold.py)). Patient IDs become HMAC-SHA256 pseudonyms, birth dates become ages capped at 90, and names, phones and postcodes are dropped. Counts under 5 are suppressed. Gold refuses to write if a direct identifier would leak.
4. **Orchestrate** ([orchestration/pipeline.py](orchestration/pipeline.py)). Runs the steps with retries and writes a run record. It raises an alert when a run fails or a table's quality score drops below the threshold.
5. **Monitor and query.** A Streamlit dashboard ([dashboard/app.py](dashboard/app.py)) shows run status, data quality and Gold aggregates only. On AWS, Athena runs SQL over Gold.

## AWS architecture

![Healthcare Data Platform: AWS architecture and CI/CD](docs/images/aws-architecture.svg)

**How to read it, top to bottom:**

1. **CI/CD.** Every push and pull request runs GitHub Actions: the tests, Terraform checks for the AWS and GCP stacks, and a Docker build. Deploying is a deliberate manual step for now (push the Lambda image to ECR, then `terraform apply`). Automated CD through a GitHub OIDC role is the planned next step (dashed).
2. **Trigger.** A source system uploads a batch to `landing/` and writes a `_SUCCESS` marker. EventBridge sees it (or the daily schedule fires) and invokes the Lambda.
3. **Process.** The Lambda runs the same pandas pipeline as locally: Bronze → Silver → Gold in the S3 lake, with bad rows sent to `quarantine/`. It reads the pseudonymization key from Secrets Manager and the quality threshold from SSM. It sends alerts to SNS, and CloudWatch alarms on crashes.
4. **Consume.** Analysts only reach Gold: through Athena, or through the dashboard, which shows aggregates only.
5. **Security and audit.** These controls run underneath everything: one rotating KMS key, least-privilege IAM checked by Access Analyzer, and CloudTrail writing to an audit bucket kept for 6 years.

> **In 30 seconds:** an event-driven, serverless pipeline on AWS (S3 + EventBridge + Lambda) that turns messy hospital extracts into pseudonymized, analysis-ready data. It is encrypted with KMS end to end, uses least-privilege IAM, is fully audited with CloudTrail, defined entirely in Terraform and checked by CI on every change.

<details>
<summary>Text version of the diagram (Mermaid)</summary>

```mermaid
flowchart LR
    SRC["Source systems<br/>EHR · HMS · LIS"] -->|"upload batch +<br/>_SUCCESS marker"| LAND
    subgraph S3["S3 data lake · SSE-KMS · versioned · TLS-only · no public access"]
        LAND[landing/] --> BR[bronze/] --> SI[silver/] --> GO[gold/]
        SI -.-> QU[quarantine/]
        RUNS["runs/ · reports/<br/>alerts.jsonl"]
    end
    EB["EventBridge<br/>S3 event + daily schedule"] --> L["Lambda (container image)<br/>orchestration/lambda_handler.py"]
    LAND -. Object Created .-> EB
    L -->|read / write| S3
    L --> SM[("Secrets Manager<br/>pseudonymization key")]
    L --> SSM[("SSM Parameter Store<br/>quality threshold")]
    L -->|alerts| SNS["SNS topic (KMS)"]
    CW["CloudWatch Logs (KMS)<br/>+ Errors alarm"] --> SNS
    GO --> ATH["Athena workgroup<br/>+ Glue Data Catalog"]
    GO & RUNS --> DASH["Streamlit dashboard<br/>(local, your SSO login)"]
    CT["CloudTrail<br/>S3 data events"] --> AUD[("Audit bucket<br/>6-year retention")]
```

</details>

| Component | Service | Why |
|---|---|---|
| Data lake | One S3 bucket with prefixes per zone, encrypted with a customer-managed KMS key | Encryption at rest with a rotating key, versioning to recover overwritten data, TLS-only access |
| Pipeline | AWS Lambda running the pipeline as a container image ([Dockerfile.lambda](Dockerfile.lambda)) | The pandas code runs unchanged. It costs nothing between runs and needs no VPC. At this data size a run takes seconds; Spark/Glue is planned for when volume grows |
| Triggers | EventBridge: `landing/<batch>/_SUCCESS` objects, plus a daily schedule | A batch runs once its files have all arrived, not once per file |
| Concurrency | Reserved concurrency = 1 | Runs are serialized, so the Bronze manifest and `alerts.jsonl` are never written by two runs at once |
| Configuration | Environment variables set by Terraform; tunables in SSM Parameter Store (`/hdp-dev/HDP_QUALITY_THRESHOLD`) | No config is baked into the image, and the threshold can be changed without a redeploy |
| Secret | Secrets Manager, KMS-encrypted | The key is never in Git, the image or Terraform state, and only the pipeline role can read it |
| Queries | Athena workgroup over Glue catalog tables for `gold/` only | Bronze and Silver hold identifiers and are not catalogued. Query results are KMS-encrypted and each query is capped at 1 GiB scanned |
| Alerts | The pipeline publishes to SNS; a CloudWatch alarm on Lambda `Errors` covers crashes and timeouts | Optional email subscription through `alert_email` |
| Audit | CloudTrail (management + S3 object-level events on the lake) and S3 server access logs, stored in a separate audit bucket | Records who read or changed which object. Logs are kept for 6 years and moved to Glacier Instant Retrieval after 90 days |
| IaC | Terraform in [infrastructure/terraform/](infrastructure/terraform/) | The repo already used Terraform, and its IAM policies are standalone files that IAM Access Analyzer validates |

### HIPAA-relevant choices

- **Encryption everywhere.** S3, Secrets Manager, SNS, CloudWatch Logs, ECR and Lambda environment variables all use the lake's KMS key (with automatic rotation). Athena results use SSE-KMS. The audit bucket uses SSE-S3, because S3 access logging can't write to KMS-encrypted buckets. Every bucket denies non-TLS requests.
- **Least privilege** ([policies/](infrastructure/terraform/policies/)):
  - The pipeline role can only read `landing/`, append to `bronze/` and rebuild `silver/`, `gold/` and `quarantine/`. It can also read its own secret and SSM path and publish to its own topic.
  - The `hdp-dev-analyst-read` policy (attach it to the dashboard users' permission set) can read only `gold/`, run records and quality reports, and query Gold in one Athena workgroup.
  - `python -m scripts.validate_iam_policies` checks every policy with IAM Access Analyzer.
- **No PHI in logs.** Logs, run records, alerts and Lambda error messages carry step names, counts, file keys and error *types*. Exception messages from pandas or parsers can quote a cell value, so they are withheld ([config/errors.py](config/errors.py)). Only messages written by this code (`SafeError`) are logged in full. Tests check this.
- **Minimum necessary.** The dashboard shows aggregates only, and Gold suppresses cells under 5.
- **Audit and retention.** CloudTrail data events and log file validation are on, and audit logs are kept 6 years.
- **Before any real PHI:** sign the AWS BAA in AWS Artifact and use only HIPAA-eligible services (everything here is). Add separate prod accounts and remote state, run a risk assessment, and replace synthetic sources with real, authorized feeds.

## Quick start (local)

Requires Python 3.11+.

```powershell
python -m venv .venv
.venv/Scripts/activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then set HDP_PSEUDONYMIZATION_KEY:
python -c "import secrets; print(secrets.token_hex(32))"

python -m orchestration.pipeline --generate 1000   # generate a synthetic batch + run the full pipeline
streamlit run dashboard/app.py                     # http://localhost:8501
python -m pytest                                   # unit tests, no cloud needed
```

Run the pipeline again without `--generate` to process only new landing files. Use `--generate N --seed S` with a new seed to simulate another source batch.

`HDP_DATA_DIR` (or `--data-dir`) is a local folder by default, or `s3://bucket[/prefix]` to work directly on S3 ([config/storage.py](config/storage.py)).

### Configuration

| Variable | Where it's set | Meaning |
|---|---|---|
| `HDP_DATA_DIR` | `.env` / Lambda env | Local folder or `s3://bucket[/prefix]` |
| `HDP_PSEUDONYMIZATION_KEY` | `.env` (local only) | HMAC key, 32+ characters |
| `HDP_PSEUDONYMIZATION_KEY_SECRET_ID` | Lambda env | Secrets Manager ARN/name holding the key (used when the variable above is unset) |
| `HDP_SSM_PREFIX` | Lambda env | e.g. `/hdp-dev/`; parameters under it become env vars (real env vars win) |
| `HDP_QUALITY_THRESHOLD` | `.env` or SSM | Alert when a table's quality score is below this (default 0.85) |
| `HDP_ALERT_TOPIC_ARN` | Lambda env | SNS topic for alerts; unset locally |
| `AWS_ENDPOINT_URL` | `.env` (local only) | Points every AWS client at MiniStack; never set it on AWS |

## Deploy to AWS

Prerequisites: Terraform ≥ 1.10, AWS CLI v2, Docker, and an AWS SSO profile for a **dev** account (here `hdp-dev`). Nothing below runs automatically: you decide when to apply. Commands are PowerShell, from the repo root.

**1. Sign in and check the plan**

```powershell
aws sso login --profile hdp-dev
powershell -File scripts/plan_dev.ps1          # init + validate + plan, never applies
$env:AWS_PROFILE = "hdp-dev"; python -m scripts.validate_iam_policies
```

**2. Create the infrastructure (without the function yet)**

```powershell
cd infrastructure/terraform
terraform apply -var-file=environments/dev.tfvars
```

This creates the KMS key, buckets, ECR repository, secret (empty), SSM parameter, SNS topic, CloudTrail, Glue/Athena and IAM. The Lambda function is skipped while `pipeline_image` is empty.

**3. Store the pseudonymization key**

```powershell
$key = python -c "import secrets; print(secrets.token_hex(32))"
aws secretsmanager put-secret-value --secret-id (terraform output -raw pseudonymization_secret_id) --secret-string $key
Remove-Variable key
```

**4. Build and push the pipeline image, then create the function**

```powershell
$repo = terraform output -raw ecr_repository_url
$tag = "v1"                                      # tags are immutable: bump per build
aws ecr get-login-password | docker login --username AWS --password-stdin $repo.Split('/')[0]
docker build --platform linux/amd64 --provenance=false -f ../../Dockerfile.lambda -t "${repo}:$tag" ../..
docker push "${repo}:$tag"
terraform apply -var-file=environments/dev.tfvars -var "pipeline_image=${repo}:$tag"
```

Optional: add `-var alert_email=you@example.com` and confirm the email AWS sends.

**5. Send a synthetic batch and watch it run**

```powershell
$bucket = terraform output -raw lake_bucket
cd ../..
python -m ingestion.sources.synthetic --out "s3://$bucket/landing" --patients 1000 --seed 1   # writes _SUCCESS last
aws logs tail /aws/lambda/hdp-dev-pipeline --follow
```

The `_SUCCESS` marker starts the pipeline. You can also run it at any time with `aws lambda invoke --function-name hdp-dev-pipeline out.json`.

**6. Look at the results**

```powershell
$env:HDP_DATA_DIR = "s3://$bucket"; streamlit run dashboard/app.py
```

The dashboard reads S3 with your SSO credentials. Attach the `analyst_policy_arn` output policy to the dashboard users' permission set. In the Athena console, choose workgroup `hdp-dev` and run, for example:

```sql
SELECT age_band, sex, patients, diabetes_prevalence FROM hdp_dev_gold.cohort_summary ORDER BY age_band, sex;
```

**Updating code:** build and push a new tag, then `terraform apply ... -var "pipeline_image=${repo}:v2"`.

**Remote state:** before a second person applies, copy `infrastructure/terraform/backend.tf.example` to `backend.tf`, fill in a state bucket and run `terraform init -migrate-state`.

**Tear down:** empty the lake and audit buckets (all object versions) first, then run `terraform destroy -var-file=environments/dev.tfvars`. The KMS key and secret are only scheduled for deletion, with a 30-day recovery window.

### Cost notes (dev, synthetic data, ap-south-1, approximate)

| Item | Monthly |
|---|---|
| KMS customer-managed key | $1.00 + requests (S3 Bucket Keys keep these low) |
| Secrets Manager (1 secret) | $0.40 |
| Lambda (2 GB, ~30 s/run, ~30–60 runs) | ~$0 (inside the free tier: 400,000 GB-seconds) |
| S3 (a few MB) + ECR (~0.5 GB image) | < $0.10 |
| CloudWatch Logs, 1 alarm, SNS email | ~$0.10–0.20 |
| CloudTrail management events (first trail) + S3 data events ($0.10 per 100k) | ~$0 |
| Athena ($5 per TB scanned, 10 MB minimum per query) + Glue catalog | ~$0 |
| **Total** | **about $1.50–3** |

Cost drivers if usage grows:
- **Lambda duration.** It is billed per GB-second.
- **Athena bytes scanned.** Gold is Parquet, and each query is capped at 1 GiB.
- **CloudTrail data events.** They scale with object reads and writes.
- **A hosted dashboard.** Running Streamlit on ECS Fargate behind an ALB with Cognito sign-in would add about $25–35/month. It is not built; the dashboard runs locally against S3.

Set an AWS Budget alert on the account.

## Local testing

| Where | What | Command |
|---|---|---|
| **Locally, always** | Pipeline logic, S3 storage against an in-memory fake, Lambda handler, Secrets Manager/SSM/SNS wiring, PHI-safe errors, dashboard, IAM policy and Terraform checks | `python -m pytest` |
| **Locally, with MiniStack** ([LOCAL_AWS.md](LOCAL_AWS.md)) | Full pipeline on emulated S3, plus DynamoDB and Athena-over-S3 round trips | `docker compose up -d ministack` then `python -m pytest -m aws_local` |
| **Dev AWS account only** | `terraform plan`, IAM Access Analyzer, IAM denials, the deployed Lambda | see [Deploy to AWS](#deploy-to-aws) |

The Lambda image can also be run locally (the base image includes the Lambda runtime emulator):

```powershell
docker build -f Dockerfile.lambda -t hdp-pipeline .
docker run --rm -p 9000:8080 --env-file .env -e HDP_DATA_DIR=/data -v "${PWD}/data:/data" hdp-pipeline
# then POST {} to http://localhost:9000/2015-03-31/functions/function/invocations
```

## CI

[.github/workflows/ci.yml](.github/workflows/ci.yml) runs on every push and pull request without cloud credentials. It runs `pytest`, `terraform fmt -check` + `validate` for the AWS and GCP stacks, and a Docker image build. Continuous deployment to AWS (pushing to ECR and applying through a GitHub OIDC role with manual approval for prod) is not built yet.

## Docker (local)

```powershell
cp .env.example .env    # set the key
docker compose run --rm pipeline
docker compose up dashboard   # http://localhost:8501
```

## Deploy to GCP (alternative)

[infrastructure/terraform-gcp/main.tf](infrastructure/terraform-gcp/main.tf) deploys the same container to GCP:
- a CMEK-encrypted Cloud Storage bucket mounted at `/app/data`
- the pipeline as a Cloud Run job
- the dashboard as a Cloud Run service behind IAP (Google sign-in, only for `dashboard_users`)

First fill in `project_id` and `dashboard_users` in `environments/dev.tfvars`.

```powershell
gcloud config set project PROJECT_ID
cd infrastructure/terraform-gcp
$IMAGE = "asia-south1-docker.pkg.dev/PROJECT_ID/hdp/hdp:v1"   # immutable tag, bump per build
terraform init
terraform apply -var-file=environments/dev.tfvars -var image=$IMAGE -target=google_artifact_registry_repository.hdp -target=google_secret_manager_secret.pseudonymization_key

cd ../..
gcloud builds submit --tag $IMAGE .     # follows .gitignore: .env, .venv and data/ are not uploaded
python -c "import secrets;print(secrets.token_hex(32),end='')" | gcloud secrets versions add hdp-dev-pseudonymization-key --data-file=-

cd infrastructure/terraform-gcp
terraform apply -var-file=environments/dev.tfvars -var image=$IMAGE
gcloud run jobs execute hdp-dev-pipeline --region asia-south1 --wait
terraform output dashboard_url          # open it and sign in with an allowed account
```

## Data layout (`data/` locally, the lake bucket on AWS)

| Path | Contents |
|---|---|
| `landing/<batch>/` | Incoming source files; `_SUCCESS` marks a complete batch |
| `bronze/<table>/*.parquet` | Raw values plus lineage columns, one file per source file; `_manifest.json` records ingested hashes |
| `silver/*.parquet` | Validated, typed, deduplicated `patients`, `encounters`, `diagnoses`, `observations` |
| `quarantine/*.parquet` | Rejected rows with `_reject_reason` |
| `gold/patient_features/`, `gold/cohort_summary/` | Pseudonymized features and the small-cell-suppressed cohort (one folder per Athena table) |
| `reports/quality_latest.json` | Per-table quality report |
| `runs/*.json`, `alerts.jsonl` | Run records and alerts |
| `athena-results/` (AWS) | Athena query output, expires after 30 days |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `ConfigError: The pseudonymization key must be at least 32 characters` | Locally: set `HDP_PSEUDONYMIZATION_KEY` in `.env`. On AWS: step 3 of the deploy (put the secret value) |
| `Bronze is missing data for: [...]` | Nothing in landing yet: run with `--generate N`, or upload a batch |
| Run status `succeeded_with_quality_alerts` | A table's quality score fell below `HDP_QUALITY_THRESHOLD`. Check `quarantine/` and `alerts.jsonl` |
| An error shows `(message withheld: it may contain record values)` | Intended. Reproduce the run locally on the same synthetic batch to see the full error |
| Dashboard says "No pipeline runs yet" | Run the pipeline first, with the same `HDP_DATA_DIR` |
| `AccessDenied` from the dashboard on AWS | Your role needs the `hdp-dev-analyst-read` policy |

## Status

- **Built and tested:**
  - **Pipeline:** synthetic generator; idempotent Bronze; Silver validation, dedupe and quarantine; pseudonymized Gold; orchestration with retries, run records and alerts; Streamlit dashboard.
  - **AWS deployment:** S3 + KMS, Lambda, EventBridge, Secrets Manager, SSM, SNS + CloudWatch, CloudTrail, Athena + Glue catalog, least-privilege IAM.
  - **Also:** GCP deployment and CI.
- **Not yet built:**
  - **Deployment:** separate staging/prod accounts and CD to AWS.
  - **Phase 3 (ML):** diabetes risk baseline with MLflow, calibration and bias checks.
  - **Phase 4:** PySpark/Glue with Iceberg incremental MERGE, streaming (Kinesis), FHIR API connector, lineage, threat model.
- **Known limitations:**
  - Silver is fully rebuilt each run.
  - pandas runs on a single node, and Lambda has 10 GB memory and a 15-minute limit, so large volumes need the Phase 4 Spark path.
  - Only patients, encounters, diagnoses and observations are modeled.

## License

[MIT](LICENSE)

# FORME.md: The Healthcare Data Platform, Explained

*A plain-language guide to what this project is, how it works, why it was built this way, and where the landmines are buried.*

---

## 1. The Big Picture

### The 30-second version

This project is a **data refinery for hospital records**. Messy files come in from three pretend hospital systems: patient registrations, hospital visits, and lab results. The platform cleans them, throws out (and labels) the broken bits, removes anything that could identify a real person, and produces a tidy, privacy-safe dataset that analysts or a future machine-learning model could use. A small web dashboard shows whether the refinery is running well. Today it runs on synthetic (made-up) data only, on a laptop or in Docker, and there is a ready-to-use recipe for running it on Google Cloud.

### What problem does this solve, and for whom?

Hospital data is a mess, and nobody who works with it is surprised by that. The registration desk writes "male", the lab system writes "M", and someone else typed "?". One system records times in UTC (world clock time), another in Indian Standard Time. Glucose shows up in two different units. The same patient appears twice. A blood-pressure value says "N/A", and a BMI says 400, which would make for a very unusual patient.

Anyone who wants to *use* this data has the same two problems:

1. **Trust.** "Can I believe these numbers?" Analysts, researchers and ML engineers need clean, consistent, deduplicated data with a clear record of what was thrown out and why.
2. **Privacy.** "Am I allowed to look at this?" Medical records are among the most sensitive data there is. The people analysing trends should not see names, phone numbers or birth dates.

This platform solves both at once. The intended users are **data and analytics teams in a healthcare organisation** (and, eventually, the diabetes-risk model planned for Phase 3).

### The user journey, in plain words

Right now there are really two kinds of "user":

- **The operator** (you) runs the pipeline with one command. Behind the scenes it generates or picks up new data files, refines them, and writes a run report.
- **The viewer** opens the dashboard in a browser and sees: did the last run succeed? How fresh is the data? How many records were rejected, and for what reasons? What does the patient population look like in aggregate (for example "diabetes prevalence among women aged 60–74")?

Nobody, not even the viewer, ever sees an individual patient's row on the dashboard. That's by design.

### If this were a restaurant...

Picture a **restaurant kitchen that only serves food safety inspectors and nutritionists**.

- **Suppliers** (the three hospital systems) drop crates of raw ingredients at the back door. Some crates have mislabelled items, some are duplicates, and a few contain things that are clearly not food.
- The **receiving dock** (Bronze) signs for every crate exactly as it arrived, notes who delivered it and when, and puts it in the walk-in fridge untouched. If a crate arrives twice with identical contents, the dock clerk recognises it and doesn't sign for it again.
- The **prep station** (Silver) unpacks everything, washes it, converts all measurements to the same units, and checks each item. Anything rotten goes into a labelled **reject bin** (Quarantine) with a note saying exactly what was wrong ("expired", "not actually a tomato").
- The **plating station** (Gold) assembles finished dishes. Before anything leaves the kitchen, the chef removes every label that says which farm (patient) it came from and replaces it with a secret code number only the kitchen can decode.
- The **head chef** (the Orchestrator) runs the whole service in order, retries a station if the fridge door was stuck for a second, and writes a log of every service.
- The **window into the kitchen** (the Dashboard) lets inspectors watch the operation: how many crates came in, how many were rejected and why, and summary nutrition facts, but never the individual farm labels.

We'll keep coming back to this kitchen.

---

## 2. Technical Architecture: The Blueprint

### The simple version

Data flows in one direction, through four "zones", each cleaner than the last. This pattern is called the **medallion architecture** (Bronze → Silver → Gold, like Olympic medals, with each tier more refined and more valuable than the one before).

```
  ┌───────────────────────────── SOURCES (synthetic) ─────────────────────────────┐
  │  EHR patients (CSV)       Hospital encounters (JSON)      Lab results (CSV)   │
  └───────────────────────────────────────┬───────────────────────────────────────┘
                                          ▼
                                 ┌──────────────────┐
                                 │  data/landing/   │   "the back door"
                                 └────────┬─────────┘
                                          │  ingestion/batch.py
                                          ▼
                                 ┌──────────────────┐
                                 │  data/bronze/    │   raw, untouched, + "who/when" stamps
                                 └────────┬─────────┘
                                          │  processing/silver.py  (+ data_quality/checks.py)
                         ┌────────────────┴────────────────┐
                         ▼                                 ▼
                ┌──────────────────┐              ┌──────────────────┐
                │  data/silver/    │              │ data/quarantine/ │  rejected rows + reason
                │  clean & typed   │              └──────────────────┘
                └────────┬─────────┘
                         │  processing/gold.py
                         ▼
                ┌──────────────────┐        ┌──────────────────────────┐
                │   data/gold/     │        │ data/reports, runs,      │
                │ no identifiers   │        │ alerts.jsonl             │
                └────────┬─────────┘        └────────────┬─────────────┘
                         └─────────────┬─────────────────┘
                                       ▼
                             ┌───────────────────┐
                             │ dashboard/app.py  │   aggregates only
                             └───────────────────┘

       orchestration/pipeline.py runs every arrow above, in order, with retries.
```

### The building tour

Let's walk through the kitchen, station by station.

**The back door: `data/landing/`.** This is just a folder where source files get dropped. In real life, hospital systems would push extracts here. Today, a built-in **synthetic data generator** (`ingestion/sources/synthetic.py`) plays the role of all three suppliers. It invents patients with realistic Indian and Western names, visits, lab results and diagnoses, and then *deliberately sabotages* them: it blanks out birth dates, writes "?" for sex, duplicates rows, inserts "not-a-date", adds visits for a patient who doesn't exist, writes "N/A" as a lab value, and sets some BMIs to 400. Why break your own test data? Because a cleaning pipeline that has only ever seen clean data has never really been tested.

**The receiving dock: Bronze (`ingestion/batch.py`).** Bronze copies every incoming file into the lake **exactly as it arrived**, with every value stored as plain text, and stamps four "lineage" columns on each row: which file it came from, which system, which batch, and when it was received. *Lineage* just means "the paper trail of where a piece of data came from."

Bronze also keeps a **manifest**, a guest book of every file it has ever accepted, identified by a **content hash** (a SHA-256 fingerprint, a short code computed from the file's contents; change one byte and the fingerprint changes completely). If the same file shows up again, Bronze sees the fingerprint in the guest book and skips it. This makes re-running the pipeline **idempotent**: running it twice has the same effect as running it once. You can't accidentally double-count a batch.

**The prep station: Silver (`processing/silver.py` + `data_quality/checks.py`).** This is where the real work happens. For each table it:

1. **Converts text to real types.** "1985-03-02" becomes a real date, "165.0" becomes a number.
2. **Normalises.** "male", "M" and "m" all become `M`. Times in `+05:30` become UTC. Glucose in mmol/L is multiplied by 18.016 to become mg/dL, so every value uses one standard unit (UCUM, the medical world's agreed list of unit spellings).
3. **Validates.** It checks that required fields are present, dates make sense (not in the future), values are plausible (a BMI between 10 and 80), lab codes are ones we know, and every visit or lab result belongs to a patient who actually exists.
4. **Quarantines.** Failing rows don't vanish. They go to `data/quarantine/` with a `_reject_reason` like `implausible_value` or `patient_not_in_silver`. Think of it as the labelled reject bin rather than the garbage chute.
5. **Deduplicates.** If the same record appears more than once, the most recently received *valid* version wins.
6. **Reports.** It writes a quality report: rows in, rows valid, rows rejected, duplicates removed, % missing per field, and a **quality score** (the share of rows that weren't rejected).

Silver produces four clean tables: `patients`, `encounters` (visits), `diagnoses` (unpacked from each visit) and `observations` (lab results and vitals).

**The plating station: Gold (`processing/gold.py`).** Gold builds two "dishes":

- **`patient_features`**: one row per patient with age, sex, latest BMI and HbA1c, average glucose and blood pressure, number of visits, and a diabetes yes/no flag. It's built to be fed straight into a future risk model.
- **`cohort_summary`**: counts by age band and sex, with diabetes prevalence and average BMI.

Before anything is written, Gold strips identity:

- The patient ID is replaced with a **pseudonym** made by **HMAC-SHA256**, a keyed fingerprint. It's like a wax seal: anyone holding the secret key gets the same seal for the same patient every time (so you can still link a patient's records across runs), but without the key you can't work backwards to the original ID.
- Birth date becomes **age**, with everyone over 89 grouped as "90" (a rule borrowed from the US HIPAA "Safe Harbor" method, because very old ages are rare enough to identify people).
- Name, phone and postal code are dropped entirely.
- In the cohort summary, any group with **fewer than 5 people is blanked out** (small-cell suppression), so nobody can say "there's only one 80-year-old woman with diabetes in this dataset, and I know who she is."

And there's a final safety latch: if any column on the list of direct identifiers is still present, Gold **refuses to write** and raises an error.

**The head chef: the Orchestrator (`orchestration/pipeline.py`).** One command runs the stations in order: (optionally) generate → Bronze → Silver → Gold. For each step it:

- times it,
- **retries up to 3 times** with growing pauses (1s, then 2s) if the failure is a file or disk hiccup,
- **fails immediately** on anything else (a real bug shouldn't be retried; it should be fixed),
- writes a **run record** (`data/runs/<run_id>.json`) whether the run succeeded or not,
- writes an **alert** to `data/alerts.jsonl` if the run failed or any table's quality score fell below the threshold (85% by default).

**The window: the Dashboard (`dashboard/app.py`).** A Streamlit web page (more on Streamlit in section 5) that reads the run records, quality report, Gold cohort summary and alerts, and shows them as metrics, tables and charts. It never reads Silver, so it never touches patient-level rows.

### Why this, and not the obvious alternative?

| Decision | The obvious alternative | Why we did it this way |
|---|---|---|
| **Bronze stores raw text, untouched** | Convert types as you load | If a value is malformed, a type-converting loader either crashes the whole load or quietly turns it into a blank. Keeping it as text means Silver can reject *that one row* with a clear reason, and you can always go back to the original. |
| **Silver is rebuilt from scratch every run** | Only process the new rows ("incremental") | A full rebuild is simple and always gives the same answer from the same inputs. At thousands of rows it takes seconds. The cost: it won't scale to millions. Phase 4 plans an incremental approach (Iceberg MERGE). |
| **Latest *valid* version wins on duplicates** | Keep the first one, or the latest one | Hospitals send corrections. "Latest" means a correction replaces the original. "Valid" means a *broken* correction can't wipe out a good record, because validation runs first and dedupe second. |
| **Each rejected row gets exactly one reason (the first rule it fails)** | List every reason | One reason per row means the counts add up and charts are honest. The trade-off: a row with three problems only shows the first. |
| **Records link only on the source `patient_id`** | Fuzzy-match people across systems by name and birth date | Fuzzy matching (a "Master Patient Index") is powerful but can wrongly merge two different people, and in healthcare that's dangerous. It's deliberately left as future work that needs proper validation. |
| **Pseudonyms with a secret key (HMAC)** | Plain hashing, or random IDs | A plain hash of "P0000001" can be cracked by hashing every possible ID. Random IDs can't link a patient across runs. A keyed hash gives you stable linkage *and* resistance to guessing, as long as the key stays secret. |
| **Plain pandas instead of Spark** | Start with Spark/Glue for "scale" | pandas runs on a laptop and is easy to test. The cleaning functions take a table and return a table, so they can later be moved to Spark without redesign. |
| **Local files instead of a database** | Postgres, a warehouse, etc. | Parquet files in folders map one-to-one onto cloud storage (S3 / Google Cloud Storage), which is exactly where this is headed. No database server to run. |

### Clever or unusual choices worth noticing

- **The generator sabotages its own data.** Most demo projects use clean sample data. This one injects every common real-world defect, so the tests prove the cleaning actually works.
- **Atomic writes.** Every Parquet file is written to a temporary name first and then renamed into place. If the machine crashes mid-write, you get the old file or the new file, never half of one. (See the landmine about Google Cloud in section 7, though.)
- **The "refuse to leak" latch in Gold.** A cheap, final check that has saved real teams from real incidents.
- **Logs are JSON.** Every log line is a structured record, so the cloud logging tools can search and filter it later without any changes.
- **One switch for fake vs real AWS.** All AWS connections go through `config/aws.py`. Set `AWS_ENDPOINT_URL` and everything talks to a local emulator with fake credentials. Leave it unset and it talks to real AWS. The two scripts that *must* hit real AWS actively refuse to run against the emulator.

### What could go wrong (architecturally)?

- **A source sends a file in a new format** (say, `.xml`). Bronze only knows CSV, JSON and Parquet, so it silently ignores anything else. Nothing breaks, but the data never arrives. Watch the "Records in" number on the dashboard.
- **A source renames a column.** Silver's checks will flag it as missing in every row, the quality score will crash, and an alert fires. That's good: loud failure beats silent corruption.
- **Data volume grows 100×.** The full rebuild and single-machine pandas will slow down and eventually run out of memory. That's the Phase 4 trigger.

---

## 3. Codebase Structure: The Filing System

### The folder tree

```
healthcare-data-platform/
├── config/                  Settings and the AWS connection switch
│   ├── settings.py          Reads .env, data folder, quality threshold, secret key
│   └── aws.py               One place that creates AWS connections (real or emulator)
├── healthcare_models/
│   └── schemas.py           The "rule book": file names, required fields, units, codes, PII list
├── ingestion/
│   ├── batch.py             Bronze: land files, fingerprint them, add lineage
│   └── sources/
│       └── synthetic.py     The fake-data generator (with deliberate defects)
├── data_quality/
│   └── checks.py            Reusable validation, quarantine, dedupe and report helpers
├── processing/
│   ├── silver.py            Clean, normalise, validate, dedupe
│   └── gold.py              Pseudonymise, build features and cohort summary
├── orchestration/
│   └── pipeline.py          ★ ENTRY POINT: runs everything, retries, records, alerts
├── dashboard/
│   └── app.py               ★ ENTRY POINT: the Streamlit monitoring page
├── infrastructure/
│   ├── terraform/           AWS blueprint (S3 bucket, encryption key, IAM role)
│   │   ├── environments/    dev.tfvars: region and environment name
│   │   └── policies/        IAM permission documents, kept as separate files
│   └── terraform-gcp/       Google Cloud blueprint (bucket, Cloud Run, IAP sign-in)
│       └── environments/    dev.tfvars: project, region, allowed dashboard users
├── scripts/
│   ├── plan_dev.ps1         Preview AWS changes (never applies them)
│   └── validate_iam_policies.py   Ask AWS to lint our permission files
├── tests/                   Automated checks (pytest)
├── docs/architecture.md     The technical architecture doc
├── data/                    ⚠ Generated, gitignored: landing/bronze/silver/gold/...
├── Dockerfile               Recipe for the container image
├── docker-compose.yml       Runs pipeline, dashboard and the AWS emulator locally
├── .env.example             Template for your settings file
├── README.md                Engineer-facing quick start
└── LOCAL_AWS.md             How the local AWS emulator works
```

### What each folder is for, and when you'd open it

**`healthcare_models/`: the rule book.** If this project were a legal system, this would be the constitution. It lists which file each source produces, which fields are required, which lab codes we accept (glucose, HbA1c, blood pressure, BMI), their correct units and plausible ranges, and which columns count as personal identifiers. **Open it when** a source adds a new lab test, a range needs adjusting, or a new identifier column appears. Almost every other folder reads from it, so changes here ripple everywhere (in a good way, since that's the point of having one rule book).

**`config/`: the thermostat.** Where the project reads its settings: where data lives, how strict the quality alarm is, and the secret pseudonymisation key. **Open it when** you add a new setting. You'll rarely need to.

**`ingestion/`: the receiving dock.** `batch.py` is Bronze. `sources/synthetic.py` is the fake supplier. **Open it when** you add a real data source or a new file format.

**`data_quality/`: the inspector's toolkit.** Small, generic helpers ("is this field missing?", "split good rows from bad", "keep the latest version", "write a report card"). Silver uses them. **Open it when** you change how quality is scored or how rejects are recorded.

**`processing/`: the kitchen proper.** Silver and Gold. **Open it when** you change a cleaning rule, add a Gold feature, or change privacy handling.

**`orchestration/`: the head chef.** **Open it when** you change the order of steps, retries, alerts, or command-line options.

**`dashboard/`: the window.** **Open it when** you want to show something new on the monitoring page.

**`infrastructure/`: the architect's drawings for the cloud.** Written in **Terraform**, a language for describing cloud resources ("I want a bucket, encrypted with this key, readable only by this account") so they can be created reproducibly instead of by clicking around a console. There are two sets of drawings, one for AWS (partial) and one for Google Cloud (complete enough to deploy). **Open it when** you deploy, or change who has access to what.

**`scripts/`: safety tools for AWS.** Neither changes anything; they only preview and check.

**`tests/`: the quality-control lab.** 19 automated checks run locally (plus 3 that need extra setup). **Open it when** you change anything, and run them afterwards.

**`data/`: the actual lake.** Created when the pipeline runs. Gitignored (never saved to version control), because one day it might hold real patient data.

### Naming conventions that aren't obvious

- **Columns starting with `_`** (`_source_file`, `_batch_id`, `_ingested_at`, `_reject_reason`) are bookkeeping added by the pipeline, not data from the source.
- **File prefixes `ehr_`, `hms_`, `lis_`** name the pretend source systems: Electronic Health Record (registration), Hospital Management System (visits), Laboratory Information System (lab results).
- **`hdp-`** in cloud resource names stands for "healthcare data platform", followed by the environment (`hdp-dev-...`).
- **Bronze file names are the first 16 characters of the file's fingerprint**, not a date. That's how the same content always maps to the same file.
- **`batch_seed42/`** in landing: the generator names its output folder by its random seed. Same seed, same data.
- **"Encounter"** is medical-data-speak for "a visit" (outpatient, inpatient or emergency). **"Observation"** means a measurement (lab result or vital sign).
- **`# shortcut:` comments** in the code mark deliberate simplifications, each with a note on when to upgrade. They're the project's technical debt ledger (see section 7).

### Entry points: where things start

1. **`orchestration/pipeline.py`** runs the whole pipeline (`python -m orchestration.pipeline`).
2. **`dashboard/app.py`** runs the monitoring page (`streamlit run dashboard/app.py`).
3. **`infrastructure/terraform-gcp/main.tf`** is where a cloud deployment starts.

---

## 4. Connections & Data Flow: How Things Talk to Each Other

Let's follow the ingredients through the kitchen for three real actions.

### Journey 1: "Run the pipeline with fresh data"

You type `python -m orchestration.pipeline --generate 1000`. Here's what happens:

1. **The head chef wakes up.** `main()` in `orchestration/pipeline.py` reads your options, sets up JSON logging, and calls `run()`. It creates a run ID like `20261021T083000Z-a1b2c3`, a timestamp plus a short random tag, and starts a run record marked "running".
2. **The supplier delivers.** Because you said `--generate 1000`, `synthetic.generate()` invents 1,000 patients (plus visits and lab results), sabotages a few percent of them, and drops three files into `data/landing/batch_seed42/`.
3. **The dock signs for crates.** `batch.ingest()` finds each file, computes its fingerprint, checks the guest book (`bronze/_manifest.json`), and if it's new, saves it to `bronze/<table>/<fingerprint>.parquet` with lineage stamps. If you run this again tomorrow with the same seed, the fingerprints match and nothing is re-ingested.
4. **The prep station gets to work.** `silver.build()` reads *all* Bronze files for each table and cleans patients first, because visits and lab results are only accepted if their patient made it through. Here's a concrete example: a lab row says glucose `6.2 mmol/L`. Silver multiplies by 18.016 → 111.7 mg/dL, checks that it's between 20 and 1000 (it is), and keeps it, preserving the original `6.2` and `mmol/L` in `source_value` and `source_unit`. A row saying BMI `400` fails the 10–80 range and goes to quarantine as `implausible_value`.
5. **Report card.** Silver writes `reports/quality_latest.json` and the quarantine files.
6. **Plating.** `gold.build()` reads the key from settings, builds features, swaps IDs for pseudonyms, checks nothing identifying slipped through, builds the cohort summary with small groups blanked, and writes both to `data/gold/`.
7. **Verdict.** The chef checks each table's quality score against the threshold (0.85). If any is lower, the run is marked `succeeded_with_quality_alerts` and an alert is written. Otherwise `succeeded`.
8. **Logbook.** Whatever happened (success or crash) the run record is saved to `data/runs/<run_id>.json`. A one-line summary prints to the screen.

If a step hits a file-system hiccup (an `OSError`, like a locked file), the chef waits 1 second and retries, then 2 seconds, then gives up. Any other error is treated as a real bug: the step is marked failed, an alert is written, and the run stops.

### Journey 2: "Open the dashboard"

1. You run `streamlit run dashboard/app.py` and open http://localhost:8501.
2. The page reads **every** run record in `data/runs/`, takes the latest, and shows its status, total records in/valid/rejected, and **data freshness** (hours since the last *successful* run).
3. It pulls the Silver quality results from inside the latest run record (not from Silver itself) and draws the quality table, rejection-reason chart and missing-fields table.
4. It reads `gold/cohort_summary/data.parquet` and shows it.
5. It shows run history and the 10 most recent alerts.

There are no buttons that change anything. The dashboard is strictly read-only, and in Docker and on Google Cloud the data folder is even mounted read-only, so it *couldn't* change anything if it tried.

### Journey 3: "A hospital sends a correction"

Imagine patient P0000042's birth date was wrong in Monday's file, and Tuesday's file has the corrected version.

1. Tuesday's file has a different fingerprint, so Bronze accepts it as a new batch. Monday's version stays in Bronze too, since Bronze never deletes.
2. Silver rebuilds from **all** Bronze files, so it sees both versions of P0000042.
3. Both are validated. Assuming both pass, dedupe sorts by `_ingested_at` and keeps Tuesday's.
4. If Tuesday's "correction" were itself broken (say, a blank birth date), it would be quarantined *before* dedupe, and Monday's good version would survive. A bad correction can't erase a good record.

### External services: who we talk to, and what happens if they fail

**Locally, nothing.** The pipeline and dashboard need no internet and no external service. That's a feature: there's nothing to go down.

**When deployed to Google Cloud**, these come into play:

| Service | Its job | If it fails... |
|---|---|---|
| **Cloud Storage** (the bucket) | Holds the whole `data/` lake, mounted into the containers like a folder | The pipeline can't read or write. File errors trigger the 3-try retry; if it's a real outage, the run fails and is logged. The dashboard shows stale data or errors. Nothing is corrupted, but see the atomic-write caveat in section 7. |
| **Secret Manager** | Holds the pseudonymisation key | The pipeline job can't start (the key is injected at startup). Data stays untouched. Retry later. |
| **Cloud KMS** | The encryption key for the bucket | Bucket reads/writes fail. Same as above. ⚠ If the KMS key is ever *destroyed*, the encrypted data is gone for good. |
| **Cloud Run** | Runs the pipeline job and the dashboard | No runs, no dashboard. Data is safe in the bucket. |
| **IAP** (Identity-Aware Proxy) | The bouncer that makes you sign in with Google before seeing the dashboard | No one can reach the dashboard. That's the safe way to fail. |

**For AWS**, the only external call today is from `scripts/validate_iam_policies.py` to AWS IAM Access Analyzer, which is a check you run by hand, not part of the pipeline.

### Authentication: how does the system know who you are?

The answer depends on where it's running.

- **Locally: it doesn't.** Anyone on your machine can run the pipeline and open the dashboard. The dashboard only listens on your own machine (`localhost`, or `127.0.0.1` in Docker), so nobody on your Wi-Fi can reach it. This is a known, accepted limitation for a local, synthetic-data MVP.
- **On Google Cloud: Google sign-in via IAP.** Think of IAP as a bouncer with a guest list. When you open the dashboard URL, Google asks you to sign in. IAP checks your account against `dashboard_users` in `environments/dev.tfvars`. On the list, you're in. Not on the list, you get turned away before the request ever reaches our code. Terraform even refuses entries that aren't `user:` or `group:`, so you can't accidentally list "everyone", and a test checks that nothing is ever granted to `allUsers`.
- **Machine identities.** Each piece of the system gets its own Google "service account" (a robot identity) with only the access it needs: the pipeline can read and write the bucket and read the key. The dashboard can only *read* the bucket and can't touch the key at all. No robot gets project-wide powers.
- **On AWS (blueprint only):** the planned pipeline role can be assumed only by AWS Glue jobs in your own account, and its permissions are split by zone: it can only *read* landing, *add to* Bronze (never delete), and fully rewrite Silver, Gold and Quarantine.

---

## 5. Technology Choices: The Toolbox

Think of the stack as a small kitchen crew:

- **Python** is the language everyone in the kitchen speaks.
- **pandas** is the prep cook. It chops, sorts, joins and counts tables of data.
- **Parquet / PyArrow** is the vacuum-sealed container. It stores tables compactly and keeps their types.
- **Streamlit** is the window display. It turns a Python script into a web page.
- **pytest** is the food-safety inspector who tastes everything before service.
- **Docker** is the food truck, the same kitchen packed so it runs anywhere.
- **Terraform** is the architect, drawing up the building plans for the cloud.
- **boto3 / MiniStack** are the AWS phone line and a practice phone that rings a fake AWS.

| Technology | What It Does Here | Why This One | Watch Out For |
|---|---|---|---|
| **Python 3.11+** (image uses 3.13) | Everything in the pipeline and dashboard | The default language of data work; every library we need exists | Local version and Docker version can differ; test with both if behaviour seems odd |
| **pandas 3.0** | All cleaning, joining and aggregating | Simple, well known, runs on a laptop, easy to unit-test | Single machine, everything in memory. Fine for thousands to low millions of rows, not beyond. Free. |
| **PyArrow / Parquet** | File format for every zone | Compact, keeps types (dates stay dates), readable by Spark, Athena, BigQuery, so it's future-proof | Not human-readable. You can't just open it in Notepad. Free. |
| **Streamlit 1.66** | The monitoring dashboard | A useful dashboard in ~80 lines of Python, no front-end skills needed | Re-runs the whole script on every page interaction; fine for a small internal tool, not for heavy public traffic. Usage telemetry is turned **off** in `.streamlit/config.toml`. Free. |
| **pytest 9** | 19 automated tests (+3 optional) | The Python standard for testing | Some tests are deliberately skipped by default (see section 6). Free. |
| **Docker / Docker Compose** | Packages the app; runs pipeline, dashboard and emulator side by side | "Works on my machine" becomes "works on every machine", and the same image is deployed to Cloud Run | The container runs as a non-root user, which is good. The Docker socket is never shared with containers (that would give them control of your computer). Free locally. |
| **Terraform** | Describes cloud resources for AWS and GCP | Repeatable, reviewable, version-controlled infrastructure instead of console clicking | State is a **local file** right now (see landmines). Free tool; you pay for what it creates. |
| **boto3** | Talks to AWS | The official AWS library for Python | Only used by scripts and tests today, not by the pipeline. Free. |
| **MiniStack** (Docker image) | Pretends to be AWS on your laptop (S3, DynamoDB, Athena...) | Test AWS code without an AWS account or a bill | It's an imitation: it **doesn't enforce permissions**, Glue Spark jobs don't run, and it forgets everything on restart. "It answered" doesn't mean "it behaves like AWS". Free. |
| **Google Cloud Run** | Runs the pipeline (as a job) and dashboard (as a service) | No servers to manage; you pay only while it runs; the dashboard is capped at 1 instance | Pay-per-use, typically very low for a dev workload. The dashboard can go idle and take a moment to "wake up". |
| **Google Cloud Storage + KMS** | The data lake bucket, encrypted with our own key (CMEK) | Customer-managed key means *we* control (and can revoke) the encryption, a common requirement for health data | Storage is cheap; KMS keys have a small monthly cost per key version. The bucket keeps old file versions for 30 days (useful for recovery, costs a little extra). |
| **Secret Manager** | Stores the pseudonymisation key | The key never touches the image, Git or Terraform's records | Small per-secret and per-access cost. |
| **IAP** | Google sign-in in front of the dashboard | Proper login without writing any login code | Uses some beta Terraform features (`google-beta`), which may change. |
| **Cloud Audit Logs (data access)** | Records every read/write of lake files and the key | You need to know who accessed health data, and when | Data-access logs can generate a *lot* of log volume. Keep an eye on logging costs. |
| **AWS (S3, KMS, IAM)**: blueprint only | Bucket, encryption key and pipeline role are defined, not deployed | The original long-term target (Glue, Step Functions, etc.) | Only a slice of the planned AWS setup exists. There's no compute (Glue/Lambda) defined yet. |

**Medical standards** are part of the toolbox too, even though they aren't software:

- **LOINC** codes identify lab tests (e.g. `2345-7` = glucose).
- **ICD-10** codes identify diagnoses (e.g. `E11` = type 2 diabetes).
- **UCUM** standardises unit spellings (e.g. `mm[Hg]`).
- **FHIR R4** is the modern standard format for exchanging health records. The Silver tables are designed to map neatly onto FHIR's Patient, Encounter, Condition and Observation (see `docs/architecture.md`), so a future FHIR connector won't need a redesign.

**Why not the alternatives?**

- **Why pandas and not Spark from day one?** Spark needs a cluster, is slow to start, and is much harder to test. Writing the logic as plain "table in, table out" functions means it can be moved to Spark later, once there's a real scale problem to solve.
- **Why Streamlit and not a React app or a BI tool?** A React app would take far longer to build, and a BI tool (QuickSight, Looker) needs a warehouse behind it. For an internal monitoring page, Streamlit is the fastest path.
- **Why Parquet files and not a database?** It keeps the local and cloud setups the same: folders of files become buckets of files. A database would add a server to run, secure and pay for.
- **Why both AWS and GCP?** AWS was the original Phase 2 plan. The GCP setup was added as a quicker, complete route to a working, secured cloud deployment with zero Python changes. Both blueprints exist side by side, but only GCP is ready to deploy.

---

## 6. Environment & Configuration

### The settings file

Settings live in a file called **`.env`** in the project root. It's a simple list of `NAME=value` lines. You make yours by copying `.env.example`. It is **never** saved to Git.

| Setting | What it controls, in plain words | Required? |
|---|---|---|
| `HDP_PSEUDONYMIZATION_KEY` | The secret used to scramble patient IDs into pseudonyms in Gold. Must be at least 32 characters. Without it, the Gold step refuses to run. | **Yes** |
| `HDP_DATA_DIR` | Which folder holds the data lake. Defaults to `./data`. In Docker and Cloud Run it's `/app/data`. | No |
| `HDP_QUALITY_THRESHOLD` | How strict the quality alarm is. `0.85` means "alert if more than 15% of a table's rows were rejected." | No |
| `AWS_ENDPOINT_URL` | If set (to `http://localhost:4566`), all AWS code talks to the local MiniStack emulator with fake credentials. If unset, it talks to real AWS. | No; leave unset unless testing with MiniStack |
| `AWS_PROFILE` | Which of your AWS logins to use for the AWS scripts (e.g. `hdp-dev`). Set in your shell, not `.env`. | Only for AWS scripts |

**Small but important detail:** if a setting exists *both* in your shell and in `.env`, the **shell wins**. And the `.env` reader is deliberately basic: it doesn't understand quotes, so `KEY="abc"` would include the quote marks as part of the value. Write values without quotes.

### Environments: development vs staging vs production

Honest answer: **there is only one environment today, `dev`.**

- **Local** (your laptop or Docker): synthetic data, no login.
- **GCP dev**: defined in `infrastructure/terraform-gcp/environments/dev.tfvars` (project, region `asia-south1` Mumbai, allowed dashboard users).
- **AWS dev**: defined in `infrastructure/terraform/environments/dev.tfvars` (region `ap-south-1` Mumbai). Plan-only so far.

The Terraform is written so that a `staging.tfvars` or `prod.tfvars` could be added, and resource names already include the environment (`hdp-dev-...`). But no staging or production files exist yet, and there's no automated deployment pipeline (CI/CD).

### "If you need to change X..."

- **Make the quality alarm stricter or looser.** Set `HDP_QUALITY_THRESHOLD` in `.env` (locally) or as an environment variable on the Cloud Run job. *Be careful:* too strict and every run alerts, so people start ignoring alerts. Too loose and real problems slip through.
- **Add a new lab test (e.g. cholesterol).** Add its LOINC code, unit and plausible range to `OBSERVATION_CODES` in `healthcare_models/schemas.py`, plus any unit conversions to `UNIT_CONVERSIONS`. *Be careful:* until you do, every cholesterol row is quarantined as `unknown_code`, and the quality score drops. To *use* it in Gold you'd also edit `processing/gold.py`.
- **Change the small-cell suppression limit (5).** It's `MIN_CELL_SIZE` in `config/settings.py`. *Be careful:* lowering it increases re-identification risk. Treat that as a privacy decision, not a tuning knob.
- **Let someone else see the cloud dashboard.** Add `"user:their@email.com"` to `dashboard_users` in `infrastructure/terraform-gcp/environments/dev.tfvars` and run `terraform apply`. *Be careful:* they will see cohort aggregates. Make sure they're allowed to.
- **Point at real hospital data.** **Don't**, not yet. The README is explicit: real patient data needs authorisation, a privacy assessment and the planned cloud controls first. Also, the Docker image's default command *always generates synthetic data*, so the cloud job would keep mixing fake patients into the lake (see landmines).

### Secrets and keys (what they connect to, never the values)

| Secret | Where it lives | What it unlocks |
|---|---|---|
| Pseudonymisation key | Locally: `.env`. On GCP: Secret Manager secret `hdp-dev-pseudonymization-key` (only the pipeline's robot identity can read it). | The ability to turn patient IDs into pseudonyms, and anyone holding it plus the original IDs could link pseudonyms back to patients |
| AWS credentials | Your AWS SSO login (`aws sso login --profile hdp-dev`), never in the repo | Your AWS dev account |
| Google credentials | Your `gcloud` login, never in the repo | Your Google Cloud project |

`.gitignore` blocks `.env`, key files, `credentials.json`, `token.json` and Terraform state files from ever being committed. `.dockerignore` keeps `.env` and `data/` out of the container image too.

---

## 7. Lessons Learned: The War Stories

A note on honesty first: this project's Git history is two commits long, so there's no long diary of bugs and fixes to mine. What follows comes from the code itself: comments left by the builder, deliberate defences that only exist because someone thought about a failure, and problems found while writing this document. Where something is an inference rather than a recorded event, it says so.

### Bugs & Fixes

**The PowerShell dot trap.** In `scripts/plan_dev.ps1` there's a comment explaining that Windows PowerShell 5.1 splits an unquoted argument like `-out=dev.tfplan` at the dot, so Terraform receives garbage. *Cause:* PowerShell's argument parsing is surprising around dots and equals signs. *Fix:* quote the arguments. *Lesson:* when a command works in a tutorial but fails on Windows, suspect the shell before the tool.

**Athena on the emulator wouldn't create tables.** `LOCAL_AWS.md` records that on MiniStack, Athena's `CREATE DATABASE` / `CREATE EXTERNAL TABLE` commands fail and there's no default database. *Fix:* define tables in the Glue Data Catalog instead, which is how Terraform will do it in real AWS anyway. *Lesson:* emulators imitate, and they don't always imitate the part you need.

**Mixed time zones in hospital visits.** The generator deliberately writes ~20% of visit times in Indian Standard Time (`+05:30`) instead of UTC, because real hospital systems do this. Silver converts everything to UTC. Without that step, a visit at 9 a.m. IST and one at 3:30 a.m. UTC (the same moment) would look 5½ hours apart.

**Two glucose units.** About 30% of glucose results come in mmol/L instead of mg/dL. Without conversion, a perfectly normal reading of 5.5 mmol/L would look like a dangerously low 5.5 mg/dL. Silver converts first and *then* checks plausibility, so the range check is always applied in one unit.

### Found while writing this document (worth fixing)

1. **✅ Fixed: a typo in the cloud dashboard guest list.** `infrastructure/terraform-gcp/environments/dev.tfvars` had an extra "h" in the one allowed email address, which would have made IAP turn the owner away at their own dashboard. *Lesson:* IAP gives no warning for an address that doesn't match anyone. It just denies access, so double-check spellings in `dashboard_users`.
2. **🟡 The README says "16 tests"; there are now 19** (plus 3 optional). Minor, but stale docs erode trust.
3. **🟡 The README GCP section and `terraform-gcp/` are uncommitted.** They exist only on this machine until committed.

### Pitfalls & Landmines

**💣 The pseudonymisation key is forever.** This is the biggest one. Gold pseudonyms are only stable *because the key never changes*. If you rotate or lose the key, every patient gets a brand-new pseudonym on the next run, and anything downstream that linked records by pseudonym (a model's training history, an analyst's saved cohort) silently breaks. If the key leaks, anyone with it and a list of patient IDs can reverse the pseudonyms. Treat it like the master key to the building: back it up securely, and never "just regenerate" it.

**💣 One bad patient record takes their whole history with it.** Silver only accepts visits and lab results for patients who passed validation. So if a patient's registration has a blank birth date, *all* of their visits and lab results get quarantined as `patient_not_in_silver`. That's deliberately strict, but it means one upstream typo can make a patient vanish from Gold entirely, and it inflates rejection counts in the other tables. When `patient_not_in_silver` spikes, look at the patients table first.

**💣 The cloud job always generates fake data.** The Docker image's default command is `--generate 1000`. That's fine for a demo. But the Cloud Run job uses that default, so every execution writes a synthetic batch into the lake. (Thanks to fingerprinting, re-running with the same seed adds nothing new, but it's still fake data in the lake.) Before any real data, override the job's command to drop `--generate`.

**💣 "Atomic" writes aren't atomic on Google Cloud Storage.** Locally, writing to a temp file and renaming it is instant and safe. On Cloud Run, the data folder is a Cloud Storage bucket pretending to be a disk, and there a rename is really "copy, then delete". A crash at the wrong moment could leave a stray `.tmp` file or a half-finished swap. The bucket keeps 30 days of old versions, which is your safety net, but the guarantee is weaker in the cloud than the code comment suggests. *(Inference from how the storage mount works; not observed in this project.)*

**💣 Two runs at once will step on each other.** Nothing stops two pipeline runs from going at the same time. Both would read and rewrite the Bronze guest book and Silver files. Locally that's unlikely. On Cloud Run, someone pressing "execute" twice could do it. Run one at a time.

**💣 Changing a validation rule rewrites history.** Because Silver is rebuilt from *all* of Bronze every run, a stricter rule applies retroactively to every record ever received. That's often what you want, but your dashboard's numbers will jump and it will look like an incident.

**💣 Gold's ages change every day.** Age is calculated against "today", so the same Silver data produces slightly different Gold on different days. That matters if you ever need to reproduce a past analysis exactly. The functions accept an `as_of` date for precisely this reason, but the pipeline doesn't pass one.

**💣 Terraform's memory is a file on one laptop.** Terraform keeps a "state" file to remember what it has built. Here it's stored locally (flagged with a `shortcut:` comment in both blueprints). If that file is lost, Terraform forgets the cloud resources exist. If two people apply at once, they can corrupt it. Move it to a shared, locked bucket before anyone else touches the infrastructure.

**💣 Nobody actually gets paged.** "Alerts" are lines in a local file and log messages. If a run fails at 3 a.m., nobody is told unless they look. Phase 2 plans real notifications (SNS on AWS).

**💣 The dashboard reads *every* run record, every time.** Fine for hundreds of runs, but the `runs/` folder grows forever and the page will get slower. Eventually you'll want to prune old runs or read only the latest few.

**💣 MiniStack makes permission bugs invisible.** It accepts any request regardless of IAM policy. A test passing against MiniStack tells you nothing about whether real AWS will allow it. That's why the IAM checks run only against the real dev account.

### Known technical debt (and why it exists)

Every item below is a conscious MVP trade-off, most marked in the code with a `# shortcut:` comment:

| Debt | Why it's acceptable for now | When to pay it off |
|---|---|---|
| Silver full rebuild each run | Simple, correct, fast at this size | When runs take minutes, or data reaches millions of rows (Phase 4: Iceberg MERGE) |
| pandas on one machine | Easy to build and test | Same trigger (Phase 4: PySpark/Glue) |
| Homemade `.env` reader | Four settings don't need a library | If `.env` grows or needs quoting (switch to `python-dotenv`) |
| Alerts in a local file | Nobody else is watching yet | Before anyone depends on the data |
| Local Terraform state | One person, dev only | Before a second person applies |
| No access control locally | Local, synthetic data only | Handled in the cloud by IAP/IAM |
| Only 4 tables modelled | Enough to build a diabetes feature set | When procedures, medications or allergies matter |
| No CI/CD | Solo project | Before multiple contributors or a production environment |

### Discoveries

- **Breaking your own test data is the most effective testing trick in the project.** The generator's sabotage makes every rejection reason appear in every test run, so the tests prove each defence actually fires.
- **"Table in, table out" functions pay off twice.** They're trivially testable today and portable to Spark tomorrow.
- **Emulators are great for wiring, useless for permissions.** MiniStack proved S3, DynamoDB and Athena calls work. It cannot prove anything about who is allowed to do what.
- **GCP got to a secure deployment faster than AWS.** Cloud Run can mount a bucket as a folder, so the Python code didn't change at all, and IAP gave real login with zero login code. The AWS path needs Glue jobs, Step Functions and code changes.

**If I were starting over, I would...**

- pass a fixed `as_of` date through the pipeline from day one, so every run is reproducible;
- add a simple lock (even a "run in progress" file) to prevent overlapping runs;
- write down the key-management policy (backup, who holds it, "never rotate without a migration plan") before writing the key code;
- set up remote Terraform state and a tiny CI job (run `pytest` on every change) before the second commit.

### Engineering Wisdom

- **Never throw data away silently.** Quarantine with a reason beats deleting, and deleting beats silently "fixing". The reject bin is evidence.
- **Validate, then deduplicate.** Order matters: it's what keeps a broken correction from overwriting a good record.
- **Keep raw data raw.** If you ever wonder "what did the hospital *actually* send?", Bronze has the answer.
- **Make re-runs safe.** Fingerprints, full rebuilds and atomic writes all serve one goal: you should never be afraid to press "run" again.
- **Retry the weather, not the bugs.** Retrying a locked file makes sense. Retrying a coding error just produces the same error three times, slower.
- **Put privacy checks in code, not in a checklist.** The "refuse to write if an identifier leaks" latch is three lines long and never forgets.
- **Pseudonymisation is not anonymisation.** The README says this plainly, and it's worth repeating: this project *reduces* re-identification risk, it doesn't eliminate it, and it doesn't by itself make anything HIPAA or DPDP-compliant.
- **Least privilege by default.** The dashboard can't write and can't read the key. The pipeline can't delete raw data (on AWS). Every identity gets the narrowest door that works.

---

## 8. Quick Reference Card

### Run it locally (from zero)

You need **Python 3.11 or newer** installed. Then, in a terminal in the project folder:

1. Create an isolated Python environment:
   ```bash
   python -m venv .venv
   ```
2. Activate it (Windows):
   ```bash
   .venv/Scripts/activate
   ```
3. Install the libraries:
   ```bash
   pip install -r requirements.txt
   ```
4. Create your settings file:
   ```bash
   cp .env.example .env
   ```
5. Generate a secret key, then paste the output after `HDP_PSEUDONYMIZATION_KEY=` in `.env`:
   ```bash
   python -c "import secrets; print(secrets.token_hex(32))"
   ```
6. Generate 1,000 synthetic patients and run the whole pipeline:
   ```bash
   python -m orchestration.pipeline --generate 1000
   ```
7. Open the dashboard at http://localhost:8501:
   ```bash
   streamlit run dashboard/app.py
   ```

**Or with Docker** (after steps 4–5):

```bash
docker compose run --rm pipeline
```

```bash
docker compose up dashboard
```

### Key URLs

| What | Where |
|---|---|
| Local dashboard | http://localhost:8501 |
| Local AWS emulator (MiniStack) health check | http://localhost:4566/_ministack/health |
| Cloud dashboard (GCP) | Run `terraform output dashboard_url` in `infrastructure/terraform-gcp` after deploying |
| Production / staging | **None exist yet** |

### When something breaks

There's no on-call team. You're it. Check these places, in this order:

1. **The terminal output.** Every log line is JSON with a `msg` and details.
2. **`data/alerts.jsonl`**, the list of alerts.
3. **`data/runs/<latest>.json`**, which step failed and the exact error.
4. **`data/quarantine/*.parquet`**, the rejected rows and their `_reject_reason`.
5. **`data/reports/quality_latest.json`**, the per-table report card.
6. The **Troubleshooting** table in `README.md`.

| You see | It means | Do this |
|---|---|---|
| `HDP_PSEUDONYMIZATION_KEY must be set...` | No key, or too short | Put a 32+ character key in `.env` |
| `Bronze is missing data for: [...]` | Nothing in `data/landing/` | Run with `--generate 1000` |
| Status `succeeded_with_quality_alerts` | A table had too many rejected rows | Look at quarantine and the rejection-reason chart |
| Dashboard: "No pipeline runs yet" | Pipeline hasn't run, or is looking at a different data folder | Run the pipeline; check `HDP_DATA_DIR` matches |
| Lots of `patient_not_in_silver` | Patients were rejected, taking their visits/labs with them | Fix the patients table problem first |

### Most-used commands

Run all tests:
```bash
python -m pytest
```

Process only new files (no generation):
```bash
python -m orchestration.pipeline
```

Simulate a second, different source batch:
```bash
python -m orchestration.pipeline --generate 500 --seed 7
```

Start the local AWS emulator:
```bash
docker compose up -d ministack
```

Run the emulator-only tests:
```bash
python -m pytest -m aws_local
```

Preview AWS infrastructure changes (needs `aws sso login --profile hdp-dev` first; never applies):
```bash
powershell -File scripts/plan_dev.ps1
```

Run the cloud pipeline job on GCP (after deploying per `README.md`):
```bash
gcloud run jobs execute hdp-dev-pipeline --region asia-south1 --wait
```

### Where to read more

- `README.md`: the engineer's quick start, Docker, GCP deploy steps, troubleshooting.
- `docs/architecture.md`: the technical architecture, design decisions, FHIR mapping, AWS roadmap.
- `LOCAL_AWS.md`: everything about the MiniStack emulator and its limits.

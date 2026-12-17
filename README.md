# Real-Time Fraud Detection Platform

A production-style portfolio system that turns payment events into calibrated fraud probabilities,
business decisions, alerts, delayed-label metrics, drift reports, and operational dashboards. This is
an engineered application, not a notebook classifier, and deliberately separates model risk from the
policy that approves, reviews, or blocks a payment.

## Why this project exists

Fraud detection is a useful intersection of machine learning, streaming, backend design, data
engineering, MLOps, and business decision-making. This repository demonstrates those disciplines in
one locally reproducible system while being honest about its synthetic data and single-machine scale.

```mermaid
flowchart LR
    S[Transaction simulator] -->|transactions.v1| K[Redpanda]
    A[FastAPI] --> O[(Transactional outbox)]
    K --> W[Fraud scoring worker]
    A --> F[Feature engine]
    W --> F
    F --> M[Calibrated champion]
    M --> D[Decision engine]
    D --> P[(PostgreSQL)]
    P --> O
    O -->|predictions / alerts| K
    K --> X[SHAP worker]
    P --> UI[Next.js Fraud Command Center]
    A --> PR[Prometheus]
    W --> PR
    PR --> G[Grafana]
    T[Training pipeline] --> ML[MLflow registry]
```

## Fraud Command Center

The analyst-facing Next.js interface connects scoring, investigation, and model monitoring in one operational workflow.

### Operational overview

<img src="https://cenkakcadogan.com/images/projects/fraud/01-overview.png" alt="Fraud Command Center overview showing fraud KPIs, transaction activity, and risk monitoring." width="100%" />

<p align="center"><sub><strong>Command center overview.</strong> Live fraud KPIs, transaction activity, policy decisions, and risk monitoring in one workspace.</sub></p>

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="https://cenkakcadogan.com/images/projects/fraud/02-alerts.png" alt="Fraud Command Center alert and analyst review workflow." width="100%" />
      <br />
      <sub><strong>Alert and review workflow.</strong> Analyst-facing investigation flow for reviewing high-risk transactions and operational decisions.</sub>
    </td>
    <td width="50%" valign="top">
      <img src="https://cenkakcadogan.com/images/projects/fraud/03-model.png" alt="Fraud Command Center model monitoring interface." width="100%" />
      <br />
      <sub><strong>Model monitoring.</strong> Performance, thresholds, and active model state exposed alongside the operational system.</sub>
    </td>
  </tr>
</table>

## Implemented capabilities

- FastAPI scoring with strict Pydantic contracts, OpenAPI docs, health checks, idempotent transaction
  IDs, and a normalized SQLAlchemy/PostgreSQL data model.
- Redpanda topics for transactions, predictions, alerts, confirmed labels, and dead-letter events;
  manual offset commits and a transactional outbox prevent database/event divergence.
- Point-in-time amount, behavioral, velocity, novelty, IP, and geographic features. Every online
  history query excludes the current and future events.
- Logistic Regression, random undersampling, and SMOTE baselines plus Optuna-tuned Random Forest and
  XGBoost with chronological splits, calibration, business-cost thresholding, nested MLflow runs,
  lineage metadata, and guarded champion/challenger aliases.
- Separate risk score and decision policy with configurable review/block thresholds and escalation
  rules for bursts, anomalous amounts, new devices, and impossible travel.
- Asynchronous SHAP explanations for alerts, a transparent reason-code fallback, delayed confirmed
  labels, PSI/KS/Jensen–Shannon drift checks, and champion/challenger promotion gates.
- Two-window segment drift and 200-label delayed-performance triggers create idempotent retraining
  jobs; passing challengers still require explicit, audited manual promotion.
- Next.js/TypeScript Fraud Command Center plus Prometheus/Grafana system telemetry.
- A filterable authorization feed and same-page investigation workspace with immutable point-in-time
  feature snapshots, user history, reason codes/SHAP factors, and lightweight analyst case resolution.
- Alembic migrations, structured JSON logs, Docker Compose, pytest, Ruff, mypy configuration, and a
  real Locust workload.

## Measured demo model results

These values come from `artifacts/challenger_model_report.json`, generated locally on 2026-08-26 UTC. The demo used a
deterministic 249,992-row sample distributed across the full Fraud Detection Handbook timeline. The
latest 15% was untouched until final evaluation.

| Metric | Held-out result |
|---|---:|
| Selected challenger | Random Forest |
| Precision | 0.9266 |
| Recall | 0.3108 |
| F1 | 0.4654 |
| PR-AUC | 0.3363 |
| ROC-AUC | 0.6677 |
| False-positive rate | 0.000215 |
| False-negative rate | 0.6892 |
| Review / block thresholds | 0.15 / 0.40 |

Accuracy is intentionally not a selection metric: a model predicting “legitimate” for nearly every
payment can have excellent accuracy and still miss the fraud class. The champion was selected by
validation-period expected business cost, with PR-AUC as a tie-breaker. The reported cost value is a
configured simulation objective, not claimed financial savings.

## Data and leakage controls

The core source is the open [Fraud Detection Handbook simulated dataset](https://fraud-detection-handbook.github.io/fraud-detection-handbook/Chapter_3_GettingStarted/SimulatedDataset.html).
It contains chronological customer/terminal/amount events and time-dependent fraud scenarios. The
download script records the observed archive SHA-256.

Deterministic enrichment adds operational fields needed by the live event contract. Country/device
takeover context is label-conditioned synthetic behavior and is therefore **excluded from model
features**; it is used only to exercise explicit online rules and dashboards. `TX_FRAUD_SCENARIO`, the
target, and future aggregates are never model inputs; shared feature contracts and leakage tests enforce
these exclusions.

## Run locally

### Docker Compose

Docker Desktop is required. The Compose topology has been verified locally, including first-run data
preparation, model training and registration, application migrations, and service health checks.

```bash
cp .env.example .env
docker compose up --build
```

The first start downloads the public data, creates a distributed demo sample, trains/registers the
model, applies migrations, and starts the services. Cached named volumes make later starts faster.
MLflow keeps its metadata database beside its registry artifacts in the persistent
`model_artifacts` volume, isolating its internal migrations from the application's PostgreSQL schema.

| Service | URL |
|---|---|
| API | http://localhost:8000 |
| Swagger | http://localhost:8000/docs |
| Fraud Command Center | http://localhost:8501 |
| MLflow | http://localhost:5000 |
| Prometheus | http://localhost:9090 |
| Grafana | http://localhost:3000 |

Use `docker compose --profile full up --build` to expose Redpanda Console and run the full-dataset
training job. This is substantially heavier than the demo profile.

### Native development

```bash
python -m venv .venv
.venv/Scripts/pip install -e ".[ml,streaming,dashboard,dev]"
python -m scripts.bootstrap
uvicorn apps.api.main:app --reload
```

Run the worker, simulator, explainer, monitor, and dashboard in separate terminals. PostgreSQL and
Redpanda connection settings come from `.env`.

## API example

```bash
curl -X POST http://localhost:8000/transactions \
  -H "Content-Type: application/json" \
  -d '{
    "transaction_id":"txn-123","user_id":"user-883","merchant_id":"merchant-124",
    "timestamp":"2026-08-10T18:43:21Z","amount":149.95,"currency":"USD",
    "merchant_category":"electronics","country":"US","device_id":"device-992",
    "ip_address":"192.0.2.10","channel":"web"
  }'
```

Important endpoints include the filterable `GET /transactions` feed,
`/transactions/{id}/investigation`, `/transactions/{id}`, `/predictions/{id}`,
`/predictions/{id}/explanation`, `/alerts`, `PATCH /alerts/{id}` analyst workflow,
`/transactions/{id}/label`, `/model/info`, `/analytics/model-performance`, `/health/ready`, and
`/metrics`.

In the Fraud Command Center, select a transaction row to inspect its authorization-time behavior,
model decision, triggered rules, explanation, and earlier user activity. Review/block alerts can be
moved into review and resolved as fraud or legitimate; resolution atomically writes the delayed label
used by performance monitoring.

## Testing and benchmarks

```powershell
./scripts/verify.ps1 -Integration -Frontend
```

The 2026-08-27 Phase 6 core acceptance run passed 33 backend unit/contract tests, 2 real-infrastructure
Testcontainers tests (PostgreSQL and Redpanda), and 2 Playwright analyst-flow tests. Ruff, strict mypy,
ESLint, TypeScript, both production image builds, and a clean-volume Compose bootstrap also passed.
The complete 10/50/100-user and streaming benchmark matrix has not yet been published; latency and
throughput therefore remain **Not measured**. Never copy the target p95 under 100 ms into a CV as if it
were a result. The V1 release gate therefore remains conditional on publishing that matrix.

### Phase 7A benchmark runbook (FD-701 and FD-702)

Baseline commit `c630c640458c0c5255980c9b49027b6994e172ce` passed 35 backend tests before
these changes. Run the commands from the repository root on a dedicated development stack.
The measured setup used Debian 13 x86-64, Python 3.12.14, a four-CPU quota, 32 GiB RAM,
PostgreSQL 16 Alpine and Redpanda v24.2.18 from Compose. One native Uvicorn process, one
scoring worker and the load generator share this machine. The Next.js production server
can remain idle. Stop any other simulator, API or scorer on the same stack before switching
models. The tests persist transactions, alerts, topic data and outbox rows. Use a fresh
database and broker for an independent matrix and retain them across its 18 runs.

#### Cloud setup and calibrated demo

Use the prepared virtual environment or create it with `uv venv --python 3.12 .venv`.
The overrides below take precedence over Compose hostnames in the local .env file.

```bash
cd /workspace/Real-Time-Fraud-Detection-Platform
source .venv/bin/activate
export UV_CACHE_DIR=/tmp/frauduv UV_SYSTEM_CERTS=true
uv pip install -e '.[ml,streaming,dashboard,dev]' 'numpy==2.4.6' 'scikit-learn==1.10.0' \
  'mlflow==2.22.5' 'sqlalchemy==2.0.59' 'locust==2.48.0' 'confluent-kafka==2.16.2'
uv pip check
test -e .env || cp .env.example .env
export DATABASE_URL="$(sed -n 's/^DATABASE_URL=//p' .env.example | sed 's/@postgres:/@127.0.0.1:/')"
export KAFKA_BOOTSTRAP_SERVERS=127.0.0.1:19092 KAFKA_FETCH_WAIT_MS=5
docker compose up -d --wait postgres redpanda
alembic upgrade head
mkdir -p mlruns artifacts/benchmarks
export MODEL_PATH=artifacts/models/fd702-demo.joblib
export REPORT=artifacts/benchmarks/fd702-demo-report.json
export MLFLOW_TRACKING_URI=sqlite:///mlruns/fd702.db
unset MLFLOW_TRACKING_DISABLED
```

Reuse the trusted artifact and matching report when available. Otherwise run this block
once. It downloads the public archive, selects up to 250,000 evenly spaced rows, and
runs the existing chronological pipeline with sigmoid calibration and **one** Optuna trial
per tree family for readiness. This differs from the default 20-trial training budget.
It registers a local MLflow challenger without promoting it. SQLAlchemy 2.0 is needed
because MLflow 2.22.5 imports a pool class removed in 2.1.

```bash
python -m pipelines.training.data --profile demo --output data/processed/fd702.parquet
python -m pipelines.training.train --data data/processed/fd702.parquet --trials 1 \
  --artifact "$MODEL_PATH" --report "$REPORT"
```

The cloud smoke used 249,992 rows, archive SHA-256
`ef3de0bf9a4795b85b9a2b7bd3fc194bb05caf571b11314cf6f7679eeef8d2ea`
(see `data/raw/download_manifest.json`), seed 42 and calibrated Random Forest
`20261215214123-fd1c4fda7381`, MLflow `fraud-detector` version 1, alias `challenger`.
Its joblib SHA-256 was `35a1b0654a9d3a477fc21f267a4b6f71e0b18781ae104dc5f2a3649c1b5fcc6d`.
A new training run generates a new timestamped version. Check the fingerprint, registration
and artifact together. The report records the dataset fingerprint and tuning budget.

```bash
test -s "$MODEL_PATH" && sha256sum "$MODEL_PATH"
EXPECTED=$(python -c 'import json,os; r=json.load(open(os.environ["REPORT"])); assert r.get("registered_model_version"); print(r["model_version"])')
python -m uvicorn apps.api.main:app >artifacts/benchmarks/api.log 2>&1 &
API_PID=$!
python -m apps.worker.main >artifacts/benchmarks/worker.log 2>&1 &
WORKER_PID=$!
curl -fsS --retry 15 --retry-connrefused --retry-delay 1 http://127.0.0.1:8000/health/ready
curl -fsS http://127.0.0.1:8000/model/info
curl -fsS --retry 15 --retry-connrefused --retry-delay 1 http://127.0.0.1:9101/metrics | grep '^fraud_scorer_info'
```

Verify that both versions equal `$EXPECTED` and `bootstrap_model` is false. The smoke
thresholds were 0.05 and 0.15. If training or registration fails, inspect its output
and keep the run separate. For an explicit heuristic control only, before starting both
processes set `export MODEL_PATH=artifacts/models/absent-control.joblib`, confirm the path
is absent, and set `EXPECTED=bootstrap-heuristic`. Check for `bootstrap_model=true`.
The runner checks the API before and after each workload, samples worker identity, and
rejects predictions from a different model. Restart both processes after changing paths.

#### Smoke and subsequent matrix

```bash
# Pipeline check only
python -m benchmarks.run --expect-model "$EXPECTED" --level 10 --warmup 3 --measure 8 --repeats 1
# Full matrix for a subsequent task only
python -m benchmarks.run --expect-model "$EXPECTED" --seed 42 --warmup 120 --measure 300 --repeats 3
# After the last run, stop only the two processes launched above
kill "$API_PID" "$WORKER_PID"
```

Each invocation creates a new directory. Use `--workload stream` or `--workload api`
and optionally `--level 10`, `50` or `100` to split work across tasks. With the same native
dependencies and services on Windows, activate `.venv\Scripts\Activate.ps1`, set the same
environment variables in PowerShell and run the Python module or use
`./scripts/run_benchmarks.ps1 -ExpectedModel $Expected -Level 10 -WarmupSeconds 3 -MeasureSeconds 8 -Repeats 1`.
Set `$Expected` from the report's `model_version`. Omit the level and timing switches for
the full matrix. Both platforms use native Locust and the broker's published listener.

- Streaming runs at 10, 50 and 100 events/s, then Locust at 10, 50 and 100 concurrent
  users, three repetitions each. Each run warms up for 120 s and measures for 300 s.
  Allow at least 126 minutes plus startup, drain and queue recovery. API scoring also
  publishes to the input topic. The runner waits for three consecutive idle samples
  of worker lag and outbox depth before each run, with a four-hour timeout. The worker
  uses a 5 ms Kafka fetch wait for this profile to limit synchronous commit delays.
  The application default remains 500 ms. Lag is the worker's last observed high
  watermark minus processed offset per partition and can be stale between commits.
- The simulator and API identity sequence use seed 42 and unique run prefixes. Timestamps,
  run IDs, user scheduling and Locust's 50–200 ms think times vary. The API sends
  `POST /transactions` and ramps at the selected user count per second.
- Save `artifacts/benchmarks/<invocation>/<api|stream>-<level>-r<repeat>/` outside the
  checkout before discarding the machine. These files, the model, local MLflow store
  and reports are ignored by Git. `metadata.json` identifies source revision, dirty
  paths, package versions, parameters and both scorers. `events.jsonl` contains monotonic
  seconds relative to the start record. `summary.json` uses the half-open measurement
  window. Locust CSVs and logs include a two-second stopping margin. Use the JSON
  summary for the exact window. Missing summaries indicate incomplete runs.
- API throughput counts successful responses completed in the window. Errors divide
  failed responses by all completions. Percentiles use successful request latencies.
  Stream throughput counts unique first predictions received in the window, including
  warmup sends. Stream latency measures send to first receipt for IDs sent in the
  window, including drain. `in_window` counts IDs both sent and received in that window.
  Compare `sent` with `target_sends`. Duplicates are extra predictions for measured IDs.
  `lost` and stream error rate count measured IDs still missing after observation
  (up to 60 s drain plus 2 s duplicate watch), which may include delayed events.
  Producer errors are separately counted. Empty latency samples yield null percentiles.
- `resources.jsonl` samples host CPU, used memory, lag and pending outbox roughly twice
  per second. Linux cgroup v2 adds cumulative CPU microseconds and memory bytes, including
  the generator and other processes in the group. Mean cores use the CPU delta divided by
  elapsed microseconds. Peak memory is the maximum sampled value within the window.
  Keep smoke results separate from the matrix and inspect errors, lag and missed sends
  before interpreting any latency percentiles.

## Phase 8A — Point-in-time training features

Rebuild the demo from the repository root with the Python environment active.
Keep the Phase 7A Parquet file and registered model for historical comparisons.

```bash
python -m pipelines.training.data --profile demo --output data/processed/phase8-demo.parquet
python -m pytest tests/test_feature_parity.py tests/test_training_lifecycle.py
```

The training materializer replays each user's transactions through the live feature
calculator using the half-open UTC interval `[timestamp - 30 days, timestamp)`.
Chronological split boundaries move to the beginning of a timestamp group. Rebuild
both feature sets from the same source before comparing models.

The training CLI defaults to `--feature-set baseline` (10 columns, schema 1.0).
Opt in with `--feature-set extended` (schema 2.0) to include one-minute transaction
count, one-hour amount sum and distinct merchants in the last 24 hours. Both sets
exclude synthetic country and device signals. Use distinct artifact and report paths
and a separate MLflow store for experiments because training updates the challenger alias.

## Phase 8B — Offline comparison (FD-803 through FD-805)

Start in the repository root with the ML and development extras installed and the Phase 8A
demo Parquet file rebuilt. Use a new output directory for each experiment. The example
assumes the standard cached Handbook archive in `data/raw`. Run the full profile only
after the demo verifier succeeds.

```bash
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=4 LOKY_MAX_CPU_COUNT=4
export MPLCONFIGDIR=/tmp/mpl8 XDG_CACHE_HOME=/tmp/phase8-cache
python -m pipelines.training.compare --profile smoke
python -m pipelines.training.compare --profile demo --output artifacts/phase8/demo
python -m scripts.verify_phase8 artifacts/phase8/demo
python -m pipelines.training.data --profile full --output data/processed/phase8-full.parquet
python -m pipelines.training.compare --profile full --output artifacts/phase8/full
python -m scripts.verify_phase8 artifacts/phase8/full
```

Each run uses seed 42 and an isolated MLflow SQLite store at `mlruns/phase8.db`.
Smoke uses the demo data with one trial per tree family. Demo runs 10 per family
and full runs 20. Use `--trials N` or `--calibration sigmoid` for targeted experiments.
The comparison profile searches 50–150 trees with a 10–40% bootstrap fraction per
Random Forest tree and 100–300 rounds for XGBoost. The original training CLI retains
its search ranges. The comparison fits on the entire training partition, with the
existing class balancing, undersampling and SMOTE strategies for logistic regression.

1. Tune trees using the 13-feature training split and rank by selection-period cost
   with average precision as tie-breaker. Reuse those hyperparameters for both
   feature sets to compare inputs under matched settings.
2. Refit all five families through the end of selection. Freeze each fitted estimator,
   fit sigmoid and isotonic calibrators on the next 10%, and keep raw scores as a control.
3. On the threshold partition, use the existing 0.05 grid and a 5% manual-review cap.
   Report cost, block-only recall, precision, average precision (PR-AUC), Brier score,
   log loss and expected calibration error (ECE, 10 equal-width bins weighted by count).
   These are tuning estimates on the same rows used to choose thresholds. They exclude
   business-rule escalations. Phase 8D evaluates the reserved final 15%.
4. Archive the output directory with the source revision. The manifest records input
   hashes, split boundaries, source hashes, versions and MLflow run ID. CSV and JSON
   reports, a reliability plot, threshold probabilities and ten joblib bundles are
   retained locally. Bundles contain three estimator variants by default. They are
   offline comparison files and cannot be used directly as the API's MODEL_PATH.
   Use the verifier only on trusted local artifacts. It checks MLflow completion,
   model hashes, a prediction sample and all threshold costs and review rates.

### Recorded Phase 8B validation results

[All 60 comparisons](artifacts/phase8_comparison.csv) and [run settings, selected
parameters and file hashes](artifacts/phase8_runs.json) cover 249,992 demo and 1,754,113
full transactions. The demo used 24,999 threshold rows. The following results use the
175,412 full-profile threshold rows. Costs are simulated units. Compare within a profile.

| Model | Inputs | Calibration | Cost | Block recall | Review rate | PR-AUC | Brier |
|---|---:|---|---:|---:|---:|---:|---:|
| Random Forest reference | 10 | Sigmoid | 63,731.82 | 29.92% | 0.0103% | 0.3335 | 0.006431 |
| XGBoost | 13 | Raw | 61,894.69 | 30.74% | 0.1345% | 0.3394 | 0.133868 |
| Random Forest | 10 | Isotonic | 61,895.58 | 30.36% | 0.0393% | 0.3268 | 0.006277 |

Raw XGBoost had the lowest grid cost. Isotonic Random Forest was within one cost unit
and had the lowest Brier score. Its PR-AUC fell by 0.0067 against the refitted sigmoid
reference. The same rows served for threshold tuning and comparison, so these differences
require independent validation. No final test evaluation or alias change took place.

## Phase 8C — Cost-aware threshold search (FD-806 and FD-807)

Use the two verified Phase 8B comparison directories from the preceding commands.
The analysis reads only the threshold predictions and matching feature rows. It never
loads a serving model or updates a registry alias. Each output directory must be new.

```bash
python -m pipelines.training.business artifacts/phase8/demo --output artifacts/phase8/demo-policy
python -m pipelines.training.business artifacts/phase8/full --output artifacts/phase8/full-policy
python -m pytest tests/test_cost_policy.py
```

Pass `--cost-config configs/base.yaml` to specify the versioned cost assumptions.
By default a missed fraud costs its amount, a false block costs 25 and a review costs
5 with an assumed 80% catch rate. Compare against the 10-input sigmoid Random Forest
refitted in each profile using its Phase 8B grid thresholds. These are offline references.

The optimizer sorts each candidate's scores and scans cumulative counts and fraud
amounts with a sliding minimum. Equal scores stay together. Ordered cutoffs can also
fall in an empty gap to allow zero reviews. A candidate must preserve the number of
blocked frauds, stay within 5% reviews including observable rule escalations, lose
at most 0.01 average precision and reduce expected model-only cost. Ties favor higher
average precision, then model identifier. Infeasible candidates are reported explicitly.

[Demo results](artifacts/phase8c/demo/business_impact.json) and
[full-profile results](artifacts/phase8c/full/business_impact.json) separate score-only
decisions from replay with velocity and amount-ratio rules. The source lacks coordinates
for travel rules. Label-derived device and country signals receive no credit.

| Full validation, 175,412 transactions | Reference | Selected |
|---|---:|---:|
| Review / block thresholds (rounded) | 0.05 / 0.10 | 0.022244 / 0.068060 |
| Expected cost | 63,731.82 | 61,780.58 |
| Cost per 1,000 transactions | 363.33 | 352.20 |
| Blocked frauds out of 1,581 | 473 | 480 |
| Expected fraud amount captured including review | 70.81% | 71.88% |
| False blocks | 10 | 14 |
| Manual reviews | 18 | 71 |

The [30-candidate search](artifacts/phase8c/full/threshold_analysis.csv) retained the
reference model with revised thresholds. Its raw-score counterpart tied on cost.
The [81 scenarios](artifacts/phase8c/full/cost_sensitivity.csv) hold both policies fixed
while crossing review costs 2/5/10, false-block costs 10/25/50, catch rates 60/80/95%
and review caps 1/3/5%. All 81 showed lower cost within capacity. These estimates use
the same window that selected the thresholds. See Phase 8D for independent evaluation and registration. Use the full-precision JSON values for replay.

![Cost and block recall on the validation window](artifacts/phase8c/full/plots/cost_threshold.png)

## Phase 8D — Frozen holdout evaluation (FD-808 and FD-809)

The [final report](artifacts/phase8d/final_report.json) compares two policies on
263,117 later transactions, including 2,330 frauds from September 3–30, 2018 UTC.
Phase 8C froze both cutoffs before this evaluation. Both policies use the same
full-profile, 10-feature sigmoid Random Forest. The reference is the offline Phase 8B
grid policy. No deployed model or production alias was changed.

| Test metric | Reference | Challenger |
|---|---:|---:|
| Expected cost (simulated units) | 91,681.20 | 90,438.65 |
| Cost per 1,000 transactions | 348.44 | 343.72 |
| Block recall | 28.58% | 29.01% |
| Precision | 98.23% | 97.13% |
| Blocked frauds | 666 | 676 |
| False blocks | 12 | 20 |
| Manual reviews | 40 | 90 |
| Review rate including observable rules | 0.0152% | 0.0342% |
| Expected fraud amount captured including reviews | 69.57% | 70.14% |
| Average precision | 0.31837 | 0.31837 |

Expected cost fell 1.36%. The 95% percentile intervals for challenger minus reference
were −2,164.53 to −416.46 cost units and +0.208 to +0.692 percentage points of block
recall. The paired bootstrap resampled 28 UTC dates with replacement 10,000 times
(seed 42), using the same days for both policies and recomputing recall denominators.
Intervals describe day-to-day variation in this simulated holdout. The recommendation
uses point estimates. All [four checks](artifacts/phase8d/promotion_gates.json) passed,
including the 5% review cap and maximum 0.01 drop in average precision.

[Confusion matrices](artifacts/phase8d/confusion_matrix.png) ·
[Precision–recall curve](artifacts/phase8d/precision_recall.png) ·
[MLflow registration](artifacts/phase8d/registry.json)

The isolated Phase 8 registry recorded fraud-detector version 1 as challenger.
No champion existed there. The registration verification was resumed after normalizing
numeric alias targets to strings. The holdout was scored once. The model and registry
database remain local. The API-compatible bundle path is in the registration record.

For a fresh reproduction, use trusted, verified Phase 8B outputs and the new full
Phase 8C selection from the commands above. The evaluator accepts the recorded
shared sigmoid Random Forest design only. Use a new output directory. Passing checks
updates the challenger alias in the local Phase 8 store. Never tune against this report.

```bash
python -m pipelines.training.finalize \
  --selection artifacts/phase8/full-policy/business_impact.json \
  --output artifacts/phase8/full-evaluation
python -m pytest tests/test_final_evaluation.py
```

## Repository map

```text
apps/                 API, workers, simulator, Next.js dashboard
src/fraud_detection/ Shared domain, feature, model, decision, DB, streaming, monitoring code
pipelines/            Data preparation, training, evaluation, retraining
alembic/              Database migrations
configs/              Auditable policy/cost defaults
docker/               Prometheus and Grafana provisioning
tests/                Unit, API, ML, drift, and lifecycle tests
docs/                 Architecture, modeling, ADRs, interview and portfolio material
```

## Limitations and future improvements

This is a local portfolio platform using synthetic data. It has no authentication, PCI controls,
real payment integration, Redis/online feature store, Kubernetes deployment, managed secrets, schema
registry, or measured high-throughput claim. The demo’s uniformly sampled timeline approximates
rolling activity; full-data training is required for authoritative velocity evaluation.

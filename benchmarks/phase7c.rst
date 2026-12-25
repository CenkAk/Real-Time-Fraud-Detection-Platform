Phase 7C API latency
====================

Ten users passed three long runs. V1 remains open. The short tests at 50 and
100 users missed the 120 ms qualification threshold for long runs. Six long
runs are unmeasured. These single-host synthetic results describe one setup.

Reference and setup
-------------------

* Host clock 2026-12-18 UTC, revision 774deeb0d527d1ca01e2a17768407365714e0ebd
  plus the existing race fixes and single-job RF inference in the working tree.
  The evidence bundle includes the starting diff and each run's source diff.
* AMD EPYC 9V74, Linux x86-64, four CPU quota, 32 GiB, PostgreSQL 16.16,
  Redpanda 24.2.18, one scoring worker, 5 ms fetch wait. Locust, API, worker
  and containers share this quota. Each comparison arm used isolated storage.
* Phase 8D challenger phase8d-21ed33d5a495, portable SHA-256
  63157b91eec8c909ad8fdbc4bc957eb9727a77099ad445e7fa165fdd768ae896.
  Review 0.02224435101843077, block 0.06806003569354203. Seed 42.
* The selected profile uses two Uvicorn processes with 20 persistent connections
  each and no overflow. The API still defaults to five plus ten overflow per
  process. SQLite and worker settings remain unchanged.

Long confirmation at 10 users
-----------------------------

120 s warmup and 300 s measurement per run, same stack, detailed probes off.
Percentiles use client latency on successful POST /transactions completions.

==========  ========  =======  =======  =======  ========  ======
Run prefix  Requests  p50 ms   p95 ms   p99 ms   OK/s      Errors
==========  ========  =======  =======  =======  ========  ======
c9caac         18890    25.98    69.40   130.52     62.97       0
d61a0c         19119    26.05    63.35    98.38     63.73       0
9ebfd5         19080    26.41    65.07    97.05     63.60       0
==========  ========  =======  =======  =======  ========  ======

All 57,089 measured IDs matched exactly one prediction after recovery. Final
consumer lag and pending outbox were zero. Prometheus counted 80,228 successful
POSTs across processes including warmup and the Locust stopping margin.

Short comparisons
-----------------

Each entry is the mean of two run p95 values in ms followed by successful
requests/s. Arms ran in forward and reverse order, 10 s warmup, 30 s measurement.
Probes were active. No measured HTTP errors. Do not compare these directly to
the previous Phase 7 matrix or the uninstrumented long confirmation.

============================  ===============  =================  ==================
Arm                           10 users         50 users           100 users
============================  ===============  =================  ==================
Pool 5 + 10 overflow          126.53 / 54.40   1028.96 / 56.38   unmeasured
Pool 15 + 0                   140.34 / 52.68   959.28 / 59.95    unmeasured
Pool 25 + 0                   119.30 / 54.88   914.38 / 61.23    unmeasured
Pool 40 + 0                   115.52 / 55.32   913.25 / 60.57    unmeasured
Code control, pool 40         127.07 / 54.02   964.88 / 58.52    unmeasured
User insert with lookup       141.48 / 53.32   890.35 / 62.38    unmeasured
Array-backed input            130.45 / 54.60   879.22 / 63.12    unmeasured
Queued logging                132.15 / 54.05   972.71 / 59.20    unmeasured
One API process, 40           130.85 / 54.73   896.73 / 61.90    unmeasured
Two API processes, 20+20      78.15 / 62.02    647.04 / 88.15    1382.69 / 89.05
Three processes, 14+13+13     96.67 / 59.67    524.76 / 111.38   1214.73 / 111.33
============================  ===============  =================  ==================

The fixed pool of 40 improved 50-user p95 by 11.2% and reduced connection churn.
The SQL experiment combined user creation with merchant lookup and reduced the
typical cursor count from eight to seven. None of the three code alternatives
met the 10% improvement and 5% regression limits. They were discarded.
The two-process configuration had the lowest 10-user p95 in both comparisons.
Three processes delivered higher throughput under heavy load. Locust keeps
connections alive, so distribution can be uneven across processes.

In the selected 50-user short runs, connection acquisition p95 was 30.89 and
32.04 ms. Checkout-to-checkin p95 was 379.01 and 414.10 ms. SQL cursor time
per request reached 188.19 and 193.26 ms at p95. The final history EXPLAIN
ANALYZE used ix_transactions_user_timestamp. One sampled query took 0.031 ms
in its index scan. This does not measure queueing under load. The next test
should isolate the eight database calls per request, especially transactional
writes, without changing the commit boundary. Overlapping timings cannot be added.

Reproduction
------------

Use the existing Phase 7A native environment with an isolated empty stack,
migrations applied, the verified joblib at the registry path, and topics
created. Start the worker separately with the same DATABASE_URL, MODEL_PATH,
KAFKA_BOOTSTRAP_SERVERS and KAFKA_FETCH_WAIT_MS=5. Only the API inherits the
Prometheus directory. Use a new empty directory for every process group.

::

    export MODEL_PATH=$(python -c 'import json; print(json.load(open("artifacts/phase8d/registry.json"))["portable_path"])')
    sha256sum "$MODEL_PATH"
    export KAFKA_BOOTSTRAP_SERVERS=127.0.0.1:29092 KAFKA_FETCH_WAIT_MS=5
    python -m apps.worker.main &
    API_DB_POOL_SIZE=20 API_DB_MAX_OVERFLOW=0 PROMETHEUS_MULTIPROC_DIR="$(mktemp -d)" \
      python -m uvicorn apps.api.main:app --host 127.0.0.1 --port 8100 --workers 2

From another activated shell verify /model/info and worker fraud_scorer_info,
then run the same three windows. The evidence launcher invoked the runner
three times with --repeats 1 to export each completed run immediately.

::

    python -m benchmarks.run --api http://127.0.0.1:8100 --bootstrap 127.0.0.1:29092 \
      --expect-model phase8d-21ed33d5a495 --workload api --level 10 \
      --seed 42 --warmup 120 --measure 300 --repeats 3

The phase7c-evidence.zip bundle contains results.csv, stages.csv, raw events,
resources, per-PID identities, Locust output, broker reconciliation and scripts.
The 48 short windows covered 93,171 measured API calls. The separate streaming
smoke delivered 80/80 IDs. No model or policy changes were made.

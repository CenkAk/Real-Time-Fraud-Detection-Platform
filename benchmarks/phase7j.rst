Phase 7J — 100-user queue and database profiling
================================================

The 100-user V1 target remains open. Keep the Phase 7I writer. A single
set-based SQL command per group did not demonstrate a reliable benefit.
The experiment is archived as candidate.patch. Only the expanded PostgreSQL
regression coverage remains in the test suite.

Setup
-----

Working tree from Phase 7I on 774deeb0d527d1ca01e2a17768407365714e0ebd.
Synthetic Locust POST /transactions, 100 users, seed 42, 10 s warmup,
30 s measurement per fresh stack. Shared Linux 6.18.64 host, EPYC 9V74,
4 CPU / 32 GiB, Python 3.12.14, PostgreSQL 16.16, Redpanda 24.2.18.
Three API processes with 14/13/13 pool slots, no overflow, one worker,
one partition, 5 ms fetch wait. API_BATCH_SIZE=32, API_BATCH_WINDOW_MS=12
and PACKED_FOREST_ENABLED=true. Trained phase8d-21ed33d5a495, SHA-256
63157b91eec8c909ad8fdbc4bc957eb9727a77099ad445e7fa165fdd768ae896,
review 0.02224435101843077, block 0.06806003569354203. No model or policy
change. This small screen cannot certify production capacity.

Uninstrumented API comparison
------------------------------

A used the existing executemany write. B used a JSON recordset with
set-based inserts for users, merchants, transactions, predictions and
outbox. Both used identical locks, replay checks, feature cutoffs and
commit boundaries. Worker instrumentation remained active throughout.

=========  ========  ========  ========  ========  =========
Order      p50 ms    p95 ms    p99 ms    req/s     Requests
=========  ========  ========  ========  ========  =========
A1         44.28     85.38     204.21    566.07    16982
B1         51.65     125.14    209.79    528.97    15869
B2         69.16     171.64    324.27    472.60    14178
A2         84.19     284.15    668.94    405.23    12157
=========  ========  ========  ========  ========  =========

The two controls differed by 198.77 ms in p95. A paired comparison
changes sign with run order. Neither arm met the gate of two short
runs at or below 120 ms, so no long test was run. The 7I long results
remain separate.

Instrumented profiles
---------------------

Separate runs before and after ABBA. Each measured transaction was
joined by ID to its group's timings. Each row below uses 16,420 requests
for A and 15,604 for B. Group spans are request-weighted and correlated.
Values are milliseconds. Independent percentiles cannot be added.

====================  ========  ========  ========  ========
Stage                 A p50     A p95     B p50     B p95
====================  ========  ========  ========  ========
Client                47.71     108.14    55.00     136.11
Queue                 11.38     33.10     11.89     37.67
Thread dispatch       2.01      8.15      2.56      11.03
DB spans combined     15.89     34.24     17.50     36.44
Checkout and ping     1.04      4.97      1.19      5.59
Advisory lock SQL     1.60      6.71      2.01      7.98
Replay SQL            1.16      4.93      1.47      5.50
History SQL           1.85      6.38      2.39      7.34
Inference             1.06      4.60      1.17      4.86
Write SQL             5.06      13.39     4.91      13.05
Commit                2.45      8.30      2.87      8.98
====================  ========  ========  ========  ========

DB spans combine pool checkout, cursor execution and driver commit per
group. They include network and scheduling time and exclude ORM hydration.
Queue runs from submission to thread dispatch, including group collection.
Among A's slowest 821 requests, median queue time was 24.86 ms. An
estimated 24.69 ms median overlapped the preceding group's execution,
using consecutive per-process completion timestamps and group durations.
This estimate includes scheduling jitter. The median remaining wait was
0.14 ms. Shortening the collection timer alone is unlikely to fix the tail.
Next test a bounded second in-flight group only during prolonged waits,
keeping overlapping user and transaction keys serialized within a process.

Evidence
--------

All 91,210 measured requests across six archives had zero HTTP errors.
After drain there were no missing or duplicate predictions, pending
outbox rows or outstanding transaction offsets. No group retries were
logged. The largest sampled lag was 52 and pending outbox peak was 616.
The separate phase7j-evidence.zip contains repro.txt, code patches,
the profiling harness, per-run raw ZIPs, results.csv, profile-times.csv,
batchprofile-times.csv and audits. The model itself is not distributed.
From a fresh isolated checkout follow repro.txt. To recheck the archived
runs with the harness and original output paths use::

    source .venv/bin/activate
    root=artifacts/benchmarks/j7
    PYTHONPATH=. python "$root/audit.py"
    python "$root/split.py" profile batchprofile
    python "$root/overlap.py"

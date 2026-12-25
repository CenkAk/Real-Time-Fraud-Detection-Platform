Phase 7H inference queue and concurrent scoring
===============================================

Both 50 and 100 users remain above the V1 p95 target below 100 ms.
Neither qualified for long confirmation (short p95 at most 120 ms).
These are synthetic single-host measurements. Use the fresh controls
below for comparisons. Earlier phases ran at different times on shared
hardware with different absolute latencies.

Client measurements
-------------------

Each row is the mean of four run statistics. Two blocks each ran control,
candidate, candidate, control. A second block was added because the first
two 100-user comparisons disagreed. All trials are included. Each stage
used fresh PostgreSQL and Redpanda volumes and ran 50 then 100 users.
The main comparison excludes API probes. Worker timers stayed on.
OK/s counts successful POST /transactions responses. Lag and outbox are
sampled peak records, averaged over repeats.

=====  =========  ======  ======  ======  ======  =====  ======
Users  Arm        p50 ms  p95 ms  p99 ms  OK/s    Lag    Outbox
=====  =========  ======  ======  ======  ======  =====  ======
50     Control     66.91  203.81  362.61  239.06  31.25   204.0
50     Candidate   49.46  166.68  312.43  260.93  28.00   226.0
100    Control    230.51  538.78  890.94  259.57  41.25   236.0
100    Candidate  196.71  474.77  633.71  285.93  28.50   257.5
=====  =========  ======  ======  ======  ======  =====  ======

At 50 users p95 was 248.11/200.03/176.42/190.68 ms before and
207.92/138.52/168.05/152.22 after. At 100 users it was
639.58/483.48/570.62/461.45 versus 478.63/579.53/427.17/413.74.
The mean fell 18.2% and 11.9% respectively. At 100 users repeat B
regressed by 96 ms. Peak outbox increased at both levels. Mean whole
cgroup CPU changed from 3.38 to 3.42 and 3.62 to 3.69 cores. Mean peak
memory including cache changed from 14.50 to 14.55 and 14.50 to 14.58 GiB.

Diagnostic profiles
-------------------

A separate instrumented pass tracked request entry to batch start, elapsed
predict_rows time and delay from batch completion to caller return. The
last interval includes result distribution and thread scheduling. For each
request the full elapsed batch duration is attributed to that request.
Percentiles do not add. Times below are p50/p95 ms. Counts include ASGI
requests ending in the window, so the boundary differs from client counts.

=====  =========  ====  =============  =============  ============  ==============
Users  Arm        N     Queue          Execution      Resume        Total
=====  =========  ====  =============  =============  ============  ==============
50     Control    7293  3.34 / 21.51   7.32 / 28.54   0.06 / 5.04   13.26 / 46.50
50     Candidate  7905  0.02 / 7.52    1.82 / 10.77   0.02 / 1.98   2.73 / 17.31
100    Control    7909  11.75 / 51.15  21.30 / 67.61  2.22 / 12.31  43.50 / 101.56
100    Candidate  7089  2.66 / 21.92   6.00 / 31.98   0.07 / 8.47   12.18 / 52.54
=====  =========  ====  =============  =============  ============  ==============

At 100 users the 2,323 control batches averaged 3.41 rows, versus 4,486
candidate batches averaging 1.58. Per-batch median thread CPU was 3.35
versus 1.13 ms. Wall time includes waiting to run. No artificial batch
delay or extra scoring process was introduced.

Vector traversal alone reduced inference p95 at 100 to 59.80 ms but
client p95 rose from 478.07 to 570.25 ms. The combined candidate profile
also had worse client p95 at 100 (618.18 ms), despite faster inference.
Its request logging p95 rose from 77.08 to 130.85 ms, with connection
hold p95 at 232.54 ms. Profile runs have overhead and are separate from
the four paired client measurements. The next diagnostic is to separate
log handler lock waits from formatting and output time under load.

Implementation and compatibility
--------------------------------

The API still batches only rows already waiting during inference. The
candidate traverses the fitted trees together using indexed NumPy arrays,
compares float32 feature values to the original thresholds and accumulates
leaf probabilities in tree order. The fitted sigmoid and sklearn's own
probability-to-logit conversion are reused. No training, threshold, SQL,
transaction, logging or policy changes were made.

The specialization is limited to the existing eligible frozen binary
sigmoid forest, sklearn 1.10.x with the private _ensure_logits helper,
depth at most 32 and up to 500,000 nodes. These are implementation guards
to limit traversal and memory cost. Other versions retain the earlier
scoring path. Non-finite inputs and batches over 64 use the original
estimator. Recheck parity on sklearn upgrades. The measured model has
100 trees, 209,720 nodes and maximum depth 20. A depth-zero broadcast fix
between blocks affects only forests consisting entirely of stumps.
The profiles preceded the version and size guards. The same calculation
applies to this artifact. Tests cover split boundaries, stumps, concurrent
batches, missing fields and fallback. Scores matched sklearn exactly on
6,000 synthetic rows in batches of 1, 13 and 64.

Low load and direct streaming
-----------------------------

Two additional matched pairs used 10 API users then a direct stream at
100 sends/s in a fresh stack for each arm. At 10 users control p95 was
27.13/30.51 ms and candidate p95 was 42.57/38.90 ms. Mean latency at p95
increased from 28.82 to 40.74 ms, while OK/s declined from 70.22 to 69.34.

The stream sent 3,000 measured inputs per trial. Output counts unique
first receipts in the window including warmup sends, so it may exceed
100/s. Slope is sends minus outputs per second. Tail measures time from
window end to last prediction. Idle also includes shutdown and quiet polls.

=========  ====  ======  =======  =====  =====  =====  =====
Arm        Pair  Out/s   p95 ms   Slope  Lag    Tail   Idle
=========  ====  ======  =======  =====  =====  =====  =====
Control    A      82.80  6454.53  17.20   1199   5.93  12.05
Candidate  A     100.87   966.94  -0.87    119   1.13   7.48
Candidate  B      91.43  4075.43   8.57    748   3.88  10.09
Control    B      97.80  2217.56   2.20    404   1.82   8.12
=========  ====  ======  =======  =====  =====  =====  =====

The direction reversed in pair B. These checks do not establish sustained
100/s capacity. All 12,000 measured events were matched exactly once
after drain, including the 63 and 355 late candidate predictions.

Selection and replay
--------------------

Because both low-load runs regressed and streaming results were mixed,
the optimization is opt-in. Set PACKED_FOREST_ENABLED=true in the desired
service environment before startup. Leave it false for the Phase 7G
default. The measured candidate enabled the path in both API and worker.
Setting it only on one service would be a separate experiment. The switch
was added after the comparisons. A final 3 s warmup / 8 s measurement
smoke checks service wiring separately. With the switch both off and on,
all 6,000 synthetic rows matched the original artifact exactly in groups
of 1, 13, 64 and 65.

Reference 774deeb0d527d1ca01e2a17768407365714e0ebd plus start.patch.
Python 3.12, sklearn 1.10.0, Linux AMD EPYC 9V74, 4 CPU / 32 GiB cgroup,
PostgreSQL 16.16 and Redpanda v24.2.18. Three Uvicorn processes, pools
14/13/13 with no overflow, one worker, one partition and fetch wait 5 ms.
All comparisons used seed 42, 10 s warmup and 30 s measurement.
Model phase8d-21ed33d5a495 SHA-256
63157b91eec8c909ad8fdbc4bc957eb9727a77099ad445e7fa165fdd768ae896,
review 0.02224435101843077 and block 0.06806003569354203.

The external phase7h-evidence.zip contains repro.txt with exact setup
and run order, patches, tools, parity fixture and raw run archives.
Supply the trusted joblib separately. The profile arms oldprobe, newprobe
and fastprobe are control, traversal only and combined respectively.
Use results.csv for raw run statistics and batches.csv for the separated
timings. After following repro.txt, regenerate the audit and summaries::

    PYTHONPATH=. python artifacts/benchmarks/h7/audit.py
    python artifacts/benchmarks/h7/stats.py
    python artifacts/benchmarks/h7/trace.py
    python artifacts/benchmarks/h7/batches.py
    python artifacts/benchmarks/h7/means.py

All 31 archives passed summary recomputation, identity, ledger, offset
and empty outbox checks. There were 177,768 API requests across comparison
and profile windows, plus 2,230 in the final flag smoke. No HTTP errors,
producer errors or final missing or duplicate predictions were detected.
The backend regression suite passed 84 tests with 13 warnings.

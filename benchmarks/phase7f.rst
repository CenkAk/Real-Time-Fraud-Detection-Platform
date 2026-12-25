Phase 7F scoring profile and inference optimization
===================================================

Scope and verification
----------------------

The control was 774deeb0d527d1ca01e2a17768407365714e0ebd plus the
uncommitted Phase 7E workspace. Both arms used phase8d-21ed33d5a495,
SHA-256 63157b91eec8c909ad8fdbc4bc957eb9727a77099ad445e7fa165fdd768ae896,
review 0.02224435101843077 and block 0.06806003569354203. No model,
threshold, feature, SQL or durability changes were made. Timings are
synthetic, on a shared 4 CPU / 32 GiB Linux cgroup, AMD EPYC 9V74,
PostgreSQL 16.16, Redpanda v24.2.18, Python 3.12.14 and sklearn 1.10.0.
Three API processes shared 14/13/13 connections with zero overflow. One
worker used a single partition and 5 ms fetch wait. Each stage began with
new isolated volumes and ran 50 then 100, seed 42, 10 s warmup, 30 s
measurement. All stages timed worker calls. API trace runs are separate.

In the initial 100/s control, inference consumed 12.83 s of 30 s, compared
with 2.79 s for history, 1.12 s for dimension writes and 3.68 s for other
INSERT statements. This motivated optimizing forest execution first.
The candidate passes ordered float32 arrays to the same fitted trees and
accumulates both classes serially. A shallow copy preserves sklearn's
calibration path, including its probability-to-logit transform. The original
estimator remains available for incompatible schemas or non-finite inputs.
The optimization is restricted to a single frozen binary random forest with
sigmoid calibration and an exact column match. It depends on sklearn's
fitted tree interface. Repeat the parity check on library upgrades.

An initial prototype calling the sigmoid directly failed parity and was
discarded before benchmarking. Final probabilities exactly matched sklearn
on 6,000 synthetic feature snapshots scored individually and in groups of
13 and 64. Regression tests cover feature ordering, missing fields and
fallback for isotonic calibration.

Streaming
---------

Two repeats per arm, control/candidate/candidate/control. All target sends
were achieved. Output counts unique first receipts in the window including
warmup sends. Slope is input minus output per second. Tail is seconds to
the last prediction after the window. Idle includes runner shutdown and
quiet checks. Means of per-run statistics except individual p95s in ms.

=====  =========  ===================  =====  =====  =====  =====
In/s   Arm        E2E p95 A / B        Out/s  Slope  Tail   Idle
=====  =========  ===================  =====  =====  =====  =====
50     Control    572.14 / 1822.70     51.13  -1.13   0.69   6.77
50     Candidate  542.87 / 531.30      49.90   0.10   0.25   6.46
100    Control    14569.70 / 20811.98  70.22  29.78  18.41  24.73
100    Candidate  1649.84 / 4628.46    90.92   9.08   2.80   8.91
=====  =========  ===================  =====  =====  =====  =====

At 100/s sampled mean peak lag dropped from 1988.5 to 550.5 records.
Mean peak pending outbox increased from 9.5 to 33.5. The worker still
fell behind. Kafka lag includes republished transactions. After drain all
18,000 measured sends had exactly one matching prediction.

Worker 100/s first pair, sample counts and p50/p95 wall time in ms.
SQL write counts include alerts. Commit counts include nested SQLAlchemy
transactions and the outbox thread. Spans overlap and must not be summed.

============  ==================  ==================
Span          Base n p50 p95      Opt n p50 p95
============  ==================  ==================
Inference     2221  5.32   8.55   2868  1.33   2.52
History       2221  1.16   1.90   2868  1.33   2.33
Dimensions    2221  0.45   0.88   2868  0.50   1.01
Other INSERT  6401  0.45   1.17   8524  0.48   1.20
Commit        4697  0.59   1.86   6262  0.57   2.14
Score         2221 11.32  18.13   2868  7.84  13.70
============  ==================  ==================

API profiling
-------------

One separate instrumented pair at each level. At 100 users, control
(n=6007) and candidate (n=7927) p50/p95 in ms were 35.22/238.20 and
15.10/107.41 for connection acquisition, 66.59/132.92 and 44.29/99.86
for inference including batch queueing, 6.93/25.40 and 6.36/20.48 for
history, 16.59/41.84 and 14.26/34.49 for writes, and 7.43/28.55 and
7.43/21.82 for commit. Candidate connection hold time was 110.39/187.40.
The next experiment should measure per-process pool contention and request
distribution while keeping the same total connection budget.

API comparison without API tracing
----------------------------------

Two blocks of control/candidate/candidate/control. The second block was
added after the large variation in the first two 100-user pairs. No runs
were excluded. Means of four independent window statistics per arm.
OK/s counts successful POST /transactions responses.

=====  =========  ======  ======  =======  ======  =====  =======
Users  Arm        p50 ms  p95 ms  p99 ms   OK/s    Lag    Pending
=====  =========  ======  ======  =======  ======  =====  =======
50     Control    138.88  282.58   419.79  181.22  30.50   123.50
50     Candidate   75.10  173.50   300.87  234.98  26.00   174.50
100    Control    345.42  612.78  1483.27  198.91  39.25   201.50
100    Candidate  233.03  566.20   837.38  259.97  74.75   267.50
=====  =========  ======  ======  =======  ======  =====  =======

Lag and pending are averages of sampled peaks in records. Mean cgroup
cores rose from 3.41 to 3.49 at 50 and 3.46 to 3.55 at 100. Mean peak
cgroup memory including cache was 15.48/15.51 and 15.41/15.47 GiB.
Use these controls for comparisons. Earlier 7E measurements used different
worker probes and had different absolute latencies.

At 50 users p95 was 276.87/377.29/261.31/214.84 ms versus
153.94/168.38/176.51/195.16 ms. At 100 it was
533.09/643.41/666.42/608.18 versus 451.66/973.04/407.18/432.92 ms.
At 100 the candidate regressed on repeat B and had higher peak lag on
average. The mean 7.6% reduction is uncertain. Neither level qualified
for long tests (short p95 at most 120 ms). The V1 target below 100 ms
remains unmet in screening. No full V1 benchmark was run.

Evidence and replay
-------------------

Across 16 short API comparisons and four API profiles, all 130,502
measurement requests succeeded. All 28 archives passed model, raw summary,
prediction ID, committed offset and empty outbox checks. No final missing
or duplicate predictions were observed. The external phase7f-evidence.zip
contains repro.txt, source patches, synthetic parity inputs, runner tools,
results.csv, timers.csv, api-timers.csv, audit.txt and individual raw ZIPs.
Supply the trusted joblib separately. After setup in repro.txt run::

    python artifacts/benchmarks/f7/parity.py
    bash artifacts/benchmarks/f7/run.sh
    bash artifacts/benchmarks/f7/profile.sh
    bash artifacts/benchmarks/f7/extra.sh
    PYTHONPATH=. python artifacts/benchmarks/f7/audit.py

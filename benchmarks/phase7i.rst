Phase 7I high-concurrency API scoring
=====================================

Synthetic Locust POST /transactions on one shared host. The target is client
p95 strictly below 100 ms. No streaming capacity test, model change, threshold
change or production inference is implied. The tests used a working tree
based on 774deeb0d527d1ca01e2a17768407365714e0ebd including Phase 7H changes.

Method
------

* Linux 6.18.64 x86_64, AMD EPYC 9V74, quota 4 CPUs / 32 GiB. Python
  3.12.14, PostgreSQL 16.16 and Redpanda 24.2.18. One worker, one partition,
  5 ms fetch wait. The client, API, worker and databases share the quota.
* Trained phase8d-21ed33d5a495 with SHA-256
  63157b91eec8c909ad8fdbc4bc957eb9727a77099ad445e7fa165fdd768ae896.
  Review 0.02224435101843077, block 0.06806003569354203.
  PACKED_FOREST_ENABLED=true throughout. Each run checked the artifact,
  API, worker and published predictions. No heuristic measurements.
* Seed 42, unchanged Locust wait 50–200 ms. A fresh isolated stack per
  arm, with 50 followed by 100 where both loads were screened. Additional
  100-only screens and each long run started fresh. The API pool ceiling
  was 40, overflow zero (three Uvicorn processes with 14/13/13 slots,
  four with 10 each or two with 20 each). Always-on worker timings.
* Short screens used 10 s warmup and 30 s measurement. Two p95 values
  at most 120 ms qualified an arm for three independent runs with 120 s
  warmup and 300 s measurement. No pooling across configurations.
  Non-randomized screens on a shared host cannot isolate small effects.

Short client p95 in milliseconds
---------------------------------

==============================  ==================  ==================
Arm                             50 users            100 users
==============================  ==================  ==================
7H control (oldref)             204.53              401.63
Group writes (newa)             62.17               134.24
Plus ASGI observer (asgi)       52.39 / 73.81       96.00 / 228.00
Four processes (four)           46.96 / 156.34      87.26 / 122.29
Two lanes per process (dual)    53.19 / 77.23       95.66 / 133.37
Two processes (two)             unmeasured          116.29 / 169.37
12 ms window (window)           unmeasured          94.98 / 99.77
12 ms, four processes           unmeasured          109.72 / 118.92
==============================  ==================  ==================

The fresh 7H control sustained 254.50 / 309.80 req/s at 50 / 100.
The initial grouped path retained the old middleware and reached 316.27 /
555.43 req/s. The ASGI and window arms include both changes. The dual
queue experiment was confined to the test harness. Two early setup
failures (snapshot import paths, oldprobe and olda) yielded no verified
archives and are excluded.

Why group transactions
----------------------

In an instrumented control at 100 users (8,825 samples) p50/p95 in ms
were 6.22/65.03 acquiring connections, 66.44/150.22 holding them and
26.78/83.78 acquiring logging locks. These intervals overlap. This probe
is separate from the control above. Grouping reduces concurrent thread
dispatches, repeated round trips and commits. The ASGI observer avoids
the middleware response pipe and measures through response completion.
The target uses Locust latency, never the model's processing_time_ms.

API_BATCH_SIZE=32 allows one bounded queue per process for PostgreSQL
and compatible trained models. The default 1 retains individual writes.
API_BATCH_WINDOW_MS=0 waits 3 ms only when the queue is empty after
taking the first item. With 12, the collection deadline is 12 ms after
the oldest item's arrival. This may add latency under lighter load.
It does not bound the execution or total queue time. These are separate
static settings, with no automatic switching based on load.

A group stops before a repeated user or transaction ID. This ordering is
local to the queue, with the same cross-process concurrency as before.
The transaction takes ordered advisory locks before a separate replay
lookup. Each history ends strictly before its transaction timestamp.
The existing policy, persisted feature snapshot, alerts and outbox writes
share one commit per group. No response is returned before commit.
A failed group retries via the individual idempotent path. Investigate
api_batch_retry logs for failures and the fraud_api_batch_size histogram
for actual group sizes.

Long confirmation
-----------------

========  ========  ========  =========  ========  ========  ========  ========
Users     Procs     Window    Run        p50 ms    p95 ms    p99 ms    req/s
========  ========  ========  =========  ========  ========  ========  ========
50        3         idle      longa      22.41     60.96     141.20    323.77
50        3         idle      longb      23.80     77.02     186.36    315.15
50        3         idle      longc      23.76     72.76     169.87    315.46
100       3         12 ms     longwa     38.52     115.76    266.15    562.48
100       3         12 ms     longwb     45.45     161.40    327.73    523.35
100       3         12 ms     longwc     35.57     97.69     200.96    584.06
100       4         12 ms     longfoura  41.66     111.04    274.62    552.37
100       4         12 ms     longfourb  49.21     128.29    292.92    525.68
100       4         12 ms     longfourc  44.30     118.64    256.95    544.25
========  ========  ========  =========  ========  ========  ========  ========

All three 50-user runs passed (median p95 72.76 ms). At 100 users only
one three-process run passed (median 115.76 ms). None of the four-process
runs passed (median 118.64 ms). The 100-user target remains open. These
are different profiles and do not establish a single V1 configuration.

Across the nine long runs 1,273,971 measured requests completed with
zero errors. Peak sampled lag was 100 messages and peak pending outbox
was 672 rows. After drain the consumer offset reached the high watermark,
the outbox was empty, and each measured transaction had exactly one
published prediction. These are transient queues, not loss counts.
Mean CPU ranged from 2.42 to 3.42 cores per run and peak cgroup memory
from 6.48 to 14.50 GiB including cache and co-located services.

Reproduction and evidence
-------------------------

The separate phase7i-evidence.zip contains repro.txt, baseline and candidate
patches, the Linux harness, raw per-run ZIPs, results.csv, windows.csv,
timers.csv and integrity checks. Follow repro.txt on a fresh test host.
It requires the trusted registered artifact at its original path. For the
long measurements the harness runs these commands from the repository
root after preparing the isolated environment and copying the tools::

    source .venv/bin/activate
    root=artifacts/benchmarks/i7
    bash "$root/long.sh"
    bash "$root/hundred.sh"
    bash "$root/longfour.sh"
    PYTHONPATH=. python "$root/audit.py"

Each script invokes benchmarks.run separately per repetition. The shared
runner arguments are::

    python -m benchmarks.run --expect-model phase8d-21ed33d5a495 --seed 42 \
      --api http://127.0.0.1:8100 --bootstrap 127.0.0.1:29092 \
      --workload api --level "$level" --warmup 120 --measure 300 --repeats 1

Remaining bottleneck
--------------------

In the slowest 5% of requests of each 100-user long run, median time
from transaction_received to features_generated was 47–91 ms, versus
25–35 ms from that point to prediction_completed. The first interval
includes queueing, thread dispatch, connection checkout, lock/replay,
history read and feature generation. Log timestamps are approximate.
Do not attribute the whole interval to SQL or add independent quantiles.
Next isolate queue wait from database time within the grouped path at
100 users before changing concurrency again. See longphases.txt.

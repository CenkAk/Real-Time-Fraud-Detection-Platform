Phase 7E worker and outbox measurements
======================================

At 50 and 100 users the API still exceeds the V1 p95 target of 100 ms.
Neither level qualified for long validation (both short p95s at most 120 ms).
No long runs or V1 pass are claimed here. These are synthetic single-host
measurements, with simultaneous API, worker, database, broker and load client.

API observations
----------------

Each cell is the mean of two independent run statistics, except the p95
column which shows both observations followed by their mean. Lag and pending
are sampled peaks in records. Idle is seconds from measurement end to the
runner's quiet check, including client shutdown and three idle polls.
OK/s counts successful POST /transactions responses in the window.

=====  ======  =======================  ======  ======  =======  =====
Users  Arm     p95 ms (A / B, mean)     OK/s    Lag     Pending  Idle
=====  ======  =======================  ======  ======  =======  =====
10     Base    44.41 / 36.19, 40.30     67.05   30.5    6        5.89
10     Chosen  48.07 / 33.32, 40.69     68.15   2.0     4        5.94
50     Base    184.02 / 181.35, 182.68  209.48  5494.0  243      37.47
50     Chosen  154.49 / 163.70, 159.10  230.27  44.0    179      5.64
100    Base    551.33 / 473.09, 512.21  235.88  6685.5  213      44.63
100    Chosen  453.98 / 477.00, 465.49  265.27  50.0    242      5.81
=====  ======  =======================  ======  ======  =======  =====

Mean p95 fell 12.9% and 9.1% respectively at 50 and 100. With two repeats
the 100-user change is uncertain. In repeat B latency rose 3.91 ms. The
pending outbox peak also increased on average at 100. The consistent effect
was lower worker lag. Whole-cgroup mean cores fell from 3.58 to 3.37 at 50
and 3.72 to 3.53 at 100. Mean peak cgroup memory rose from 9.12 to 9.84
and 9.04 to 9.95 GiB respectively, including cache and other services.

Stages ran in order base, out, both, fast, fast, both, out, base, with a
fresh isolated PostgreSQL and Redpanda project per stage and levels 10,
50, 100 in sequence. Base includes the uncommitted 7C/7D changes.
Out grouped outbox sends alone. Mean p95 at 50/100 was 203.92/469.58 ms
and lag peaked at 5664.5/7421 on average. Both is the chosen version with
consumer batching added. Fast also reduced the empty poll delay to 20 ms
with exponential backoff to 500 ms. This cut pending peaks to 23/60 but
raised p95 to 175.32/513.25 ms. The original 500 ms idle delay remains.

Worker cost and guarantees
--------------------------

In the first 100-user control, 13,661 producer flushes took 21.28 s total
over 30 s (p50/p95 1.14/4.13 ms). In the chosen arm 491 flushes took 1.39 s
(2.34/6.04 ms). Sync offset commits fell from 1,861 (2.41/6.22 ms) to 402
(2.69/7.50 ms). The old score path checked 1,862 events (6.86/14.23 ms),
returning existing predictions without inference. The new path found 7,947
committed predictions in 402 queries (7.85/15.30 ms per query). The counts
differ because the old worker accumulated a backlog. Timings overlap across
threads and include wall-clock waits.

The worker validates payloads and looks up up to 64 transaction IDs at once.
Missing predictions still run in input order with the original transaction,
locking, point-in-time history and policy. Offsets advance synchronously by
partition after durable work and confirmed invalid-event delivery. A scoring
or offset failure stops consumption for replay on restart. A persistent
failure can stall the worker. Outbox rows require individual broker ACKs
after a shared flush. Publishing remains at least once across crashes.
An exception handler for interrupted flushes was added after API comparison
and tested separately. It leaves unconfirmed rows pending for retry.

All 127,950 measured requests across 24 API trials succeeded. Each ID had
exactly one matching prediction after drain. Audits checked worker and API
identity, prediction versions, committed offsets, empty DLQ and empty outbox.

Direct streaming check
----------------------

One independent short run per arm and rate, using the final exception
handler. All target sends were achieved (300, 1,500 and 3,000 in 30 s).
Output counts distinct first receipts in the window including warmup sends.
Slope is sent minus output per second. Tail is seconds from the end to the
last receipt. End-to-end latency includes publication and consumer waits.

=====  ======  ======  =========  =======  =====  =====  =====
In/s   Arm     Out/s   p95 ms     Slope/s  Tail   Idle   Lag
=====  ======  ======  =========  =======  =====  =====  =====
10     Base    10.03      498.08    -0.03   0.41   6.27      5
10     Chosen   9.90      507.08     0.10   0.21   6.21      6
50     Base    48.20     1679.35     1.80   1.71   7.53    153
50     Chosen  49.87      538.17     0.13   0.16   6.01     30
100    Base    50.67    34460.61    49.33  36.02  48.86   2823
100    Chosen  83.33     7382.27    16.67   7.72  13.59   1213
=====  ======  ======  =========  =======  =====  =====  =====

All 9,600 measured inputs were matched exactly once after drain. No producer
errors occurred. Consumer lag includes transaction events republished by
the outbox and is distinct from the backlog of predictions. At 100/s the
worker still falls behind. The chosen worker spent 26.30 s in 2,494 calls
to score_and_persist (p50/p95 9.70/15.09 ms, excluding commit) versus
0.061 s in 71 offset commits. The next experiment should separate history
queries, inference and SQL writes inside scoring for new transactions.

Reproduction
------------

Reference 774deeb0d527d1ca01e2a17768407365714e0ebd plus start.patch.
Python 3.12.14, Linux x86_64 AMD EPYC 9V74, 4 CPU and 32 GiB cgroup,
PostgreSQL 16.16, Redpanda v24.2.18, single partition, fetch wait 5 ms.
Three Uvicorn processes, pool sizes 14/13/13, zero overflow, one worker.
All trials used seed 42, 10 s warmup and 30 s measurement with worker
timing enabled and API probes off. Model phase8d-21ed33d5a495 SHA-256
63157b91eec8c909ad8fdbc4bc957eb9727a77099ad445e7fa165fdd768ae896,
review 0.02224435101843077 and block 0.06806003569354203.

The external phase7e-evidence.zip contains reproduce.txt, both patches,
variant sources and runner scripts, results.csv, timers.csv, audit.txt and
one raw archive per run. Supply the trusted model separately. Follow
reproduce.txt in a fresh checkout. After setup the run sequence is::

    bash artifacts/benchmarks/e7/forward.sh
    bash artifacts/benchmarks/e7/reverse.sh
    bash artifacts/benchmarks/e7/streams.sh
    PYTHONPATH=. python artifacts/benchmarks/e7/audit.py
    python artifacts/benchmarks/e7/stats.py
    python artifacts/benchmarks/e7/means.py

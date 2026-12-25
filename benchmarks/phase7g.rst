Phase 7G connection pool and API request distribution
======================================================

The selected change reduces the time the API holds a connection by
combining PostgreSQL user and merchant writes with the existing transaction,
prediction and outbox statement. History reads only prior transactions.
The dimension writes now occur after inference, so they cannot hold a
merchant write lock during model execution. The transaction-key lock and
subsequent READ COMMITTED replay check remain separate statements. Conflict
handling, pre-ping, per-request commit, alerts and SQLite behavior remain
in place. No model, decision policy or deployment settings changed.

SQL comparison
--------------

Two fresh controls and two candidates, ordered basea, newa, newb, baseb
with an additional instrumented candidate between newa and newb. All used
three API processes and PostgreSQL pool sizes 14/13/13 with no overflow.
These averages are per-run statistics for POST /transactions. Lag and
pending are means of sampled peaks. Idle includes shutdown and idle polls.

=====  =======  ======  ======  ======  ======  =====  =======  =====
Users  SQL      p50 ms  p95 ms  p99 ms  OK/s    Lag    Pending  Idle
=====  =======  ======  ======  ======  ======  =====  =======  =====
50     Before    70.84  200.96  336.52  236.25  50.00   175.00   5.73
50     After     56.77  140.44  267.53  258.87  34.50   223.00   6.44
100    Before   215.77  467.26  610.89  272.68  31.00   266.00   6.30
100    After    222.46  458.41  610.69  270.42  35.50   248.00   6.50
=====  =======  ======  ======  ======  ======  =====  =======  =====

At 50 users, p95 fell from 229.65/172.27 to 121.06/159.82 ms (30.1%
on average), with higher peak outbox and longer idle checks. At 100 it
went from 498.14/436.39 to 471.78/445.05 ms. The 1.9% mean change reversed
direction on repeat B and throughput declined 0.8%. There is no reliable
100-user improvement. Cgroup CPU means before/after were 3.41/3.42 and
3.72/3.76 cores respectively. Mean peak memory including cache was
10.33/10.49 and 10.42/10.57 GiB. Neither level met the 120 ms short-test
qualification rule. The V1 p95 target below 100 ms remains unmet in
screening. No long or full-matrix runs were performed.

Separate diagnostic profiles
----------------------------

One instrumented control and one combined-write profile per level.
At 100 users the three processes completed 33.1 to 33.6% of traced
requests each in the control. At 50 the candidate shares ranged from
24.9 to 41.6%. No new database connections were recorded in either
measurement window. Client keep-alive can make per-process load uneven.

Wall times in ms, p50 / p95. Counts are ASGI completions per profile.
Spans overlap. Acquisition includes the pool wait and connection check.
Inference includes waiting for an existing batch. See pools.csv and
api-timers.csv for the per-process split and other spans.

==================  ==============  =============  ===============  ==============
Span                50 base 6723    50 new 7731    100 base 7570    100 new 8716
==================  ==============  =============  ===============  ==============
Pool wait           0.01 / 0.05     0.01 / 0.03    0.62 / 111.86    0.01 / 77.68
Acquire             3.56 / 15.80    2.62 / 11.56   18.74 / 122.53   9.79 / 85.41
Checkout to return  55.85 / 118.79  36.49 / 90.37  114.84 / 213.55  93.93 / 167.64
Writes              8.82 / 22.75    3.47 / 11.54   14.62 / 35.84    6.75 / 20.90
Inference           16.83 / 53.79   10.69 / 41.35  44.90 / 105.79   39.14 / 91.99
Commit              5.24 / 16.53    3.75 / 12.73   7.35 / 24.44     6.46 / 20.54
==================  ==============  =============  ===============  ==============

A separate baseline experiment limited thread dispatch to pool capacity.
At 100 users pool wait p95 fell to 0.02 ms while dispatch p95 rose from
28.46 to 202.75 ms. Client p95 moved from 471.93 to 470.96 ms. At 50 it
moved from 197.76 to 180.42 ms. The gate was discarded. A local SQL
compilation check overlapped the 50-user gate screen. Neither profile
is included in the uninstrumented SQL comparison.

Process count experiment
------------------------

The combined write was held fixed. Four processes with 10 slots each ran
before and after two three-process runs (foura, newc, newd, fourb).
At 50 users, mean p95 was 155.28 ms for three processes (134.14/176.43)
and 162.60 ms for four (185.43/139.77). At 100 users, the respective
means were 396.27 (419.60/372.94) and 425.38 ms (440.74/410.02).
At 100 users four processes consumed 3.96 cores versus 3.69 and delivered
289.00 versus 298.38 OK/s. Retain the three-process benchmark profile.

Regression checks and reproduction
----------------------------------

A single separate control/candidate pair ran 10 API users then 100 direct
stream inputs/s per stack. API p95 was 98.89/28.70 ms. Streaming first
receipts in the window rose from 66.40 to 91.27 per second (including
warmup sends). End-to-end p95 fell from 15536.55 to 3719.59 ms. The
candidate still accumulated 8.73 unmatched events/s, with peak Kafka lag
586 compared with 2010. The final prediction arrived 3.36 s after the
window versus 15.65 s. Idle checks completed after 9.48 versus 22.08 s.
All 3,000 inputs per arm were matched once, including 341 late candidate
outputs. These short synthetic checks do not establish sustained capacity.

The 26 raw archives cover 177,367 measured API requests and 6,000 measured
stream inputs. No HTTP or producer errors, missing predictions or duplicate
predictions were observed. Post-drain checks verified offsets, outbox, DLQ,
model identity and prediction IDs. The backend suite passed 81 tests
including concurrent first writes, replay, history and a new test checking
the single statement and rollback of both dimensions.

Reference 774deeb0d527d1ca01e2a17768407365714e0ebd plus start.patch.
Python 3.12.14, Linux AMD EPYC 9V74, 4 CPU / 32 GiB cgroup, PostgreSQL
16.16, Redpanda v24.2.18, one partition, single worker, fetch wait 5 ms.
Every trial used seed 42, 10 s warmup and 30 s measurement. Stages used
fresh projects and ran 50 then 100 users unless specified otherwise.
Worker timers stayed on. API probes ran only for stages ending in probe.
Model phase8d-21ed33d5a495 SHA-256
63157b91eec8c909ad8fdbc4bc957eb9727a77099ad445e7fa165fdd768ae896,
review 0.02224435101843077 and block 0.06806003569354203.

The external phase7g-evidence.zip contains repro.txt with exact setup,
source patches, tools and the execution order, results.csv, pools.csv,
api-timers.csv, timers.csv, test logs and one raw archive per trial.
Supply the trusted joblib separately. After the setup and runs in repro.txt
verify the archives and generate the tables with::

    PYTHONPATH=. python artifacts/benchmarks/g7/audit.py
    python artifacts/benchmarks/g7/stats.py
    python artifacts/benchmarks/g7/trace.py
    python artifacts/benchmarks/g7/pools.py
    python artifacts/benchmarks/g7/means.py

The next diagnostic is to separate per-process inference queue wait from
actual batch execution while the database connection is checked out.
At 100 users combined inference and queueing still reached 91.99 ms p95.

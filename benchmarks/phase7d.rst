Phase 7D high-concurrency API experiments
=========================================

Neither 50 nor 100 concurrent users met the V1 p95 target below 100 ms.
Both levels also exceeded the 120 ms short-test qualification limit.
Long runs at these levels remain unmeasured. The 10-user measurements here
are short regression checks. See phase7c.rst for the earlier long confirmation.

Controlled comparison
---------------------

Mean of two independent run statistics, synthetic POST /transactions requests.
Both arms used three Uvicorn processes, 14/13/13 PostgreSQL connections, no
overflow, one worker, Kafka fetch wait 5 ms, seed 42, 10 s warmup and 30 s
measurement. No additional profiling hooks were enabled. The control was
774deeb0d527d1ca01e2a17768407365714e0ebd with the existing uncommitted
Phase 7C changes. The final arm includes the scoring and SQL changes below.

=====  ============  ===========  ===========  ===========  =========
Users  Arm           p50 ms       p95 ms       p99 ms       OK/s
=====  ============  ===========  ===========  ===========  =========
10     Control             30.14        89.30       134.95      61.22
10     Final               20.80        49.23        86.40      66.65
50     Control            324.98       518.38       618.16     110.43
50     Final              108.12       195.92       320.50     207.22
100    Control            804.31      1259.93      1484.00     103.07
100    Final              259.40       476.71       619.29     246.37
=====  ============  ===========  ===========  ===========  =========

Control p95 values were 499.27/537.48 ms at 50 users and 1219.18/1300.69 ms
at 100. Final values were 209.65/182.20 and 490.15/463.27 ms respectively.
The final high-load runs completed 27,215 requests without HTTP errors.
Variation includes client scheduling, keep-alive distribution and host load.

The API groups only inference rows already waiting behind another call.
It preserves independent histories, policies, database sessions, commits and
outbox events. A failed batch retries rows individually. Session creation,
scoring and cleanup share a thread dispatch. PostgreSQL writes user and
merchant data in one statement. A second statement persists the transaction,
prediction and two outbox events. The transaction-key lock and subsequent
read remain separate. Alerts are flushed before the same commit.

Intermediate mean p95 at 50/100 was 325.77/792.25 ms for inference grouping
alone and 244.98/599.39 ms after combining the main writes and thread dispatch.
Limiting scoring to six threads per process regressed both levels in screening.
Four processes yielded 184.81/529.13 ms in one screening pass and consumed
3.99 cores at 100 users. The three-process profile was retained.

Capacity and correctness
------------------------

Final 100-user runs used 3.73 and 3.76 cores out of four, on one EPYC 9V74 host
with a 32 GiB quota shared by load generation and services. At 50/100 users,
sampled worker lag peaked at 5,552/7,061 records. The corresponding maximum
pending outbox depths were 250/326. The idle check completed 36–37 s and
46–47 s after the measurement windows, including runner shutdown and polling.
Every measured successful ID had one broker prediction after recovery.
The output rates do not represent sustainable end-to-end production capacity.

Phase 8D model phase8d-21ed33d5a495, SHA-256
63157b91eec8c909ad8fdbc4bc957eb9727a77099ad445e7fa165fdd768ae896,
and both thresholds were unchanged. A separate 1,000-example check found zero
maximum absolute probability difference and identical policy results.
The streaming smoke matched 80/80 measured IDs. No performance claim is
based on this smoke.

Evidence and repetition
-----------------------

The phase7d-evidence.zip export contains per-run archives, model identities,
Locust logs, resource samples, broker counts, patches, runner scripts and
results.csv. Run order by archive prefix was basea, batcha, sqltest, cached,
dispatch, slots, dims, four, finala, finalb, repeatdispatch, repeatbatcha,
repeatbasea and smoke. Each API arm used a fresh synthetic stack and ran
10, 50 and 100 users sequentially. The two control runs bracketed the other
experiments. One historical replay startup failed before load because Uvicorn
resolved a mixed source path. The replay launcher verified both imports before
the successful rerun.

For a fresh isolated checkout with the same virtual environment, original
trusted model and Docker images, follow NOTES.txt in the export. The selected
profile runs the existing runner once per level with these arguments::

    python -m benchmarks.run --api http://127.0.0.1:8100 --bootstrap 127.0.0.1:29092 \
      --expect-model phase8d-21ed33d5a495 --workload api --level 50 \
      --seed 42 --warmup 10 --measure 30 --repeats 1

Use level 100 for the other high-load case. The next experiment should measure
worker processing of already-scored API transaction echoes and outbox delivery
under sustained load before raising the producer rate.

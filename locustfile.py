import json
import os
import random
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import gevent
from locust import HttpUser, between, events, task

run_id = os.getenv("BENCHMARK_RUN_ID")
rng = random.Random(int(os.getenv("BENCHMARK_SEED", "42")))
start = 0.0


@events.test_start.add_listener
def reset_after_warmup(environment: object, **_: object) -> None:
    global start
    start = time.perf_counter()
    if run_id:
        Path(os.environ["BENCHMARK_OUTPUT"]).write_text(
            json.dumps({"kind": "start", "epoch": time.time()}) + "\n", encoding="utf8"
        )
    warmup_seconds = int(os.getenv("BENCHMARK_WARMUP_SECONDS", "120"))

    def reset() -> None:
        runner = getattr(environment, "runner", None)
        if runner is not None:
            runner.stats.reset_all()

    gevent.spawn_later(warmup_seconds, reset)


@events.request.add_listener
def record_request(response_time, response, exception, context, **kwargs):
    if not run_id:
        return
    row = dict(
        kind="request",
        t=time.perf_counter() - start,
        latency_ms=response_time,
        id=context["id"],
        status=response.status_code,
        model=context.get("model"),
        error=str(exception) if exception else None,
    )
    with Path(os.environ["BENCHMARK_OUTPUT"]).open("a", encoding="utf8") as log:
        log.write(json.dumps(row) + "\n")


@events.test_stop.add_listener
def record_stop(**kwargs):
    if run_id:
        with Path(os.environ["BENCHMARK_OUTPUT"]).open("a", encoding="utf8") as log:
            log.write(json.dumps(dict(kind="stop", t=time.perf_counter() - start)) + "\n")


class FraudApiUser(HttpUser):
    wait_time = between(0.05, 0.2)

    @task
    def score_transaction(self) -> None:
        identifier = f"{rng.getrandbits(64):016x}-{run_id}" if run_id else uuid4().hex
        user = f"{run_id}-{identifier[:4]}" if run_id else identifier[:4]
        with self.client.post(
            "/transactions",
            json={
                "transaction_id": f"load-{identifier}",
                "user_id": f"user-{user}",
                "merchant_id": "merchant-load",
                "timestamp": datetime.now(UTC).isoformat(),
                "amount": 99.95,
                "currency": "USD",
                "merchant_category": "grocery",
                "country": "US",
                "device_id": f"device-{user}",
                "ip_address": "192.0.2.20",
                "channel": "web",
            },
            name="POST /transactions",
            context={"id": f"load-{identifier}"},
            catch_response=True,
        ) as response:
            if response.status_code == 200:
                try:
                    prediction = response.json()
                    response.request_meta["context"]["model"] = prediction["model_version"]
                    if prediction["transaction_id"] != f"load-{identifier}":
                        response.failure("Transaction ID mismatch")
                except (ValueError, KeyError, TypeError):
                    response.failure("Invalid prediction")

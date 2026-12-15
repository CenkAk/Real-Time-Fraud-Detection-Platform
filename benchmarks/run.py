"""Native Locust and Redpanda matrix. Run as python -m benchmarks.run."""

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from importlib.metadata import version
from pathlib import Path
from threading import Event
from uuid import uuid4

import httpx
import numpy as np
import psutil
from prometheus_client.parser import text_string_to_metric_families

from benchmarks.streaming_benchmark import run as stream

LEVELS = (10, 50, 100)


def write(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf8")


def worker_metrics(client, worker):
    metrics = client.get(worker + "/metrics").raise_for_status().text
    row = {"lag": {}}
    for family in text_string_to_metric_families(metrics):
        for sample in family.samples:
            if sample.name == "fraud_consumer_lag":
                row["lag"][sample.labels["partition"]] = sample.value
            elif sample.name == "fraud_outbox_pending":
                row["outbox_pending"] = sample.value
            elif sample.name == "fraud_scorer_info":
                row["scorer"] = sample.labels
    return row


def await_idle(args):
    deadline = time.monotonic() + 14400
    quiet = 0
    with httpx.Client() as client:
        while time.monotonic() < deadline:
            row = worker_metrics(client, args.worker)
            if row.get("scorer", {}).get("version") != args.expect_model:
                raise ValueError(f"Missing or mismatched worker model: {row}")
            if not any(row["lag"].values()) and row["outbox_pending"] == 0:
                quiet += 1
                if quiet == 3:
                    return row["scorer"]
            else:
                quiet = 0
            time.sleep(1)
    raise TimeoutError("Scoring queue did not settle")


def resources(path, worker, stop):
    cg = Path("/sys/fs/cgroup")
    with httpx.Client(timeout=3) as client, path.open("w", encoding="utf8") as log:
        psutil.cpu_percent()
        while not stop.wait(0.5):
            row = {
                "epoch": time.time(),
                "host_cpu_pct": psutil.cpu_percent(),
                "host_used_bytes": psutil.virtual_memory().used,
            }
            if (cg / "cpu.stat").exists() and (cg / "memory.current").exists():
                cpu = dict(line.split() for line in (cg / "cpu.stat").read_text().splitlines())
                row.update(
                    cpu_usec=int(cpu["usage_usec"]),
                    memory_bytes=int((cg / "memory.current").read_text()),
                )
            try:
                row.update(worker_metrics(client, worker))
            except httpx.HTTPError as exc:
                row["scrape_error"] = str(exc)
            log.write(json.dumps(row) + "\n")
            log.flush()


def summarize(rows, warmup, seconds, version, kind):
    end = warmup + seconds
    samples = []
    counts = Counter()
    for row in rows:
        prediction = row["kind"] == "received" or (row["kind"] == "request" and not row["error"])
        if prediction and row["model"] != version:
            raise ValueError(f"Unexpected scorer model {row['model']}, expected {version}")
    if kind == "api":
        if rows[-1]["kind"] != "stop" or rows[-1]["t"] < end:
            raise ValueError("Incomplete Locust window")
        requests = [r for r in rows if r["kind"] == "request" and warmup <= r["t"] < end]
        samples = [r["latency_ms"] for r in requests if not r["error"]]
        total = len(requests)
        completed = len(samples)
        counts.update(requests=total, errors=total - completed)
    else:
        sent = {r["id"]: r["t"] for r in rows if r["kind"] == "sent" and warmup <= r["t"] < end}
        # Output rate includes warmup sends first observed in the measurement window.
        # Keep cohort throughput separately for direct comparison with the send count.
        first = {}
        for row in rows:
            if row["kind"] == "received":
                first.setdefault(row["id"], row["t"])
        counts["window_outputs"] = sum(warmup <= t < end for t in first.values())
        seen = set()
        completed = 0
        counts.update(duplicates=0, producer_errors=0)
        for r in rows:
            key = r["id"]
            if key not in sent:
                continue
            if r["kind"] == "failed":
                counts["producer_errors"] += 1
            if r["kind"] != "received":
                continue
            if key in seen:
                counts["duplicates"] += 1
                continue
            seen.add(key)
            samples.append((r["t"] - sent[key]) * 1000)
            completed += int(r["t"] < end)
        total = len(sent)
        counts.update(sent=total, received=len(seen), lost=total - len(seen), in_window=completed)
    if not total:
        raise ValueError("Empty measurement window")
    return dict(
        counts=counts,
        throughput_per_second=counts.get("window_outputs", completed) / seconds,
        error_rate=(total - len(samples)) / total,
        latency_ms={
            f"p{p}": float(np.percentile(samples, p)) if samples else None for p in (50, 95, 99)
        },
    )


def api(path, args, level, run_id):
    env = dict(
        os.environ,
        BENCHMARK_WARMUP_SECONDS=str(args.warmup),
        BENCHMARK_RUN_ID=run_id,
        BENCHMARK_SEED=str(args.seed),
        BENCHMARK_OUTPUT=str(path / "events.jsonl"),
    )
    with (path / "locust.log").open("w") as log:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "locust",
                "-f",
                "locustfile.py",
                "--headless",
                "--host",
                args.api,
                "--users",
                str(level),
                "--spawn-rate",
                str(level),
                "--run-time",
                f"{args.warmup + args.measure + 2}s",
                "--csv",
                str(path / "locust"),
                "--exit-code-on-error",
                "42",
            ],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        # HTTP errors are observations. Other failures must abort the run.
        if result.returncode != 42:
            result.check_returncode()


def benchmark(args, kind, level, repeat, root):
    model = httpx.get(args.api + "/model/info").raise_for_status().json()
    if model["model_version"] != args.expect_model or model["bootstrap_model"] != (
        args.expect_model == "bootstrap-heuristic"
    ):
        raise ValueError(f"Active API model differs from requested model: {model}")
    scorer = await_idle(args)
    path = root / f"{kind}-{level}-r{repeat}"
    path.mkdir(parents=True)
    run_id = uuid4().hex
    metadata = dict(
        vars(args),
        kind=kind,
        level=level,
        repeat=repeat,
        run_id=run_id,
        model=model,
        worker_scorer=scorer,
        packages={
            name: version(name)
            for name in (
                "locust",
                "confluent-kafka",
                "scikit-learn",
                "numpy",
                "mlflow",
                "sqlalchemy",
            )
        },
        python=sys.version,
        platform=platform.platform(),
        commit=subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        changes=subprocess.check_output(["git", "status", "--short"], text=True),
    )
    write(path / "metadata.json", metadata)
    print(path, model, flush=True)
    stop = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        monitor = pool.submit(resources, path / "resources.jsonl", args.worker, stop)
        try:
            (api if kind == "api" else stream)(path, args, level, run_id)
        finally:
            stop.set()
            monitor.result()
    rows = [json.loads(s) for s in (path / "events.jsonl").read_text().splitlines()]
    summary = summarize(rows, args.warmup, args.measure, args.expect_model, kind)
    begin = rows[0]["epoch"] + args.warmup
    metrics = [json.loads(s) for s in (path / "resources.jsonl").read_text().splitlines()]
    window = [r for r in metrics if begin <= r["epoch"] < begin + args.measure]
    if any(r.get("scorer") != scorer for r in window):
        raise ValueError("Missing or changed worker identity during measurement")
    if not window or (kind == "stream" and not any(r.get("lag") for r in window)):
        raise ValueError("Missing resource or worker lag samples")
    if httpx.get(args.api + "/model/info").raise_for_status().json() != model:
        raise ValueError("Model changed during run")
    summary.update(model=model, window_start_epoch=begin, resource_samples=len(window))
    if kind == "stream":
        summary["target_sends"] = level * args.measure
    if "cpu_usec" in window[0] and len(window) > 1:
        first, last = window[0], window[-1]
        summary["mean_cpu_cores"] = (
            (last["cpu_usec"] - first["cpu_usec"]) / 1e6 / (last["epoch"] - first["epoch"])
        )
        summary["peak_memory_bytes"] = max(r["memory_bytes"] for r in window)
    write(path / "summary.json", summary)
    print(summary, flush=True)
    if summary["error_rate"] == 1 and not summary["counts"].get("window_outputs"):
        raise RuntimeError("No successful measurements")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expect-model", required=True)
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    parser.add_argument("--worker", default="http://127.0.0.1:9101")
    parser.add_argument("--bootstrap", default="127.0.0.1:19092")
    parser.add_argument("--warmup", type=int, default=120)
    parser.add_argument("--measure", type=int, default=300)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--workload", choices=["api", "stream", "both"], default="both")
    parser.add_argument("--level", choices=LEVELS, type=int)
    args = parser.parse_args()
    if min(args.warmup, args.measure, args.repeats) < 1:
        parser.error("Durations and repeats must be positive")
    root = Path("artifacts/benchmarks") / uuid4().hex
    for kind in ("stream", "api"):
        if args.workload in ("both", kind):
            for level in [args.level] if args.level else LEVELS:
                for repeat in range(1, args.repeats + 1):
                    benchmark(args, kind, level, repeat, root)


if __name__ == "__main__":
    main()

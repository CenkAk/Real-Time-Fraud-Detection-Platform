"""Measure the scorer and transactional outbox from publish to prediction receipt."""

import json
import time
from pathlib import Path

from confluent_kafka import Consumer, TopicPartition
from confluent_kafka.admin import AdminClient, NewTopic

from apps.simulator.main import TransactionSimulator
from fraud_detection.streaming import build_producer

PREDICTIONS = "fraud_predictions.v1"


def subscribe(bootstrap, run_id):
    # Resolve numeric end offsets before publishing. A lazy "latest" subscription can
    # skip early responses while the consumer group is still rebalancing.
    client = AdminClient({"bootstrap.servers": bootstrap})
    topics = client.list_topics(timeout=10).topics
    if PREDICTIONS not in topics:
        client.create_topics([NewTopic(PREDICTIONS, 1, 1)])[PREDICTIONS].result(timeout=10)
    partitions = client.list_topics(PREDICTIONS, timeout=10).topics[PREDICTIONS].partitions
    if not partitions:
        raise RuntimeError("Prediction topic has no partitions")
    consumer = Consumer(
        {"bootstrap.servers": bootstrap, "group.id": run_id, "enable.auto.commit": False}
    )
    offsets = []
    for number in partitions:
        part = TopicPartition(PREDICTIONS, number)
        _, part.offset = consumer.get_watermark_offsets(part, timeout=10)
        offsets.append(part)
    consumer.assign(offsets)
    return consumer


def run(path: Path, args, rate, run_id):
    producer = build_producer(args.bootstrap)
    simulator = TransactionSimulator(args.seed)
    consumer = subscribe(args.bootstrap, run_id)
    pending = set()
    start = time.perf_counter()
    finish = args.warmup + args.measure
    with (path / "events.jsonl").open("w", encoding="utf8") as log:

        def record(kind, key, **fields):
            log.write(
                json.dumps(dict(kind=kind, id=key, t=time.perf_counter() - start, **fields)) + "\n"
            )

        def delivered(error, msg):
            if error:
                record("failed", msg.key().decode(), error=str(error))

        def receive(timeout):
            message = consumer.poll(timeout)
            if message is None:
                return
            if message.error():
                raise RuntimeError(str(message.error()))
            key = (message.key() or b"").decode()
            if key.startswith(run_id + "-"):
                payload = json.loads(message.value())
                if payload["transaction_id"] != key:
                    raise ValueError("Prediction key mismatch")
                record("received", key, model=payload["model_version"])
                pending.discard(key)

        try:
            record("start", run_id, epoch=time.time())
            index = 0
            while (elapsed := time.perf_counter() - start) < finish:
                delay = index / rate - elapsed
                if delay <= 0:
                    event, _ = simulator.next()
                    key = f"{run_id}-{index}"
                    event.transaction_id = key
                    event.user_id = f"{run_id}-{event.user_id}"
                    pending.add(key)
                    record("sent", key)
                    producer.produce(
                        "transactions.v1",
                        event.model_dump_json().encode(),
                        key.encode(),
                        on_delivery=delivered,
                    )
                    producer.poll(0)
                    index += 1
                receive(max(0, min(delay, 0.01)))
            deadline = time.perf_counter() + 60
            if producer.flush(10):
                raise RuntimeError("Producer did not flush")
            # Keep observing duplicates for two seconds after the last outstanding ID.
            while pending and time.perf_counter() < deadline:
                receive(0.1)
            quiet = time.perf_counter() + 2
            while time.perf_counter() < quiet:
                receive(0.1)
        finally:
            consumer.close()

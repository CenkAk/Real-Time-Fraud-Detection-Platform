import logging
import signal
import threading
import time
from datetime import UTC, datetime
from typing import Any

from prometheus_client import Info, start_http_server
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from fraud_detection.config import get_settings
from fraud_detection.database import (
    OutboxEventRecord,
    PredictionRecord,
    create_session_factory,
    score_and_persist,
)
from fraud_detection.decision import DecisionEngine
from fraud_detection.domain import Transaction
from fraud_detection.model import ProbabilityModel, load_model
from fraud_detection.observability import (
    CONSUMER_LAG,
    DLQ_EVENTS,
    ERRORS,
    EVENT_LATENCY,
    OUTBOX_OLDEST_AGE,
    OUTBOX_PENDING,
    REQUEST_ID,
    TRANSACTIONS,
    WORKER_EVENTS,
    configure_logging,
)
from fraud_detection.streaming import build_producer, publish_confirmed, publish_outbox_batch

logger = logging.getLogger(__name__)
running = True


def stop(*_: object) -> None:
    global running
    running = False


def outbox_loop(factory: Any, producer: Any) -> None:
    while running:
        published = publish_outbox_batch(factory, producer)
        with factory() as session:
            pending, oldest = session.execute(
                select(func.count(), func.min(OutboxEventRecord.created_at)).where(
                    OutboxEventRecord.published_at.is_(None)
                )
            ).one()
            OUTBOX_PENDING.set(pending)
            if oldest is None:
                OUTBOX_OLDEST_AGE.set(0)
            else:
                if oldest.tzinfo is None:
                    oldest = oldest.replace(tzinfo=UTC)
                OUTBOX_OLDEST_AGE.set(max((datetime.now(UTC) - oldest).total_seconds(), 0))
        if published == 0:
            time.sleep(0.5)


def existing_predictions(
    factory: sessionmaker[Session], ids: list[str]
) -> dict[str, tuple[str, str]]:
    """Only committed predictions may bypass scoring. Broker keys are untrusted."""
    if not ids:
        return {}
    with factory() as session:
        rows = session.execute(
            select(
                PredictionRecord.transaction_id,
                PredictionRecord.decision,
                PredictionRecord.model_version,
            ).where(PredictionRecord.transaction_id.in_(ids))
        )
        return {key: (decision, version) for key, decision, version in rows}


def process_batch(
    messages: list[Any],
    consumer: Any,
    producer: Any,
    factory: sessionmaker[Session],
    model: ProbabilityModel,
    decisions: DecisionEngine,
) -> None:
    from confluent_kafka import KafkaError, TopicPartition

    offsets: dict[tuple[str, int], int] = {}
    transactions: list[Transaction] = []
    for message in messages:
        error = message.error()
        if error is not None:
            if error.code() == KafkaError._PARTITION_EOF:
                continue
            raise RuntimeError(str(error))
        topic, partition, offset = message.topic(), message.partition(), message.offset()
        if topic is None or partition is None or offset is None:
            raise ValueError("Kafka message metadata is incomplete")
        offsets[topic, partition] = offset + 1
        raw = message.value()
        try:
            if raw is None:
                raise ValueError("Kafka message payload is empty")
            transactions.append(Transaction.model_validate_json(raw))
        except ValueError as exc:
            ERRORS.labels("consumer", type(exc).__name__).inc()
            WORKER_EVENTS.labels("failed").inc()
            logger.exception("prediction_error")
            publish_confirmed(
                producer,
                "transactions.dlq.v1",
                (message.key() or b"unknown").decode(errors="replace"),
                {"original_payload": (raw or b"").decode(errors="replace"), "error": str(exc)},
            )
            DLQ_EVENTS.inc()

    known = existing_predictions(factory, [tx.transaction_id for tx in transactions])
    for tx in transactions:
        token = REQUEST_ID.set(str(tx.request_id))
        try:
            if tx.transaction_id not in known:
                # Process misses in input order. Each commit is visible to the
                # next history query. The normal path rechecks concurrent writes.
                with factory.begin() as session:
                    prediction = score_and_persist(session, tx, model, decisions)
                known[tx.transaction_id] = (prediction.decision.value, prediction.model_version)
            decision, version = known[tx.transaction_id]
            TRANSACTIONS.labels(decision).inc()
            WORKER_EVENTS.labels("processed").inc()
            EVENT_LATENCY.observe(max((datetime.now(UTC) - tx.timestamp).total_seconds(), 0))
            logger.info(
                "prediction_completed",
                extra={
                    "transaction_id": tx.transaction_id,
                    "decision": decision,
                    "model_version": version,
                },
            )
        finally:
            REQUEST_ID.reset(token)

    if not offsets:
        return
    # Never acknowledge beyond an uncommitted record. On failure the worker
    # exits and replays from committed offsets using the same DB idempotency key.
    targets = [TopicPartition(t, p, n) for (t, p), n in offsets.items()]
    committed = consumer.commit(offsets=targets, asynchronous=False)
    for result in committed:
        if result.error is not None:
            raise RuntimeError(str(result.error))
    for (topic, partition), next_offset in offsets.items():
        _, high = consumer.get_watermark_offsets(TopicPartition(topic, partition), cached=False)
        CONSUMER_LAG.labels("fraud-scorers-v1", topic, str(partition)).set(
            max(high - next_offset, 0)
        )


def run() -> None:
    from confluent_kafka import Consumer

    settings = get_settings()
    configure_logging(settings.log_level)
    start_http_server(9101)
    _, factory = create_session_factory(settings.database_url)
    model = load_model(settings.model_path, packed_forest=settings.packed_forest_enabled)
    Info("fraud_scorer", "Active streaming scorer").info(
        {"version": model.version, "fetch_wait_ms": str(settings.kafka_fetch_wait_ms)}
    )
    decisions = DecisionEngine(
        review_threshold=(
            model.review_threshold
            if settings.use_model_thresholds
            else settings.fraud_review_threshold
        ),
        block_threshold=(
            model.block_threshold
            if settings.use_model_thresholds
            else settings.fraud_block_threshold
        ),
    )
    producer = build_producer(settings.kafka_bootstrap_servers)
    consumer = Consumer(
        {
            "bootstrap.servers": settings.kafka_bootstrap_servers,
            "group.id": "fraud-scorers-v1",
            "fetch.wait.max.ms": settings.kafka_fetch_wait_ms,
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
        }
    )
    consumer.subscribe(["transactions.v1"])
    publisher = threading.Thread(target=outbox_loop, args=(factory, producer), daemon=True)
    publisher.start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    logger.info("model_loaded", extra={"model_version": model.version})

    try:
        while running:
            messages = consumer.consume(num_messages=64, timeout=0.01)
            if messages:
                process_batch(messages, consumer, producer, factory, model, decisions)
    except Exception as exc:
        ERRORS.labels("consumer", type(exc).__name__).inc()
        logger.exception("consumer_batch_failed")
        raise
    finally:
        consumer.close()
        producer.flush(10)


if __name__ == "__main__":
    run()

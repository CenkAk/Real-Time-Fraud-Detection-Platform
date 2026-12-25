from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from apps.simulator.main import TransactionSimulator
from apps.worker.main import process_batch
from fraud_detection.database import (
    Base,
    OutboxEventRecord,
    PredictionRecord,
    create_session_factory,
)
from fraud_detection.decision import DecisionEngine
from fraud_detection.model import HeuristicBootstrapModel
from fraud_detection.streaming import publish_outbox_batch


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine, sessions = create_session_factory("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        yield sessions
    finally:
        engine.dispose()


class Producer:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.flushes = 0
        self.failures: dict[bytes, str] = {}

    def produce(self, **kwargs: Any) -> None:
        if self.failures.get(kwargs["key"]) == "full":
            raise BufferError("queue full")
        self.messages.append(kwargs)

    def poll(self, timeout: int) -> None:
        pass

    def flush(self, timeout: int) -> int:
        self.flushes += 1
        pending = 0
        for msg in reversed(self.messages):
            failure = self.failures.get(msg["key"])
            if failure == "timeout":
                pending += 1
            else:
                msg["on_delivery"](failure, msg)
        return pending


def test_outbox_tracks_individual_confirmations(factory: sessionmaker[Session]) -> None:
    producer = Producer()
    producer.failures = {b"b": "rejected", b"c": "timeout", b"d": "full"}
    with factory.begin() as session:
        for key in "abcd":
            session.add(OutboxEventRecord(topic="test", event_key=key, payload={}))
    assert publish_outbox_batch(factory, producer) == 1
    assert producer.flushes == 1
    with factory() as session:
        rows = list(
            session.scalars(select(OutboxEventRecord).order_by(OutboxEventRecord.event_key))
        )
        assert [r.published_at is not None for r in rows] == [True, False, False, False]
        assert all(r.attempts == 1 for r in rows)
        assert rows[1].last_error == "rejected"
        assert rows[2].last_error and "timeout" in rows[2].last_error
        assert rows[3].last_error == "queue full"
    retry = Producer()
    assert publish_outbox_batch(factory, retry) == 3
    assert {msg["key"] for msg in retry.messages} == {b"b", b"c", b"d"}
    assert publish_outbox_batch(factory, retry) == 0
    assert retry.flushes == 1


def message(value: bytes, offset: int, partition: int = 0) -> Mock:
    msg = Mock()
    msg.error.return_value = None
    msg.topic.return_value = "transactions.v1"
    msg.value.return_value = value
    msg.key.return_value = b"key"
    msg.partition.return_value = partition
    msg.offset.return_value = offset
    return msg


def consumer() -> Mock:
    client = Mock()
    client.commit.side_effect = lambda offsets, asynchronous: offsets
    client.get_watermark_offsets.return_value = (0, 100)
    return client


def test_batch_replay_and_partition_offsets(factory: sessionmaker[Session]) -> None:
    simulator = TransactionSimulator(42)
    first, _ = simulator.next()
    second, _ = simulator.next()
    a, b = first.model_dump_json().encode(), second.model_dump_json().encode()
    model = Mock(wraps=HeuristicBootstrapModel(), version="unit-model")
    client = consumer()
    process_batch(
        [message(a, 2), message(a, 3), message(b, 9, 1)],
        client,
        Producer(),
        factory,
        model,
        DecisionEngine(),
    )
    assert model.predict_probability.call_count == 2
    client.commit.assert_called_once()
    args = client.commit.call_args.kwargs
    assert args["asynchronous"] is False
    assert {(p.partition, p.offset) for p in args["offsets"]} == {(0, 4), (1, 10)}
    assert client.get_watermark_offsets.call_count == 2
    with factory() as session:
        events = list(session.scalars(select(OutboxEventRecord.event_id)))
    process_batch(
        [message(a, 4), message(b, 5)], client, Producer(), factory, model, DecisionEngine()
    )
    assert model.predict_probability.call_count == 2
    with factory() as session:
        assert len(list(session.scalars(select(PredictionRecord)))) == 2
        assert list(session.scalars(select(OutboxEventRecord.event_id))) == events


def test_no_commit_past_failed_score(factory: sessionmaker[Session]) -> None:
    simulator = TransactionSimulator(42)
    messages = [message(simulator.next()[0].model_dump_json().encode(), i) for i in range(2)]
    model = Mock(version="test")
    model.predict_probability.side_effect = [0.1, RuntimeError("scoring failed")]
    client = consumer()
    with pytest.raises(RuntimeError, match="scoring failed"):
        process_batch(messages, client, Producer(), factory, model, DecisionEngine())
    client.commit.assert_not_called()
    with factory() as session:
        assert len(list(session.scalars(select(PredictionRecord)))) == 1
    process_batch(
        messages, client, Producer(), factory, HeuristicBootstrapModel(), DecisionEngine()
    )
    client.commit.assert_called_once()
    with factory() as session:
        assert len(list(session.scalars(select(PredictionRecord)))) == 2


def test_invalid_event_needs_confirmed_dlq(factory: sessionmaker[Session]) -> None:
    client, producer = consumer(), Producer()
    producer.failures[b"key"] = "timeout"
    invalid = [message(b"invalid", 15)]
    with pytest.raises(RuntimeError, match="not confirmed"):
        process_batch(
            invalid, client, producer, factory, HeuristicBootstrapModel(), DecisionEngine()
        )
    client.commit.assert_not_called()
    producer = Producer()
    process_batch(invalid, client, producer, factory, HeuristicBootstrapModel(), DecisionEngine())
    assert producer.messages[0]["topic"] == "transactions.dlq.v1"
    assert client.commit.call_args.kwargs["offsets"][0].offset == 16


def test_flush_failure_keeps_unconfirmed_rows_pending(factory: sessionmaker[Session]) -> None:
    class InterruptedProducer(Producer):
        def flush(self, timeout: int) -> int:
            self.messages[0]["on_delivery"](None, self.messages[0])
            raise RuntimeError("interrupted")

    with factory.begin() as session:
        for key in "ab":
            session.add(OutboxEventRecord(topic="test", event_key=key, payload={}))
    producer = InterruptedProducer()
    assert publish_outbox_batch(factory, producer) == 1
    producer.messages[1]["on_delivery"](None, producer.messages[1])
    retry = Producer()
    assert publish_outbox_batch(factory, retry) == 1
    assert retry.messages[0]["key"] == producer.messages[1]["key"]


def test_offset_failure_replays_committed_prediction(factory: sessionmaker[Session]) -> None:
    tx, _ = TransactionSimulator(42).next()
    messages = [message(tx.model_dump_json().encode(), 4)]
    client = consumer()
    client.commit.side_effect = lambda **kwargs: [Mock(error="partition failure")]
    model = Mock(wraps=HeuristicBootstrapModel(), version="unit-model")
    with pytest.raises(RuntimeError, match="partition failure"):
        process_batch(messages, client, Producer(), factory, model, DecisionEngine())
    client.get_watermark_offsets.assert_not_called()
    process_batch(messages, consumer(), Producer(), factory, model, DecisionEngine())
    assert model.predict_probability.call_count == 1

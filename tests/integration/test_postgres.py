from __future__ import annotations

from datetime import UTC, datetime

import pytest
from alembic.config import Config
from sqlalchemy import inspect, select, text

from alembic import command
from fraud_detection.config import get_settings
from fraud_detection.database import (
    ConfirmedLabelRecord,
    FraudAlertRecord,
    OutboxEventRecord,
    PredictionRecord,
    TransactionRecord,
    create_session_factory,
    score_and_persist,
    upsert_label,
)
from fraud_detection.decision import DecisionEngine
from fraud_detection.domain import ConfirmedLabel, Transaction

pytestmark = pytest.mark.integration


class AlwaysBlockModel:
    version = "integration-always-block"
    review_threshold = 0.10
    block_threshold = 0.30

    def predict_probability(self, features: dict[str, float]) -> float:
        del features
        return 0.95


def transaction(identifier: str, amount: float = 125.0) -> Transaction:
    return Transaction.model_validate(
        {
            "transaction_id": identifier,
            "user_id": "integration-user",
            "merchant_id": "integration-merchant",
            "timestamp": datetime.now(UTC),
            "amount": amount,
            "currency": "USD",
            "merchant_category": "electronics",
            "country": "US",
            "device_id": "integration-device",
            "ip_address": "192.0.2.40",
            "channel": "web",
        }
    )


@pytest.fixture
def migrated_postgres(
    postgres_url: str,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> str:
    monkeypatch.setenv("DATABASE_URL", postgres_url)
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", postgres_url)
    command.upgrade(config, "head")

    return postgres_url


def test_migrations_and_atomic_scoring(migrated_postgres: str) -> None:
    engine, factory = create_session_factory(migrated_postgres)
    assert {"transactions", "predictions", "fraud_alerts", "outbox_events"} <= set(
        inspect(engine).get_table_names()
    )
    with factory() as session:
        scored = score_and_persist(
            session,
            transaction("integration-block", amount=5000),
            AlwaysBlockModel(),
            DecisionEngine(0.10, 0.30),
        )
        session.commit()
        repeated = score_and_persist(
            session,
            transaction("integration-block", amount=5000),
            AlwaysBlockModel(),
            DecisionEngine(0.10, 0.30),
        )
        session.commit()
        assert repeated.transaction_id == scored.transaction_id
        assert repeated.decision == scored.decision
        assert repeated.fraud_probability == scored.fraud_probability
        assert repeated.model_version == scored.model_version
        assert session.scalar(
            select(TransactionRecord).where(
                TransactionRecord.transaction_id == scored.transaction_id
            )
        )
        assert session.scalar(
            select(PredictionRecord).where(
                PredictionRecord.transaction_id == scored.transaction_id
            )
        )
        assert session.scalar(
            select(FraudAlertRecord).where(
                FraudAlertRecord.transaction_id == scored.transaction_id
            )
        )
        outbox_events = session.scalars(
            select(OutboxEventRecord).where(
                OutboxEventRecord.event_key == scored.transaction_id
            )
        )
        assert len(list(outbox_events)) == 3

        upsert_label(
            session,
            scored.transaction_id,
            ConfirmedLabel(is_fraud=True, source="integration", confirmed_at=datetime.now(UTC)),
        )
        session.commit()
        assert session.get(ConfirmedLabelRecord, scored.transaction_id) is not None
        version = session.execute(text("SELECT version_num FROM alembic_version"))
        assert version.scalar_one() == "0004_promotion_idempotency"


@pytest.mark.parametrize("shared", ["user", "merchant", "transaction"])
def test_concurrent_first_writes(
    migrated_postgres: str, monkeypatch: pytest.MonkeyPatch, shared: str
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from typing import Any
    from uuid import uuid4

    from fastapi.testclient import TestClient
    from httpx import Response
    from sqlalchemy import event

    from apps.api import main as api
    from fraud_detection.database import MerchantRecord, UserRecord

    engine, factory = create_session_factory(migrated_postgres)
    monkeypatch.setattr(api, "SessionFactory", factory)
    monkeypatch.setattr(api, "model", AlwaysBlockModel())
    monkeypatch.setattr(api, "decision_engine", DecisionEngine(0.10, 0.30))
    prefix = uuid4().hex
    first = transaction(prefix)
    first.user_id = first.merchant_id = prefix
    second = first.model_copy()
    if shared == "transaction":
        # Isolate replay from first-time user/merchant creation.
        with factory.begin() as session:
            session.add(UserRecord(user_id=prefix))
            session.add(MerchantRecord(merchant_id=prefix, category="electronics", country="US"))
    else:
        second.transaction_id += "-2"
        if shared == "user":
            second.merchant_id += "-2"
        else:
            second.user_id += "-2"

    gate = Barrier(2, timeout=10)
    # Both first writers must reach the same INSERT before either can commit.
    table = {"user": "users", "merchant": "merchants"}.get(shared)

    @event.listens_for(engine, "before_cursor_execute")
    def synchronize(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if table and f"INSERT INTO {table} " in statement:
            gate.wait()

    with TestClient(api.app) as client, ThreadPoolExecutor(max_workers=2) as pool:

        def post(tx: Transaction) -> Response:
            if not table:
                gate.wait()
            return client.post("/transactions", json=tx.model_dump(mode="json"))

        responses = list(pool.map(post, [first, second]))
        assert [r.status_code for r in responses] == [200, 200]
        if shared == "transaction":
            replay = client.post("/transactions", json=first.model_dump(mode="json"))
            assert replay.status_code == 200
            for field in ("transaction_id", "model_version", "decision", "processing_time_ms"):
                assert (
                    responses[0].json()[field] == responses[1].json()[field] == replay.json()[field]
                )

    with factory() as session:
        for key in {first.transaction_id, second.transaction_id}:
            assert session.get(TransactionRecord, key)
            assert session.get(PredictionRecord, key)
            assert session.scalars(select(FraudAlertRecord).filter_by(transaction_id=key)).one()
            topics = session.scalars(select(OutboxEventRecord.topic).filter_by(event_key=key))
            assert sorted(topics) == ["fraud_alerts.v1", "fraud_predictions.v1", "transactions.v1"]
    engine.dispose()


def test_postgres_pool_exhaustion_and_rollback(
    migrated_postgres: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import uuid4

    from sqlalchemy.exc import TimeoutError as PoolTimeout
    from sqlalchemy.pool import QueuePool

    engine, factory = create_session_factory(migrated_postgres, pool_size=1, max_overflow=0)
    assert isinstance(engine.pool, QueuePool)
    # Avoid the production 30-second wait in this deliberately exhausted pool.
    monkeypatch.setattr(engine.pool, "_timeout", 0.05)
    tx = transaction(uuid4().hex)
    try:
        with factory() as session:
            score_and_persist(session, tx, AlwaysBlockModel(), DecisionEngine())
            assert engine.pool.checkedout() == 1
            with pytest.raises(PoolTimeout), engine.connect():
                pytest.fail("pool exceeded its hard limit")
            session.rollback()
        assert engine.pool.checkedout() == 0

        with factory.begin() as session:
            assert session.get(TransactionRecord, tx.transaction_id) is None
            assert session.get(PredictionRecord, tx.transaction_id) is None
            assert not session.scalar(
                select(OutboxEventRecord).filter_by(event_key=tx.transaction_id)
            )
            assert not session.scalar(
                select(FraudAlertRecord).filter_by(transaction_id=tx.transaction_id)
            )
            score_and_persist(session, tx, AlwaysBlockModel(), DecisionEngine())
        assert engine.pool.checkedout() == 0
        with factory() as session:
            assert session.get(PredictionRecord, tx.transaction_id) is not None
        assert engine.pool.checkedout() == 0
    finally:
        engine.dispose()


def test_postgres_scoring_preserves_history_and_event_payloads(migrated_postgres: str) -> None:
    from datetime import timedelta
    from uuid import uuid4

    from fraud_detection.database import MerchantRecord

    key = uuid4().hex
    tx = transaction(key)
    tx.user_id = tx.merchant_id = key
    engine, factory = create_session_factory(migrated_postgres)
    model, policy = AlwaysBlockModel(), DecisionEngine()
    try:
        with factory.begin() as session:
            score_and_persist(session, tx, model, policy)
        later = tx.model_copy(
            update={
                "transaction_id": key + "-2",
                "timestamp": tx.timestamp + timedelta(seconds=1),
                "merchant_category": "travel",
                "country": "GB",
            }
        )
        with factory.begin() as session:
            scored = score_and_persist(session, later, model, policy)
        with factory.begin() as session:
            score_and_persist(session, tx, model, policy)
        with factory() as session:
            merchant = session.get(MerchantRecord, key)
            assert merchant and (merchant.category, merchant.country) == ("travel", "GB")
            prediction = session.get(PredictionRecord, later.transaction_id)
            assert prediction and prediction.feature_snapshot
            assert prediction.feature_snapshot["transactions_last_5m"] == 1
            events = session.scalars(
                select(OutboxEventRecord).filter_by(event_key=later.transaction_id)
            ).all()
            assert len(events) == 3
            payloads = {event.topic: event.payload for event in events}
            assert payloads["transactions.v1"] == later.model_dump(mode="json")
            assert payloads["fraud_predictions.v1"] == scored.model_dump(mode="json")
            assert payloads["fraud_alerts.v1"]["transaction_id"] == later.transaction_id
    finally:
        engine.dispose()


def test_postgres_dimensions_share_transaction_write(migrated_postgres: str) -> None:
    from typing import Any
    from uuid import uuid4

    from sqlalchemy import event

    from fraud_detection.database import MerchantRecord, UserRecord

    engine, factory = create_session_factory(migrated_postgres)
    key = uuid4().hex
    tx = transaction(key)
    tx.user_id = tx.merchant_id = key
    writes: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if "INSERT INTO transactions " in statement or "INSERT INTO users " in statement:
            writes.append(statement)

    try:
        with factory() as session:
            score_and_persist(session, tx, AlwaysBlockModel(), DecisionEngine())
            assert len(writes) == 1
            for table in ("users", "merchants", "transactions", "predictions", "outbox_events"):
                assert f"INSERT INTO {table} " in writes[0]
            session.rollback()
        with factory() as session:
            assert session.get(UserRecord, key) is None
            assert session.get(MerchantRecord, key) is None
            assert session.get(TransactionRecord, key) is None
    finally:
        engine.dispose()


def test_postgres_grouped_scoring_and_replay(migrated_postgres: str) -> None:
    from datetime import timedelta
    from unittest.mock import Mock
    from uuid import uuid4

    from fraud_detection.database import MerchantRecord, score_batch
    from fraud_detection.model import SklearnModel

    key = uuid4().hex
    a, b = transaction(key), transaction(key + "-b")
    a.user_id, b.user_id = a.transaction_id, b.transaction_id
    a.merchant_id = b.merchant_id = key
    b.merchant_category = "electronics"
    b.country = "DE"
    b.latitude, b.longitude = 52.52, 13.405
    engine, factory = create_session_factory(migrated_postgres)
    model = Mock(spec=SklearnModel, version="test")
    model.predict_rows.return_value = [0.0, 1.0]
    try:
        with factory.begin() as session:
            for i, hours in enumerate((-1, 0, 1, -800)):
                prior = a.model_copy(
                    update={
                        "transaction_id": f"{key}-prior{i}",
                        "timestamp": a.timestamp + timedelta(hours=hours),
                    }
                )
                score_and_persist(session, prior, AlwaysBlockModel(), DecisionEngine())
        with factory.begin() as session:
            results = score_batch(session, [a, b], model, DecisionEngine())
            assert [r.transaction_id for r in results] == [a.transaction_id, b.transaction_id]
            assert [r.fraud_probability for r in results] == [0.0, 1.0]
            history = model.predict_rows.call_args.args[0]
            assert [row["transactions_last_24h"] for row in history] == [1, 0]
        with factory.begin() as session:
            merchant = session.get(MerchantRecord, key)
            assert merchant and (merchant.category, merchant.country) == ("electronics", "DE")
            for tx, result, snapshot in zip((a, b), results, history, strict=True):
                record = session.get(TransactionRecord, tx.transaction_id)
                assert record and record.merchant_category == tx.merchant_category
                assert (record.latitude, record.longitude) == (tx.latitude, tx.longitude)
                prediction = session.get(PredictionRecord, tx.transaction_id)
                assert prediction and prediction.feature_snapshot == snapshot
                events_by_topic = {
                    e.topic: e.payload
                    for e in session.scalars(
                        select(OutboxEventRecord).filter_by(event_key=tx.transaction_id)
                    )
                }
                assert events_by_topic["transactions.v1"] == tx.model_dump(mode="json")
                assert events_by_topic["fraud_predictions.v1"] == result.model_dump(mode="json")
        with factory.begin() as session:
            replay = score_batch(session, [b, a], model, DecisionEngine())
            assert [r.fraud_probability for r in replay] == [1.0, 0.0]
            model.predict_rows.assert_called_once()
            for tx, count in [(a, 2), (b, 3)]:
                events = session.scalars(
                    select(OutboxEventRecord).filter_by(event_key=tx.transaction_id)
                )
                assert len(events.all()) == count
        with factory.begin() as session, pytest.raises(ValueError, match="distinct"):
            score_batch(session, [a, a], model, DecisionEngine())
    finally:
        engine.dispose()


def test_group_racing_single_write(migrated_postgres: str) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from unittest.mock import Mock
    from uuid import uuid4

    from fraud_detection.database import score_batch
    from fraud_detection.model import SklearnModel

    engine, factory = create_session_factory(migrated_postgres)
    key = uuid4().hex
    common, other = transaction(key), transaction(key + "-2")
    common.user_id, other.user_id = key, key + "-2"
    gate = Barrier(2, timeout=10)
    model = Mock(spec=SklearnModel, version="group")
    model.predict_rows.side_effect = lambda rows: [0.0] * len(rows)

    def grouped() -> float:
        with factory.begin() as session:
            gate.wait()
            predictions = score_batch(session, [common, other], model, DecisionEngine())
            return predictions[0].fraud_probability

    def single() -> float:
        with factory.begin() as session:
            gate.wait()
            result = score_and_persist(session, common, AlwaysBlockModel(), DecisionEngine())
            return result.fraud_probability

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            group_future = pool.submit(grouped)
            single_future = pool.submit(single)
            assert group_future.result(timeout=15) == single_future.result(timeout=15)
        with factory() as session:
            for tx in (common, other):
                topics = session.scalars(
                    select(OutboxEventRecord.topic).filter_by(event_key=tx.transaction_id)
                ).all()
                assert topics.count("transactions.v1") == topics.count("fraud_predictions.v1") == 1
                assert topics.count("fraud_alerts.v1") == int(
                    tx is common and single_future.result() > 0
                )
    finally:
        engine.dispose()

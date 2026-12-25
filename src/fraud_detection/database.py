from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import cast

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    bindparam,
    create_engine,
    func,
    insert,
    select,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    sessionmaker,
)
from sqlalchemy.pool import StaticPool

from fraud_detection.decision import DecisionEngine
from fraud_detection.domain import ConfirmedLabel, Decision, Prediction, Transaction
from fraud_detection.features import HISTORY_DAYS, HistoryProvider
from fraud_detection.model import ProbabilityModel, SklearnModel
from fraud_detection.service import ScoringResult, ScoringService


class Base(DeclarativeBase):
    pass


class UserRecord(Base):
    __tablename__ = "users"
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class MerchantRecord(Base):
    __tablename__ = "merchants"
    merchant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    category: Mapped[str] = mapped_column(String(64))
    country: Mapped[str] = mapped_column(String(2))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class TransactionRecord(Base):
    __tablename__ = "transactions"
    transaction_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.user_id"), nullable=False)
    merchant_id: Mapped[str] = mapped_column(ForeignKey("merchants.merchant_id"), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    merchant_category: Mapped[str] = mapped_column(String(64), nullable=False)
    country: Mapped[str] = mapped_column(String(2), nullable=False)
    device_id: Mapped[str] = mapped_column(String(64), nullable=False)
    ip_address: Mapped[str] = mapped_column(String(45), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    request_id: Mapped[str] = mapped_column(String(36), nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    prediction: Mapped[PredictionRecord | None] = relationship(back_populates="transaction")

    __table_args__ = (
        Index("ix_transactions_user_timestamp", "user_id", "timestamp"),
        Index("ix_transactions_timestamp", "timestamp"),
    )


class PredictionRecord(Base):
    __tablename__ = "predictions"
    transaction_id: Mapped[str] = mapped_column(
        ForeignKey("transactions.transaction_id"), primary_key=True
    )
    fraud_probability: Mapped[float] = mapped_column(Float, nullable=False)
    risk_score: Mapped[int] = mapped_column(Integer, nullable=False)
    decision: Mapped[str] = mapped_column(String(24), nullable=False)
    model_version: Mapped[str] = mapped_column(String(128), nullable=False)
    processing_time_ms: Mapped[float] = mapped_column(Float, nullable=False)
    rule_reasons: Mapped[list[str]] = mapped_column(JSON, default=list)
    feature_snapshot: Mapped[dict[str, float] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    transaction: Mapped[TransactionRecord] = relationship(back_populates="prediction")


class FraudAlertRecord(Base):
    __tablename__ = "fraud_alerts"
    alert_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    transaction_id: Mapped[str] = mapped_column(
        ForeignKey("transactions.transaction_id"), index=True
    )
    severity: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="OPEN")
    explanation: Mapped[dict[str, object] | None] = mapped_column(JSON)
    analyst_note: Mapped[str | None] = mapped_column(Text)
    resolution: Mapped[str | None] = mapped_column(String(16))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class ConfirmedLabelRecord(Base):
    __tablename__ = "confirmed_labels"
    transaction_id: Mapped[str] = mapped_column(
        ForeignKey("transactions.transaction_id"), primary_key=True
    )
    is_fraud: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OutboxEventRecord(Base):
    __tablename__ = "outbox_events"
    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    topic: Mapped[str] = mapped_column(String(128), nullable=False)
    event_key: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (Index("ix_outbox_unpublished", "published_at", "created_at"),)


class DriftReportRecord(Base):
    __tablename__ = "drift_reports"
    report_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_version: Mapped[str] = mapped_column(String(128), nullable=False)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metrics: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    drift_detected: Mapped[bool] = mapped_column(Boolean, nullable=False)
    segment: Mapped[str] = mapped_column(String(128), nullable=False, default="all")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class ModelVersionRecord(Base):
    __tablename__ = "model_versions"
    version: Mapped[str] = mapped_column(String(128), primary_key=True)
    stage: Mapped[str] = mapped_column(String(24), nullable=False)
    artifact_uri: Mapped[str] = mapped_column(Text, nullable=False)
    metrics: Mapped[dict[str, object]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PerformanceReportRecord(Base):
    __tablename__ = "performance_reports"
    report_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    model_version: Mapped[str] = mapped_column(String(128), nullable=False)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    label_count: Mapped[int] = mapped_column(Integer, nullable=False)
    metrics: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    degradation_detected: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class RetrainingJobRecord(Base):
    __tablename__ = "retraining_jobs"
    job_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    trigger_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="QUEUED")
    trigger_metadata: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False, default=dict)
    champion_version: Mapped[str] = mapped_column(String(128), nullable=False)
    challenger_version: Mapped[str | None] = mapped_column(String(128))
    promotion_recommended: Mapped[bool | None] = mapped_column(Boolean)
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False, default="system")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)


class ModelPromotionRecord(Base):
    __tablename__ = "model_promotions"
    promotion_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(
        ForeignKey("retraining_jobs.job_id"), nullable=False, unique=True
    )
    previous_champion: Mapped[str] = mapped_column(String(128), nullable=False)
    promoted_version: Mapped[str] = mapped_column(String(128), nullable=False)
    promoted_by: Mapped[str] = mapped_column(String(128), nullable=False)
    gate_results: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    promoted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


def create_session_factory(
    database_url: str, *, pool_size: int = 5, max_overflow: int = 10
) -> tuple[Engine, sessionmaker[Session]]:
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    if database_url.endswith(":memory:"):
        engine = create_engine(
            database_url,
            pool_pre_ping=True,
            connect_args=connect_args,
            poolclass=StaticPool,
        )
    elif database_url.startswith("postgresql"):
        engine = create_engine(
            database_url, pool_pre_ping=True, pool_size=pool_size, max_overflow=max_overflow
        )
    else:
        engine = create_engine(database_url, pool_pre_ping=True, connect_args=connect_args)
    return engine, sessionmaker(bind=engine, expire_on_commit=False)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def transaction_from_record(record: TransactionRecord) -> Transaction:
    timestamp = record.timestamp
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    return Transaction.model_validate(
        {
            "transaction_id": record.transaction_id,
            "user_id": record.user_id,
            "merchant_id": record.merchant_id,
            "timestamp": timestamp,
            "amount": record.amount,
            "currency": record.currency,
            "merchant_category": record.merchant_category,
            "country": record.country,
            "device_id": record.device_id,
            "ip_address": record.ip_address,
            "channel": record.channel,
            "latitude": record.latitude,
            "longitude": record.longitude,
            "request_id": record.request_id,
        }
    )


def prediction_from_record(record: PredictionRecord) -> Prediction:
    created_at = record.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return Prediction(
        transaction_id=record.transaction_id,
        fraud_probability=record.fraud_probability,
        risk_score=record.risk_score,
        decision=Decision(record.decision),
        model_version=record.model_version,
        processing_time_ms=record.processing_time_ms,
        rule_reasons=record.rule_reasons,
        created_at=created_at,
    )


class SQLHistoryProvider(HistoryProvider):
    def __init__(self, session: Session) -> None:
        self.session = session

    def prior_transactions(self, transaction: Transaction, days: int) -> Sequence[Transaction]:
        statement = (
            select(TransactionRecord)
            .where(
                TransactionRecord.user_id == transaction.user_id,
                TransactionRecord.timestamp >= transaction.timestamp - timedelta(days=days),
                TransactionRecord.timestamp < transaction.timestamp,
                TransactionRecord.transaction_id != transaction.transaction_id,
            )
            .order_by(TransactionRecord.timestamp)
        )
        return [transaction_from_record(row) for row in self.session.scalars(statement)]


# Do not lock a popular merchant for every unchanged transaction.
# The conflict handler covers concurrent first writers of either key.
_PG_USER = (
    text("""
        INSERT INTO users (user_id, created_at)
        VALUES (:v_user_id, :v_created_at)
        ON CONFLICT (user_id) DO NOTHING
        RETURNING user_id
    """)
    .columns(user_id=String)
    .cte("ensure_user")
)
_PG_MERCHANT = (
    text("""
        INSERT INTO merchants (merchant_id, category, country, created_at)
        SELECT CAST(:v_merchant_id AS varchar), CAST(:v_merchant_category AS varchar),
               CAST(:v_country AS varchar), :v_created_at
        WHERE NOT EXISTS (
            SELECT 1 FROM merchants
            WHERE merchant_id = :v_merchant_id AND category = :v_merchant_category
              AND country = :v_country
        )
        ON CONFLICT (merchant_id) DO UPDATE
        SET category = excluded.category, country = excluded.country
        RETURNING merchant_id
    """)
    .columns(merchant_id=String)
    .cte("ensure_merchant")
)


# PostgreSQL checks the foreign keys at the end of this single statement.
# Bind values per call, without sharing sessions or committing inside scoring.
_TX_FIELDS = (
    "transaction_id",
    "user_id",
    "merchant_id",
    "timestamp",
    "amount",
    "currency",
    "merchant_category",
    "country",
    "device_id",
    "ip_address",
    "channel",
    "latitude",
    "longitude",
    "request_id",
)
_PREDICTION_FIELDS = (
    "transaction_id",
    "fraud_probability",
    "risk_score",
    "decision",
    "model_version",
    "processing_time_ms",
    "rule_reasons",
    "feature_snapshot",
)
_PG_WRITE = (
    insert(cast(Table, OutboxEventRecord.__table__))
    .values(
        topic="fraud_predictions.v1",
        event_key=bindparam("v_transaction_id"),
        payload=bindparam("prediction_payload"),
        created_at=bindparam("v_created_at"),
        attempts=0,
    )
    .add_cte(
        _PG_USER,
        _PG_MERCHANT,
        insert(cast(Table, TransactionRecord.__table__))
        .values({k: bindparam("v_" + k) for k in _TX_FIELDS})
        .values(received_at=bindparam("v_created_at"))
        .cte("write_transaction"),
        insert(cast(Table, PredictionRecord.__table__))
        .values({k: bindparam("v_" + k) for k in _PREDICTION_FIELDS})
        .values(created_at=bindparam("v_created_at"))
        .cte("write_prediction"),
        insert(cast(Table, OutboxEventRecord.__table__))
        .values(
            topic="transactions.v1",
            event_key=bindparam("v_transaction_id"),
            payload=bindparam("tx_payload"),
            created_at=bindparam("v_created_at"),
            attempts=0,
        )
        .cte("write_event"),
    )
)


def score_and_persist(
    session: Session,
    transaction: Transaction,
    model: ProbabilityModel,
    decision_engine: DecisionEngine,
) -> Prediction:
    postgres = session.get_bind().dialect.name == "postgresql"
    if postgres:
        # Serialize only identical transaction keys until commit. The following
        # READ COMMITTED statement sees the winner's prediction on replay.
        session.execute(
            select(func.pg_advisory_xact_lock(func.hashtextextended(transaction.transaction_id, 0)))
        )
    existing = session.get(PredictionRecord, transaction.transaction_id)
    if existing is not None:
        return prediction_from_record(existing)

    # History reads transactions only. Defer dimension writes until after
    # inference to avoid holding merchant locks and an extra round trip.
    if not postgres:
        session.merge(UserRecord(user_id=transaction.user_id))
        session.merge(
            MerchantRecord(
                merchant_id=transaction.merchant_id,
                category=transaction.merchant_category,
                country=transaction.country,
            )
        )
    scoring_service = ScoringService(SQLHistoryProvider(session), model, decision_engine)
    scoring = scoring_service.score_with_features(transaction)
    prediction = scoring.prediction
    if postgres:
        session.execute(_PG_WRITE, _write_params(transaction, scoring))
    else:
        tx, pred, tx_payload, prediction_payload = _payloads(transaction, scoring)
        session.add_all(
            [
                TransactionRecord(**tx),
                PredictionRecord(**pred),
                OutboxEventRecord(
                    topic="transactions.v1",
                    event_key=transaction.transaction_id,
                    payload=tx_payload,
                ),
                OutboxEventRecord(
                    topic="fraud_predictions.v1",
                    event_key=transaction.transaction_id,
                    payload=prediction_payload,
                ),
            ]
        )
        # Insert parents before alerts on SQLite, which lacks writable CTEs.
        session.flush()
    _add_alert(session, prediction)
    session.flush()
    return prediction


def _payloads(
    transaction: Transaction, scoring: ScoringResult
) -> tuple[dict[str, object], dict[str, object], dict[str, object], dict[str, object]]:
    prediction = scoring.prediction
    tx_payload = transaction.model_dump(mode="json")
    prediction_payload = prediction.model_dump(mode="json")
    tx = {k: tx_payload[k] for k in _TX_FIELDS}
    tx["timestamp"] = transaction.timestamp
    pred = {k: prediction_payload[k] for k in _PREDICTION_FIELDS if k != "feature_snapshot"}
    pred["feature_snapshot"] = scoring.feature_snapshot
    return tx, pred, tx_payload, prediction_payload


def _write_params(transaction: Transaction, scoring: ScoringResult) -> dict[str, object]:
    tx, pred, tx_payload, prediction_payload = _payloads(transaction, scoring)
    return {
        **{"v_" + k: v for k, v in (tx | pred).items()},
        "tx_payload": tx_payload,
        "prediction_payload": prediction_payload,
        "v_created_at": datetime.now(UTC),
    }


def _add_alert(session: Session, prediction: Prediction) -> None:
    if prediction.decision != Decision.APPROVE:
        alert = FraudAlertRecord(
            transaction_id=prediction.transaction_id,
            severity="HIGH" if prediction.decision == Decision.BLOCK else "MEDIUM",
        )
        session.add(alert)
        session.add(
            OutboxEventRecord(
                topic="fraud_alerts.v1",
                event_key=prediction.transaction_id,
                payload={
                    "transaction_id": prediction.transaction_id,
                    "decision": prediction.decision.value,
                    "risk_score": prediction.risk_score,
                    "rule_reasons": prediction.rule_reasons,
                },
            )
        )


def score_batch(
    session: Session, transactions: list[Transaction], model: SklearnModel, policy: DecisionEngine
) -> list[Prediction]:
    """Score distinct users under the same transaction-key locks as individual writes."""
    ids = [tx.transaction_id for tx in transactions]
    users = [tx.user_id for tx in transactions]
    if not ids or len(set(users)) != len(users) or len(set(ids)) != len(ids):
        raise ValueError("Batch requires distinct users and transaction IDs")

    # Order locks consistently across processes. The next statement has a fresh
    # READ COMMITTED snapshot, so a concurrent winner is visible on replay.
    session.execute(
        text("""
            SELECT pg_advisory_xact_lock(k) FROM (
                SELECT hashtextextended(id, 0) AS k
                FROM unnest(CAST(:ids AS text[])) AS t(id) ORDER BY k
            ) AS keys
        """),
        {"ids": ids},
    )
    results = {
        row.transaction_id: prediction_from_record(row)
        for row in session.scalars(
            select(PredictionRecord).where(PredictionRecord.transaction_id.in_(ids))
        )
    }
    pending = [tx for tx in transactions if tx.transaction_id not in results]
    if pending:
        started = perf_counter()
        history: dict[str, list[Transaction]] = {tx.user_id: [] for tx in pending}
        rows = session.scalars(
            select(TransactionRecord).from_statement(
                text("""
                SELECT t.* FROM transactions t
                JOIN unnest(CAST(:users AS text[]), CAST(:starts AS timestamptz[]),
                            CAST(:ends AS timestamptz[]), CAST(:ids AS text[]))
                    AS w(uid, lower_bound, upper_bound, id)
                ON t.user_id = w.uid AND t.timestamp >= w.lower_bound
                   AND t.timestamp < w.upper_bound AND t.transaction_id <> w.id
                ORDER BY t.timestamp
            """)
            ),
            {
                "users": [tx.user_id for tx in pending],
                "starts": [tx.timestamp - timedelta(days=HISTORY_DAYS) for tx in pending],
                "ends": [tx.timestamp for tx in pending],
                "ids": [tx.transaction_id for tx in pending],
            },
        )
        for row in rows:
            history[row.user_id].append(transaction_from_record(row))
        service = ScoringService(SQLHistoryProvider(session), model, policy)
        features = [service.features(tx, history[tx.user_id]) for tx in pending]
        scores = model.predict_rows(features)
        writes = []
        for tx, vector, score in zip(pending, features, scores, strict=True):
            scored = service.finish(tx, vector, score, started)
            results[tx.transaction_id] = scored.prediction
            writes.append(_write_params(tx, scored))
        session.execute(_PG_WRITE, writes)
        for tx in pending:
            _add_alert(session, results[tx.transaction_id])
        session.flush()
    return [results[key] for key in ids]


def upsert_label(session: Session, transaction_id: str, label: ConfirmedLabel) -> None:
    if session.get(TransactionRecord, transaction_id) is None:
        raise LookupError(transaction_id)
    session.merge(
        ConfirmedLabelRecord(
            transaction_id=transaction_id,
            is_fraud=label.is_fraud,
            source=label.source,
            confirmed_at=label.confirmed_at,
        )
    )
    session.add(
        OutboxEventRecord(
            topic="confirmed_labels.v1",
            event_key=transaction_id,
            payload={"transaction_id": transaction_id, **label.model_dump(mode="json")},
        )
    )

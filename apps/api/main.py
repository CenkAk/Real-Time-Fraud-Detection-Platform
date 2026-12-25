import logging
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from time import perf_counter
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.concurrency import run_in_threadpool
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest, multiprocess
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from apps.api.batching import BatchScorer
from fraud_detection.config import get_settings
from fraud_detection.database import (
    ConfirmedLabelRecord,
    FraudAlertRecord,
    PerformanceReportRecord,
    PredictionRecord,
    RetrainingJobRecord,
    TransactionRecord,
    create_session_factory,
    prediction_from_record,
    score_and_persist,
    score_batch,
    transaction_from_record,
    upsert_label,
)
from fraud_detection.decision import DecisionEngine
from fraud_detection.domain import (
    AlertResolution,
    AlertStatus,
    AlertUpdate,
    ConfirmedLabel,
    Decision,
    ManualRetrainingRequest,
    Prediction,
    PromotionRequest,
    Transaction,
)
from fraud_detection.explainability import reason_code_explanation
from fraud_detection.lifecycle import queue_retraining_job
from fraud_detection.model import ConcurrentScorer, SklearnModel, load_model
from fraud_detection.observability import (
    ERRORS,
    HTTP_REQUEST_LATENCY,
    HTTP_REQUESTS,
    INFERENCE_LATENCY,
    REQUEST_ID,
    TRANSACTIONS,
    configure_logging,
)

logger = logging.getLogger(__name__)

settings = get_settings()
engine, SessionFactory = create_session_factory(
    settings.database_url,
    pool_size=settings.api_db_pool_size,
    max_overflow=settings.api_db_max_overflow,
)
model = load_model(settings.model_path, packed_forest=settings.packed_forest_enabled)
if isinstance(model, SklearnModel) and model.batch_supported:
    model = ConcurrentScorer(model)
decision_engine = DecisionEngine(
    review_threshold=(
        model.review_threshold if settings.use_model_thresholds else settings.fraud_review_threshold
    ),
    block_threshold=(
        model.block_threshold if settings.use_model_thresholds else settings.fraud_block_threshold
    ),
)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging(settings.log_level)
    if (
        settings.api_batch_size > 1
        and engine.dialect.name == "postgresql"
        and isinstance(model, ConcurrentScorer)
    ):
        batcher = BatchScorer(
            _score_batch, _score_transaction, settings.api_batch_size, settings.api_batch_window_ms
        )
        app.state.scorer = batcher
        try:
            yield
        finally:
            del app.state.scorer
            await batcher.close()
    else:
        yield


app = FastAPI(
    title="Real-Time Fraud Detection Platform",
    version="0.1.0",
    description="Synchronous risk scoring backed by event-driven processing.",
    lifespan=lifespan,
)


class RequestObserver:
    """Observe responses directly without a per-request streaming task and pipe."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = Headers(scope=scope).get("x-request-id") or str(uuid4())
        token = REQUEST_ID.set(request_id)
        started = perf_counter()
        status = 500
        method = scope["method"]

        async def observe(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["x-request-id"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, observe)
        except Exception as exc:
            ERRORS.labels("api", type(exc).__name__).inc()
            logger.exception("request_error", extra={"method": method, "path": scope["path"]})
            raise
        finally:
            route_path = getattr(scope.get("route"), "path", scope["path"])
            elapsed = perf_counter() - started
            HTTP_REQUESTS.labels(method, route_path, str(status)).inc()
            HTTP_REQUEST_LATENCY.labels(method, route_path).observe(elapsed)
            logger.info(
                "request_completed",
                extra={
                    "method": method,
                    "route": route_path,
                    "status": status,
                    "duration_ms": elapsed * 1000,
                },
            )
            REQUEST_ID.reset(token)


app.add_middleware(RequestObserver)


def database_session() -> Iterator[Session]:
    session = SessionFactory()
    try:
        yield session
    finally:
        session.close()


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def _alert_payload(row: FraudAlertRecord | None) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "alert_id": row.alert_id,
        "transaction_id": row.transaction_id,
        "severity": row.severity,
        "status": row.status,
        "explanation": row.explanation,
        "analyst_note": row.analyst_note,
        "resolution": row.resolution,
        "resolved_at": _as_utc(row.resolved_at),
        "created_at": _as_utc(row.created_at),
    }


def _label_payload(row: ConfirmedLabelRecord | None) -> dict[str, object] | None:
    if row is None:
        return None
    return {
        "is_fraud": row.is_fraud,
        "source": row.source,
        "confirmed_at": _as_utc(row.confirmed_at),
    }


def _transaction_summary(
    transaction: TransactionRecord,
    prediction: PredictionRecord,
    alert: FraudAlertRecord | None,
    label: ConfirmedLabelRecord | None,
) -> dict[str, object]:
    return {
        "transaction_id": transaction.transaction_id,
        "timestamp": _as_utc(transaction.timestamp),
        "user_id": transaction.user_id,
        "merchant_id": transaction.merchant_id,
        "merchant_category": transaction.merchant_category,
        "amount": transaction.amount,
        "currency": transaction.currency,
        "country": transaction.country,
        "risk_score": prediction.risk_score,
        "fraud_probability": prediction.fraud_probability,
        "decision": prediction.decision,
        "model_version": prediction.model_version,
        "processing_time_ms": prediction.processing_time_ms,
        "case_status": alert.status if alert is not None else None,
        "resolution": alert.resolution if alert is not None else None,
        "confirmed_label": (
            AlertResolution.FRAUD.value if label is not None and label.is_fraud else
            AlertResolution.LEGITIMATE.value if label is not None else None
        ),
    }


@app.post("/transactions", response_model=Prediction)
async def create_transaction(transaction: Transaction) -> Prediction:
    batcher: BatchScorer | None = getattr(app.state, "scorer", None)
    logger.info(
        "transaction_received",
        extra={
            "transaction_id": transaction.transaction_id,
            "request_id": str(transaction.request_id),
        },
    )
    with INFERENCE_LATENCY.time():
        if batcher is None:
            prediction = await run_in_threadpool(_score_transaction, transaction)
        else:
            prediction = await batcher.submit(transaction)
    TRANSACTIONS.labels(prediction.decision.value).inc()
    logger.info(
        "prediction_completed",
        extra={
            "transaction_id": prediction.transaction_id,
            "decision": prediction.decision.value,
            "model_version": prediction.model_version,
            "processing_time_ms": prediction.processing_time_ms,
        },
    )
    if prediction.decision != Decision.APPROVE:
        logger.info(
            "alert_created",
            extra={
                "transaction_id": prediction.transaction_id,
                "decision": prediction.decision.value,
            },
        )
    return prediction


def _score_batch(transactions: list[Transaction]) -> list[Prediction]:
    assert isinstance(model, ConcurrentScorer)
    with SessionFactory.begin() as session:
        return score_batch(session, transactions, model.model, decision_engine)


def _score_transaction(transaction: Transaction) -> Prediction:
    with SessionFactory.begin() as session:
        return score_and_persist(session, transaction, model, decision_engine)


@app.get("/transactions")
def list_transactions(
    hours: int = Query(default=24, ge=1, le=24 * 365),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    decision: Decision | None = Query(default=None),
    min_risk: int = Query(default=0, ge=0, le=100),
    max_risk: int = Query(default=100, ge=0, le=100),
    country: str | None = Query(default=None, min_length=2, max_length=2),
    merchant_category: str | None = Query(default=None, min_length=1, max_length=64),
    min_amount: float | None = Query(default=None, ge=0),
    session: Session = Depends(database_session),
) -> dict[str, object]:
    if min_risk > max_risk:
        raise HTTPException(422, "min_risk cannot be greater than max_risk")
    since = datetime.now(UTC) - timedelta(hours=hours)
    filters = [
        TransactionRecord.timestamp >= since,
        PredictionRecord.risk_score >= min_risk,
        PredictionRecord.risk_score <= max_risk,
    ]
    if decision is not None:
        filters.append(PredictionRecord.decision == decision.value)
    if country is not None:
        filters.append(TransactionRecord.country == country.upper())
    if merchant_category is not None:
        filters.append(TransactionRecord.merchant_category == merchant_category)
    if min_amount is not None:
        filters.append(TransactionRecord.amount >= min_amount)

    total = session.scalar(
        select(func.count())
        .select_from(TransactionRecord)
        .join(PredictionRecord)
        .where(*filters)
    ) or 0
    rows = session.execute(
        select(
            TransactionRecord,
            PredictionRecord,
            FraudAlertRecord,
            ConfirmedLabelRecord,
        )
        .join(PredictionRecord)
        .outerjoin(
            FraudAlertRecord,
            FraudAlertRecord.transaction_id == TransactionRecord.transaction_id,
        )
        .outerjoin(
            ConfirmedLabelRecord,
            ConfirmedLabelRecord.transaction_id == TransactionRecord.transaction_id,
        )
        .where(*filters)
        .order_by(TransactionRecord.timestamp.desc())
        .offset(offset)
        .limit(limit)
    ).all()
    return {
        "items": [_transaction_summary(*row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "as_of": datetime.now(UTC),
    }


@app.get("/transactions/{transaction_id}", response_model=Transaction)
def get_transaction(
    transaction_id: str, session: Session = Depends(database_session)
) -> Transaction:
    row = session.get(TransactionRecord, transaction_id)
    if row is None:
        raise HTTPException(404, "transaction not found")
    return transaction_from_record(row)


@app.get("/transactions/{transaction_id}/investigation")
def investigate_transaction(
    transaction_id: str, session: Session = Depends(database_session)
) -> dict[str, object]:
    transaction_row = session.get(TransactionRecord, transaction_id)
    prediction_row = session.get(PredictionRecord, transaction_id)
    if transaction_row is None or prediction_row is None:
        raise HTTPException(404, "transaction or prediction not found")
    alert = session.scalar(
        select(FraudAlertRecord).where(FraudAlertRecord.transaction_id == transaction_id)
    )
    label = session.get(ConfirmedLabelRecord, transaction_id)
    snapshot = prediction_row.feature_snapshot
    if alert is not None and alert.explanation is not None:
        explanation_status = "complete"
        explanation = alert.explanation
    elif snapshot is not None:
        explanation_status = "fallback"
        explanation = {
            "method": "reason_codes",
            "top_risk_factors": [
                factor.model_dump() for factor in reason_code_explanation(snapshot)
            ],
        }
    else:
        explanation_status = "unavailable"
        explanation = {"method": None, "top_risk_factors": []}

    recent_rows = session.execute(
        select(TransactionRecord, PredictionRecord)
        .join(PredictionRecord)
        .where(
            TransactionRecord.user_id == transaction_row.user_id,
            TransactionRecord.transaction_id != transaction_id,
            TransactionRecord.timestamp <= transaction_row.timestamp,
        )
        .order_by(TransactionRecord.timestamp.desc())
        .limit(10)
    ).all()
    recent = [
        {
            "transaction_id": transaction.transaction_id,
            "timestamp": _as_utc(transaction.timestamp),
            "amount": transaction.amount,
            "currency": transaction.currency,
            "country": transaction.country,
            "merchant_id": transaction.merchant_id,
            "risk_score": prediction.risk_score,
            "decision": prediction.decision,
        }
        for transaction, prediction in recent_rows
    ]
    return {
        "transaction": transaction_from_record(transaction_row),
        "prediction": prediction_from_record(prediction_row),
        "feature_snapshot": snapshot,
        "feature_snapshot_status": "available" if snapshot is not None else "unavailable",
        "explanation_status": explanation_status,
        "explanation": explanation,
        "alert": _alert_payload(alert),
        "confirmed_label": _label_payload(label),
        "recent_user_transactions": recent,
    }


@app.get("/predictions/{transaction_id}", response_model=Prediction)
def get_prediction(transaction_id: str, session: Session = Depends(database_session)) -> Prediction:
    row = session.get(PredictionRecord, transaction_id)
    if row is None:
        raise HTTPException(404, "prediction not found")
    return prediction_from_record(row)


@app.get("/predictions/{transaction_id}/explanation")
def get_explanation(
    transaction_id: str, session: Session = Depends(database_session)
) -> dict[str, object]:
    alert = session.scalar(
        select(FraudAlertRecord).where(FraudAlertRecord.transaction_id == transaction_id)
    )
    if alert is None:
        raise HTTPException(404, "alert not found for transaction")
    if alert.explanation is None:
        return {"status": "pending", "transaction_id": transaction_id}
    return {"status": "complete", "transaction_id": transaction_id, **alert.explanation}


@app.get("/alerts")
def get_alerts(
    limit: int = Query(default=100, ge=1, le=1000),
    session: Session = Depends(database_session),
) -> list[dict[str, object]]:
    rows = session.scalars(
        select(FraudAlertRecord).order_by(FraudAlertRecord.created_at.desc()).limit(limit)
    )
    payloads: list[dict[str, object]] = []
    for row in rows:
        payload = _alert_payload(row)
        if payload is not None:
            payloads.append(payload)
    return payloads


@app.patch("/alerts/{alert_id}")
def update_alert(
    alert_id: int,
    update: AlertUpdate,
    session: Session = Depends(database_session),
) -> dict[str, object]:
    alert = session.get(FraudAlertRecord, alert_id)
    if alert is None:
        raise HTTPException(404, "alert not found")
    if alert.status == AlertStatus.RESOLVED.value:
        if (
            update.status == AlertStatus.RESOLVED
            and update.resolution is not None
            and update.resolution.value == alert.resolution
        ):
            if update.analyst_note is not None:
                alert.analyst_note = update.analyst_note
                session.commit()
            payload = _alert_payload(alert)
            assert payload is not None
            return payload
        raise HTTPException(409, "resolved alert cannot be transitioned or relabeled")
    if alert.status == AlertStatus.IN_REVIEW.value and update.status == AlertStatus.OPEN:
        raise HTTPException(409, "an in-review alert cannot return to OPEN")

    alert.status = update.status.value
    if update.analyst_note is not None:
        alert.analyst_note = update.analyst_note
    if update.status == AlertStatus.RESOLVED:
        assert update.resolution is not None
        confirmed_at = datetime.now(UTC)
        alert.resolution = update.resolution.value
        alert.resolved_at = confirmed_at
        upsert_label(
            session,
            alert.transaction_id,
            ConfirmedLabel(
                is_fraud=update.resolution == AlertResolution.FRAUD,
                source="analyst",
                confirmed_at=confirmed_at,
            ),
        )
    session.commit()
    payload = _alert_payload(alert)
    assert payload is not None
    return payload


@app.post("/transactions/{transaction_id}/label", status_code=204)
def label_transaction(
    transaction_id: str,
    label: ConfirmedLabel,
    session: Session = Depends(database_session),
) -> Response:
    try:
        upsert_label(session, transaction_id, label)
        session.commit()
    except LookupError:
        session.rollback()
        raise HTTPException(404, "transaction not found") from None
    return Response(status_code=204)


@app.get("/analytics/overview")
def analytics_overview(session: Session = Depends(database_session)) -> dict[str, object]:
    since = datetime.now(UTC) - timedelta(days=1)
    total = (
        session.scalar(
            select(func.count())
            .select_from(TransactionRecord)
            .where(TransactionRecord.timestamp >= since)
        )
        or 0
    )
    grouped = session.execute(
        select(PredictionRecord.decision, func.count())
        .join(TransactionRecord)
        .where(TransactionRecord.timestamp >= since)
        .group_by(PredictionRecord.decision)
    ).all()
    confirmed_fraud = session.scalar(
        select(func.count())
        .select_from(ConfirmedLabelRecord)
        .join(TransactionRecord)
        .where(ConfirmedLabelRecord.is_fraud.is_(True), TransactionRecord.timestamp >= since)
    ) or 0
    confirmed_blocked_amount = session.scalar(
        select(func.coalesce(func.sum(TransactionRecord.amount), 0.0))
        .select_from(ConfirmedLabelRecord)
        .join(TransactionRecord)
        .join(PredictionRecord)
        .where(
            ConfirmedLabelRecord.is_fraud.is_(True),
            PredictionRecord.decision == Decision.BLOCK.value,
            TransactionRecord.timestamp >= since,
        )
    ) or 0.0
    return {
        "transactions_24h": total,
        "decisions": {name: count for name, count in grouped},
        "confirmed_fraud_24h": confirmed_fraud,
        "confirmed_fraud_blocked_amount_24h": float(confirmed_blocked_amount),
        "as_of": datetime.now(UTC),
    }


@app.get("/analytics/fraud-trends")
def fraud_trends(
    dimension: str = Query(default="hour", pattern="^(hour|country|merchant_category)$"),
    hours: int = Query(default=24, ge=1, le=24 * 365),
    session: Session = Depends(database_session),
) -> list[dict[str, object]]:
    since = datetime.now(UTC) - timedelta(hours=hours)
    rows = session.execute(
        select(TransactionRecord, PredictionRecord)
        .join(PredictionRecord)
        .where(TransactionRecord.timestamp >= since)
    ).all()
    buckets: dict[str, dict[str, float]] = {}
    for transaction, prediction in rows:
        timestamp = _as_utc(transaction.timestamp) or transaction.timestamp
        key = (
            timestamp.strftime("%Y-%m-%d %H:00")
            if dimension == "hour"
            else str(getattr(transaction, dimension))
        )
        bucket = buckets.setdefault(
            key, {"transactions": 0.0, "review": 0.0, "blocked": 0.0, "amount": 0.0}
        )
        bucket["transactions"] += 1
        bucket["amount"] += transaction.amount
        bucket["review"] += float(prediction.decision == Decision.MANUAL_REVIEW.value)
        bucket["blocked"] += float(prediction.decision == Decision.BLOCK.value)
    return [{"key": key, **values} for key, values in sorted(buckets.items())]


@app.get("/analytics/drift-reports")
def drift_reports(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: Session = Depends(database_session),
) -> dict[str, object]:
    from fraud_detection.database import DriftReportRecord

    total = session.scalar(select(func.count()).select_from(DriftReportRecord)) or 0
    rows = session.scalars(
        select(DriftReportRecord)
        .order_by(DriftReportRecord.window_end.desc())
        .offset(offset)
        .limit(limit)
    )
    return {
        "items": [
            {
                "report_id": row.report_id,
                "model_version": row.model_version,
                "window_start": _as_utc(row.window_start),
                "window_end": _as_utc(row.window_end),
                "metrics": row.metrics,
                "drift_detected": row.drift_detected,
                "segment": row.segment,
                "created_at": _as_utc(row.created_at),
            }
            for row in rows
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@app.get("/analytics/performance-reports")
def performance_reports(
    limit: int = Query(default=50, ge=1, le=500),
    session: Session = Depends(database_session),
) -> list[dict[str, object]]:
    rows = session.scalars(
        select(PerformanceReportRecord)
        .order_by(PerformanceReportRecord.window_end.desc())
        .limit(limit)
    )
    return [
        {
            "report_id": row.report_id,
            "model_version": row.model_version,
            "window_start": _as_utc(row.window_start),
            "window_end": _as_utc(row.window_end),
            "label_count": row.label_count,
            "metrics": row.metrics,
            "degradation_detected": row.degradation_detected,
        }
        for row in rows
    ]


def _job_payload(row: RetrainingJobRecord) -> dict[str, object]:
    return {
        "job_id": row.job_id,
        "trigger_type": row.trigger_type,
        "status": row.status,
        "trigger_metadata": row.trigger_metadata,
        "champion_version": row.champion_version,
        "challenger_version": row.challenger_version,
        "promotion_recommended": row.promotion_recommended,
        "requested_by": row.requested_by,
        "created_at": _as_utc(row.created_at),
        "started_at": _as_utc(row.started_at),
        "completed_at": _as_utc(row.completed_at),
        "error": row.error,
    }


@app.get("/admin/retraining-jobs")
def retraining_jobs(session: Session = Depends(database_session)) -> list[dict[str, object]]:
    rows = session.scalars(
        select(RetrainingJobRecord).order_by(RetrainingJobRecord.created_at.desc()).limit(100)
    )
    return [_job_payload(row) for row in rows]


@app.post("/admin/retraining-jobs", status_code=202)
def request_retraining(
    request: ManualRetrainingRequest,
    session: Session = Depends(database_session),
) -> dict[str, object]:
    job = queue_retraining_job(
        session,
        trigger_type="MANUAL",
        champion_version=model.version,
        metadata={"reason": request.reason},
        requested_by=request.requested_by,
    )
    session.commit()
    return _job_payload(job)


@app.post("/admin/retraining-jobs/{job_id}/promote")
def promote_retraining_job(
    job_id: str,
    request: PromotionRequest,
    session: Session = Depends(database_session),
) -> dict[str, object]:
    from pipelines.retraining.promotion import promote_completed_job

    job = session.get(RetrainingJobRecord, job_id)
    if job is None:
        raise HTTPException(404, "retraining job not found")
    try:
        promotion = promote_completed_job(
            session,
            job,
            tracking_uri=settings.mlflow_tracking_uri,
            requested_by=request.requested_by,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {
        "promotion_id": promotion.promotion_id,
        "previous_champion": promotion.previous_champion,
        "promoted_version": promotion.promoted_version,
        "promoted_by": promotion.promoted_by,
        "promoted_at": _as_utc(promotion.promoted_at),
    }


@app.get("/analytics/risk-distribution")
def risk_distribution(session: Session = Depends(database_session)) -> list[dict[str, int]]:
    rows = session.execute(
        select(PredictionRecord.risk_score, func.count())
        .group_by(PredictionRecord.risk_score)
        .order_by(PredictionRecord.risk_score)
    ).all()
    return [{"risk_score": score, "count": count} for score, count in rows]


@app.get("/analytics/model-performance")
def model_performance(session: Session = Depends(database_session)) -> dict[str, object]:
    rows = session.execute(
        select(
            ConfirmedLabelRecord.is_fraud,
            PredictionRecord.fraud_probability,
            PredictionRecord.decision,
        ).join(
            PredictionRecord, PredictionRecord.transaction_id == ConfirmedLabelRecord.transaction_id
        )
    ).all()
    if not rows:
        return {"status": "awaiting_labels", "labeled_transactions": 0}
    labels = [int(row.is_fraud) for row in rows]
    predicted = [int(row.decision == "BLOCK") for row in rows]
    true_positive = sum(
        actual == 1 and guess == 1 for actual, guess in zip(labels, predicted, strict=True)
    )
    false_positive = sum(
        actual == 0 and guess == 1 for actual, guess in zip(labels, predicted, strict=True)
    )
    false_negative = sum(
        actual == 1 and guess == 0 for actual, guess in zip(labels, predicted, strict=True)
    )
    precision = true_positive / max(true_positive + false_positive, 1)
    recall = true_positive / max(true_positive + false_negative, 1)
    probabilities = [float(row.fraud_probability) for row in rows]
    pr_auc = average_precision_score(labels, probabilities)
    roc_auc = roc_auc_score(labels, probabilities) if len(set(labels)) > 1 else None
    return {
        "status": "available",
        "labeled_transactions": len(rows),
        "precision": precision,
        "recall": recall,
        "f1": 2 * precision * recall / max(precision + recall, 1e-12),
        "pr_auc": float(pr_auc),
        "roc_auc": float(roc_auc) if roc_auc is not None else None,
        "brier_score": float(brier_score_loss(labels, probabilities)),
        "minimum_retraining_labels": 200,
    }


@app.get("/model/info")
def model_info() -> dict[str, object]:
    return {
        "model_version": model.version,
        "review_threshold": decision_engine.review_threshold,
        "block_threshold": decision_engine.block_threshold,
        "bootstrap_model": model.version == "bootstrap-heuristic",
    }


@app.get("/health/live")
def liveness() -> dict[str, str]:
    return {"status": "alive"}


@app.get("/health/ready")
def readiness(session: Session = Depends(database_session)) -> dict[str, str]:
    session.execute(text("SELECT 1"))
    return {"status": "ready"}


@app.get("/health")
def health(session: Session = Depends(database_session)) -> dict[str, object]:
    session.execute(text("SELECT 1"))
    return {"status": "healthy", "model_version": model.version}


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

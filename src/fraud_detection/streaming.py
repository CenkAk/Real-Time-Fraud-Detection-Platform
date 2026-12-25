from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from fraud_detection.database import OutboxEventRecord

logger = logging.getLogger(__name__)


def build_producer(bootstrap_servers: str) -> Any:
    from confluent_kafka import Producer

    return Producer(
        {
            "bootstrap.servers": bootstrap_servers,
            "enable.idempotence": True,
            "acks": "all",
            "retries": 10,
            "client.id": "fraud-platform",
        }
    )


def publish_json(
    producer: Any,
    topic: str,
    key: str,
    payload: dict[str, object],
    *,
    on_delivery: Callable[[Any, Any], None] | None = None,
) -> None:
    producer.produce(
        topic=topic,
        **({"on_delivery": on_delivery} if on_delivery is not None else {}),
        key=key.encode(),
        value=json.dumps(payload, separators=(",", ":"), default=str).encode(),
    )
    producer.poll(0)


def publish_confirmed(producer: Any, topic: str, key: str, payload: dict[str, object]) -> None:
    """Require an explicit delivery report before advancing a dead-letter offset."""
    reports: list[Any] = []
    publish_json(producer, topic, key, payload, on_delivery=lambda err, _: reports.append(err))
    producer.flush(10)
    if reports != [None]:
        raise RuntimeError(f"Delivery not confirmed for {topic}: {reports}")


def publish_outbox_batch(
    factory: sessionmaker[Session], producer: Any, batch_size: int = 100
) -> int:
    session = factory()
    try:
        rows = list(
            session.scalars(
                select(OutboxEventRecord)
                .where(OutboxEventRecord.published_at.is_(None))
                .order_by(OutboxEventRecord.created_at, OutboxEventRecord.event_id)
                .limit(batch_size)
                .with_for_update(skip_locked=True)
            )
        )
        # Capture only the ID in callbacks. A late callback must never modify
        # an ORM object after its owning transaction has completed.
        reports: dict[int, str | None] = {}

        def delivered(event_id: int, error: Any, message: Any) -> None:
            reports[event_id] = None if error is None else str(error)

        for row in rows:
            row.attempts += 1
            try:
                publish_json(
                    producer,
                    row.topic,
                    row.event_key,
                    row.payload,
                    on_delivery=partial(delivered, row.event_id),
                )
            except Exception as exc:
                reports[row.event_id] = str(exc)
        if rows:
            try:
                producer.flush(10)
            except Exception as exc:
                # Keep confirmed deliveries, retry every unconfirmed row.
                logger.exception("outbox_flush_failed")
                for row in rows:
                    reports.setdefault(row.event_id, str(exc))
        for row in rows:
            error = reports.get(row.event_id, "Delivery not confirmed before timeout")
            if error is None:
                row.published_at = datetime.now(UTC)
                row.last_error = None
            else:
                row.last_error = error[:2000]
                logger.error("outbox_publish_failed", extra={"event_id": row.event_id})
        session.commit()
        return sum(row.published_at is not None for row in rows)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

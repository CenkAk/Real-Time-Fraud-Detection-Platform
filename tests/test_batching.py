import asyncio
from datetime import UTC, datetime
from threading import Event

import pytest

from apps.api.batching import BatchScorer
from fraud_detection.domain import Decision, Prediction, Transaction


def transaction(key: str, user: str) -> Transaction:
    return Transaction.model_validate(
        dict(
            transaction_id=key,
            user_id=user,
            merchant_id="shop",
            timestamp=datetime.now(UTC),
            amount=12,
            merchant_category="food",
            country="US",
            device_id="phone",
            ip_address="192.0.2.1",
        )
    )


def predict(tx: Transaction) -> Prediction:
    return Prediction(
        transaction_id=tx.transaction_id,
        fraud_probability=0.01,
        risk_score=1,
        decision=Decision.APPROVE,
        model_version="test",
        processing_time_ms=1,
    )


def test_batch_score_splits_repeated_users_and_keys() -> None:
    groups: list[list[str]] = []

    def score(items: list[Transaction]) -> list[Prediction]:
        groups.append([item.transaction_id for item in items])
        return [predict(item) for item in items]

    async def run() -> None:
        scorer = BatchScorer(score, predict, 8)
        items = [
            transaction("a", "1"),
            transaction("b", "2"),
            transaction("c", "1"),
            transaction("c", "3"),
            transaction("d", "4"),
        ]
        results = await asyncio.gather(*(scorer.submit(item) for item in items))
        await scorer.close()
        assert [r.transaction_id for r in results] == [item.transaction_id for item in items]
        assert groups == [["a", "b"], ["c"], ["c", "d"]]

    asyncio.run(run())


def test_group_failure_isolates_bad_request() -> None:
    def score(items: list[Transaction]) -> list[Prediction]:
        raise RuntimeError("rollback")

    def single(tx: Transaction) -> Prediction:
        if tx.transaction_id == "bad":
            raise ValueError("bad")
        return predict(tx)

    async def run() -> None:
        scorer = BatchScorer(score, single, 8)
        results = await asyncio.gather(
            scorer.submit(transaction("bad", "1")),
            scorer.submit(transaction("ok", "2")),
            return_exceptions=True,
        )
        await scorer.close()
        assert isinstance(results[0], ValueError)
        assert isinstance(results[1], Prediction) and results[1].transaction_id == "ok"

    asyncio.run(run())


def test_cancelled_request_cannot_cancel_peers_or_early_ack() -> None:
    started, release = Event(), Event()

    def score(items: list[Transaction]) -> list[Prediction]:
        started.set()
        assert release.wait(5)
        return [predict(item) for item in items]

    async def run() -> None:
        scorer = BatchScorer(score, predict, 8)
        first = asyncio.create_task(scorer.submit(transaction("a", "1")))
        second = asyncio.create_task(scorer.submit(transaction("b", "2")))
        assert await asyncio.to_thread(started.wait, 5)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not second.done()
        release.set()
        assert (await second).transaction_id == "b"
        await scorer.close()

    asyncio.run(run())


def test_request_observer_propagates_and_resets_ids() -> None:
    from fastapi.testclient import TestClient

    from apps.api.main import app
    from fraud_detection.observability import REQUEST_ID

    with TestClient(app) as client:
        invalid = client.post("/transactions", json={}, headers={"x-request-id": "trace-one"})
        assert invalid.status_code == 422
        assert invalid.headers["x-request-id"] == "trace-one"
        missing = client.get("/not-a-route")
        assert missing.status_code == 404
        assert missing.headers["x-request-id"] != "trace-one"
        assert REQUEST_ID.get() is None


def test_batch_window_uses_oldest_arrival(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    started, release = Event(), Event()

    async def observe_sleep(delay: float) -> None:
        waits.append(delay)

    def score(items: list[Transaction]) -> list[Prediction]:
        started.set()
        assert release.wait(5)
        return [predict(item) for item in items]

    async def run() -> None:
        monkeypatch.setattr(asyncio, "sleep", observe_sleep)
        loop = asyncio.get_running_loop()
        start = loop.time()
        monkeypatch.setattr(loop, "time", lambda: start)
        scorer = BatchScorer(score, predict, 8, window_ms=12)
        first = asyncio.create_task(scorer.submit(transaction("a", "1")))
        assert await asyncio.to_thread(started.wait, 5)
        second = asyncio.create_task(scorer.submit(transaction("b", "2")))
        # Let the second request queue, then advance past its collection deadline.
        ready = asyncio.Event()
        loop.call_soon(ready.set)
        await ready.wait()
        assert scorer.queue.qsize() == 1
        monkeypatch.setattr(loop, "time", lambda: start + 1)
        release.set()
        await asyncio.gather(first, second)
        await scorer.close()
        assert len(waits) == 1 and 0 < waits[0] <= 0.0121

    asyncio.run(run())

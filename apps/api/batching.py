"""Bounded, per-event-loop dispatch for PostgreSQL transaction scoring."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from fastapi.concurrency import run_in_threadpool
from prometheus_client import Histogram

from fraud_detection.domain import Prediction, Transaction

logger = logging.getLogger(__name__)
BATCH_SIZE = Histogram(
    "fraud_api_batch_size", "Transactions per API write", buckets=(1, 2, 4, 8, 16, 32, 64)
)


@dataclass
class _Item:
    transaction: Transaction
    result: asyncio.Future[Prediction]
    enqueued: float


class BatchScorer:
    def __init__(
        self,
        score: Callable[[list[Transaction]], list[Prediction]],
        single: Callable[[Transaction], Prediction],
        size: int,
        window_ms: int = 0,
    ) -> None:
        self.score = score
        self.single = single
        self.size = size
        self.window = window_ms / 1000
        self.queue: asyncio.Queue[_Item] = asyncio.Queue(maxsize=4 * size)
        self.task = asyncio.create_task(self._run())

    async def submit(self, transaction: Transaction) -> Prediction:
        loop = asyncio.get_running_loop()
        item = _Item(transaction, loop.create_future(), loop.time())
        await self.queue.put(item)
        return await item.result

    async def close(self) -> None:
        await self.queue.join()
        self.task.cancel()
        with suppress(asyncio.CancelledError):
            await self.task

    async def _run(self) -> None:
        carry = None
        while True:
            first = carry or await self.queue.get()
            carry = None
            batch = [first]
            users = {first.transaction.user_id}
            keys = {first.transaction.transaction_id}
            if self.window:
                # Never add a full window to requests already waiting behind a commit.
                remaining = first.enqueued + self.window - asyncio.get_running_loop().time()
                if remaining > 0 and self.queue.qsize() + 1 < self.size:
                    await asyncio.sleep(remaining)
            elif self.queue.empty():
                await asyncio.sleep(0.003)
            while len(batch) < self.size and not self.queue.empty():
                item = self.queue.get_nowait()
                tx = item.transaction
                # Never take a second history snapshot for a user until the
                # preceding transaction has committed or failed.
                if tx.user_id in users or tx.transaction_id in keys:
                    carry = item
                    break
                users.add(tx.user_id)
                keys.add(tx.transaction_id)
                batch.append(item)
            try:
                BATCH_SIZE.observe(len(batch))
                predictions = await run_in_threadpool(self.score, [i.transaction for i in batch])
                if len(predictions) != len(batch):
                    raise ValueError("Incomplete scoring batch")
                for entry, value in zip(batch, predictions, strict=True):
                    if not entry.result.done():
                        entry.result.set_result(value)
            except Exception:
                # The group's transaction is closed. Re-enter the ordinary
                # idempotent path to isolate a failed request from its peers.
                logger.exception("api_batch_retry")
                for entry in batch:
                    try:
                        result = await run_in_threadpool(self.single, entry.transaction)
                    except Exception as exc:
                        if not entry.result.done():
                            entry.result.set_exception(exc)
                    else:
                        if not entry.result.done():
                            entry.result.set_result(result)
            finally:
                for _ in batch:
                    self.queue.task_done()

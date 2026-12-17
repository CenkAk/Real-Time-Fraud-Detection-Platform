"""Offline cost minimization for ordered approval, review and block decisions."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import yaml
from numpy.typing import NDArray

from pipelines.training.train import CostConfig

Floats = NDArray[np.float64]
Flags = NDArray[np.bool_]


def load_costs(path: Path) -> CostConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf8"))["costs"]
    if raw["version"] != 1 or raw["missed_fraud_uses_amount"] is not True:
        raise ValueError("Expected version 1 amount-based costs")
    costs = CostConfig(
        false_positive_cost=raw["false_positive"],
        review_cost=raw["manual_review"],
        review_catch_rate=raw["review_catch_rate"],
        max_review_rate=raw["maximum_review_rate"],
    )
    if not (
        0 <= costs.review_catch_rate <= 1
        and 0 <= costs.max_review_rate <= 1
        and 0 <= costs.review_cost < np.inf
        and 0 <= costs.false_positive_cost < np.inf
    ):
        raise ValueError("Invalid costs or rates")
    return costs


@dataclass(frozen=True)
class Policy:
    review: float
    block: float

    def __post_init__(self) -> None:
        if not 0 <= self.review < self.block <= 1:
            raise ValueError("Expected 0 <= review < block <= 1")


class InfeasiblePolicy(ValueError):
    """No ordered cutoffs can meet both capacity and minimum block recall."""


def optimize(
    fraud: Flags,
    amounts: Floats,
    scores: Floats,
    costs: CostConfig,
    min_blocked: int,
    forced_reviews: Flags,
) -> Policy:
    """Minimize score-only cost, accounting for rule escalations in the review budget."""
    if not (
        fraud.shape == amounts.shape == scores.shape == forced_reviews.shape
        and scores.ndim == 1
        and scores.size
        and np.isfinite(amounts).all()
        and (amounts > 0).all()
        and ((scores >= 0) & (scores <= 1)).all()
    ):
        raise ValueError("Invalid policy inputs")
    order = np.argsort(scores, kind="stable")
    sorted_scores = scores[order]
    cuts = np.unique(np.r_[0.0, sorted_scores, 1.0])
    n = np.searchsorted(sorted_scores, cuts)
    loss = np.r_[0.0, np.cumsum((amounts * fraud)[order])][n]
    positives = np.r_[0, np.cumsum(fraud[order])][n]
    negative = n - positives
    escalations = np.r_[0, np.cumsum(forced_reviews[order])][n]
    # For review cut i and block cut j, cost equals left[i] + right[j].
    # Increasing i never increases n[j] - n[i] + escalations[i].
    left = costs.review_catch_rate * loss - costs.review_cost * n
    right = (
        (1 - costs.review_catch_rate) * loss
        + costs.review_cost * n
        + ((~fraud).sum() - negative) * costs.false_positive_cost
    )
    budget = costs.max_review_rate * len(scores)
    available = n - escalations
    remaining = int(fraud.sum()) - min_blocked
    queue: deque[int] = deque()
    best_cost = float("inf")
    best = None
    for j in range(1, len(cuts)):
        if positives[j] > remaining:
            break
        i = j - 1
        while queue and left[queue[-1]] >= left[i]:
            queue.pop()
        queue.append(i)
        while queue and n[j] - available[queue[0]] > budget:
            queue.popleft()
        if queue:
            i = queue[0]
            cost = float(left[i] + right[j])
            if cost < best_cost:
                best_cost = cost
                best = Policy(float(cuts[i]), float(cuts[j]))
        # A gap between scores permits ordered thresholds with zero model reviews.
        # Never split a tied score group, including scores exactly zero or one.
        if escalations[j] <= budget and left[j] + right[j] < best_cost:
            lower = float(np.nextafter(cuts[j], 0.0))
            if n[j] == 0 or sorted_scores[n[j] - 1] < lower:
                best_cost = float(left[j] + right[j])
                best = Policy(lower, float(cuts[j]))
    if best is None:
        raise InfeasiblePolicy("No ordered thresholds satisfy capacity and recall")
    return best


def impact(
    fraud: Flags,
    amounts: Floats,
    scores: Floats,
    policy: Policy,
    costs: CostConfig,
    forced_reviews: Flags | None = None,
) -> dict[str, float]:
    block = scores >= policy.block
    review = (scores >= policy.review) & ~block
    if forced_reviews is not None:
        review |= forced_reviews & ~block
    approved = ~(block | review)
    caught = costs.review_catch_rate
    total_fraud = float(amounts[fraud].sum())
    if not fraud.any() or fraud.all() or total_fraud <= 0:
        raise ValueError("Expected both classes and positive fraud amount")
    missed = float(amounts[fraud & approved].sum())
    residual = float(amounts[fraud & review].sum()) * (1 - caught)
    friction = float((block & ~fraud).sum()) * costs.false_positive_cost
    investigation = float(review.sum()) * costs.review_cost
    total = missed + residual + friction + investigation
    return dict(
        review_threshold=policy.review,
        block_threshold=policy.block,
        blocked_fraud=int((block & fraud).sum()),
        reviewed_fraud=int((review & fraud).sum()),
        block_recall=float(block[fraud].mean()),
        expected_recall=float(block[fraud].mean() + caught * review[fraud].mean()),
        block_amount_recall=float(amounts[fraud & block].sum() / total_fraud),
        expected_amount_recall=1 - (missed + residual) / total_fraud,
        false_positive_rate=float(block[~fraud].mean()),
        review_rate=float(review.mean()),
        block_rate=float(block.mean()),
        missed_loss=missed,
        review_residual=residual,
        false_block_cost=friction,
        investigation_cost=investigation,
        expected_cost=total,
        cost_per_1000=1000 * total / len(scores),
    )

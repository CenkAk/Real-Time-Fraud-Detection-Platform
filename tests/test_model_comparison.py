import numpy as np
import pandas as pd
import pytest

from pipelines.training.compare import TRIALS, evaluate, partitions, reliability
from pipelines.training.contract import EXTENDED_COLUMNS
from pipelines.training.train import CostConfig, expected_cost


def test_calibration_bins_include_endpoints_and_weight_by_count():
    y = np.array([0, 0, 1, 1])
    p = np.array([0.0, 0.04, 0.1, 1.0])
    ece, points = reliability(y, p)
    assert [v["bin"] for v in points] == [0, 1, 9]
    assert [v["count"] for v in points] == [2, 1, 1]
    assert ece == pytest.approx((0.04 + 0.9) / 4)


def test_calibration_evaluation_respects_review_cap_and_tied_scores():
    y = np.array([0, 1, 1, 0, 1, 0, 1, 0, 0, 0])
    p = np.array([0.0, 0.1, 0.15, 0.15, 0.9, 0.2, 1.0, 0.4, 0.35, 0.05])
    frame = pd.DataFrame({"is_fraud": y, "amount": np.arange(1, 11) * 25.0})
    costs = CostConfig(max_review_rate=0.2)
    result = evaluate(frame, p, costs)
    review, block = result["review_threshold"], result["block_threshold"]
    assert result["review_rate"] <= costs.max_review_rate
    assert result["expected_cost"] == pytest.approx(
        expected_cost(y, frame.amount.to_numpy(), p, review, block, costs)
    )
    assert result["brier"] == pytest.approx(np.mean((p - y) ** 2))
    p[0] = np.nan
    with pytest.raises(ValueError, match="probabilities"):
        evaluate(frame, p, costs)


def test_validation_does_not_consult_final_test_inputs_or_labels():
    frame = pd.DataFrame(np.ones((100, len(EXTENDED_COLUMNS))), columns=EXTENDED_COLUMNS)
    frame["timestamp"] = pd.date_range("2026-01-01", periods=100, freq="min")
    frame["is_fraud"] = np.arange(100) % 2
    frame.loc[85:, ["is_fraud", *EXTENDED_COLUMNS]] = np.nan
    parts = partitions(frame)
    assert [len(part) for part in parts.values()] == [50, 15, 10, 10]
    frame.loc[65:74, "is_fraud"] = 1
    with pytest.raises(ValueError, match="calibration"):
        partitions(frame)


def test_profile_trial_budgets():
    assert TRIALS == {"smoke": 1, "demo": 10, "full": 20}

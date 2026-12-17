from itertools import combinations
from pathlib import Path

import numpy as np
import pytest

from pipelines.training.business import scenarios
from pipelines.training.policy import InfeasiblePolicy, Policy, impact, load_costs, optimize
from pipelines.training.train import CostConfig, expected_cost


def test_optimizer_matches_exhaustive_policies_with_ties_and_escalations():
    rng = np.random.default_rng(42)
    for _ in range(100):
        fraud = rng.random(10) < 0.4
        fraud[:2] = [True, False]
        amounts = rng.uniform(1, 500, 10)
        p = rng.integers(0, 7, 10) / 6
        forced = rng.random(10) < 0.3
        floor = int(rng.integers(0, fraud.sum() + 1))
        costs = CostConfig(max_review_rate=float(rng.choice([0, 0.1, 0.3, 1])))
        boundaries = np.unique(np.r_[0.0, p, 1.0])
        cuts = np.sort(np.r_[boundaries, (boundaries[1:] + boundaries[:-1]) / 2])
        valid = []
        for review, block in combinations(cuts, 2):
            if ((p >= block) & fraud).sum() < floor:
                continue
            if (((p >= review) | forced) & (p < block)).mean() > costs.max_review_rate:
                continue
            valid.append(expected_cost(fraud.astype(int), amounts, p, review, block, costs))
        if not valid:
            with pytest.raises(InfeasiblePolicy):
                optimize(fraud, amounts, p, costs, floor, forced)
            continue
        best = optimize(fraud, amounts, p, costs, floor, forced)
        report = impact(fraud, amounts, p, best, costs)
        assert report["expected_cost"] == pytest.approx(min(valid))
        assert report["blocked_fraud"] >= floor
        assert (
            impact(fraud, amounts, p, best, costs, forced)["review_rate"] <= costs.max_review_rate
        )


def test_manual_review_and_amount_capture_are_separate_from_block_recall():
    fraud = np.array([True, True, True, False, False])
    amounts = np.array([100.0, 200.0, 300.0, 1.0, 1.0])
    scores = np.array([0.1, 0.3, 0.8, 0.9, 0.2])
    args = (fraud, amounts, scores, Policy(0.3, 0.8), CostConfig())
    result = impact(*args)
    assert result["expected_cost"] == pytest.approx(100 + 40 + 25 + 5)
    assert result["block_recall"] == pytest.approx(1 / 3)
    assert result["expected_recall"] == pytest.approx(1.8 / 3)
    assert result["block_amount_recall"] == 0.5
    assert result["expected_amount_recall"] == pytest.approx(460 / 600)
    assert result["cost_per_1000"] == pytest.approx(34000)
    replay = impact(*args, np.ones(5, dtype=bool))
    assert replay["review_rate"] == 0.6
    assert replay["block_rate"] == 0.4
    assert replay["expected_cost"] == pytest.approx(60 + 25 + 15)


def test_unreachable_recall_is_explicit():
    with pytest.raises(InfeasiblePolicy):
        optimize(
            np.array([True, False]), np.ones(2), np.zeros(2), CostConfig(), 1, np.zeros(2, bool)
        )


def test_cost_scenarios_and_config(tmp_path: Path):
    config = Path("configs/base.yaml")
    assert load_costs(config) == CostConfig()
    assert len(set(scenarios())) == 81
    assert CostConfig() in scenarios()
    invalid = tmp_path / "bad.yaml"
    invalid.write_text(
        config.read_text().replace("maximum_review_rate: 0.05", "maximum_review_rate: 1.1")
    )
    with pytest.raises(ValueError, match="Invalid"):
        load_costs(invalid)

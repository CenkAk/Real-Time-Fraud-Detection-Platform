import numpy as np
import pandas as pd
import pytest

from pipelines.training.finalize import daily_outcomes, gates, paired_intervals
from pipelines.training.policy import Policy, impact
from pipelines.training.train import CostConfig


def test_paired_intervals_resample_whole_days_and_keep_denominators():
    dates = pd.Series(pd.to_datetime(["2026-01-01", "2026-01-01", "2026-01-02"], utc=True))
    result = paired_intervals(
        dates, np.ones(3, dtype=bool), np.array([-15.0, 5.0, -10.0]), np.array([1.0, 0.0, 1.0])
    )
    assert result["days"] == 2
    assert result["cost_delta_95"] == [-20.0, -20.0]
    assert result["recall_delta_95"] == [0.5, 1.0]
    assert result["valid_recall_draws"] == 10000


def test_bootstrap_cost_components_match_policy():
    fraud = np.array([True, True, True, False, False])
    amounts = np.array([10.0, 20.0, 30.0, 15.0, 50.0])
    p = np.array([0.0, 0.2, 0.4, 0.6, 0.2])
    policy = Policy(0.2, 0.4)
    costs = CostConfig()
    loss, blocked = daily_outcomes(fraud, amounts, p, policy, costs)
    assert loss.tolist() == pytest.approx([10.0, 9.0, 0.0, 25.0, 5.0])
    assert blocked.sum() == 1
    assert loss.sum() == pytest.approx(impact(fraud, amounts, p, policy, costs)["expected_cost"])


@pytest.mark.parametrize(
    "field,value",
    [
        ("block_recall", 0.4999),
        ("pr_auc", 0.38),
        ("expected_cost", 100.0),
        ("review_rate", 0.051),
        ("rules_review_rate", 0.051),
    ],
)
def test_rejects_failed_gates(field, value):
    ref = {"block_recall": 0.5, "pr_auc": 0.4, "expected_cost": 100.0}
    candidate = dict(ref, expected_cost=99.0, review_rate=0.04, rules_review_rate=0.05)
    assert all(gates(ref, candidate, 0.05).values())
    candidate[field] = value
    assert not all(gates(ref, candidate, 0.05).values())


def test_registry_normalizes_numeric_alias_versions():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from pipelines.training.finalize import registry_aliases

    client = Mock()
    client.search_registered_models.return_value = [
        SimpleNamespace(name="fraud-detector", aliases={"challenger": 1, "champion": "2"})
    ]
    assert registry_aliases(client) == {"challenger": "1", "champion": "2"}

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from fraud_detection.domain import Transaction
from fraud_detection.features import InMemoryHistory, calculate_features
from pipelines.training.contract import EXTENDED_COLUMNS, FEATURE_COLUMNS
from pipelines.training.data import materialize_features
from pipelines.training.train import chronological_slices


def test_offline_matches_online_history_at_window_edges_and_timestamp_ties():
    now = datetime(2026, 1, 31, tzinfo=UTC)
    events = [
        Transaction(
            transaction_id=str(i),
            timestamp=now - age,
            amount=10.0 + i,
            user_id="other" if i == 2 else "user",
            merchant_id=f"m{i % 3}",
            merchant_category="food",
            country="US",
            device_id="device",
            ip_address="192.0.2.1",
        )
        for i, age in enumerate(
            [
                timedelta(days=30, seconds=1),
                timedelta(days=30),
                timedelta(hours=12),
                timedelta(days=1),
                timedelta(hours=1),
                timedelta(minutes=5),
                timedelta(minutes=1),
                timedelta(0),
                timedelta(0),
                timedelta(seconds=-1),
            ]
        )
    ]
    history = InMemoryHistory()
    for event in events:
        history.add(event)
    frame = pd.DataFrame([e.model_dump() for e in reversed(events)])
    result = materialize_features(frame).set_index("transaction_id")
    for event in events:
        expected = calculate_features(event, history.prior_transactions(event)).values
        actual = result.loc[event.transaction_id, EXTENDED_COLUMNS].to_dict()
        assert actual == pytest.approx({key: expected[key] for key in EXTENDED_COLUMNS})
    for key in ["7", "8"]:
        assert result.at[key, "user_average_amount"] == pytest.approx((11 + 13 + 14 + 15 + 16) / 5)
        assert result.at[key, "transactions_last_1m"] == 1
        assert result.at[key, "amount_last_1h"] == 45
        assert result.at[key, "unique_merchants_last_24h"] == 3


def test_expired_history_and_label_conditioned_context():
    frame = pd.DataFrame(
        {
            "transaction_id": ["a", "b"],
            "timestamp": ["2026-01-01", "2026-02-01"],
            "user_id": "u",
            "amount": [100, 20],
            "merchant_id": ["m", "n"],
            "merchant_category": "food",
            "country": "US",
            "device_id": "a",
            "ip_address": "192.0.2.1",
            "channel": "web",
            "is_fraud": 0,
        }
    )
    original = materialize_features(frame)
    assert original.loc[1, "user_average_amount"] == 20
    assert original.loc[1, "new_merchant"] == 0
    changed = materialize_features(frame.assign(country="GB", device_id="other", is_fraud=1))
    pd.testing.assert_frame_equal(original[EXTENDED_COLUMNS], changed[EXTENDED_COLUMNS])
    assert set(EXTENDED_COLUMNS) - set(FEATURE_COLUMNS) == {
        "transactions_last_1m",
        "amount_last_1h",
        "unique_merchants_last_24h",
    }
    assert not set(EXTENDED_COLUMNS) & {
        "new_country",
        "new_device",
        "is_fraud",
        "TX_FRAUD_SCENARIO",
    }


def test_timestamp_groups_never_cross_splits():
    times = pd.Series(pd.date_range("2026-01-01", periods=100, freq="min"))
    for i in (50, 65, 75, 85):
        times.iloc[i] = times.iloc[i - 1]
    parts = [times.iloc[section] for section in chronological_slices(times).values()]
    pd.testing.assert_series_equal(pd.concat(parts), times)
    for left, right in zip(parts, parts[1:], strict=False):
        assert left.max() < right.min()
    with pytest.raises(ValueError, match="distinct"):
        chronological_slices(pd.Series([times.iloc[0]] * 100))

"""Explicit model inputs. Synthetic device and country signals stay outside both sets."""

FEATURE_COLUMNS = [
    "amount",
    "hour",
    "weekday",
    "user_average_amount",
    "user_median_amount",
    "amount_vs_user_average",
    "transactions_last_5m",
    "transactions_last_1h",
    "transactions_last_24h",
    "new_merchant",
]


EXTENDED_COLUMNS = [
    *FEATURE_COLUMNS,
    "transactions_last_1m",
    "amount_last_1h",
    "unique_merchants_last_24h",
]
FEATURE_SETS = {"baseline": FEATURE_COLUMNS, "extended": EXTENDED_COLUMNS}

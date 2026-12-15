"""Verify a trusted local comparison against the source parquet and tracking database."""

import argparse
import json
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from mlflow.tracking import MlflowClient

from pipelines.training.compare import checksum
from pipelines.training.contract import FEATURE_SETS
from pipelines.training.train import CostConfig, expected_cost


def verify(root: Path) -> None:
    meta = json.loads((root / "experiment_manifest.json").read_text())
    data = Path(meta["data"])
    if meta["test_evaluated"] or checksum(data) != meta["data_sha256"]:
        raise ValueError("Unexpected evaluation scope or dataset checksum")
    client = MlflowClient(tracking_uri="sqlite:///mlruns/phase8.db")
    parent = client.get_run(meta["mlflow_run_id"])
    runs = client.search_runs(
        [parent.info.experiment_id],
        filter_string=f"tags.mlflow.parentRunId = '{parent.info.run_id}'",
    )
    expected = 10 * len(meta["calibration"])
    if len(runs) != expected + 2 * meta["trials"] or any(
        r.info.status != "FINISHED" for r in [parent, *runs]
    ):
        raise ValueError("Incomplete MLflow run tree")
    checks = json.loads((root / "checksums.json").read_text())
    results = pd.read_csv(root / "model_comparison.csv").set_index(
        ["feature_set", "family", "method"], verify_integrity=True
    )
    if len(checks) != 10 or len(results) != expected or results.isna().any().any():
        raise ValueError("Incomplete model comparison")
    scores = pd.read_parquet(root / "threshold_predictions.parquet")
    bounds = meta["splits"]["threshold"]
    sample = pd.read_parquet(
        data,
        filters=[
            ("timestamp", ">=", pd.Timestamp(bounds["start"])),
            ("timestamp", "<=", pd.Timestamp(bounds["end"])),
        ],
    )
    if len(sample) != bounds["rows"] or len(scores) != len(sample):
        raise ValueError("Unexpected threshold window")
    for col in ["timestamp", "amount", "is_fraud"]:
        pd.testing.assert_series_equal(sample[col], scores[col])
    costs = CostConfig(**meta["costs"])
    for name, digest in checks.items():
        if checksum(root / name) != digest:
            raise ValueError(f"Model checksum mismatch for {name}")
        artifact = joblib.load(root / name)
        key = Path(name).stem
        feature_set, family = key.split("-", 1)
        if artifact["columns"] != FEATURE_SETS[feature_set]:
            raise ValueError(f"Unexpected features for {name}")
        for method in meta["calibration"]:
            model = artifact["variants"][method]
            p = scores[f"{key}-{method}"].to_numpy()
            np.testing.assert_allclose(
                model.predict_proba(sample[artifact["columns"]].iloc[:200])[:, 1],
                p[:200],
                atol=1e-7,
            )
            row = results.loc[(feature_set, family, method)]
            cost = expected_cost(
                scores.is_fraud.to_numpy(),
                scores.amount.to_numpy(),
                p,
                row.review_threshold,
                row.block_threshold,
                costs,
            )
            np.testing.assert_allclose(cost, row.expected_cost)
            rate = ((p >= row.review_threshold) & (p < row.block_threshold)).mean()
            np.testing.assert_allclose(rate, row.review_rate)
            if rate > costs.max_review_rate:
                raise ValueError(f"Capacity exceeded for {key}-{method}")
    print(f"Verified {len(runs)} nested runs, {len(results)} variants, {len(scores)} rows")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    verify(parser.parse_args().output)

"""Offline Phase 8B model comparison. No registry writes or final test evaluation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from dataclasses import asdict
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

import joblib
import mlflow
import numpy as np
import pandas as pd
from matplotlib.figure import Figure
from numpy.typing import NDArray
from sklearn.base import clone
from sklearn.calibration import CalibratedClassifierCV
from sklearn.frozen import FrozenEstimator
from sklearn.metrics import brier_score_loss, log_loss

from pipelines.training.contract import EXTENDED_COLUMNS, FEATURE_SETS
from pipelines.training.tracking import MlflowTracker
from pipelines.training.train import (
    CostConfig,
    candidate_models,
    chronological_slices,
    git_metadata,
    metrics,
    optimize_thresholds,
)
from pipelines.training.tuning import tune_tree_models

TRIALS = {"smoke": 1, "demo": 10, "full": 20}
METHODS = ("uncalibrated", "sigmoid", "isotonic")
Scores = NDArray[np.float64]


def write(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf8")


def checksum(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def reliability(y: Scores, p: Scores) -> tuple[float, list[dict[str, float]]]:
    """Ten fixed-width probability bins, including 1 in the final bin."""
    bins = np.minimum((10 * p).astype(int), 9)
    points = []
    ece = 0.0
    for i in range(10):
        mask = bins == i
        count = int(mask.sum())
        if count:
            predicted = float(p[mask].mean())
            observed = float(y[mask].mean())
            points.append(dict(bin=i, count=count, predicted=predicted, observed=observed))
            ece += count * abs(predicted - observed) / len(y)
    return ece, points


def evaluate(frame: pd.DataFrame, probabilities: Scores, costs: CostConfig) -> dict[str, float]:
    if not np.isfinite(probabilities).all() or ((probabilities < 0) | (probabilities > 1)).any():
        raise ValueError("Invalid model probabilities")
    labels = frame.is_fraud.to_numpy()
    review, block, cost = optimize_thresholds(labels, frame.amount.to_numpy(), probabilities, costs)
    rate = float(((probabilities >= review) & (probabilities < block)).mean())
    if not np.isfinite(cost) or rate > costs.max_review_rate:
        raise ValueError("No feasible review/block pair on the current grid")
    return dict(
        **metrics(labels, probabilities, block),
        expected_cost=cost,
        review_threshold=review,
        block_threshold=block,
        review_rate=rate,
        brier=float(brier_score_loss(labels, probabilities)),
        log_loss=float(log_loss(labels, probabilities)),
        ece=reliability(labels, probabilities)[0],
    )


def partitions(frame: pd.DataFrame) -> dict[str, pd.DataFrame]:
    splits = chronological_slices(frame.timestamp)
    parts = {}
    for name, section in splits.items():
        if name == "test":
            continue
        part = frame.iloc[section]
        if set(part.is_fraud.unique()) != {0, 1}:
            raise ValueError(f"{name} requires both classes")
        if not np.isfinite(part[EXTENDED_COLUMNS].to_numpy()).all():
            raise ValueError(f"Missing or non-finite inputs in {name}")
        parts[name] = part
    return parts


def compare(
    profile: str, data: Path, out: Path, trials: int, methods: tuple[str, ...] = METHODS
) -> None:
    out.mkdir(parents=True, exist_ok=False)
    (out / "plots").mkdir()
    frame = pd.read_parquet(data, columns=["timestamp", "is_fraud", *EXTENDED_COLUMNS])
    frame["timestamp"] = pd.to_datetime(frame.timestamp, utc=True)
    frame = frame.sort_values("timestamp", kind="stable").reset_index(drop=True)
    if profile == "full" and len(frame) <= 250_000:
        raise ValueError("Full comparison requires the full dataset")
    parts = partitions(frame)
    training, selection, calibration, threshold = (
        parts[k] for k in ("train", "selection", "calibration", "threshold")
    )
    fit = frame.iloc[: len(training) + len(selection)]
    costs = CostConfig()
    sha, dirty = git_metadata()
    manifest = dict(
        profile=profile,
        rows=len(frame),
        data=str(data),
        data_sha256=checksum(data),
        archive_sha256=checksum(Path("data/raw/fraud-handbook-main.zip")),
        seed=42,
        git_sha=sha,
        git_dirty=dirty,
        trials=trials,
        tuning_features="extended",
        calibration=methods,
        costs=asdict(costs),
        evaluation="threshold",
        test_evaluated=False,
        splits={
            k: {"rows": len(v), "start": str(v.timestamp.min()), "end": str(v.timestamp.max())}
            for k, v in parts.items()
        },
        packages={
            k: version(k)
            for k in (
                "numpy",
                "pandas",
                "scikit-learn",
                "imbalanced-learn",
                "xgboost",
                "optuna",
                "mlflow",
                "pyarrow",
                "matplotlib",
            )
        },
    )
    write(out / "feature_contract.json", FEATURE_SETS)
    tracker = MlflowTracker("sqlite:///mlruns/phase8.db", {"profile": profile, "seed": 42})
    if tracker.mlflow is None:
        raise RuntimeError("Phase 8B requires MLflow tracking")
    records = []
    curves = {}
    predictions = threshold[["timestamp", "amount", "is_fraud"]].copy()

    def log_trial(name: str, n: int, params: dict[str, object], result: dict[str, float]) -> None:
        tracker.nested_run(
            f"{name}-trial-{n}", params, result, {"run_type": "tuning_trial", "model_family": name}
        )

    with tracker.parent_run(out.name) as parent:
        manifest["mlflow_run_id"] = parent.info.run_id
        manifest["source_sha256"] = {
            f.name: checksum(f) for f in Path(__file__).parent.glob("*.py")
        }
        write(out / "experiment_manifest.json", manifest)
        mlflow.log_params(
            {
                "data_sha256": manifest["data_sha256"],
                "git_sha": sha,
                "profile": profile,
                "trials": trials,
                "seed": 42,
            }
        )
        tuned, summary = tune_tree_models(
            training[EXTENDED_COLUMNS],
            training.is_fraud,
            selection[EXTENDED_COLUMNS],
            trials,
            lambda p: evaluate(selection, p, costs),
            log_trial,
            comparison=True,
        )
        write(out / "tuning.json", summary)
        estimators = {**candidate_models(fit.is_fraud), **tuned}
        if len(estimators) != 5:
            raise RuntimeError("Install the ml extra for all five families")
        fig = Figure(figsize=(15, 7), layout="constrained")
        for i, (feature_set, columns) in enumerate(FEATURE_SETS.items()):
            for j, (family, estimator) in enumerate(estimators.items()):
                name = f"{feature_set}-{family}"
                print("Fitting", name, flush=True)
                model = clone(estimator).fit(fit[columns], fit.is_fraud)
                axis = fig.add_subplot(2, 5, i * 5 + j + 1)
                axis.plot([0, 1], [0, 1], "k--", linewidth=0.6)
                axis.set(title=name.replace("_", "\n"), xlabel="Predicted", ylabel="Observed")
                variants = {}
                for method in methods:
                    calibrated = model
                    if method != "uncalibrated":
                        calibrated = CalibratedClassifierCV(FrozenEstimator(model), method=method)
                        calibrated.fit(calibration[columns], calibration.is_fraud)
                    key = f"{name}-{method}"
                    p = calibrated.predict_proba(threshold[columns])[:, 1]
                    result = evaluate(threshold, p, costs)
                    row: dict[str, object] = dict(
                        feature_set=feature_set, family=family, method=method
                    )
                    records.append({**row, **result})
                    tracker.nested_run(key, row, result, {"run_type": "calibration"})
                    predictions[key] = p
                    _, points = reliability(threshold.is_fraud.to_numpy(), p)
                    curves[key] = points
                    axis.plot(
                        [v["predicted"] for v in points],
                        [v["observed"] for v in points],
                        ".-",
                        label=method,
                    )
                    variants[method] = calibrated
                axis.legend(fontsize=7)
                joblib.dump({"columns": columns, "variants": variants}, out / f"{name}.joblib")
        fig.savefig(out / "plots" / "calibration.png", dpi=130)
        predictions.to_parquet(out / "threshold_predictions.parquet", index=False)
        pd.DataFrame(records).to_csv(out / "model_comparison.csv", index=False)
        write(out / "calibration_report.json", curves)
        write(out / "checksums.json", {f.name: checksum(f) for f in out.glob("*.joblib")})
        for file in out.glob("*.*"):
            if file.suffix in {".json", ".csv"}:
                mlflow.log_artifact(str(file))
        mlflow.log_artifact(str(out / "plots" / "calibration.png"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=TRIALS, required=True)
    parser.add_argument("--trials", type=int)
    parser.add_argument("--calibration", choices=("all", *METHODS), default="all")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    os.environ.setdefault("LOKY_MAX_CPU_COUNT", "4")
    Path("mlruns").mkdir(exist_ok=True)
    profile = args.profile
    data = Path("data/processed") / (
        "phase8-full.parquet" if profile == "full" else "phase8-demo.parquet"
    )
    out = args.output or Path("artifacts/phase8") / f"{profile}-{datetime.now(UTC):%Y%m%dT%H%M%S}"
    print(out, flush=True)
    compare(
        profile,
        data,
        out,
        TRIALS[profile] if args.trials is None else args.trials,
        METHODS if args.calibration == "all" else (args.calibration,),
    )


if __name__ == "__main__":
    main()

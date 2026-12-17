"""One-shot Phase 8D evaluation of the two frozen full-profile threshold policies."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import joblib
import mlflow
import numpy as np
import pandas as pd
from matplotlib.figure import Figure
from mlflow.tracking import MlflowClient
from sklearn.metrics import confusion_matrix, precision_recall_curve

from fraud_detection.decision import DecisionEngine
from fraud_detection.domain import Decision
from fraud_detection.model import load_model
from pipelines.training.business import REFERENCE
from pipelines.training.compare import checksum, write
from pipelines.training.contract import FEATURE_COLUMNS
from pipelines.training.policy import Flags, Floats, Policy, impact
from pipelines.training.tracking import MlflowTracker
from pipelines.training.train import CostConfig, chronological_slices, git_metadata, metrics

TRACKING = "sqlite:///mlruns/phase8.db"
DRAWS = 10000


def daily_outcomes(
    fraud: Flags, amounts: Floats, scores: Floats, policy: Policy, costs: CostConfig
) -> tuple[Floats, Flags]:
    blocked = scores >= policy.block
    reviewed = (scores >= policy.review) & ~blocked
    loss = np.where(
        blocked,
        (~fraud) * costs.false_positive_cost,
        fraud * amounts * (1 - reviewed * costs.review_catch_rate) + reviewed * costs.review_cost,
    )
    return loss, blocked & fraud


def paired_intervals(
    days: pd.Series, fraud: Flags, loss_delta: Floats, caught_delta: Floats
) -> dict[str, Any]:
    """Resample whole UTC days with replacement and recompute both paired deltas."""
    totals = (
        pd.DataFrame(
            {"day": days.dt.floor("D"), "loss": loss_delta, "caught": caught_delta, "fraud": fraud}
        )
        .groupby("day")
        .sum()
    )
    if len(totals) < 2 or not fraud.any():
        raise ValueError("Paired bootstrap requires multiple dates and fraud cases")
    rng = np.random.default_rng(42)
    indices = rng.integers(len(totals), size=(DRAWS, len(totals)))
    sums = totals.to_numpy(dtype=float)[indices].sum(axis=1)
    valid = sums[:, 2] > 0
    return dict(
        days=len(totals),
        draws=DRAWS,
        seed=42,
        valid_recall_draws=int(valid.sum()),
        cost_delta_95=np.percentile(sums[:, 0], [2.5, 97.5]).tolist(),
        recall_delta_95=np.percentile(sums[valid, 1] / sums[valid, 2], [2.5, 97.5]).tolist(),
    )


def gates(ref: dict[str, float], candidate: dict[str, float], capacity: float) -> dict[str, bool]:
    return {
        "strict_cost_reduction": candidate["expected_cost"] < ref["expected_cost"],
        "block_recall_preserved": candidate["block_recall"] >= ref["block_recall"],
        "pr_auc": candidate["pr_auc"] >= ref["pr_auc"] - 0.01,
        "review_capacity": max(candidate["review_rate"], candidate["rules_review_rate"])
        <= capacity,
    }


def plots(out: Path, fraud: Flags, scores: Floats, policies: dict[str, Policy]) -> None:
    fig = Figure(figsize=(6, 4), layout="constrained")
    ax = fig.subplots()
    precision, recall, _ = precision_recall_curve(fraud, scores)
    ax.plot(recall, precision)
    ax.set(xlabel="Recall", ylabel="Precision", title="Full holdout · shared probability model")
    fig.savefig(out / "precision_recall.png", dpi=150)
    fig = Figure(figsize=(8, 4), layout="constrained")
    for axis, (name, policy) in zip(fig.subplots(1, 2), policies.items(), strict=True):
        matrix = confusion_matrix(fraud, scores >= policy.block, labels=[False, True])
        axis.imshow(matrix, cmap="Blues")
        for (y, x), v in np.ndenumerate(matrix):
            axis.text(
                x,
                y,
                f"{v:,}",
                ha="center",
                va="center",
                color="white" if v > matrix.max() / 2 else "black",
            )
        axis.set(
            xticks=[0, 1],
            xticklabels=["Other", "Block"],
            yticks=[0, 1],
            yticklabels=["Legitimate", "Fraud"],
            title=name.title(),
        )
    fig.savefig(out / "confusion_matrix.png", dpi=150)


def evaluate(out: Path, selection: Path) -> None:
    frozen = json.loads(selection.read_text())
    root = Path(frozen["source"])
    manifest = json.loads((root / "experiment_manifest.json").read_text())
    bundle_path = root / "baseline-random_forest.joblib"
    data = Path(manifest["data"])
    hashes = json.loads((root / "checksums.json").read_text())
    if (
        manifest["profile"] != "full"
        or manifest["test_evaluated"]
        or frozen["test_evaluated"]
        or any(frozen[k]["model"] != REFERENCE for k in ("reference", "selected"))
        or checksum(data) != manifest["data_sha256"]
        or checksum(root / "threshold_predictions.parquet") != frozen["prediction_sha256"]
        or checksum(bundle_path) != hashes[bundle_path.name]
    ):
        raise ValueError("Frozen full-profile inputs do not match")
    policies = {}
    for role, field in [("reference", "reference"), ("challenger", "selected")]:
        cfg = frozen[field]["model_only"]
        policies[role] = Policy(cfg["review_threshold"], cfg["block_threshold"])
    costs = CostConfig(**frozen["costs"])
    bundle = joblib.load(bundle_path)
    if bundle["columns"] != FEATURE_COLUMNS:
        raise ValueError("Feature contract mismatch")
    model = bundle["variants"]["sigmoid"]
    out.mkdir(parents=True, exist_ok=False)
    frame = pd.read_parquet(data, columns=["timestamp", "is_fraud", *FEATURE_COLUMNS])
    frame = frame.sort_values("timestamp", kind="stable").reset_index(drop=True)
    slices = chronological_slices(frame.timestamp)
    test = frame.iloc[slices["test"]].reset_index(drop=True)
    if (
        test.timestamp.min() <= pd.Timestamp(manifest["splits"]["threshold"]["end"])
        or len(frame) != manifest["rows"]
        or set(test.is_fraud.unique()) != {0, 1}
    ):
        raise ValueError("Invalid final partition")
    x = test[FEATURE_COLUMNS]
    fraud = test.is_fraud.to_numpy(dtype=bool)
    amounts = test.amount.to_numpy(dtype=float)
    scores = model.predict_proba(x)[:, 1].astype(float)
    if not ((scores >= 0) & (scores <= 1)).all():
        raise ValueError("Invalid holdout probabilities")
    engine = DecisionEngine()
    forced = np.array(
        [
            engine.decide(0.0, {"transactions_last_5m": n, "amount_vs_user_average": a}).decision
            == Decision.MANUAL_REVIEW
            for n, a in zip(test.transactions_last_5m, test.amount_vs_user_average, strict=True)
        ]
    )
    results = {}
    outcomes = {}
    for name, policy in policies.items():
        base = impact(fraud, amounts, scores, policy, costs)
        replay = impact(fraud, amounts, scores, policy, costs, forced)
        results[name] = {
            **metrics(fraud.astype(int), scores, policy.block),
            **base,
            "rules_review_rate": replay["review_rate"],
            "rules_cost": replay["expected_cost"],
        }
        outcomes[name] = daily_outcomes(fraud, amounts, scores, policy, costs)
        np.testing.assert_allclose(outcomes[name][0].sum(), base["expected_cost"])
    ref, challenger = results["reference"], results["challenger"]
    intervals = paired_intervals(
        test.timestamp,
        fraud,
        outcomes["challenger"][0] - outcomes["reference"][0],
        outcomes["challenger"][1].astype(float) - outcomes["reference"][1],
    )
    checks = gates(ref, challenger, costs.max_review_rate)
    passed = all(checks.values())
    decision = dict(checks=checks, promotion_recommended=passed, automatic_promotion=False)
    version = "phase8d-" + checksum(selection)[:12]
    report = dict(
        model_version=version,
        model=REFERENCE,
        selection_sha256=checksum(selection),
        data_sha256=manifest["data_sha256"],
        model_sha256=hashes[bundle_path.name],
        source_run=manifest["mlflow_run_id"],
        git_sha=git_metadata()[0],
        rows=len(test),
        start=str(test.timestamp.min()),
        end=str(test.timestamp.max()),
        fraud_count=int(fraud.sum()),
        costs=frozen["costs"],
        **results,
        paired_bootstrap=intervals,
        cost_delta=challenger["expected_cost"] - ref["expected_cost"],
        recall_delta=challenger["block_recall"] - ref["block_recall"],
        decision=decision,
    )
    write(out / "final_report.json", report)
    write(out / "promotion_gates.json", decision)
    plots(out, fraud, scores, policies)
    portable = root / f"{version}.joblib"
    contract = {
        "schema_version": "1.0",
        "features": [
            {"name": c, "required": True, "dtype": str(x[c].dtype)} for c in FEATURE_COLUMNS
        ],
    }
    joblib.dump(
        dict(
            model=model,
            version=version,
            feature_columns=FEATURE_COLUMNS,
            feature_contract=contract,
            review_threshold=policies["challenger"].review,
            block_threshold=policies["challenger"].block,
        ),
        portable,
    )
    loaded = load_model(str(portable))
    np.testing.assert_allclose(loaded.predict_probability(x.iloc[0].to_dict()), scores[0])
    # Never send holdout examples to the registry.
    example = frame.iloc[slices["calibration"]][FEATURE_COLUMNS].head(5)
    register(out, report, portable, model, example, contract)


def registry_aliases(client: MlflowClient) -> dict[str, str]:
    """MLflow SQL stores may return numeric alias targets and string model versions."""
    for model in client.search_registered_models(filter_string="name = 'fraud-detector'"):
        if model.name == "fraud-detector":
            return {key: str(value) for key, value in model.aliases.items()}
    return {}


def register(
    out: Path,
    report: dict[str, Any],
    portable: Path,
    model: Any,
    example: pd.DataFrame,
    contract: dict[str, Any],
) -> None:
    tracker = MlflowTracker(TRACKING, {"app_version": report["model_version"]})
    if tracker.mlflow is None:
        raise RuntimeError("Phase 8D requires MLflow tracking")
    client = MlflowClient(tracking_uri=TRACKING)

    before = registry_aliases(client)
    registered = None
    with tracker.parent_run(report["model_version"]) as run:
        mlflow.log_artifacts(str(out), "evaluation")
        mlflow.log_metrics(
            {"cost_delta": report["cost_delta"], "recall_delta": report["recall_delta"]}
        )
        if report["decision"]["promotion_recommended"]:
            registered = tracker.log_final(
                model,
                example,
                out / "final_report.json",
                portable,
                {
                    "review_threshold": report["challenger"]["review_threshold"],
                    "block_threshold": report["challenger"]["block_threshold"],
                },
                report["challenger"],
                contract,
            )
            if registered is None or registry_aliases(client).get("challenger") != registered:
                raise RuntimeError("Challenger registration failed")
        after = registry_aliases(client)
        if before.get("champion") != after.get("champion") or (
            registered is None and before != after
        ):
            raise RuntimeError("Unexpected MLflow alias change")
        write(
            out / "registry.json",
            dict(
                run_id=run.info.run_id,
                tracking_uri=TRACKING,
                registered_version=registered,
                aliases_before=before,
                aliases_after=after,
                portable_sha256=checksum(portable),
                portable_path=str(portable),
            ),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--selection", type=Path, default=Path("artifacts/phase8c/full/business_impact.json")
    )
    parser.add_argument("--output", type=Path, default=Path("artifacts/phase8d"))
    args = parser.parse_args()
    evaluate(args.output, args.selection)

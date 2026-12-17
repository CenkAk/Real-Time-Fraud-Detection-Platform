"""Phase 8C validation-only threshold and cost sensitivity analysis."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from itertools import product
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from matplotlib.figure import Figure
from sklearn.metrics import average_precision_score

from fraud_detection.decision import DecisionEngine
from fraud_detection.domain import Decision
from pipelines.training.compare import checksum, write
from pipelines.training.policy import Flags, InfeasiblePolicy, Policy, impact, load_costs, optimize
from pipelines.training.train import CostConfig, git_metadata

REFERENCE = "baseline-random_forest-sigmoid"


def inputs(root: Path) -> tuple[pd.DataFrame, Flags]:
    meta = json.loads((root / "experiment_manifest.json").read_text())
    bounds = meta["splits"]["threshold"]
    data = Path(meta["data"])
    if (
        meta["test_evaluated"]
        or meta["evaluation"] != "threshold"
        or checksum(data) != meta["data_sha256"]
    ):
        raise ValueError("Expected unchanged Phase 8B validation data")
    scores = pd.read_parquet(root / "threshold_predictions.parquet")
    source = pd.read_parquet(
        data,
        columns=[
            "timestamp",
            "amount",
            "is_fraud",
            "transactions_last_5m",
            "amount_vs_user_average",
        ],
        filters=[
            ("timestamp", ">=", pd.Timestamp(bounds["start"])),
            ("timestamp", "<=", pd.Timestamp(bounds["end"])),
        ],
    )
    if len(scores) != bounds["rows"] or set(scores.is_fraud.unique()) != {0, 1}:
        raise ValueError("Invalid threshold rows or labels")
    for col in ["timestamp", "amount", "is_fraud"]:
        pd.testing.assert_series_equal(source[col], scores[col])
    # Only velocity and amount escalation are observable in the Handbook data.
    # Evaluate an approval once per row to identify all rule-forced reviews.
    engine = DecisionEngine()
    forced = np.array(
        [
            engine.decide(
                0.0, {"transactions_last_5m": count, "amount_vs_user_average": ratio}
            ).decision
            == Decision.MANUAL_REVIEW
            for count, ratio in zip(
                source.transactions_last_5m, source.amount_vs_user_average, strict=True
            )
        ]
    )
    return scores, forced


def scenarios() -> list[CostConfig]:
    return [
        CostConfig(fp, review, catch, cap)
        for review, fp, catch, cap in product(
            (2.0, 5.0, 10.0), (10.0, 25.0, 50.0), (0.6, 0.8, 0.95), (0.01, 0.03, 0.05)
        )
    ]


def analyze(root: Path, out: Path, config: Path) -> dict[str, Any]:
    costs = load_costs(config)
    scores, forced = inputs(root)
    grid = pd.read_csv(root / "model_comparison.csv")
    policies = {
        f"{r.feature_set}-{r.family}-{r.method}": Policy(r.review_threshold, r.block_threshold)
        for r in grid.itertuples()
    }
    if set(scores.columns) - {"timestamp", "amount", "is_fraud"} != set(policies) or len(
        grid
    ) != len(policies):
        raise ValueError("Mismatched Phase 8B score and policy keys")
    if REFERENCE not in policies:
        raise ValueError("Phase 8C requires the baseline Random Forest sigmoid comparison")
    out.mkdir(parents=True, exist_ok=False)
    fraud = scores.is_fraud.to_numpy(dtype=bool)
    amounts = scores.amount.to_numpy(dtype=float)

    def assess(key: str, policy: Policy, c: CostConfig) -> dict[str, Any]:
        p = scores[key].to_numpy(dtype=float)
        return {
            "model": key,
            "model_only": impact(fraud, amounts, p, policy, c),
            "with_rules": impact(fraud, amounts, p, policy, c, forced),
        }

    ref = assess(REFERENCE, policies[REFERENCE], costs)
    floor = int(ref["model_only"]["blocked_fraud"])
    min_ap = float(average_precision_score(fraud, scores[REFERENCE])) - 0.01
    rows: list[dict[str, Any]] = []
    eligible = []
    for key in policies:
        p = scores[key].to_numpy(dtype=float)
        ap = float(average_precision_score(fraud, p))
        row: dict[str, Any] = {"model": key, "pr_auc": ap}
        try:
            candidate = optimize(fraud, amounts, p, costs, floor, forced)
        except InfeasiblePolicy as exc:
            rows.append({**row, "status": str(exc)})
            continue
        result = assess(key, candidate, costs)
        values = result["model_only"]
        rules = result["with_rules"]
        delta = ref["model_only"]["expected_cost"] - values["expected_cost"]
        row.update(
            values,
            with_rules_cost=rules["expected_cost"],
            with_rules_review_rate=rules["review_rate"],
            savings=delta,
            status="eligible",
        )
        if ap < min_ap:
            row["status"] = "pr_auc_below_floor"
        elif delta <= 0:
            row["status"] = "no_savings"
        else:
            eligible.append((values["expected_cost"], -ap, key, candidate))
        rows.append(row)
    table = pd.DataFrame(rows)
    table.to_csv(out / "threshold_analysis.csv", index=False)
    if not eligible:
        raise InfeasiblePolicy("No policy improved the reference within the constraints")
    _, negative_ap, key, policy = min(eligible)
    selected = assess(key, policy, costs)
    ref["pr_auc"] = min_ap + 0.01
    selected["pr_auc"] = -negative_ap
    sha, dirty = git_metadata()
    report = dict(
        reference=ref,
        selected=selected,
        costs=asdict(costs),
        config_version=1,
        git_sha=sha,
        git_dirty=dirty,
        source_hashes={
            f.name: checksum(f)
            for f in (Path(__file__), Path(__file__).with_name("policy.py"), config)
        },
        forced_review_signals=int(forced.sum()),
        source=str(root),
        prediction_sha256=checksum(root / "threshold_predictions.parquet"),
        rows=len(scores),
        fraud_count=int(fraud.sum()),
        min_blocked=floor,
        min_pr_auc=min_ap,
        test_evaluated=False,
        eligible=len(eligible),
    )
    for scope in ("model_only", "with_rules"):
        start = ref[scope]["expected_cost"]
        saved = start - selected[scope]["expected_cost"]
        selected[scope].update(savings=saved, savings_pct=100 * saved / start)
    sensitivity = []
    for scenario in scenarios():
        before = assess(REFERENCE, policies[REFERENCE], scenario)
        after = assess(key, policy, scenario)
        entry: dict[str, Any] = asdict(scenario)
        for scope in ("model_only", "with_rules"):
            base = before[scope]["expected_cost"]
            cost = after[scope]["expected_cost"]
            entry.update(
                {
                    f"{scope}_reference": base,
                    f"{scope}_selected": cost,
                    f"{scope}_savings": base - cost,
                    f"{scope}_within_capacity": after[scope]["review_rate"]
                    <= scenario.max_review_rate,
                }
            )
        sensitivity.append(entry)
    stress = pd.DataFrame(sensitivity)
    stress.to_csv(out / "cost_sensitivity.csv", index=False)
    report["scenarios"] = len(stress)
    for scope in ("model_only", "with_rules"):
        report[f"{scope}_within_capacity_and_cheaper"] = int(
            ((stress[f"{scope}_savings"] > 0) & stress[f"{scope}_within_capacity"]).sum()
        )
    write(out / "business_impact.json", report)
    fig = Figure(figsize=(9, 5), layout="constrained")
    ax = fig.subplots()
    for label, group in table.groupby("status"):
        if "block_recall" in group:
            ax.scatter(group.block_recall * 100, group.expected_cost, label=label)
    for name, point in [("Reference", ref), ("Selected", selected)]:
        ax.scatter(
            point["model_only"]["block_recall"] * 100,
            point["model_only"]["expected_cost"],
            marker="*",
            s=180,
            label=name,
        )
    ax.set(xlabel="Block recall (%)", ylabel="Expected cost", title="Threshold validation")
    ax.legend()
    (out / "plots").mkdir()
    fig.savefig(out / "plots" / "cost_threshold.png", dpi=150)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("comparison", type=Path)
    parser.add_argument("--cost-config", type=Path, default=Path("configs/base.yaml"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    out = args.output or args.comparison / "phase8c"
    result = analyze(args.comparison, out, args.cost_config)
    print(out, result["selected"]["model"], result["selected"]["model_only"]["expected_cost"])


if __name__ == "__main__":
    main()

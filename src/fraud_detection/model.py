from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from copy import copy
from pathlib import Path
from threading import Condition
from typing import Protocol, cast

import joblib
import numpy as np
import pandas as pd
from numpy.typing import NDArray
from sklearn import __version__ as sklearn_version
from sklearn import calibration
from sklearn.base import BaseEstimator, ClassifierMixin
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import RandomForestClassifier


class ProbabilityModel(Protocol):
    version: str
    review_threshold: float
    block_threshold: float

    def predict_probability(self, features: dict[str, float]) -> float: ...


class ProbabilityEstimator(Protocol):
    def predict_proba(self, features: pd.DataFrame) -> NDArray[np.float64]: ...


class HeuristicBootstrapModel:
    version = "bootstrap-heuristic"
    review_threshold = 0.40
    block_threshold = 0.70

    def predict_probability(self, features: dict[str, float]) -> float:
        logit = -4.0
        logit += min(features.get("amount_vs_user_average", 1.0), 15) * 0.12
        logit += min(features.get("transactions_last_5m", 0), 10) * 0.22
        logit += features.get("new_device", 0) * 0.8
        logit += features.get("new_country", 0) * 0.7
        logit += features.get("impossible_travel", 0) * 2.0
        return float(1 / (1 + np.exp(-logit)))


class _SerialForest(ClassifierMixin, BaseEstimator):  # type: ignore[misc]
    """Read the fitted trees in the same order as a one-job binary forest."""

    def __init__(self, forest: RandomForestClassifier) -> None:
        self.forest = forest
        self.classes_ = forest.classes_
        self.trees_ = tuple(tree.tree_ for tree in forest.estimators_)

    def predict_proba(self, values: NDArray[np.float32]) -> NDArray[np.float64]:
        probabilities = np.zeros((len(values), 2), dtype=np.float64)
        for tree in self.trees_:
            probabilities += tree.predict(values)
        probabilities /= len(self.trees_)
        return probabilities


class _PackedForest:
    """Traverse all fitted trees together for small finite online batches."""

    def __init__(self, forest: RandomForestClassifier) -> None:
        trees = [estimator.tree_ for estimator in forest.estimators_]
        self.depth_ = max(tree.max_depth for tree in trees)
        counts = np.array([tree.node_count for tree in trees], dtype=np.intp)
        self.roots_ = counts.cumsum() - counts
        offsets = np.repeat(self.roots_, counts)
        nodes = np.arange(len(offsets))
        left = np.concatenate([tree.children_left for tree in trees])
        right = np.concatenate([tree.children_right for tree in trees])
        # A path that ends early stays at its leaf for the remaining levels.
        self.left_ = np.where(left < 0, nodes, left + offsets)
        self.right_ = np.where(right < 0, nodes, right + offsets)
        self.features_ = np.maximum(np.concatenate([tree.feature for tree in trees]), 0)
        self.thresholds_ = np.concatenate([tree.threshold for tree in trees])
        self.probabilities_ = np.concatenate([tree.value[:, 0, :] for tree in trees])

    def predict_proba(self, values: NDArray[np.float32]) -> NDArray[np.float64]:
        rows = np.arange(len(values))[:, None]
        nodes = self.roots_[None, :]
        if not self.depth_:
            nodes = np.broadcast_to(nodes, (len(values), len(self.roots_)))
        for _ in range(self.depth_):
            left = values[rows, self.features_[nodes]] <= self.thresholds_[nodes]
            nodes = np.where(left, self.left_[nodes], self.right_[nodes])
        # Preserve the serial forest's addition order, including rounding.
        sums = np.add.accumulate(self.probabilities_[nodes], axis=1)[:, -1, :]
        return np.asarray(sums / len(self.roots_), dtype=np.float64)


def _binary_forest_predictor(
    artifact: CalibratedClassifierCV, columns: list[str] | None, *, packed_forest: bool
) -> Callable[[NDArray[np.float32]], NDArray[np.float64]] | None:
    """Specialize only a frozen binary forest with a single fitted sigmoid."""
    if type(artifact) is not CalibratedClassifierCV or len(artifact.calibrated_classifiers_) != 1:
        return None
    try:
        from sklearn.frozen import FrozenEstimator
    except ImportError:  # scikit-learn 1.5
        return None
    calibrated = artifact.calibrated_classifiers_[0]
    if type(calibrated.estimator) is not FrozenEstimator:
        return None
    forest = calibrated.estimator.estimator
    if (
        type(forest) is not RandomForestClassifier
        or forest.n_outputs_ != 1
        or not np.array_equal(forest.classes_, [0, 1])
        or calibrated.method != "sigmoid"
        or len(calibrated.calibrators) != 1
        or not columns
        or not np.array_equal(getattr(forest, "feature_names_in_", []), columns)
    ):
        return None
    # The binary response column and fitted calibrator are fixed. Keep
    # sklearn's own probability transform, including clipping at 0 and 1.
    transform = getattr(calibration, "_ensure_logits", None)
    if (
        packed_forest
        and sklearn_version.startswith("1.10.")
        and callable(transform)
        and np.array_equal(calibrated.classes, [0, 1])
        and sum(t.tree_.node_count for t in forest.estimators_) <= 500_000
        and max(t.tree_.max_depth for t in forest.estimators_) <= 32
    ):
        packed = _PackedForest(forest)
        sigmoid = calibrated.calibrators[0]

        def predict(values: NDArray[np.float32]) -> NDArray[np.float64]:
            raw = packed.predict_proba(values)
            logits = transform(raw[:, 1], response_method_name="predict_proba", method="sigmoid")
            positive = sigmoid.predict(logits[:, 0])
            return np.column_stack((1.0 - positive, positive))

        return predict

    # Keep sklearn's version-specific probability transforms and calibration
    # intact. Replace only the raw forest on a private copy.
    scorer = copy(artifact)
    calibrated = copy(calibrated)
    calibrated.estimator = _SerialForest(forest)
    scorer.calibrated_classifiers_ = [calibrated]
    return cast(Callable[[NDArray[np.float32]], NDArray[np.float64]], scorer.predict_proba)


class SklearnModel:
    def __init__(
        self,
        artifact: object,
        version: str,
        review: float,
        block: float,
        feature_columns: list[str] | None = None,
        *,
        packed_forest: bool = False,
    ) -> None:
        # Online scoring predicts one row per call. Avoid launching a joblib
        # thread pool per request while holding the database connection.
        self.batch_supported = False
        if isinstance(artifact, CalibratedClassifierCV):
            for calibrated in artifact.calibrated_classifiers_:
                estimator = calibrated.estimator
                forest = estimator
                if not isinstance(estimator, RandomForestClassifier):
                    forest = getattr(estimator, "estimator", None)  # FrozenEstimator
                if isinstance(forest, RandomForestClassifier) and forest.n_jobs == -1:
                    forest.n_jobs = 1
                    self.batch_supported = bool(feature_columns)
        self._packed_forest = packed_forest
        self._forest_predict = (
            _binary_forest_predictor(artifact, feature_columns, packed_forest=packed_forest)
            if self.batch_supported
            else None
        )
        self.artifact = artifact
        self.version = version
        self.review_threshold = review
        self.block_threshold = block
        self.feature_columns = feature_columns

    def predict_probability(self, features: dict[str, float]) -> float:
        return self.predict_rows([features])[0]

    def predict_rows(self, rows: list[dict[str, float]]) -> list[float]:
        columns = self.feature_columns or list(rows[0])
        if (
            self._forest_predict is not None
            and rows
            and (not self._packed_forest or len(rows) <= 64)
        ):
            values = np.asarray(
                [[row.get(name, 0.0) for name in columns] for row in rows], dtype=np.float32
            )
            if np.isfinite(values).all():
                return [float(row[1]) for row in self._forest_predict(values)]
        frame = pd.DataFrame([{name: row.get(name, 0.0) for name in columns} for row in rows])
        estimator = cast(ProbabilityEstimator, self.artifact)
        probabilities = estimator.predict_proba(frame)
        if len(probabilities) != len(rows):
            raise ValueError("Prediction count differs from input row count")
        return [float(row[1]) for row in probabilities]


class ConcurrentScorer:
    """Combine only rows already waiting behind an in-flight API prediction."""

    def __init__(self, model: SklearnModel) -> None:
        self.model = model
        self.version = model.version
        self.review_threshold = model.review_threshold
        self.block_threshold = model.block_threshold
        self._ready = Condition()
        self._busy = False
        self._pending: list[tuple[dict[str, float], Future[float]]] = []

    def predict_probability(self, features: dict[str, float]) -> float:
        ticket: Future[float] = Future()
        with self._ready:
            self._pending.append((features, ticket))
            self._ready.wait_for(lambda: ticket.done() or not self._busy)
            if ticket.done():
                return ticket.result()
            self._busy = True
            batch, self._pending = self._pending, []

        try:
            scores = self.model.predict_rows([row for row, _ in batch])
        except Exception as error:
            # Do not let one malformed row fail unrelated requests.
            if len(batch) == 1:
                ticket.set_exception(error)
            else:
                for row, future in batch:
                    try:
                        future.set_result(self.model.predict_probability(row))
                    except Exception as exc:
                        future.set_exception(exc)
        else:
            for (_, future), score in zip(batch, scores, strict=True):
                future.set_result(score)
        finally:
            with self._ready:
                self._busy = False
                self._ready.notify_all()
        return ticket.result()


def load_model(path: str, *, packed_forest: bool = False) -> ProbabilityModel:
    artifact_path = Path(path)
    if not artifact_path.exists():
        return HeuristicBootstrapModel()
    payload = joblib.load(artifact_path)
    if isinstance(payload, dict) and "model" in payload:
        return SklearnModel(
            payload["model"],
            str(payload.get("version", artifact_path.stem)),
            float(payload.get("review_threshold", 0.40)),
            float(payload.get("block_threshold", 0.70)),
            list(payload.get("feature_columns", [])) or None,
            packed_forest=packed_forest,
        )
    return SklearnModel(payload, artifact_path.stem, 0.40, 0.70)

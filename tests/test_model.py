from pathlib import Path

import joblib
import numpy as np
import pandas as pd
import pytest

from fraud_detection.model import SklearnModel, load_model


class NamedFeatureModel:
    def predict_proba(self, frame: pd.DataFrame) -> np.ndarray:
        assert list(frame.columns) == ["amount", "velocity"]
        return np.array([[0.2, 0.8]])


def test_packaged_model_preserves_named_feature_order(tmp_path: Path) -> None:
    artifact = tmp_path / "model.joblib"
    joblib.dump(
        {
            "model": NamedFeatureModel(),
            "version": "test-v1",
            "review_threshold": 0.2,
            "block_threshold": 0.6,
            "feature_columns": ["amount", "velocity"],
        },
        artifact,
    )
    model = load_model(str(artifact))
    assert model.predict_probability({"velocity": 4.0, "amount": 100.0}) == 0.8
    assert model.review_threshold == 0.2
    assert model.block_threshold == 0.6


@pytest.mark.parametrize("frozen", [False, True])
def test_single_row_calibrated_forest_preserves_probabilities(tmp_path: Path, frozen: bool) -> None:
    from sklearn.calibration import CalibratedClassifierCV
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.frozen import FrozenEstimator

    frame = pd.DataFrame({"amount": range(20)})
    labels = [0, 1] * 10
    forest = RandomForestClassifier(n_estimators=5, random_state=42, n_jobs=-1)
    base = FrozenEstimator(forest.fit(frame, labels)) if frozen else forest
    estimator = CalibratedClassifierCV(base, cv=2).fit(frame, labels)
    path = tmp_path / "forest.joblib"
    joblib.dump(estimator, path)
    model = load_model(str(path))
    assert isinstance(model, SklearnModel)
    assert isinstance(model.artifact, CalibratedClassifierCV)
    assert all(c.estimator.n_jobs == 1 for c in model.artifact.calibrated_classifiers_)
    expected = estimator.predict_proba(frame)[:, 1]
    actual = [model.predict_probability({"amount": float(i)}) for i in range(len(frame))]
    np.testing.assert_allclose(actual, expected, rtol=0, atol=1e-12)


@pytest.mark.parametrize("invalid", [False, True])
def test_concurrent_scoring_keeps_rows_and_failures_separate(invalid: bool) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic, sleep

    from fraud_detection.model import ConcurrentScorer

    started, release = Event(), Event()
    batches: list[int] = []

    class Estimator:
        def predict_proba(self, frame: pd.DataFrame) -> np.ndarray:
            batches.append(len(frame))
            if len(batches) == 1:
                started.set()
                assert release.wait(timeout=5)
            amounts = frame["amount"].to_numpy()
            if (amounts < 0).any():
                raise ValueError("bad amount")
            return np.column_stack((1 - amounts, amounts))

    scorer = ConcurrentScorer(SklearnModel(Estimator(), "v1", 0.2, 0.7, ["amount"]))
    with ThreadPoolExecutor(max_workers=4) as pool:
        first = pool.submit(scorer.predict_probability, {"amount": 0.1})
        assert started.wait(timeout=5)
        values = [0.9, -1.0 if invalid else 0.3, 0.6]
        pending = [pool.submit(scorer.predict_probability, {"amount": v}) for v in values]
        try:
            deadline = monotonic() + 3
            while monotonic() < deadline:
                with scorer._ready:
                    if len(scorer._pending) == len(values):
                        break
                sleep(0.001)
            else:
                pytest.fail("concurrent calls did not reach the queue")
        finally:
            release.set()
        assert first.result(timeout=5) == 0.1
        for value, future in zip(values, pending, strict=True):
            if value < 0:
                with pytest.raises(ValueError, match="bad amount"):
                    future.result(timeout=5)
            else:
                assert future.result(timeout=5) == value
    assert batches[:2] == [1, 3]
    assert scorer.predict_probability({"amount": 0.4}) == 0.4


@pytest.mark.parametrize("method", ["sigmoid", "isotonic"])
def test_frozen_forest_matches_sklearn_for_ordered_and_sparse_rows(method: str) -> None:
    from sklearn.calibration import CalibratedClassifierCV
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.frozen import FrozenEstimator

    rng = np.random.default_rng(42)
    frame = pd.DataFrame(rng.normal(size=(120, 3)), columns=["a", "b", "c"])
    labels = (frame.a + frame.b > 0).astype(int)
    forest = RandomForestClassifier(n_estimators=13, random_state=42, n_jobs=-1)
    estimator = CalibratedClassifierCV(
        FrozenEstimator(forest.fit(frame, labels)), method=method
    ).fit(frame, labels)
    model = SklearnModel(estimator, "test", 0.2, 0.6, list(frame.columns))
    assert (model._forest_predict is not None) == (method == "sigmoid")
    rows = [{"c": 0.42, "a": -0.2}, {}, *frame.to_dict("records")]
    expected = estimator.predict_proba(pd.DataFrame(rows, columns=frame.columns).fillna(0))[:, 1]
    np.testing.assert_array_equal(model.predict_rows(rows), expected)
    np.testing.assert_array_equal([model.predict_probability(row) for row in rows], expected)
    wrong_order = SklearnModel(estimator, "test", 0.2, 0.6, ["b", "a", "c"])
    assert wrong_order._forest_predict is None


def test_packed_forest_keeps_leaf_and_split_semantics() -> None:
    from sklearn.ensemble import RandomForestClassifier

    from fraud_detection.model import _PackedForest

    # Include both sides of exact float32 boundaries and a depth-zero tree.
    values = np.arange(32, dtype=np.float32).reshape(-1, 1)
    for training in (values, np.zeros_like(values)):
        forest = RandomForestClassifier(n_estimators=9, random_state=42, n_jobs=1)
        forest.fit(training, np.arange(32) % 2)
        splits = np.concatenate([tree.tree_.threshold for tree in forest.estimators_])
        points = splits.astype(np.float32)
        inputs = np.concatenate(
            [
                points,
                np.nextafter(points, np.float32(-np.inf)),
                np.nextafter(points, np.float32(np.inf)),
            ]
        ).reshape(-1, 1)
        np.testing.assert_array_equal(
            _PackedForest(forest).predict_proba(inputs), forest.predict_proba(inputs)
        )


@pytest.mark.parametrize("enabled", [False, True])
def test_frozen_forest_concurrent_batches_preserve_sklearn_scores(
    enabled: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from sklearn.calibration import CalibratedClassifierCV
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.frozen import FrozenEstimator

    frame = pd.DataFrame({"amount": np.arange(130, dtype=float)})
    labels = (frame.amount >= 60).astype(int)
    forest = RandomForestClassifier(n_estimators=11, random_state=42, n_jobs=-1)
    estimator = CalibratedClassifierCV(FrozenEstimator(forest.fit(frame, labels))).fit(
        frame, labels
    )
    from sklearn import __version__ as sklearn_version

    from fraud_detection.model import _PackedForest

    path = tmp_path / "frozen.joblib"
    joblib.dump({"model": estimator, "feature_columns": ["amount"]}, path)
    calls: list[int] = []
    original = _PackedForest.predict_proba

    def track(self: _PackedForest, values: np.ndarray) -> np.ndarray:
        calls.append(len(values))
        return original(self, values)

    monkeypatch.setattr(_PackedForest, "predict_proba", track)
    model = load_model(str(path), packed_forest=True) if enabled else load_model(str(path))
    assert isinstance(model, SklearnModel)
    forest.n_jobs = 1
    expected = estimator.predict_proba(frame)[:, 1]
    rows = [{"amount": float(i)} for i in range(len(frame))]
    with ThreadPoolExecutor(max_workers=4) as pool:
        batches = [rows[:1], rows[1:65], rows[65:]]
        futures = [pool.submit(model.predict_rows, batch) for batch in batches]
        actual = [value for future in futures for value in future.result(timeout=5)]
    np.testing.assert_array_equal(actual, expected)
    assert sorted(calls) == ([1, 64] if enabled and sklearn_version.startswith("1.10.") else [])

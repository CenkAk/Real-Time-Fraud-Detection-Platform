import pytest

from benchmarks.run import summarize


def test_stream_cohort_excludes_warmup_and_separates_drain_and_duplicates():
    rows = [
        dict(kind="sent", id="warm", t=0),
        dict(kind="received", id="warm", t=1.1, model="demo"),
        dict(kind="sent", id="a", t=1),
        dict(kind="sent", id="b", t=1.2),
        dict(kind="sent", id="c", t=1.3),
        dict(kind="received", id="a", t=1.5, model="demo"),
        dict(kind="failed", id="c", t=1.6),
        dict(kind="received", id="a", t=2, model="demo"),
        dict(kind="received", id="b", t=3.2, model="demo"),
    ]
    result = summarize(rows, 1, 2, "demo", "stream")
    assert result["counts"] == {
        "sent": 3,
        "received": 2,
        "in_window": 1,
        "window_outputs": 2,
        "lost": 1,
        "producer_errors": 1,
        "duplicates": 1,
    }
    assert result["latency_ms"]["p50"] == pytest.approx(1250)
    assert result["throughput_per_second"] == 1.0
    assert result["error_rate"] == pytest.approx(1 / 3)


def test_api_window_excludes_warmup_and_errors_from_latency():
    rows = [
        dict(kind="request", t=t, latency_ms=ms, error=error, model="demo")
        for t, ms, error in [(0, 10, None), (1, 20, None), (2, 99, "500"), (3, 50, None)]
    ]
    with pytest.raises(ValueError, match="Incomplete"):
        summarize(rows, 1, 2, "demo", "api")
    result = summarize([*rows, dict(kind="stop", t=4)], 1, 2, "demo", "api")
    assert result["counts"] == {"requests": 2, "errors": 1}
    assert result["latency_ms"] == {"p50": 20, "p95": 20, "p99": 20}
    assert result["error_rate"] == 0.5


@pytest.mark.parametrize("kind", ["request", "received"])
def test_reject_mixed_models(kind):
    with pytest.raises(ValueError, match="Unexpected scorer model"):
        summarize(
            [dict(kind=kind, error=None, model="bootstrap-heuristic")], 1, 2, "demo", "stream"
        )


def test_default_matrix(monkeypatch):
    from benchmarks import run

    observed = []
    monkeypatch.setattr("sys.argv", ["benchmarks.run", "--expect-model", "demo"])
    monkeypatch.setattr(
        run,
        "benchmark",
        lambda args, kind, level, repeat, root: observed.append(
            (kind, level, repeat, args.warmup, args.measure, args.seed)
        ),
    )
    run.main()
    assert observed == [
        (kind, level, repeat, 120, 300, 42)
        for kind in ("stream", "api")
        for level in (10, 50, 100)
        for repeat in (1, 2, 3)
    ]

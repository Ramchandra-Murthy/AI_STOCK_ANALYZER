from __future__ import annotations

import pandas as pd
import pytest

from services import resilient_market_data as market_data


@pytest.fixture(autouse=True)
def _isolated_market_cache(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("EROS_MARKET_CACHE_DIR", str(tmp_path / "market_cache"))
    market_data.clear_market_cache()
    yield
    market_data.clear_market_cache()


def _frame() -> pd.DataFrame:
    index = pd.date_range("2026-10-05", periods=3, freq="min")
    return pd.DataFrame(
        {
            "Open": [100.0, 101.0, 102.0],
            "High": [101.0, 102.0, 103.0],
            "Low": [99.0, 100.0, 101.0],
            "Close": [100.5, 101.5, 102.5],
            "Volume": [1000, 1100, 1200],
        },
        index=index,
    )


def test_download_symbol_frames_recovers_missing_symbols(monkeypatch) -> None:
    def fake_batch(tickers, **_kwargs):
        return (
            pd.concat(
                {"AAA.NS": _frame()},
                axis=1,
            )
            if "AAA.NS" in tickers
            else pd.DataFrame()
        )

    monkeypatch.setattr(market_data, "_download_batch", fake_batch)
    monkeypatch.setattr(market_data, "_download_single", lambda ticker, **_: _frame())

    frames, missing = market_data.download_symbol_frames(
        ["AAA.NS", "BBB.NS"],
        period="5d",
        interval="1m",
        batch_size=10,
    )

    assert set(frames) == {"AAA.NS", "BBB.NS"}
    assert missing == []


def test_download_market_frames_reports_unresolved_symbols(monkeypatch) -> None:
    monkeypatch.setattr(
        market_data,
        "_download_batch",
        lambda *_args, **_kwargs: pd.DataFrame(),
    )
    monkeypatch.setattr(
        market_data,
        "_download_single",
        lambda *_args, **_kwargs: pd.DataFrame(),
    )

    frames, diagnostics = market_data.download_market_frames(
        ["AAA.NS", "BBB.NS"],
        period="5d",
        interval="1m",
    )

    assert frames == {}
    assert diagnostics["requested"] == 2
    assert diagnostics["usable"] == 0
    assert diagnostics["coverage_pct"] == 0.0
    assert diagnostics["complete"] is False
    assert diagnostics["missing"] == ["AAA.NS", "BBB.NS"]


def test_download_batch_fails_fast_on_rate_limit(monkeypatch) -> None:
    calls = 0

    class FakeRateLimitError(RuntimeError):
        pass

    FakeRateLimitError.__name__ = "YFRateLimitError"

    def fail(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        raise FakeRateLimitError("Too Many Requests")

    monkeypatch.setattr(market_data.yf, "download", fail)
    monkeypatch.setattr(
        market_data, "sleep", lambda _s: (_ for _ in ()).throw(AssertionError("should not sleep"))
    )

    result = market_data._download_batch(
        ["^NSEI"],
        period="5d",
        interval="1m",
        auto_adjust=False,
        timeout=5.0,
        retries=2,
    )

    assert result.empty
    assert calls == 1


def test_previous_session_close_extracts_prior_day_last_bar() -> None:
    from modules.intraday import _previous_session_close

    index = pd.to_datetime(
        [
            "2026-10-05 09:15",
            "2026-10-05 15:29",
            "2026-10-06 09:15",
            "2026-10-06 10:00",
        ]
    )
    frame = pd.DataFrame({"Close": [100.0, 105.5, 106.0, 108.0]}, index=index)

    assert _previous_session_close(frame) == 105.5


def test_download_symbol_frames_reuses_parquet_cache(monkeypatch) -> None:
    batch_calls = 0

    def fake_batch(tickers, **_kwargs):
        nonlocal batch_calls
        batch_calls += 1
        return pd.concat({"AAA.NS": _frame()}, axis=1)

    monkeypatch.setattr(market_data, "_download_batch", fake_batch)
    monkeypatch.setattr(market_data, "_download_single", lambda *_a, **_k: pd.DataFrame())

    first, missing1 = market_data.download_symbol_frames(
        ["AAA.NS"], period="5d", interval="5m", cache_ttl_seconds=60.0
    )
    assert set(first) == {"AAA.NS"}
    assert missing1 == []
    assert batch_calls == 1

    # Clear in-memory cache to verify disk Parquet cache is actually hit.
    with market_data._CACHE_LOCK:
        market_data._MEMORY_CACHE.clear()

    second, missing2 = market_data.download_symbol_frames(
        ["AAA.NS"], period="5d", interval="5m", cache_ttl_seconds=60.0
    )
    assert set(second) == {"AAA.NS"}
    assert missing2 == []
    assert batch_calls == 1


def test_rate_limit_cooldown_skips_yahoo_and_serves_stale_cache(monkeypatch) -> None:
    batch_calls = 0

    class FakeRateLimitError(RuntimeError):
        pass

    FakeRateLimitError.__name__ = "YFRateLimitError"

    def seed_batch(tickers, **_kwargs):
        return pd.concat({"AAA.NS": _frame()}, axis=1)

    def fail_429(*_args, **_kwargs):
        nonlocal batch_calls
        batch_calls += 1
        raise FakeRateLimitError("Too Many Requests")

    monkeypatch.setattr(market_data, "_download_batch", seed_batch)
    frames, _ = market_data.download_symbol_frames(
        ["AAA.NS"], period="5d", interval="5m", cache_ttl_seconds=60.0
    )
    assert "AAA.NS" in frames

    # Trigger cooldown and verify Yahoo is skipped while stale cache is served.
    market_data._trigger_rate_limit_cooldown()
    assert market_data.rate_limit_cooldown_remaining() > 0

    monkeypatch.setattr(market_data, "_download_batch", fail_429)
    stale_frames, diagnostics = market_data.download_market_frames(
        ["AAA.NS"], period="5d", interval="5m", cache_ttl_seconds=0.0
    )
    assert "AAA.NS" in stale_frames
    assert diagnostics["usable"] == 1
    assert diagnostics["rate_limit_cooldown_seconds"] > 0
    assert batch_calls == 0

from __future__ import annotations

import pandas as pd

from services import resilient_market_data as market_data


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

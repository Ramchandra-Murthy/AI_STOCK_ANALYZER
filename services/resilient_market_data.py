"""Resilient Yahoo Finance market-data retrieval helpers.

These helpers keep provider failures explicit. They retry transient failures,
fall back to per-symbol retrieval for missing tickers, and never fabricate data.
They are intended for research/paper-trading workflows; Yahoo Finance is not an
exchange-tick execution feed.
"""

from __future__ import annotations

from collections.abc import Iterable
from time import sleep
from typing import Any

import pandas as pd
import yfinance as yf

DEFAULT_RETRIES = 2
DEFAULT_TIMEOUT = 12.0
RETRY_BACKOFF_SECONDS = 0.5


def _is_rate_limit_error(exc: Exception) -> bool:
    """Return True when Yahoo Finance signals HTTP 429 / rate limiting."""
    name = exc.__class__.__name__.lower()
    message = str(exc).lower()
    return "ratelimit" in name or "too many requests" in message or "429" in message


def _configure_yfinance() -> None:
    """Enable yfinance's built-in transient-network retry support when available."""
    try:
        yf.config.network.retries = max(
            int(getattr(yf.config.network, "retries", 0)),
            DEFAULT_RETRIES,
        )
    except (AttributeError, TypeError, ValueError):
        # Older yfinance versions may not expose the global config object.
        return


def _ticker_frame(history: pd.DataFrame | None, ticker: str) -> pd.DataFrame:
    """Extract one ticker from either supported yfinance column layout."""
    if history is None or history.empty:
        return pd.DataFrame()

    if not isinstance(history.columns, pd.MultiIndex):
        frame = history.copy()
    else:
        frame = pd.DataFrame()
        for level in range(history.columns.nlevels):
            if ticker in history.columns.get_level_values(level):
                frame = history.xs(ticker, axis=1, level=level).copy()
                break

    if frame.empty:
        return pd.DataFrame()

    frame = frame.loc[:, ~frame.columns.duplicated()].copy()
    if "Close" not in frame.columns:
        return pd.DataFrame()
    return frame.dropna(how="all").sort_index()


def _download_batch(
    tickers: list[str],
    *,
    period: str,
    interval: str,
    auto_adjust: bool,
    timeout: float,
    retries: int = DEFAULT_RETRIES,
) -> pd.DataFrame:
    """Download one batch with bounded retries and no hidden synthetic data."""
    _configure_yfinance()
    last_error: Exception | None = None

    retry_count = max(0, int(retries))
    for attempt in range(retry_count + 1):
        try:
            result = yf.download(
                tickers=tickers,
                period=period,
                interval=interval,
                auto_adjust=auto_adjust,
                progress=False,
                group_by="ticker",
                threads=len(tickers) > 1,
                timeout=timeout,
                repair=False,
            )
            if result is not None and not result.empty:
                return result
        except Exception as exc:
            last_error = exc
            if _is_rate_limit_error(exc):
                break

        if attempt < retry_count:
            sleep(RETRY_BACKOFF_SECONDS * (2**attempt))

    if last_error is not None:
        return pd.DataFrame()
    return pd.DataFrame()


def _download_single(
    ticker: str,
    *,
    period: str,
    interval: str,
    auto_adjust: bool,
    timeout: float,
) -> pd.DataFrame:
    """Recover one missing ticker through the direct Ticker.history endpoint."""
    _configure_yfinance()
    for attempt in range(DEFAULT_RETRIES + 1):
        try:
            result = yf.Ticker(ticker).history(
                period=period,
                interval=interval,
                auto_adjust=auto_adjust,
                timeout=timeout,
                repair=False,
                raise_errors=True,
            )
            frame = _ticker_frame(result, ticker)
            if not frame.empty:
                return frame
        except Exception as exc:
            if _is_rate_limit_error(exc):
                break
        if attempt < DEFAULT_RETRIES:
            sleep(RETRY_BACKOFF_SECONDS * (2**attempt))
    return pd.DataFrame()


def download_symbol_frames(
    tickers: Iterable[str],
    *,
    period: str,
    interval: str,
    auto_adjust: bool = False,
    batch_size: int = 10,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    recover_missing: bool = True,
) -> tuple[dict[str, pd.DataFrame], list[str]]:
    """Return usable ticker frames plus an explicit list of unresolved tickers."""
    symbols = list(dict.fromkeys(str(t).strip().upper() for t in tickers if str(t).strip()))
    if not symbols:
        return {}, []

    frames: dict[str, pd.DataFrame] = {}
    for start in range(0, len(symbols), max(1, int(batch_size))):
        chunk = symbols[start : start + max(1, int(batch_size))]
        history = _download_batch(
            chunk,
            period=period,
            interval=interval,
            auto_adjust=auto_adjust,
            timeout=timeout,
            retries=retries,
        )
        for ticker in chunk:
            frame = _ticker_frame(history, ticker)
            if not frame.empty:
                frames[ticker] = frame

    missing = [ticker for ticker in symbols if ticker not in frames]
    if recover_missing:
        for ticker in missing:
            frame = _download_single(
                ticker,
                period=period,
                interval=interval,
                auto_adjust=auto_adjust,
                timeout=timeout,
            )
            if not frame.empty:
                frames[ticker] = frame

    return frames, [ticker for ticker in symbols if ticker not in frames]


def download_market_frames(
    tickers: Iterable[str],
    *,
    period: str,
    interval: str,
    auto_adjust: bool = False,
    batch_size: int = 10,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    recover_missing: bool = True,
) -> tuple[dict[str, pd.DataFrame], dict[str, Any]]:
    """Download frames with diagnostics suitable for scanner health reporting."""
    symbols = list(dict.fromkeys(str(t).strip().upper() for t in tickers if str(t).strip()))
    frames, missing = download_symbol_frames(
        symbols,
        period=period,
        interval=interval,
        auto_adjust=auto_adjust,
        batch_size=batch_size,
        timeout=timeout,
        retries=retries,
        recover_missing=recover_missing,
    )
    return frames, {
        "requested": len(symbols),
        "usable": len(frames),
        "missing": missing,
        "coverage_pct": round(len(frames) / len(symbols) * 100, 1) if symbols else 100.0,
        "complete": not missing,
    }

"""Resilient Yahoo Finance market-data retrieval helpers.

These helpers keep provider failures explicit, cache valid frames locally
(memory + Parquet with interval-aware TTLs), fail fast with a cooldown on
HTTP 429 / YFRateLimitError, and never fabricate synthetic price data.
They are intended for research/paper-trading workflows; Yahoo Finance is not
an exchange-tick execution feed.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path
from threading import Lock
from time import monotonic, sleep, time
from typing import Any

import pandas as pd
import yfinance as yf

DEFAULT_RETRIES = 2
DEFAULT_TIMEOUT = 12.0
RETRY_BACKOFF_SECONDS = 0.5
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 120.0
INTRADAY_CACHE_TTL_SECONDS = 60.0
DAILY_CACHE_TTL_SECONDS = 1800.0

_CACHE_LOCK = Lock()
_MEMORY_CACHE: dict[str, tuple[float, pd.DataFrame]] = {}
_COOLDOWN_UNTIL: float = 0.0
_INTRADAY_INTERVALS = {"1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h"}


def _is_rate_limit_error(exc: Exception) -> bool:
    """Return True when Yahoo Finance signals HTTP 429 / rate limiting."""
    name = exc.__class__.__name__.lower()
    message = str(exc).lower()
    return "ratelimit" in name or "too many requests" in message or "429" in message


def _cooldown_duration() -> float:
    raw = os.getenv("EROS_RATE_LIMIT_COOLDOWN_SECONDS", "").strip()
    if raw:
        try:
            value = float(raw)
            if value >= 0:
                return value
        except ValueError:
            pass
    return DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS


def _trigger_rate_limit_cooldown() -> None:
    """Pause outbound Yahoo calls briefly after an HTTP 429 / rate limit."""
    global _COOLDOWN_UNTIL
    duration = _cooldown_duration()
    with _CACHE_LOCK:
        _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, monotonic() + duration)


def rate_limit_cooldown_remaining() -> float:
    """Return remaining seconds of the Yahoo rate-limit cooldown."""
    with _CACHE_LOCK:
        return max(0.0, _COOLDOWN_UNTIL - monotonic())


def clear_market_cache() -> None:
    """Clear in-memory cached frames and reset any active rate-limit cooldown."""
    global _COOLDOWN_UNTIL
    with _CACHE_LOCK:
        _MEMORY_CACHE.clear()
        _COOLDOWN_UNTIL = 0.0


def _cache_dir() -> Path:
    return Path(os.getenv("EROS_MARKET_CACHE_DIR", "data/market_cache"))


def _default_cache_ttl(interval: str) -> float:
    normalized = str(interval).strip().lower()
    return (
        INTRADAY_CACHE_TTL_SECONDS if normalized in _INTRADAY_INTERVALS else DAILY_CACHE_TTL_SECONDS
    )


def _safe_token(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(value).strip())


def _cache_key(ticker: str, period: str, interval: str, auto_adjust: bool) -> str:
    return (
        f"{_safe_token(ticker.upper())}__{_safe_token(period)}"
        f"__{_safe_token(interval)}__{int(bool(auto_adjust))}"
    )


def _read_cached_frame(key: str, *, max_age: float | None) -> pd.DataFrame | None:
    """Read a frame from memory or Parquet disk cache if age allows."""
    now = time()
    with _CACHE_LOCK:
        entry = _MEMORY_CACHE.get(key)
    if entry is not None:
        stored_at, frame = entry
        if max_age is None or (now - stored_at) <= max_age:
            return frame.copy()

    path = _cache_dir() / f"{key}.parquet"
    try:
        if not path.is_file():
            return None
        mtime = path.stat().st_mtime
        if max_age is not None and (now - mtime) > max_age:
            return None
        frame = pd.read_parquet(path)
        if frame.empty or "Close" not in frame.columns:
            return None
        with _CACHE_LOCK:
            _MEMORY_CACHE[key] = (mtime, frame)
        return frame.copy()
    except Exception:
        return None


def _write_cached_frame(key: str, frame: pd.DataFrame) -> None:
    """Persist a non-empty frame to memory and atomically to Parquet."""
    if frame is None or frame.empty or "Close" not in frame.columns:
        return
    clean = frame.copy()
    now = time()
    with _CACHE_LOCK:
        _MEMORY_CACHE[key] = (now, clean)

    directory = _cache_dir()
    path = directory / f"{key}.parquet"
    tmp_path = directory / f"{key}.{os.getpid()}.tmp.parquet"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        clean.to_parquet(tmp_path)
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception:
            pass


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
    if rate_limit_cooldown_remaining() > 0:
        return pd.DataFrame()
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
                _trigger_rate_limit_cooldown()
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
    if rate_limit_cooldown_remaining() > 0:
        return pd.DataFrame()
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
                _trigger_rate_limit_cooldown()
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
    cache_ttl_seconds: float | None = None,
) -> tuple[dict[str, pd.DataFrame], list[str]]:
    """Return usable ticker frames plus an explicit list of unresolved tickers.

    Fresh cache hits avoid outbound Yahoo calls. During an active HTTP 429
    cooldown or transient Yahoo failure, any stale cached frame is reused
    instead of dropping data.
    """
    symbols = list(dict.fromkeys(str(t).strip().upper() for t in tickers if str(t).strip()))
    if not symbols:
        return {}, []

    ttl = _default_cache_ttl(interval) if cache_ttl_seconds is None else max(0.0, cache_ttl_seconds)
    frames: dict[str, pd.DataFrame] = {}
    to_fetch: list[str] = []

    for ticker in symbols:
        if ttl > 0:
            cached = _read_cached_frame(
                _cache_key(ticker, period, interval, auto_adjust),
                max_age=ttl,
            )
            if cached is not None:
                frames[ticker] = cached
                continue
        to_fetch.append(ticker)

    if to_fetch and rate_limit_cooldown_remaining() <= 0:
        for start in range(0, len(to_fetch), max(1, int(batch_size))):
            if rate_limit_cooldown_remaining() > 0:
                break
            chunk = to_fetch[start : start + max(1, int(batch_size))]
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
                    _write_cached_frame(
                        _cache_key(ticker, period, interval, auto_adjust),
                        frame,
                    )

        missing = [ticker for ticker in symbols if ticker not in frames]
        if recover_missing and rate_limit_cooldown_remaining() <= 0:
            for ticker in missing:
                if rate_limit_cooldown_remaining() > 0:
                    break
                frame = _download_single(
                    ticker,
                    period=period,
                    interval=interval,
                    auto_adjust=auto_adjust,
                    timeout=timeout,
                )
                if not frame.empty:
                    frames[ticker] = frame
                    _write_cached_frame(
                        _cache_key(ticker, period, interval, auto_adjust),
                        frame,
                    )

    # Stale-cache fallback for any ticker still missing (e.g. during 429 cooldown).
    for ticker in symbols:
        if ticker not in frames:
            stale = _read_cached_frame(
                _cache_key(ticker, period, interval, auto_adjust),
                max_age=None,
            )
            if stale is not None:
                frames[ticker] = stale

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
    cache_ttl_seconds: float | None = None,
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
        cache_ttl_seconds=cache_ttl_seconds,
    )
    cooldown = round(rate_limit_cooldown_remaining(), 1)
    return frames, {
        "requested": len(symbols),
        "usable": len(frames),
        "missing": missing,
        "coverage_pct": round(len(frames) / len(symbols) * 100, 1) if symbols else 100.0,
        "complete": not missing,
        "rate_limit_cooldown_seconds": cooldown,
    }

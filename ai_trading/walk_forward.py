"""Walk-forward backtesting for the leakage-safe AI trading model."""

from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

from ai_trading.ml_model import (
    make_training_dataset,
    predict_latest,
    train_model,
)


@dataclass(frozen=True)
class BacktestResult:
    """Summary statistics for AI and benchmark strategies."""

    total_return: float
    max_drawdown: float
    trades: int
    win_rate: float
    profit_factor: float | None
    final_equity: float
    buy_and_hold_return: float
    majority_class_return: float
    majority_class_trades: int
    majority_class_win_rate: float
    majority_class_profit_factor: float | None
    sharpe_ratio: float | None = None
    exposure_pct: float = 0.0
    brier_score: float | None = None
    avg_net_return: float = 0.0


def _sharpe_ratio(returns: pd.Series, horizon: int) -> float | None:
    """Calculate annualized Sharpe ratio (zero risk-free baseline) for period returns."""
    if len(returns) < 2:
        return None
    std = float(returns.std(ddof=1))
    if not math.isfinite(std) or std <= 0.0:
        return None
    periods_per_year = 252.0 / max(horizon, 1)
    sharpe = (float(returns.mean()) / std) * math.sqrt(periods_per_year)
    return sharpe if math.isfinite(sharpe) else None


def _profit_factor(returns: pd.Series) -> float | None:
    """Calculate profit factor from a series of net trade returns."""
    profits = float(returns[returns > 0.0].sum())
    losses = float(-returns[returns < 0.0].sum())

    if math.isclose(losses, 0.0, abs_tol=1e-12):
        return None

    return profits / losses


def walk_forward_backtest(
    frame: pd.DataFrame,
    *,
    horizon: int = 5,
    threshold: float = 0.01,
    long_probability: float = 0.55,
    short_probability: float = 0.45,
    initial_train: int = 100,
    transaction_cost_bps: float = 10.0,
    long_only: bool = False,
    regularization: float = 1.0,
    class_weight: str | None = None,
    min_train_accuracy: float = 0.0,
    volatility_target: float | None = None,
) -> tuple[pd.DataFrame, BacktestResult]:
    """Run an expanding-window, non-overlapping ML backtest.

    Execution convention:
      Signal: after the close of session T.
      Entry:  Open of session T+1.
      Exit:   Open of session T+horizon+1.

    transaction_cost_bps is the assumed cost per side.
    A value of 10 means 10 basis points on entry and 10 on exit.

    Compares:
      1. AI model predictions.
      2. Buy-and-hold over the fixed scheduled test period.
      3. A majority-class directional baseline.

    The majority-class baseline uses only historical labels available
    before each prediction date.
    """
    if horizon < 1:
        raise ValueError("horizon must be at least 1")
    if not 0.5 <= long_probability <= 1.0:
        raise ValueError("long_probability must be between 0.5 and 1.0")
    if not 0.0 <= short_probability <= 0.5:
        raise ValueError("short_probability must be between 0.0 and 0.5")
    if short_probability >= long_probability:
        raise ValueError("short_probability must be below long_probability")
    if initial_train < 30:
        raise ValueError("initial_train must be at least 30")
    if transaction_cost_bps < 0:
        raise ValueError("transaction_cost_bps must be non-negative")
    if regularization <= 0 or not math.isfinite(regularization):
        raise ValueError("regularization must be a positive finite number")
    if not 0.0 <= min_train_accuracy <= 1.0:
        raise ValueError("min_train_accuracy must be between 0.0 and 1.0")
    if volatility_target is not None and (
        volatility_target <= 0 or not math.isfinite(volatility_target)
    ):
        raise ValueError("volatility_target must be a positive finite number")
    if "Open" not in frame.columns:
        raise ValueError("frame must contain an Open column")
    if "Close" not in frame.columns:
        raise ValueError("frame must contain a Close column")
    if not frame.index.is_unique:
        raise ValueError("frame index must be unique")
    if not frame.index.is_monotonic_increasing:
        raise ValueError("frame must be sorted in chronological order")

    if len(frame) <= initial_train + horizon + 1:
        raise ValueError("not enough rows for the requested backtest")

    open_price = pd.to_numeric(frame["Open"], errors="coerce")
    close_price = pd.to_numeric(frame["Close"], errors="coerce")
    daily_returns = close_price.where(close_price > 0.0).pct_change(fill_method=None)
    rows: list[dict[str, object]] = []

    # The exit must be available at prediction_index + horizon + 1.
    # range() has an exclusive upper bound.
    scheduled_indices = list(range(initial_train, len(frame) - horizon - 1, horizon))

    if not scheduled_indices:
        raise ValueError("no scheduled prediction windows are available")

    round_trip_cost = (2.0 * transaction_cost_bps) / 10000.0

    for prediction_index in scheduled_indices:
        # Training excludes the current prediction session.
        train_frame = frame.iloc[:prediction_index].copy()

        # Features include all information through today's close.
        prediction_frame = frame.iloc[: prediction_index + 1].copy()

        try:
            _, historical_labels = make_training_dataset(
                train_frame,
                horizon=horizon,
                threshold=threshold,
            )

            if historical_labels.empty:
                continue

            majority_class = int(historical_labels.mode().iloc[0])

            train_kwargs: dict[str, object] = {}
            if not math.isclose(regularization, 1.0, rel_tol=1e-9, abs_tol=1e-12):
                train_kwargs["regularization"] = regularization
            if class_weight is not None:
                train_kwargs["class_weight"] = class_weight

            model, validation = train_model(
                train_frame,
                horizon=horizon,
                threshold=threshold,
                test_fraction=0.2,
                refit_on_all=True,
                **train_kwargs,  # type: ignore[arg-type]
            )

            prediction = predict_latest(model, prediction_frame)

        except (TypeError, ValueError, KeyError):
            continue

        probability = float(prediction["probability_up"])

        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            continue

        quality_ok = (
            min_train_accuracy <= 0.0
            or validation is None
            or validation.accuracy >= min_train_accuracy
        )
        if not quality_ok:
            signal = "FLAT"
            direction = 0.0
        elif probability >= long_probability:
            signal = "LONG"
            direction = 1.0
        elif not long_only and probability <= short_probability:
            signal = "SHORT"
            direction = -1.0
        else:
            signal = "FLAT"
            direction = 0.0

        position_size = 0.0
        if signal != "FLAT":
            position_size = 1.0
            if volatility_target is not None:
                realized_window = daily_returns.iloc[: prediction_index + 1].dropna().tail(20)
                if len(realized_window) >= 10:
                    realized_vol = float(realized_window.std(ddof=1)) * math.sqrt(252.0)
                    if math.isfinite(realized_vol) and realized_vol > 0.0:
                        position_size = min(1.0, volatility_target / realized_vol)

        if majority_class == 1:
            majority_signal = "LONG"
            majority_direction = 1.0
        else:
            majority_signal = "SHORT"
            majority_direction = -1.0

        # Signal at T close; execution starts at T+1 open.
        entry_bar_index = prediction_index + 1
        exit_bar_index = prediction_index + horizon + 1

        entry = float(open_price.iloc[entry_bar_index])
        exit_price = float(open_price.iloc[exit_bar_index])

        if (
            not math.isfinite(entry)
            or not math.isfinite(exit_price)
            or entry <= 0.0
            or exit_price <= 0.0
        ):
            continue

        underlying_return = exit_price / entry - 1.0

        gross_return = direction * position_size * underlying_return
        cost = round_trip_cost * position_size if direction else 0.0
        net_return = gross_return - cost

        majority_gross_return = majority_direction * underlying_return
        majority_cost = round_trip_cost
        majority_net_return = majority_gross_return - majority_cost

        rows.append(
            {
                "prediction_index": frame.index[prediction_index],
                "entry_index": frame.index[entry_bar_index],
                "exit_index": frame.index[exit_bar_index],
                "prediction_bar_index": prediction_index,
                "entry_bar_index": entry_bar_index,
                "exit_bar_index": exit_bar_index,
                "signal": signal,
                "position_size": position_size,
                "probability_up": probability,
                "entry_price": entry,
                "exit_price": exit_price,
                "gross_return": gross_return,
                "transaction_cost": cost,
                "net_return": net_return,
                "majority_signal": majority_signal,
                "majority_gross_return": majority_gross_return,
                "majority_transaction_cost": majority_cost,
                "majority_net_return": majority_net_return,
            }
        )

    trades = pd.DataFrame(rows)

    if trades.empty:
        raise ValueError(
            "no valid walk-forward predictions were produced; "
            "check history length, label distribution and model validation"
        )

    # AI strategy equity curve. FLAT windows have zero return.
    trades["equity"] = (1.0 + trades["net_return"]).cumprod()

    running_peak = trades["equity"].cummax()
    trades["drawdown"] = trades["equity"] / running_peak - 1.0

    # Majority-class strategy equity curve.
    trades["majority_equity"] = (1.0 + trades["majority_net_return"]).cumprod()

    active = trades[trades["signal"] != "FLAT"]
    majority_returns = trades["majority_net_return"]

    # Fixed buy-and-hold dates: these depend on the scheduled test
    # period, not on which AI model predictions happened to succeed.
    first_prediction_index = scheduled_indices[0]
    last_prediction_index = scheduled_indices[-1]

    buy_hold_entry_index = first_prediction_index + 1
    buy_hold_exit_index = last_prediction_index + horizon + 1

    buy_hold_entry = float(open_price.iloc[buy_hold_entry_index])
    buy_hold_exit = float(open_price.iloc[buy_hold_exit_index])

    if (
        not math.isfinite(buy_hold_entry)
        or not math.isfinite(buy_hold_exit)
        or buy_hold_entry <= 0.0
        or buy_hold_exit <= 0.0
    ):
        raise ValueError("invalid prices for fixed buy-and-hold period")

    buy_hold_gross_return = buy_hold_exit / buy_hold_entry - 1.0
    buy_and_hold_return = buy_hold_gross_return - round_trip_cost

    winners = active[active["net_return"] > 0.0]
    underlying_up = (trades["exit_price"] / trades["entry_price"] - 1.0 > 0.0).astype(float)
    brier_score = float(((trades["probability_up"] - underlying_up) ** 2).mean())

    result = BacktestResult(
        total_return=float(trades["equity"].iloc[-1] - 1.0),
        max_drawdown=float(trades["drawdown"].min()),
        trades=len(active),
        win_rate=(float(len(winners) / len(active)) if not active.empty else 0.0),
        profit_factor=_profit_factor(active["net_return"]),
        final_equity=float(trades["equity"].iloc[-1]),
        buy_and_hold_return=float(buy_and_hold_return),
        majority_class_return=float(trades["majority_equity"].iloc[-1] - 1.0),
        majority_class_trades=len(trades),
        majority_class_win_rate=float((majority_returns > 0.0).mean()),
        majority_class_profit_factor=_profit_factor(majority_returns),
        sharpe_ratio=_sharpe_ratio(trades["net_return"], horizon),
        exposure_pct=float(len(active) / len(trades) * 100.0),
        brier_score=brier_score,
        avg_net_return=float(active["net_return"].mean()) if not active.empty else 0.0,
    )

    return trades, result


"""Walk-forward backtesting for the leakage-safe AI trading model."""

from __future__ import annotations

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


def _profit_factor(returns: pd.Series) -> float | None:
    """Calculate profit factor from a series of net trade returns."""
    profits = float(returns[returns > 0.0].sum())
    losses = float(-returns[returns < 0.0].sum())

    if losses == 0.0:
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
) -> tuple[pd.DataFrame, BacktestResult]:
    """Run an expanding-window, non-overlapping ML backtest.

    Compares:
    1. AI model predictions.
    2. Buy-and-hold over the test period.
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
    if "Close" not in frame.columns:
        raise ValueError("frame must contain a Close column")
    if not frame.index.is_unique:
        raise ValueError("frame index must be unique")
    if not frame.index.is_monotonic_increasing:
        raise ValueError("frame must be sorted in chronological order")

    close = pd.to_numeric(frame["Close"], errors="coerce")
    rows: list[dict[str, object]] = []

    for prediction_index in range(initial_train, len(frame) - horizon, horizon):
        # Training excludes the current prediction bar.
        train_frame = frame.iloc[:prediction_index].copy()

        # Prediction features include the current entry bar.
        prediction_frame = frame.iloc[: prediction_index + 1].copy()

        try:
            # All labels in this dataset have fully observed future horizons.
            _, historical_labels = make_training_dataset(
                train_frame,
                horizon=horizon,
                threshold=threshold,
            )

            if historical_labels.empty:
                continue

            majority_class = int(historical_labels.mode().iloc[0])

            model, _ = train_model(
                train_frame,
                horizon=horizon,
                threshold=threshold,
                test_fraction=0.2,
                refit_on_all=True,
            )

            prediction = predict_latest(model, prediction_frame)

        except (TypeError, ValueError, KeyError):
            continue

        probability = float(prediction["probability_up"])

        if not 0.0 <= probability <= 1.0:
            continue

        if probability >= long_probability:
            signal = "LONG"
            direction = 1.0
        elif probability <= short_probability:
            signal = "SHORT"
            direction = -1.0
        else:
            signal = "FLAT"
            direction = 0.0

        # Majority-class benchmark: predict the most frequent
        # historical target class at this prediction date.
        if majority_class == 1:
            majority_signal = "LONG"
            majority_direction = 1.0
        else:
            majority_signal = "SHORT"
            majority_direction = -1.0

        entry = float(close.iloc[prediction_index])
        exit_price = float(close.iloc[prediction_index + horizon])

        if (
            not pd.notna(entry)
            or not pd.notna(exit_price)
            or entry <= 0.0
            or exit_price <= 0.0
        ):
            continue

        gross_return = (
            direction * (exit_price / entry - 1.0) if direction else 0.0
        )

        cost = (
            (2.0 * transaction_cost_bps) / 10000.0
            if direction
            else 0.0
        )

        net_return = gross_return - cost

        majority_gross_return = (
            majority_direction * (exit_price / entry - 1.0)
        )
        majority_cost = (2.0 * transaction_cost_bps) / 10000.0
        majority_net_return = majority_gross_return - majority_cost

        rows.append(
            {
                "entry_index": frame.index[prediction_index],
                "exit_index": frame.index[prediction_index + horizon],
                "signal": signal,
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
        raise ValueError("no valid walk-forward trades were produced")

    # AI strategy equity curve.
    trades["equity"] = (1.0 + trades["net_return"]).cumprod()

    running_peak = trades["equity"].cummax()
    trades["drawdown"] = trades["equity"] / running_peak - 1.0

    # Majority-class strategy equity curve.
    trades["majority_equity"] = (
        1.0 + trades["majority_net_return"]
    ).cumprod()

    active = trades[trades["signal"] != "FLAT"]
    majority_returns = trades["majority_net_return"]

    # Buy-and-hold: one entry at the first test entry and one exit
    # at the final test exit, with one round-trip cost.
    buy_hold_entry = float(trades["entry_price"].iloc[0])
    buy_hold_exit = float(trades["exit_price"].iloc[-1])

    buy_hold_gross_return = buy_hold_exit / buy_hold_entry - 1.0
    buy_hold_cost = (2.0 * transaction_cost_bps) / 10000.0
    buy_and_hold_return = buy_hold_gross_return - buy_hold_cost

    winners = active[active["net_return"] > 0.0]

    result = BacktestResult(
        total_return=float(trades["equity"].iloc[-1] - 1.0),
        max_drawdown=float(trades["drawdown"].min()),
        trades=len(active),
        win_rate=(
            float(len(winners) / len(active))
            if not active.empty
            else 0.0
        ),
        profit_factor=_profit_factor(active["net_return"]),
        final_equity=float(trades["equity"].iloc[-1]),
        buy_and_hold_return=float(buy_and_hold_return),
        majority_class_return=float(
            trades["majority_equity"].iloc[-1] - 1.0
        ),
        majority_class_trades=len(trades),
        majority_class_win_rate=float(
            (majority_returns > 0.0).mean()
        ),
        majority_class_profit_factor=_profit_factor(majority_returns),
    )

    return trades, result

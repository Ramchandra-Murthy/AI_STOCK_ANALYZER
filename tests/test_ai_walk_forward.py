"""Tests for the leakage-safe AI walk-forward backtester."""

from unittest.mock import patch

import numpy as np
import pandas as pd

import ai_trading.walk_forward as walk_forward_module
from ai_trading.walk_forward import walk_forward_backtest


def _market_frame(rows: int = 240) -> pd.DataFrame:
    rng = np.random.default_rng(123)
    returns = rng.normal(0.0008, 0.015, rows)
    close = 100.0 * np.exp(np.cumsum(returns))
    open_price = close * (1.0 + rng.normal(0.0, 0.003, rows))

    return pd.DataFrame(
        {
            "Open": open_price,
            "High": np.maximum(open_price, close) * 1.01,
            "Low": np.minimum(open_price, close) * 0.99,
            "Close": close,
            "Volume": rng.integers(900_000, 1_100_000, rows),
        },
        index=pd.bdate_range("2025-01-01", periods=rows),
    )


def test_walk_forward_backtest_has_non_overlapping_trades() -> None:
    frame = _market_frame()

    trades, result = walk_forward_backtest(
        frame,
        horizon=5,
        threshold=0.0,
        initial_train=100,
    )

    assert not trades.empty
    assert result.trades == int((trades["signal"] != "FLAT").sum())
    assert result.final_equity > 0.0
    assert result.max_drawdown <= 0.0
    assert 0.0 <= result.win_rate <= 1.0

    assert result.majority_class_trades == len(trades)
    assert 0.0 <= result.majority_class_win_rate <= 1.0
    assert "majority_signal" in trades.columns
    assert "majority_net_return" in trades.columns
    assert "majority_equity" in trades.columns

    assert result.final_equity == trades["equity"].iloc[-1]
    assert result.majority_class_return == (trades["majority_equity"].iloc[-1] - 1.0)

    assert isinstance(result.buy_and_hold_return, float)

    entries = pd.to_datetime(trades["entry_index"])
    exits = pd.to_datetime(trades["exit_index"])

    if len(entries) > 1:
        assert all(entries.iloc[i] >= exits.iloc[i - 1] for i in range(1, len(entries)))


def test_backtest_uses_next_open_entry_and_horizon_exit() -> None:
    frame = _market_frame()
    horizon = 5

    trades, _ = walk_forward_backtest(
        frame,
        horizon=horizon,
        threshold=0.0,
        initial_train=100,
    )

    first = trades.iloc[0]

    prediction_index = int(first["prediction_bar_index"])
    entry_index = prediction_index + 1
    exit_index = prediction_index + horizon + 1

    assert first["prediction_index"] == frame.index[prediction_index]
    assert first["entry_index"] == frame.index[entry_index]
    assert first["exit_index"] == frame.index[exit_index]

    assert first["entry_price"] == frame["Open"].iloc[entry_index]
    assert first["exit_price"] == frame["Open"].iloc[exit_index]


def test_backtest_respects_transaction_costs() -> None:
    frame = _market_frame()

    _, free_result = walk_forward_backtest(
        frame,
        horizon=5,
        threshold=0.0,
        initial_train=100,
        transaction_cost_bps=0.0,
    )

    _, costly_result = walk_forward_backtest(
        frame,
        horizon=5,
        threshold=0.0,
        initial_train=100,
        transaction_cost_bps=20.0,
    )

    assert costly_result.final_equity <= free_result.final_equity
    assert costly_result.majority_class_return <= free_result.majority_class_return
    assert costly_result.buy_and_hold_return <= free_result.buy_and_hold_return


def test_prediction_is_aligned_to_next_session_open_without_leakage() -> None:
    frame = _market_frame()
    training_lengths: list[int] = []
    prediction_frames: list[pd.DataFrame] = []

    def fake_train_model(
        train_frame: pd.DataFrame,
        *,
        horizon: int,
        threshold: float,
        test_fraction: float,
        refit_on_all: bool,
    ) -> tuple[object, None]:
        assert horizon == 5
        assert threshold == 0.0
        assert test_fraction == 0.2
        assert refit_on_all is True
        assert "Open" in train_frame.columns

        training_lengths.append(len(train_frame))
        return object(), None

    def fake_predict_latest(
        model: object,
        prediction_frame: pd.DataFrame,
    ) -> dict[str, float | str]:
        prediction_frames.append(prediction_frame.copy())

        return {
            "probability_up": 0.6,
            "confidence": 0.2,
            "signal": "LONG",
        }

    with (
        patch.object(
            walk_forward_module,
            "train_model",
            side_effect=fake_train_model,
        ),
        patch.object(
            walk_forward_module,
            "predict_latest",
            side_effect=fake_predict_latest,
        ),
    ):
        trades, _ = walk_forward_backtest(
            frame,
            horizon=5,
            threshold=0.0,
            initial_train=100,
        )

    assert training_lengths
    assert prediction_frames

    assert training_lengths[0] == 100
    assert len(prediction_frames[0]) == 101

    # Prediction uses information through the close of session 100.
    assert prediction_frames[0].index[-1] == frame.index[100]
    assert prediction_frames[0].index[-1] not in frame.iloc[:100].index

    # Execution is on the next session's open, not the signal-day close.
    assert trades.iloc[0]["prediction_index"] == frame.index[100]
    assert trades.iloc[0]["entry_index"] == frame.index[101]
    assert trades.iloc[0]["entry_price"] == frame["Open"].iloc[101]


def test_long_only_and_risk_controls_produce_bounded_sizes_and_metrics() -> None:
    frame = _market_frame(rows=260)

    trades, result = walk_forward_backtest(
        frame,
        horizon=5,
        threshold=0.0,
        initial_train=100,
        long_only=True,
        regularization=0.25,
        min_train_accuracy=0.0,
        volatility_target=0.15,
    )

    assert "SHORT" not in set(trades["signal"])
    assert ((trades["position_size"] >= 0.0) & (trades["position_size"] <= 1.0)).all()
    assert 0.0 <= result.exposure_pct <= 100.0
    assert result.brier_score is not None and 0.0 <= result.brier_score <= 1.0
    assert result.sharpe_ratio is None or np.isfinite(result.sharpe_ratio)


def test_min_train_accuracy_gate_abstains_when_unmet() -> None:
    frame = _market_frame(rows=200)

    trades, result = walk_forward_backtest(
        frame,
        horizon=5,
        threshold=0.0,
        initial_train=100,
        min_train_accuracy=1.0,
    )

    assert (trades["signal"] == "FLAT").all()
    assert result.trades == 0
    assert result.exposure_pct == 0.0
    assert result.total_return == 0.0

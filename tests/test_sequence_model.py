import numpy as np
import pandas as pd
import pytest

from ai_trading.sequence_model import (
    make_sequences,
    predict_sequence,
    train_sequence_model,
)


def _frame() -> pd.DataFrame:
    index = pd.date_range("2020-01-01", periods=220, freq="D")
    close = np.array(
        [100.0 + (i % 40) * 2 if i % 80 < 40 else 100.0 - (i % 40) * 2 for i in range(220)]
    )
    open_price = close * (1 + 0.001 * np.sin(np.arange(220)))
    high = np.maximum(open_price, close) * 1.01
    low = np.minimum(open_price, close) * 0.99
    volume = [1000.0 + i * 10 for i in range(220)]

    return pd.DataFrame(
        {
            "Open": open_price,
            "High": high,
            "Low": low,
            "Close": close,
            "Volume": volume,
        },
        index=index,
    )


def test_make_sequences_shape() -> None:
    x, y = make_sequences(_frame(), sequence_length=20, horizon=5)
    assert x.ndim == 3
    assert x.shape[1:] == (20, 6)
    assert len(x) == len(y)


def test_train_sequence_model_uses_chronological_validation() -> None:
    trained, validation = train_sequence_model(_frame(), sequence_length=20)
    assert "model" in trained
    assert validation.train_samples > validation.test_samples
    assert 0.0 <= validation.accuracy <= 1.0


def test_predict_sequence_returns_bounded_probability() -> None:
    trained, _ = train_sequence_model(_frame(), sequence_length=20)
    prediction = predict_sequence(trained, _frame(), sequence_length=20)
    assert 0.0 <= prediction["probability_up"] <= 1.0
    assert 0.0 <= prediction["confidence"] <= 1.0
    assert prediction["signal"] in {"LONG", "SHORT"}


def test_invalid_sequence_length() -> None:
    with pytest.raises(ValueError):
        make_sequences(_frame(), sequence_length=1)


def test_train_sequence_saves_scaler_and_purges_horizon() -> None:
    from ai_trading.ml_model import make_training_dataset

    frame = _frame()
    seq_len = 20
    horizon = 5
    test_fraction = 0.2
    trained, validation = train_sequence_model(
        frame,
        sequence_length=seq_len,
        horizon=horizon,
        threshold=0.0,
        test_fraction=test_fraction,
    )
    assert "scaler" in trained
    assert trained["sequence_length"] == seq_len

    features, _ = make_training_dataset(frame, horizon=horizon, threshold=0.0)
    total_sequences = len(features) - seq_len + 1
    split = max(1, int(total_sequences * (1.0 - test_fraction)))
    assert validation.train_samples == split - horizon
    assert validation.test_samples == total_sequences - split


def test_predict_sequence_reuses_scaler_on_latest_window() -> None:
    from ai_trading.features import build_features

    frame = _frame()
    seq_len = 20
    trained, _ = train_sequence_model(frame, sequence_length=seq_len, horizon=5)
    latest_window = build_features(frame).iloc[-seq_len:]
    scaled = trained["scaler"].transform(latest_window)
    expected_prob = float(trained["model"].predict_proba(scaled.reshape(1, -1))[0, 1])

    prediction = predict_sequence(trained, frame)
    assert prediction["probability_up"] == pytest.approx(expected_prob)

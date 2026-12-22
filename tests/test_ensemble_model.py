import numpy as np
import pandas as pd
import pytest

from ai_trading.ensemble_model import predict_ensemble, train_ensemble


def _frame() -> pd.DataFrame:
    index = pd.date_range("2020-01-01", periods=200, freq="D")
    close = np.array(
        [100.0 + (i % 40) * 2 if i % 80 < 40 else 100.0 - (i % 40) * 2 for i in range(200)]
    )
    open_price = close * (1 + 0.001 * np.sin(np.arange(200)))
    high = np.maximum(open_price, close) * 1.01
    low = np.minimum(open_price, close) * 0.99
    volume = [1000.0 + i * 10 for i in range(200)]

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


def test_train_ensemble_uses_chronological_validation() -> None:
    models, validation = train_ensemble(_frame(), horizon=5, test_fraction=0.2)
    assert set(models) == {"logistic_regression", "random_forest"}
    assert validation.train_samples > validation.test_samples
    assert 0.0 <= validation.accuracy <= 1.0


def test_predict_ensemble_returns_bounded_probability() -> None:
    models, _ = train_ensemble(_frame(), horizon=5)
    prediction = predict_ensemble(models, _frame())
    assert 0.0 <= prediction["probability_up"] <= 1.0
    assert 0.0 <= prediction["confidence"] <= 1.0
    assert prediction["signal"] in {"LONG", "SHORT"}


def test_invalid_inputs_are_rejected() -> None:
    with pytest.raises(ValueError):
        train_ensemble(_frame(), test_fraction=0.05)


def test_train_ensemble_purges_horizon_before_test_window() -> None:
    from ai_trading.ml_model import make_training_dataset

    frame = _frame()
    horizon = 5
    test_fraction = 0.2
    _, validation = train_ensemble(
        frame, horizon=horizon, threshold=0.0, test_fraction=test_fraction
    )
    features, _ = make_training_dataset(frame, horizon=horizon, threshold=0.0)
    split = max(1, int(len(features) * (1.0 - test_fraction)))
    assert validation.train_samples == split - horizon
    assert validation.test_samples == len(features) - split


def test_predict_ensemble_uses_latest_bar() -> None:
    from ai_trading.features import build_features

    frame = _frame()
    models, _ = train_ensemble(frame, horizon=5)
    latest_row = build_features(frame).iloc[[-1]]
    expected_prob = sum(
        float(model.predict_proba(latest_row)[:, 1][0]) for model in models.values()
    ) / len(models)
    prediction = predict_ensemble(models, frame)
    assert prediction["probability_up"] == pytest.approx(expected_prob)

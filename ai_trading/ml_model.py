"""Leakage-safe machine-learning model for AI trading intelligence.

Signals are generated after a completed daily close.
Training labels represent an entry at the next session's open
and an exit at the open after the specified holding horizon.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from ai_trading.features import build_features

FEATURE_COLUMNS = [
    "return_1",
    "return_5",
    "return_20",
    "ema_gap",
    "volatility_20",
    "volume_ratio",
]


@dataclass(frozen=True)
class ModelValidation:
    """Metrics and sample counts for a chronological validation split."""

    accuracy: float
    roc_auc: float | None
    train_samples: int
    test_samples: int
    positive_rate: float


def make_training_dataset(
    frame: pd.DataFrame,
    *,
    horizon: int = 5,
    threshold: float = 0.01,
) -> tuple[pd.DataFrame, pd.Series]:
    """Build labels using next-session-open execution.

    At signal date t:
      Entry = Open[t + 1]
      Exit  = Open[t + horizon + 1]

    The features at t use information available at the close of t.
    """
    if horizon < 1:
        raise ValueError("horizon must be at least 1")
    if threshold < 0:
        raise ValueError("threshold must be non-negative")
    if "Open" not in frame.columns:
        raise ValueError("frame must contain an Open column")
    if "Close" not in frame.columns:
        raise ValueError("frame must contain a Close column")

    features = build_features(frame)[FEATURE_COLUMNS].copy()

    open_price = pd.to_numeric(frame["Open"], errors="coerce")

    entry_open = open_price.shift(-1)
    exit_open = open_price.shift(-(horizon + 1))

    future_return = exit_open / entry_open - 1.0

    if math.isclose(threshold, 0.0, abs_tol=1e-12):
        labels = (future_return > 0.0).astype("float")
    else:
        labels = pd.Series(
            pd.NA,
            index=frame.index,
            dtype="Float64",
        )
        labels[future_return >= threshold] = 1.0
        labels[future_return <= -threshold] = 0.0

    invalid_prices = (
        entry_open.isna()
        | exit_open.isna()
        | (entry_open <= 0.0)
        | (exit_open <= 0.0)
        | ~future_return.map(math.isfinite)
    )
    labels = labels.mask(invalid_prices)

    dataset = features.join(labels.rename("target"), how="inner").dropna()

    if dataset.empty:
        return (
            pd.DataFrame(columns=FEATURE_COLUMNS),
            pd.Series(dtype="int64"),
        )

    return dataset[FEATURE_COLUMNS], dataset["target"].astype(int)


def train_model(
    frame: pd.DataFrame,
    *,
    horizon: int = 5,
    threshold: float = 0.01,
    test_fraction: float = 0.2,
    refit_on_all: bool = False,
    regularization: float = 1.0,
    class_weight: str | None = None,
) -> tuple[Pipeline, ModelValidation]:
    """Train a logistic model using purged chronological validation.

    If refit_on_all is True, validation metrics are calculated first.
    The returned model is then refitted on all eligible labelled data.
    """
    if horizon < 1:
        raise ValueError("horizon must be at least 1")
    if regularization <= 0 or not math.isfinite(regularization):
        raise ValueError("regularization must be a positive finite number")
    if class_weight not in {None, "balanced"}:
        raise ValueError("class_weight must be None or 'balanced'")
    if not 0.1 <= test_fraction <= 0.5:
        raise ValueError("test_fraction must be between 0.1 and 0.5")
    if not frame.index.is_unique:
        raise ValueError("frame index must be unique for chronological validation")
    if not frame.index.is_monotonic_increasing:
        raise ValueError("frame must be sorted in chronological order")

    x, y = make_training_dataset(
        frame,
        horizon=horizon,
        threshold=threshold,
    )

    if len(x) < 30:
        raise ValueError("at least 30 labelled samples are required")
    if y.nunique() < 2:
        raise ValueError("training data must contain both target classes")

    split = int(len(x) * (1.0 - test_fraction))

    if split <= 0 or len(x) - split < 5:
        raise ValueError("training and test windows are too small")

    # Map labelled samples back to their original market-data positions.
    positions = frame.index.get_indexer(x.index)

    if (positions < 0).any():
        raise ValueError("could not map labelled samples to original observations")

    # First original market-data position in the validation window.
    test_start_position = positions[split]

    # A training label at t exits at Open[t + horizon + 1].
    # The first validation position enters at Open[test_start + 1].
    # Require the training exit to precede the validation entry.
    train_mask = positions[:split] + horizon < test_start_position

    x_train = x.iloc[:split].iloc[train_mask]
    y_train = y.iloc[:split].iloc[train_mask]

    x_test = x.iloc[split:]
    y_test = y.iloc[split:]

    if len(x_train) < 20 or len(x_test) < 5:
        raise ValueError("training and test windows are too small after purging")

    if y_train.nunique() < 2 or y_test.nunique() < 2:
        raise ValueError(
            "both purged training and test windows must contain " "both target classes"
        )

    model = Pipeline(
        [
            ("scaler", StandardScaler()),
            (
                "classifier",
                LogisticRegression(
                    C=regularization,
                    class_weight=class_weight,
                    max_iter=1000,
                    random_state=42,
                ),
            ),
        ]
    )

    # Fit only on the purged training window.
    model.fit(x_train, y_train)

    # Evaluate on the untouched chronological test window.
    probabilities = model.predict_proba(x_test)[:, 1]
    predictions = (probabilities >= 0.5).astype(int)

    validation = ModelValidation(
        accuracy=float(accuracy_score(y_test, predictions)),
        roc_auc=float(roc_auc_score(y_test, probabilities)),
        train_samples=len(x_train),
        test_samples=len(x_test),
        positive_rate=float(y_train.mean()),
    )

    # Optional final refit using all matured labelled observations.
    if refit_on_all:
        if y.nunique() < 2:
            raise ValueError("refit data must contain both target classes")
        model.fit(x, y)

    return model, validation


def predict_latest_from_features(
    model: Pipeline,
    features: pd.DataFrame,
) -> dict[str, float | str]:
    """Return the latest prediction from a precomputed feature matrix."""
    if features.empty:
        raise ValueError("not enough market history for a prediction")

    probability = float(model.predict_proba(features[FEATURE_COLUMNS].iloc[[-1]])[0, 1])
    signal = "LONG" if probability >= 0.5 else "SHORT"
    confidence = abs(probability - 0.5) * 2.0

    return {
        "probability_up": probability,
        "confidence": confidence,
        "signal": signal,
    }


def predict_latest(
    model: Pipeline,
    frame: pd.DataFrame,
) -> dict[str, float | str]:
    """Return the latest model probability and directional classification."""
    features = build_features(frame)[FEATURE_COLUMNS]
    return predict_latest_from_features(model, features)

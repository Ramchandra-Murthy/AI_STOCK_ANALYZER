"""Leakage-safe ensemble machine-learning engine for AI trading research."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from ai_trading.features import build_features
from ai_trading.ml_model import FEATURE_COLUMNS, make_training_dataset


@dataclass(frozen=True)
class EnsembleValidation:
    """Chronological validation metrics for the ensemble."""

    accuracy: float
    roc_auc: float | None
    train_samples: int
    test_samples: int
    positive_rate: float


def _models(random_state: int) -> dict[str, Any]:
    return {
        "logistic_regression": Pipeline(
            [
                ("scaler", StandardScaler()),
                ("model", LogisticRegression(max_iter=1000, random_state=random_state)),
            ]
        ),
        "random_forest": RandomForestClassifier(
            n_estimators=100,
            max_depth=5,
            min_samples_leaf=3,
            random_state=random_state,
        ),
    }


def train_ensemble(
    frame: pd.DataFrame,
    *,
    horizon: int = 5,
    threshold: float = 0.0,
    test_fraction: float = 0.2,
    random_state: int = 42,
) -> tuple[dict[str, Any], EnsembleValidation]:
    """Train an ensemble using purged chronological train/test data only."""
    if horizon < 1:
        raise ValueError("horizon must be at least 1")
    if threshold < 0:
        raise ValueError("threshold must be non-negative")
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
    if len(x) < 20:
        raise ValueError("not enough samples for ensemble training")
    if y.nunique() < 2:
        raise ValueError("training data must contain both target classes")

    split = max(1, int(len(x) * (1.0 - test_fraction)))
    if split >= len(x):
        raise ValueError("test split leaves no validation samples")

    # Purge training rows whose label exit overlaps the first test entry.
    positions = frame.index.get_indexer(x.index)
    if (positions < 0).any():
        raise ValueError("could not map labelled samples to original observations")
    test_start_position = positions[split]
    train_mask = positions[:split] + horizon < test_start_position

    train_x = x.iloc[:split].iloc[train_mask]
    train_y = y.iloc[:split].iloc[train_mask]
    test_x = x.iloc[split:]
    test_y = y.iloc[split:]

    if train_x.empty or test_x.empty:
        raise ValueError("training and test windows are too small after purging")
    if train_y.nunique() < 2:
        raise ValueError("purged training window must contain both target classes")

    models = _models(random_state)
    for model in models.values():
        model.fit(train_x[FEATURE_COLUMNS], train_y)

    probabilities = [
        model.predict_proba(test_x[FEATURE_COLUMNS])[:, 1] for model in models.values()
    ]
    ensemble_probability = sum(probabilities) / len(probabilities)
    predictions = (ensemble_probability >= 0.5).astype(int)
    accuracy = float(accuracy_score(test_y, predictions))
    roc_auc = float(roc_auc_score(test_y, ensemble_probability)) if test_y.nunique() > 1 else None
    validation = EnsembleValidation(
        accuracy=accuracy,
        roc_auc=roc_auc,
        train_samples=len(train_x),
        test_samples=len(test_x),
        positive_rate=float(train_y.mean()),
    )
    return models, validation


def predict_ensemble(
    models: dict[str, Any],
    frame: pd.DataFrame,
) -> dict[str, float | str]:
    """Average model probabilities into one ensemble prediction on the latest bar."""
    if not models:
        raise ValueError("models dictionary cannot be empty")
    features = build_features(frame)[FEATURE_COLUMNS]
    if features.empty:
        raise ValueError("not enough data for ensemble prediction")
    latest = features.iloc[[-1]]
    probabilities = [float(model.predict_proba(latest)[:, 1][0]) for model in models.values()]
    probability = sum(probabilities) / len(probabilities)
    signal = "LONG" if probability >= 0.5 else "SHORT"
    confidence = abs(probability - 0.5) * 2.0
    return {
        "probability_up": probability,
        "confidence": confidence,
        "signal": signal,
    }

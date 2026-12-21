"""Leakage-safe sequence learning engine for AI trading research."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics import accuracy_score, roc_auc_score
from sklearn.preprocessing import StandardScaler

from ai_trading.features import build_features
from ai_trading.ml_model import FEATURE_COLUMNS, make_training_dataset


@dataclass(frozen=True)
class SequenceValidation:
    accuracy: float
    roc_auc: float | None
    train_samples: int
    test_samples: int
    positive_rate: float


def _build_windows(scaled: np.ndarray, sequence_length: int) -> np.ndarray:
    return np.asarray(
        [scaled[i - sequence_length + 1 : i + 1] for i in range(sequence_length - 1, len(scaled))],
        dtype=float,
    )


def make_sequences(
    frame: pd.DataFrame,
    *,
    sequence_length: int = 20,
    horizon: int = 5,
    threshold: float = 0.0,
    scaler: StandardScaler | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Build chronological fixed-length feature sequences and labels."""
    if sequence_length < 2:
        raise ValueError("sequence_length must be at least 2")

    features, labels = make_training_dataset(
        frame,
        horizon=horizon,
        threshold=threshold,
    )
    if len(features) < sequence_length:
        raise ValueError("not enough samples for sequence training")

    active_scaler = (
        scaler if scaler is not None else StandardScaler().fit(features[FEATURE_COLUMNS])
    )
    scaled = active_scaler.transform(features[FEATURE_COLUMNS])
    x = _build_windows(scaled, sequence_length)
    y = labels.iloc[sequence_length - 1 :].to_numpy(dtype=int)
    return x, y


def train_sequence_model(
    frame: pd.DataFrame,
    *,
    sequence_length: int = 20,
    horizon: int = 5,
    threshold: float = 0.0,
    test_fraction: float = 0.2,
) -> tuple[dict[str, Any], SequenceValidation]:
    """Train a lightweight sequence model with purged, leak-free validation."""
    if sequence_length < 2:
        raise ValueError("sequence_length must be at least 2")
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

    features, labels = make_training_dataset(
        frame,
        horizon=horizon,
        threshold=threshold,
    )
    if len(features) < sequence_length + 10:
        raise ValueError("not enough samples for sequence training")
    if labels.nunique() < 2:
        raise ValueError("training data must contain both classes")

    total_sequences = len(features) - sequence_length + 1
    split = max(1, int(total_sequences * (1.0 - test_fraction)))
    if split >= total_sequences:
        raise ValueError("test split leaves no validation samples")

    # Sequence s ends at feature index (s + sequence_length - 1).
    positions = frame.index.get_indexer(features.index)
    if (positions < 0).any():
        raise ValueError("could not map labelled samples to original observations")

    first_test_feature_idx = split + sequence_length - 1
    test_start_position = positions[first_test_feature_idx]
    train_end_positions = positions[sequence_length - 1 : split + sequence_length - 1]
    train_mask = train_end_positions + horizon < test_start_position

    # Fit scaler strictly on feature rows available to the purged training sequences.
    valid_train_seq_indices = np.flatnonzero(train_mask)
    if len(valid_train_seq_indices) < 2:
        raise ValueError("training window is too small after purging")
    max_train_feature_idx = int(valid_train_seq_indices[-1] + sequence_length - 1)
    scaler = StandardScaler()
    scaler.fit(features[FEATURE_COLUMNS].iloc[: max_train_feature_idx + 1])

    scaled = scaler.transform(features[FEATURE_COLUMNS])
    all_x = _build_windows(scaled, sequence_length)
    all_y = labels.iloc[sequence_length - 1 :].to_numpy(dtype=int)

    train_x = all_x[:split][train_mask]
    train_y = all_y[:split][train_mask]
    test_x = all_x[split:]
    test_y = all_y[split:]
    if np.unique(train_y).size < 2:
        raise ValueError("purged training data must contain both classes")

    from sklearn.neural_network import MLPClassifier

    model = MLPClassifier(
        hidden_layer_sizes=(32, 16),
        max_iter=500,
        random_state=42,
        early_stopping=True,
    )
    model.fit(train_x.reshape(len(train_x), -1), train_y)
    probabilities = model.predict_proba(test_x.reshape(len(test_x), -1))[:, 1]
    predictions = (probabilities >= 0.5).astype(int)
    accuracy = float(accuracy_score(test_y, predictions))
    roc_auc = float(roc_auc_score(test_y, probabilities)) if np.unique(test_y).size > 1 else None
    validation = SequenceValidation(
        accuracy=accuracy,
        roc_auc=roc_auc,
        train_samples=len(train_x),
        test_samples=len(test_x),
        positive_rate=float(train_y.mean()),
    )
    return {
        "model": model,
        "scaler": scaler,
        "sequence_length": sequence_length,
    }, validation


def predict_sequence(
    trained: dict[str, Any],
    frame: pd.DataFrame,
    *,
    sequence_length: int | None = None,
) -> dict[str, float | str]:
    """Predict the latest sequence using the fitted training scaler."""
    model: Any = trained["model"]
    scaler: Any = trained.get("scaler")
    raw_seq_len = (
        sequence_length if sequence_length is not None else trained.get("sequence_length", 20)
    )
    seq_len = int(raw_seq_len)
    if seq_len < 2:
        raise ValueError("sequence_length must be at least 2")

    features = build_features(frame)[FEATURE_COLUMNS]
    if len(features) < seq_len:
        raise ValueError("not enough market history for sequence prediction")

    latest_window = features.iloc[-seq_len:]
    if scaler is None:
        raise ValueError("trained artifact is missing its fitted scaler")
    scaled_window = scaler.transform(latest_window)
    probabilities = model.predict_proba(scaled_window.reshape(1, -1))[:, 1]
    probability = float(probabilities[0])
    return {
        "probability_up": probability,
        "confidence": abs(probability - 0.5) * 2.0,
        "signal": "LONG" if probability >= 0.5 else "SHORT",
    }

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

from ai_trading.walk_forward import walk_forward_backtest
from services.resilient_market_data import download_market_frames

DEFAULT_SYMBOLS = [
    "RELIANCE.NS",
    "TCS.NS",
    "INFY.NS",
    "HDFCBANK.NS",
    "ICICIBANK.NS",
]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Leakage-safe historical NSE model validation.")
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=DEFAULT_SYMBOLS,
    )
    parser.add_argument("--period", default="5y")
    parser.add_argument("--horizon", type=int, default=5)
    parser.add_argument("--threshold", type=float, default=0.01)
    parser.add_argument("--long-prob", type=float, default=0.55)
    parser.add_argument("--short-prob", type=float, default=0.45)
    parser.add_argument("--initial-train", type=int, default=100)
    parser.add_argument("--cost-bps", type=float, default=10.0)
    parser.add_argument("--long-only", action="store_true")
    parser.add_argument("--regularization", type=float, default=1.0)
    parser.add_argument("--min-accuracy", type=float, default=0.0)
    parser.add_argument("--vol-target", type=float, default=None)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("experiments/results"),
    )
    return parser.parse_args()


def clean_frame(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.copy()
    frame.index = pd.to_datetime(frame.index)
    frame = frame.sort_index()
    frame = frame[~frame.index.duplicated(keep="last")]

    required = ["Open", "High", "Low", "Close"]
    missing = [column for column in required if column not in frame.columns]
    if missing:
        raise ValueError(f"Missing required columns: {missing}")

    for column in required + ["Volume"]:
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")

    frame = frame.dropna(subset=required)
    for column in required:
        frame = frame[frame[column] > 0]

    return frame


ALLOWED_OUTPUT_ROOT = Path("experiments").resolve()


def _resolve_output_dir(raw_output: Path) -> Path:
    """Resolve and validate that output stays inside the experiments directory."""
    resolved = raw_output.resolve()
    if not resolved.is_relative_to(ALLOWED_OUTPUT_ROOT):
        raise ValueError(f"--output must stay inside {ALLOWED_OUTPUT_ROOT}")
    return resolved


def main() -> None:
    args = parse_args()
    output_dir = _resolve_output_dir(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    print("Downloading historical market data...")
    frames, diagnostics = download_market_frames(
        args.symbols,
        period=args.period,
        interval="1d",
        auto_adjust=False,
        batch_size=10,
        timeout=15.0,
        retries=2,
        recover_missing=True,
    )

    summary_rows: list[dict] = []
    trade_frames: list[pd.DataFrame] = []
    errors: list[dict] = []

    for symbol in args.symbols:
        print(f"\nProcessing {symbol}...")

        frame = frames.get(symbol)

        if frame is None or frame.empty:
            errors.append(
                {
                    "symbol": symbol,
                    "error": "No usable market data returned",
                }
            )
            print("  SKIPPED: no usable data")
            continue

        try:
            frame = clean_frame(frame)

            print(
                f"  Data: {len(frame)} rows "
                f"({frame.index.min().date()} to "
                f"{frame.index.max().date()})"
            )

            if len(frame) <= args.initial_train + args.horizon + 1:
                raise ValueError(f"Insufficient history: {len(frame)} rows")

            trades, result = walk_forward_backtest(
                frame,
                horizon=args.horizon,
                threshold=args.threshold,
                long_probability=args.long_prob,
                short_probability=args.short_prob,
                initial_train=args.initial_train,
                transaction_cost_bps=args.cost_bps,
                long_only=args.long_only,
                regularization=args.regularization,
                min_train_accuracy=args.min_accuracy,
                volatility_target=args.vol_target,
            )

            summary_rows.append(
                {
                    "symbol": symbol,
                    "data_rows": len(frame),
                    "start_date": str(frame.index.min().date()),
                    "end_date": str(frame.index.max().date()),
                    "ai_return_pct": result.total_return * 100,
                    "ai_max_drawdown_pct": result.max_drawdown * 100,
                    "ai_trades": result.trades,
                    "ai_win_rate_pct": result.win_rate * 100,
                    "ai_profit_factor": result.profit_factor,
                    "buy_hold_return_pct": (result.buy_and_hold_return * 100),
                    "majority_return_pct": (result.majority_class_return * 100),
                    "majority_trades": result.majority_class_trades,
                    "majority_win_rate_pct": (result.majority_class_win_rate * 100),
                    "majority_profit_factor": (result.majority_class_profit_factor),
                }
            )

            if not trades.empty:
                trades = trades.copy()
                trades.insert(0, "symbol", symbol)
                trade_frames.append(trades)

            long_trades = trades[trades["signal"] == "LONG"]
            short_trades = trades[trades["signal"] == "SHORT"]
            cost_drag_pct = float(trades["transaction_cost"].sum() * 100)
            summary_rows[-1].update(
                {
                    "long_trades": len(long_trades),
                    "short_trades": len(short_trades),
                    "exposure_pct": result.exposure_pct,
                    "sharpe_ratio": result.sharpe_ratio,
                    "cost_drag_pct": cost_drag_pct,
                    "brier_score": result.brier_score,
                }
            )

            print(
                f"  AI return: {result.total_return * 100:.2f}% | "
                f"Buy & hold: {result.buy_and_hold_return * 100:.2f}% | "
                f"Majority: {result.majority_class_return * 100:.2f}%"
            )
            pf_display = (
                f"{result.profit_factor:.2f}" if result.profit_factor is not None else "N/A"
            )
            maj_pf_display = (
                f"{result.majority_class_profit_factor:.2f}"
                if result.majority_class_profit_factor is not None
                else "N/A"
            )
            print(
                f"  Trades: {result.trades} | "
                f"Win rate: {result.win_rate * 100:.1f}% | "
                f"Profit factor: {pf_display} | "
                f"Majority PF: {maj_pf_display}"
            )

        except Exception as exc:
            errors.append(
                {
                    "symbol": symbol,
                    "error": str(exc),
                }
            )
            print(f"  ERROR: {exc}")

    summary = pd.DataFrame(summary_rows)

    if not summary.empty:
        summary.to_csv(
            output_dir / "summary.csv",
            index=False,
        )

    if trade_frames:
        all_trades = pd.concat(trade_frames, ignore_index=True)
        all_trades.to_csv(
            output_dir / "trades.csv",
            index=False,
        )

    with (output_dir / "diagnostics.json").open("w", encoding="utf-8") as file:
        json.dump(diagnostics, file, indent=2, default=str)

    with (output_dir / "errors.json").open("w", encoding="utf-8") as file:
        json.dump(errors, file, indent=2)

    with (output_dir / "config.json").open("w", encoding="utf-8") as file:
        json.dump(
            {
                "symbols": args.symbols,
                "period": args.period,
                "horizon": args.horizon,
                "threshold": args.threshold,
                "initial_train": args.initial_train,
                "transaction_cost_bps": args.cost_bps,
                "long_probability": args.long_prob,
                "short_probability": args.short_prob,
                "long_only": args.long_only,
                "regularization": args.regularization,
                "min_train_accuracy": args.min_accuracy,
                "volatility_target": args.vol_target,
            },
            file,
            indent=2,
        )

    print("\n========== EXPERIMENT COMPLETE ==========")
    print(f"Stocks requested: {len(args.symbols)}")
    print(f"Stocks evaluated: {len(summary_rows)}")
    print(f"Stocks with errors: {len(errors)}")
    print(f"Output directory: {output_dir}")

    if not summary.empty:
        print("\nPer-stock results:")
        print(summary.to_string(index=False))
        print("\nCross-symbol averages:")
        print(
            f"  AI return: {summary['ai_return_pct'].mean():.2f}% | "
            f"Buy & hold: {summary['buy_hold_return_pct'].mean():.2f}% | "
            f"Majority: {summary['majority_return_pct'].mean():.2f}%"
        )
        print(
            f"  Win rate: {summary['ai_win_rate_pct'].mean():.1f}% | "
            f"Cost drag: {summary['cost_drag_pct'].mean():.2f}% | "
            f"Brier score: {summary['brier_score'].mean():.4f}"
        )


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════╗
║  apex_regime.py — Regime Detector (APEX v2 Core 1)                  ║
╠══════════════════════════════════════════════════════════════════════╣
║                                                                      ║
║  Classifies current market state into 4 regimes based on 7 features:║
║    - REGIME_TRENDING_UP                                              ║
║    - REGIME_TRENDING_DOWN                                            ║
║    - REGIME_RANGE                                                    ║
║    - REGIME_UNKNOWN (fallback; forces cash)                          ║
║                                                                      ║
║  Deterministic thresholds calibrated from Multiverse 2026-04-16 run. ║
║  Recomputes on every new 5s bar. Writes atomically to                ║
║  /root/crispr_state/regime_current.json.                             ║
║                                                                      ║
║  Usage as module:                                                    ║
║    from apex_regime import RegimeDetector, REGIME_RANGE             ║
║    det = RegimeDetector()                                            ║
║    regime = det.classify(bars_df)  # returns dict                   ║
║                                                                      ║
║  CLI:                                                                ║
║    python3 apex_regime.py --symbol ADAUSDT --daemon                 ║
║    python3 apex_regime.py --symbol ADAUSDT --once                   ║
║                                                                      ║
╚══════════════════════════════════════════════════════════════════════╝
"""
from __future__ import annotations
import os
import sys
import json
import time
import signal
import argparse
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
from dataclasses import dataclass, asdict
import numpy as np
import pandas as pd

# ═══════════════════════════════════════════════════════════════════
# CONSTANTS
# ═══════════════════════════════════════════════════════════════════

REGIME_TRENDING_UP   = "TRENDING_UP"
REGIME_TRENDING_DOWN = "TRENDING_DOWN"
REGIME_RANGE         = "RANGE"
REGIME_UNKNOWN       = "UNKNOWN"

STATE_DIR = Path(os.environ.get("CRISPR_STATE", "/root/crispr_state"))
STATE_DIR.mkdir(parents=True, exist_ok=True)
REGIME_FILE = STATE_DIR / "regime_current.json"

DATA_ROOT = Path(os.environ.get("APEX_DATA_ROOT", "/root/apex-evolution/data/l2"))

# ═══════════════════════════════════════════════════════════════════
# FEATURE COMPUTATION
# ═══════════════════════════════════════════════════════════════════

def hurst_exponent(series: np.ndarray, min_lag: int = 2, max_lag: int = 100) -> float:
    """Detrended fluctuation analysis proxy. Returns H in [0, 1].
    H > 0.5 → trending, H < 0.5 → mean-reverting, H ≈ 0.5 → random."""
    if len(series) < max_lag * 2:
        return 0.5
    lags = np.arange(min_lag, min(max_lag, len(series) // 4))
    if len(lags) < 2:
        return 0.5
    try:
        tau = [np.sqrt(np.std(np.subtract(series[lag:], series[:-lag]))) for lag in lags]
        # Filter NaN/inf
        tau = np.array(tau)
        lags_valid = lags[np.isfinite(tau) & (tau > 0)]
        tau_valid = tau[np.isfinite(tau) & (tau > 0)]
        if len(lags_valid) < 3:
            return 0.5
        poly = np.polyfit(np.log(lags_valid), np.log(tau_valid), 1)
        h = poly[0] * 2.0
        return float(np.clip(h, 0.0, 1.0))
    except Exception:
        return 0.5


def adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> float:
    """Average Directional Index. 0-100. >25 means trending."""
    if len(close) < period * 3:
        return 0.0
    try:
        # True Range
        tr = np.maximum(high[1:] - low[1:],
                        np.maximum(np.abs(high[1:] - close[:-1]),
                                     np.abs(low[1:] - close[:-1])))
        # Directional Movement
        up_move = high[1:] - high[:-1]
        down_move = low[:-1] - low[1:]
        plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
        minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)

        # Smoothed (Wilder's)
        atr = _wilder_smooth(tr, period)
        plus_di = 100 * _wilder_smooth(plus_dm, period) / (atr + 1e-9)
        minus_di = 100 * _wilder_smooth(minus_dm, period) / (atr + 1e-9)
        dx = 100 * np.abs(plus_di - minus_di) / (plus_di + minus_di + 1e-9)
        adx_val = _wilder_smooth(dx, period)
        if len(adx_val) == 0:
            return 0.0
        return float(np.clip(adx_val[-1], 0.0, 100.0))
    except Exception:
        return 0.0


def _wilder_smooth(arr: np.ndarray, period: int) -> np.ndarray:
    """Wilder's moving average (used in ADX)."""
    if len(arr) < period:
        return np.array([])
    result = np.zeros(len(arr) - period + 1)
    result[0] = np.mean(arr[:period])
    for i in range(1, len(result)):
        result[i] = (result[i - 1] * (period - 1) + arr[period + i - 1]) / period
    return result


def atr_percentile(close: np.ndarray, period: int = 14, lookback: int = 720) -> float:
    """Current ATR as percentile of last `lookback` bars. 0-100."""
    if len(close) < period + 2:
        return 50.0
    tr = np.abs(np.diff(close))
    if len(tr) < period:
        return 50.0
    atr_series = pd.Series(tr).rolling(period, min_periods=period // 2).mean().dropna().values
    if len(atr_series) == 0:
        return 50.0
    recent = atr_series[-min(lookback, len(atr_series)):]
    current = atr_series[-1]
    if len(recent) == 0:
        return 50.0
    pct = (np.sum(recent < current) / len(recent)) * 100
    return float(pct)


def volume_trend_slope(volume: np.ndarray, window: int = 240) -> float:
    """Linear regression slope of log(volume) over recent window.
    Positive = increasing activity, negative = decreasing."""
    if len(volume) < window // 2:
        return 0.0
    recent = volume[-window:]
    log_vol = np.log1p(recent)
    if len(log_vol) < 5 or np.std(log_vol) < 1e-9:
        return 0.0
    try:
        x = np.arange(len(log_vol))
        slope = np.polyfit(x, log_vol, 1)[0]
        return float(slope)
    except Exception:
        return 0.0


def bollinger_width(close: np.ndarray, period: int = 20, std_mult: float = 2.0) -> float:
    """Bollinger Band width as fraction of price. Large = volatile, small = coiled."""
    if len(close) < period:
        return 0.01
    recent = close[-period:]
    mean = np.mean(recent)
    std = np.std(recent)
    width = (2 * std_mult * std) / (mean + 1e-9)
    return float(width)


def return_stats(close: np.ndarray, lookback: int = 60) -> tuple[float, float]:
    """Returns (skewness, kurtosis) of recent returns."""
    if len(close) < lookback + 1:
        return 0.0, 3.0
    rets = np.diff(close[-lookback:]) / close[-lookback:-1]
    rets = rets[np.isfinite(rets)]
    if len(rets) < 10:
        return 0.0, 3.0
    try:
        mean = np.mean(rets)
        std = np.std(rets) + 1e-9
        z = (rets - mean) / std
        skew = np.mean(z ** 3)
        kurt = np.mean(z ** 4)
        return float(skew), float(kurt)
    except Exception:
        return 0.0, 3.0


# ═══════════════════════════════════════════════════════════════════
# CLASSIFIER
# ═══════════════════════════════════════════════════════════════════

@dataclass
class RegimeClassification:
    regime: str
    confidence: float
    features: dict
    timestamp: str
    symbol: str
    stable_since: str  # ISO timestamp of when this regime first observed


class RegimeDetector:
    """
    Deterministic 3-class classifier with UNKNOWN fallback.
    Thresholds from Multiverse 2026-04-16 calibration.
    """

    # Thresholds (calibrated empirically)
    HURST_TRENDING_MIN = 0.55
    HURST_RANGE_MAX    = 0.48
    ADX_TRENDING_MIN   = 25.0
    ADX_RANGE_MAX      = 20.0
    BB_WIDTH_HIGH_VOL  = 0.025
    BB_WIDTH_LOW_VOL   = 0.008

    # Hysteresis: require N consecutive bars of same regime to flip
    HYSTERESIS_BARS = 6  # 30 seconds at 5s bars

    def __init__(self):
        self._last_regime: str = REGIME_UNKNOWN
        self._consecutive_count: int = 0
        self._stable_since: str = datetime.now(timezone.utc).isoformat()

    def classify(self, bars_df: pd.DataFrame, symbol: str = "UNKNOWN") -> RegimeClassification:
        """Classify current regime from recent bars.

        bars_df: must have columns [close, high, low, volume]. Min 300 bars.
        """
        now = datetime.now(timezone.utc).isoformat()

        if len(bars_df) < 300:
            return RegimeClassification(
                regime=REGIME_UNKNOWN,
                confidence=0.0,
                features={"error": "insufficient_data", "bars": len(bars_df)},
                timestamp=now,
                symbol=symbol,
                stable_since=self._stable_since,
            )

        close = bars_df["close"].values.astype(np.float64)
        high = bars_df["high"].values.astype(np.float64) if "high" in bars_df else close
        low = bars_df["low"].values.astype(np.float64) if "low" in bars_df else close
        volume = bars_df["volume"].values.astype(np.float64) if "volume" in bars_df else np.ones_like(close)

        # Compute features
        features = {
            "hurst": hurst_exponent(close, max_lag=min(100, len(close) // 4)),
            "adx": adx(high, low, close, period=14),
            "atr_pct": atr_percentile(close, period=14, lookback=720),
            "vol_slope": volume_trend_slope(volume, window=240),
            "bb_width": bollinger_width(close, period=20),
        }
        skew, kurt = return_stats(close, lookback=60)
        features["return_skew"] = skew
        features["return_kurt"] = kurt

        # Price trend direction
        ema_200 = pd.Series(close).ewm(span=200, min_periods=50).mean().iloc[-1]
        current_price = close[-1]
        price_vs_ema = (current_price - ema_200) / ema_200

        # Classification logic
        h = features["hurst"]
        a = features["adx"]
        bb = features["bb_width"]

        raw_regime = REGIME_UNKNOWN
        raw_confidence = 0.0

        # Trending conditions
        if h > self.HURST_TRENDING_MIN and a > self.ADX_TRENDING_MIN:
            if price_vs_ema > 0.005:  # price above EMA200 by 0.5%+
                raw_regime = REGIME_TRENDING_UP
                # confidence grows with how far past thresholds we are
                raw_confidence = min(1.0, 0.5 + (h - self.HURST_TRENDING_MIN) * 2 + (a - self.ADX_TRENDING_MIN) / 50)
            elif price_vs_ema < -0.005:
                raw_regime = REGIME_TRENDING_DOWN
                raw_confidence = min(1.0, 0.5 + (h - self.HURST_TRENDING_MIN) * 2 + (a - self.ADX_TRENDING_MIN) / 50)
            else:
                raw_regime = REGIME_UNKNOWN
                raw_confidence = 0.3

        # Range conditions
        elif h < self.HURST_RANGE_MAX and a < self.ADX_RANGE_MAX:
            raw_regime = REGIME_RANGE
            # confidence grows with distance from threshold
            raw_confidence = min(1.0, 0.5 + (self.HURST_RANGE_MAX - h) * 2 + (self.ADX_RANGE_MAX - a) / 50)
            # but volatility in range should be low-to-moderate
            if bb > self.BB_WIDTH_HIGH_VOL:
                raw_confidence *= 0.5  # high vol range is unstable

        # Neutral zone
        else:
            raw_regime = REGIME_UNKNOWN
            raw_confidence = 0.2

        # Apply hysteresis — require consecutive observations to flip
        if raw_regime == self._last_regime:
            self._consecutive_count += 1
            final_regime = self._last_regime
            final_confidence = raw_confidence
        else:
            self._consecutive_count = 1
            if raw_confidence > 0.7 and self._consecutive_count >= self.HYSTERESIS_BARS:
                # Strong signal + stable: flip
                final_regime = raw_regime
                final_confidence = raw_confidence
                self._stable_since = now
                self._consecutive_count = 0
            else:
                # Don't flip yet; stay on last
                final_regime = self._last_regime
                final_confidence = raw_confidence * 0.5  # but lower confidence

        self._last_regime = final_regime

        features["price_vs_ema200_pct"] = float(price_vs_ema * 100)
        features["_raw_regime_candidate"] = raw_regime
        features["_raw_confidence"] = round(raw_confidence, 3)

        return RegimeClassification(
            regime=final_regime,
            confidence=round(float(final_confidence), 3),
            features={k: round(v, 4) if isinstance(v, float) else v for k, v in features.items()},
            timestamp=now,
            symbol=symbol,
            stable_since=self._stable_since,
        )

    def atomic_write(self, classification: RegimeClassification,
                     filepath: Path = None):
        """Atomic write of regime state."""
        if filepath is None:
            filepath = REGIME_FILE
        filepath.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(filepath.parent), prefix=".regime_tmp_")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(asdict(classification), f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, filepath)
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise


# ═══════════════════════════════════════════════════════════════════
# DATA LOADING (cross-compatible with crispr_loop.py)
# ═══════════════════════════════════════════════════════════════════

def load_recent_bars(symbol: str, lookback_minutes: int = 1024) -> Optional[pd.DataFrame]:
    """Load recent bars using same polars-backed loader from patch_01."""
    try:
        sys.path.insert(0, "/root")
        from patch_01_polars_lazy import _load_merged_for_symbol_polars
        return _load_merged_for_symbol_polars(symbol, lookback_minutes)
    except Exception as e:
        print(f"[regime] could not use polars loader: {e}, falling back", flush=True)

    # Fallback minimal loader
    sym_dir = DATA_ROOT / symbol
    if not sym_dir.exists():
        return None
    trade_files = sorted(sym_dir.glob("trades_*.parquet"))[-5:]
    if not trade_files:
        return None
    dfs = []
    for f in trade_files:
        try:
            df = pd.read_parquet(f)
            dfs.append(df)
        except Exception:
            continue
    if not dfs:
        return None
    trades = pd.concat(dfs).drop_duplicates(subset=["ts", "trade_id"]).sort_values("ts")
    trades["dt"] = pd.to_datetime(trades["ts"] / 1000, unit="s")
    trades.set_index("dt", inplace=True)
    bars = trades.resample("5s").agg(
        open=("price", "first"), high=("price", "max"),
        low=("price", "min"), close=("price", "last"),
        volume=("qty", "sum"),
    ).dropna(subset=["close"])
    return bars.reset_index()


# ═══════════════════════════════════════════════════════════════════
# DAEMON MODE
# ═══════════════════════════════════════════════════════════════════

def run_daemon(symbol: str, interval_sec: int = 30):
    """Continuously classify and write regime state."""
    detector = RegimeDetector()
    stop = {"flag": False}

    def _stop(*_):
        stop["flag"] = True
        print("[regime] stopping...", flush=True)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    print(f"[regime] daemon started for {symbol}, interval={interval_sec}s", flush=True)
    while not stop["flag"]:
        try:
            bars = load_recent_bars(symbol, lookback_minutes=240)
            if bars is None or len(bars) < 300:
                print(f"[regime] insufficient bars for {symbol}, sleeping", flush=True)
            else:
                result = detector.classify(bars, symbol=symbol)
                detector.atomic_write(result)
                print(f"[regime] {result.regime} conf={result.confidence:.2f} "
                      f"hurst={result.features.get('hurst', 0):.2f} "
                      f"adx={result.features.get('adx', 0):.1f} "
                      f"bars={len(bars)}", flush=True)
        except Exception as e:
            print(f"[regime] error: {e}", flush=True)

        for _ in range(interval_sec):
            if stop["flag"]:
                break
            time.sleep(1)

    print("[regime] bye.", flush=True)


# ═══════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="APEX v2 Regime Detector")
    ap.add_argument("--symbol", default="ADAUSDT")
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=int, default=30, help="Seconds between classifications")
    args = ap.parse_args()

    if args.daemon:
        run_daemon(args.symbol, args.interval)
    else:  # once or default
        detector = RegimeDetector()
        bars = load_recent_bars(args.symbol, lookback_minutes=240)
        if bars is None:
            print(f"FATAL: no bars for {args.symbol}")
            sys.exit(1)
        result = detector.classify(bars, symbol=args.symbol)
        detector.atomic_write(result)
        print(json.dumps(asdict(result), indent=2))

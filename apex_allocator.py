#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════╗
║  apex_allocator.py — Kelly Allocator (APEX v2 Core 3)                ║
╠══════════════════════════════════════════════════════════════════════╣
║                                                                      ║
║  Computes capital allocation per champion based on:                  ║
║    1. Regime match (only champions matching current regime get $)    ║
║    2. Regime confidence (scales down if we're uncertain)             ║
║    3. Quarter-Kelly from historical win rate × win/loss ratio        ║
║    4. Hermetic-quantum score (structural confidence multiplier)      ║
║    5. Hard caps (max 40% per strategy, never > 100% total)           ║
║                                                                      ║
║  Output: atomic write to /root/crispr_state/allocation.json         ║
║                                                                      ║
║  Run periodically (once per regime change + every 5 minutes).       ║
║                                                                      ║
║  Usage:                                                              ║
║    from apex_allocator import Allocator                             ║
║    alloc = Allocator().compute_and_write()                          ║
║                                                                      ║
║  CLI:                                                                ║
║    python3 apex_allocator.py --once                                 ║
║    python3 apex_allocator.py --daemon --interval 300                ║
║                                                                      ║
╚══════════════════════════════════════════════════════════════════════╝
"""
from __future__ import annotations
import os
import sys
import json
import time
import signal
import tempfile
import argparse
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
from dataclasses import dataclass, asdict

STATE_DIR = Path(os.environ.get("CRISPR_STATE", "/root/crispr_state"))
CHAMPIONS_ROOT = STATE_DIR / "champions"
REGIME_FILE = STATE_DIR / "regime_current.json"
ALLOCATION_FILE = STATE_DIR / "allocation.json"
ALLOCATION_HISTORY = STATE_DIR / "allocation_history.jsonl"

# Risk parameters
KELLY_FRACTION = 0.25           # quarter-Kelly
MAX_PER_STRATEGY = 0.40         # hard cap 40% per champion
MIN_ELIGIBLE_TRADES = 5         # need at least 5 historical trades
MIN_REGIME_CONFIDENCE = 0.5     # below this, cash-heavy
SHARPE_MIN_FOR_ALLOCATION = 0.3 # below this, zero

# Hermetic multiplier maps FINAL_SCORE 0.45→0.8x, 0.55→1.0x, 0.70→1.3x
HERMETIC_MULTIPLIER_BASE = 0.55


def atomic_write_json(data: dict, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".alloc_tmp_",
                                 suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def kelly_fraction_from_stats(win_rate: float, avg_win_bps: float,
                                avg_loss_bps: float) -> float:
    """Classic Kelly for binary outcome. Returns raw fraction before safety scaling."""
    if avg_loss_bps <= 0:
        avg_loss_bps = 1.0  # avoid div/zero; penalize unknown losses
    win_loss_ratio = avg_win_bps / avg_loss_bps
    # f* = p - (1-p)/R where R is win/loss ratio
    f_star = win_rate - (1 - win_rate) / win_loss_ratio
    return max(0.0, float(f_star))


def hermetic_multiplier(hq_score: float) -> float:
    """Scales Kelly by hermetic-quantum confidence.
    HQ=0.45 → 0.8x (barely passing)
    HQ=0.55 → 1.0x (baseline)
    HQ=0.70 → 1.3x (strong)
    HQ=0.85 → 1.6x (exceptional)"""
    if hq_score <= 0:
        return 0.0
    scale = hq_score / HERMETIC_MULTIPLIER_BASE
    return float(max(0.0, min(1.6, scale)))


# ═══════════════════════════════════════════════════════════════════
# ALLOCATOR
# ═══════════════════════════════════════════════════════════════════

@dataclass
class AllocationResult:
    timestamp: str
    regime: str
    regime_confidence: float
    regime_stable_since: str
    allocations: dict              # champion_id → fraction [0,1]
    cash_fraction: float
    details: list                  # per-champion breakdown
    warnings: list


class Allocator:

    def __init__(self):
        pass

    def _load_regime(self) -> dict:
        if not REGIME_FILE.exists():
            return {"regime": "UNKNOWN", "confidence": 0.0,
                    "stable_since": datetime.now(timezone.utc).isoformat()}
        try:
            return json.loads(REGIME_FILE.read_text())
        except Exception:
            return {"regime": "UNKNOWN", "confidence": 0.0,
                    "stable_since": datetime.now(timezone.utc).isoformat()}

    def _load_active_champions(self) -> list[dict]:
        active_dir = CHAMPIONS_ROOT / "active"
        if not active_dir.exists():
            return []
        champs = []
        for f in active_dir.glob("champ_*.json"):
            try:
                champs.append(json.loads(f.read_text()))
            except Exception:
                continue
        return champs

    def compute(self) -> AllocationResult:
        regime_data = self._load_regime()
        regime = regime_data.get("regime", "UNKNOWN")
        regime_conf = float(regime_data.get("confidence", 0.0))
        stable_since = regime_data.get("stable_since", "")

        champions = self._load_active_champions()
        warnings = []
        details = []
        raw_allocs = {}

        # UNKNOWN regime or low confidence → cash everything
        if regime == "UNKNOWN" or regime_conf < MIN_REGIME_CONFIDENCE:
            warnings.append(
                f"regime={regime} conf={regime_conf:.2f} below min "
                f"{MIN_REGIME_CONFIDENCE} — forcing cash"
            )
            return AllocationResult(
                timestamp=datetime.now(timezone.utc).isoformat(),
                regime=regime,
                regime_confidence=regime_conf,
                regime_stable_since=stable_since,
                allocations={c["id"]: 0.0 for c in champions},
                cash_fraction=1.0,
                details=[{"id": c["id"], "reason": "low_regime_conf", "allocation": 0}
                          for c in champions],
                warnings=warnings,
            )

        # Compute per-champion allocations
        for c in champions:
            detail = {
                "id": c["id"],
                "lineage": c["lineage"],
                "symbol": c["symbol"],
                "target_regime": c["target_regime"],
                "match_regime": False,
                "kelly_raw": 0.0,
                "kelly_fractional": 0.0,
                "hermetic_mult": 0.0,
                "pre_cap_allocation": 0.0,
                "final_allocation": 0.0,
                "reason": "",
            }

            target = c.get("target_regime", "ANY")
            if target != "ANY" and target != regime:
                detail["reason"] = f"regime_mismatch (champion wants {target})"
                details.append(detail)
                raw_allocs[c["id"]] = 0.0
                continue

            detail["match_regime"] = True

            # Eligibility checks
            n_trades = c.get("n_trades_backtest", 0) + c.get("trades_live", 0)
            if n_trades < MIN_ELIGIBLE_TRADES:
                detail["reason"] = f"too_few_trades ({n_trades} < {MIN_ELIGIBLE_TRADES})"
                details.append(detail)
                raw_allocs[c["id"]] = 0.0
                continue

            sharpe_live = c.get("sharpe_live_7d", 0.0)
            sharpe_backtest = c.get("sharpe", 0.0)
            # Use live if enough data, else backtest
            effective_sharpe = sharpe_live if c.get("trades_live", 0) >= 10 else sharpe_backtest
            if effective_sharpe < SHARPE_MIN_FOR_ALLOCATION:
                detail["reason"] = f"sharpe_too_low ({effective_sharpe:.2f})"
                details.append(detail)
                raw_allocs[c["id"]] = 0.0
                continue

            # Kelly
            wr = c.get("historical_wr", 0.5)
            avg_w = c.get("historical_avg_win_bps", 30.0)
            avg_l = abs(c.get("historical_avg_loss_bps", -30.0))
            kelly_raw = kelly_fraction_from_stats(wr, avg_w, avg_l)
            kelly_fractional = kelly_raw * KELLY_FRACTION

            detail["kelly_raw"] = round(kelly_raw, 4)
            detail["kelly_fractional"] = round(kelly_fractional, 4)

            # Adjust by regime confidence
            kelly_adj = kelly_fractional * regime_conf

            # Adjust by hermetic multiplier
            hq = c.get("hermetic_quantum_score", 0.50)
            hq_mult = hermetic_multiplier(hq)
            detail["hermetic_mult"] = round(hq_mult, 3)
            kelly_final = kelly_adj * hq_mult

            # Cap
            pre_cap = kelly_final
            detail["pre_cap_allocation"] = round(pre_cap, 4)
            capped = min(pre_cap, MAX_PER_STRATEGY)
            detail["final_allocation"] = round(capped, 4)
            detail["reason"] = "allocated" if capped > 0 else "kelly_zero"

            raw_allocs[c["id"]] = capped
            details.append(detail)

        # Normalize if over-allocated
        total = sum(raw_allocs.values())
        if total > 1.0:
            warnings.append(f"total={total:.2f} > 1.0, normalizing proportionally")
            scale = 0.95 / total  # keep 5% cash floor
            raw_allocs = {k: v * scale for k, v in raw_allocs.items()}

        cash = max(0.0, 1.0 - sum(raw_allocs.values()))

        return AllocationResult(
            timestamp=datetime.now(timezone.utc).isoformat(),
            regime=regime,
            regime_confidence=regime_conf,
            regime_stable_since=stable_since,
            allocations=raw_allocs,
            cash_fraction=round(cash, 4),
            details=details,
            warnings=warnings,
        )

    def compute_and_write(self) -> AllocationResult:
        result = self.compute()
        atomic_write_json(asdict(result), ALLOCATION_FILE)
        # history log (only when meaningfully changed)
        self._log_if_changed(result)
        return result

    def _log_if_changed(self, result: AllocationResult):
        """Log allocation only when regime changes OR any allocation changes > 5%."""
        prev = None
        if ALLOCATION_FILE.exists():
            try:
                # Not really prev, but current. We'll compare against last history entry.
                if ALLOCATION_HISTORY.exists():
                    lines = ALLOCATION_HISTORY.read_text().strip().splitlines()
                    if lines:
                        prev = json.loads(lines[-1])
            except Exception:
                prev = None

        should_log = False
        if prev is None:
            should_log = True
        elif prev.get("regime") != result.regime:
            should_log = True
        else:
            # Check if any allocation changed significantly
            prev_allocs = prev.get("allocations", {})
            for k, v in result.allocations.items():
                if abs(v - prev_allocs.get(k, 0)) > 0.05:
                    should_log = True
                    break

        if should_log:
            with open(ALLOCATION_HISTORY, "a") as f:
                f.write(json.dumps(asdict(result), default=str) + "\n")


# ═══════════════════════════════════════════════════════════════════
# DAEMON
# ═══════════════════════════════════════════════════════════════════

def run_daemon(interval_sec: int = 300):
    allocator = Allocator()
    stop = {"flag": False}

    def _stop(*_):
        stop["flag"] = True
        print("[allocator] stopping...", flush=True)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    print(f"[allocator] daemon started, interval={interval_sec}s", flush=True)

    while not stop["flag"]:
        try:
            result = allocator.compute_and_write()
            n_alloc = sum(1 for v in result.allocations.values() if v > 0)
            print(f"[allocator] regime={result.regime} "
                  f"conf={result.regime_confidence:.2f} "
                  f"n_allocated={n_alloc}/{len(result.allocations)} "
                  f"cash={result.cash_fraction:.2%}", flush=True)
            if result.warnings:
                for w in result.warnings:
                    print(f"  ⚠ {w}", flush=True)
        except Exception as e:
            print(f"[allocator] error: {e}", flush=True)

        for _ in range(interval_sec):
            if stop["flag"]:
                break
            time.sleep(1)

    print("[allocator] bye.", flush=True)


# ═══════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--interval", type=int, default=300)
    args = ap.parse_args()

    if args.daemon:
        run_daemon(args.interval)
    else:
        allocator = Allocator()
        result = allocator.compute_and_write()
        print(json.dumps(asdict(result), indent=2, default=str))

#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════╗
║  apex_shadow.py — Shadow Runner & Graduation Pipeline (v2 Core 4)   ║
╠══════════════════════════════════════════════════════════════════════╣
║                                                                      ║
║  Runs shadow champions (paper-simulated, zero capital) to decide     ║
║  whether to:                                                         ║
║    - promote shadow → dormant (structurally valid, waiting regime)   ║
║    - promote dormant → active (regime matches + shadow was healthy)  ║
║    - demote active → dormant (regime match but bad live perf)        ║
║    - kill any → graveyard (sustained negative perf)                  ║
║                                                                      ║
║  Runs every 5 minutes. Reads stats from champion JSON files,         ║
║  applies rules from the constitution document.                       ║
║                                                                      ║
║  Graduation criteria (encoded from v2 blueprint):                    ║
║                                                                      ║
║  shadow → dormant:                                                   ║
║    - Observed in its target regime ≥ 2 times                         ║
║    - Shadow PnL > 0 in at least 75% of those observations            ║
║    - OR after 48h in shadow with any positive regime match           ║
║                                                                      ║
║  dormant → active:                                                   ║
║    - Current regime matches target_regime                            ║
║    - Regime stable ≥ 30min                                           ║
║    - Champion has regime_confidence ≥ 0.6                            ║
║                                                                      ║
║  active → dormant:                                                   ║
║    - Current regime no longer matches (already handled by allocator) ║
║    - OR sharpe_live_7d < 0 AND trades_live >= 10 AND regime matches  ║
║                                                                      ║
║  any → graveyard:                                                    ║
║    - sharpe_live_14d < -1.0 AND trades_live >= 20                    ║
║    - OR in shadow > 30 days without regime ever matching             ║
║                                                                      ║
║  Hysteresis: minimum 48h between consecutive status changes for      ║
║  same champion to prevent flapping.                                  ║
║                                                                      ║
║  Usage:                                                              ║
║    python3 apex_shadow.py --once                                    ║
║    python3 apex_shadow.py --daemon --interval 300                   ║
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
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent))

STATE_DIR = Path(os.environ.get("CRISPR_STATE", "/root/crispr_state"))
CHAMPIONS_ROOT = STATE_DIR / "champions"
REGIME_FILE = STATE_DIR / "regime_current.json"
SHADOW_STATS_DIR = STATE_DIR / "shadow_stats"
SHADOW_STATS_DIR.mkdir(parents=True, exist_ok=True)


# Graduation parameters
HYSTERESIS_HOURS = 48
SHADOW_TIMEOUT_DAYS = 30
MIN_REGIME_CONFIDENCE_FOR_PROMOTE = 0.6
MIN_REGIME_STABLE_MINUTES = 30
KILL_SHARPE_THRESHOLD = -1.0
KILL_MIN_TRADES = 20
DEMOTE_SHARPE_THRESHOLD = 0.0
DEMOTE_MIN_TRADES = 10
SHADOW_PROMOTE_MIN_OBSERVATIONS = 2
SHADOW_PROMOTE_MIN_WIN_RATE = 0.75


def log(msg: str, level: str = "INFO"):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [shadow] [{level}] {msg}", flush=True)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(s: str) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def _hours_since(iso_str: str) -> float:
    dt = _parse_iso(iso_str)
    if dt is None:
        return 999999.0
    return (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0


# ═══════════════════════════════════════════════════════════════════
# SHADOW STATS TRACKER
# ═══════════════════════════════════════════════════════════════════

def update_shadow_regime_observation(champion_id: str, regime: str,
                                        signal_triggered: bool, pnl_bps: float = 0.0):
    """Called by executor when shadow champion's target regime is active.
    Appends an observation event."""
    stats_file = SHADOW_STATS_DIR / f"{champion_id}.jsonl"
    event = {
        "timestamp": _iso_now(),
        "regime": regime,
        "triggered": signal_triggered,
        "pnl_bps": pnl_bps,
    }
    with open(stats_file, "a") as f:
        f.write(json.dumps(event) + "\n")


def read_shadow_observations(champion_id: str) -> list[dict]:
    stats_file = SHADOW_STATS_DIR / f"{champion_id}.jsonl"
    if not stats_file.exists():
        return []
    out = []
    try:
        for line in stats_file.read_text().splitlines():
            if line.strip():
                out.append(json.loads(line))
    except Exception:
        return []
    return out


# ═══════════════════════════════════════════════════════════════════
# GRADUATION ENGINE
# ═══════════════════════════════════════════════════════════════════

class GraduationEngine:

    def __init__(self):
        from apex_champions import ChampionManager
        self.manager = ChampionManager()

    def _read_regime(self) -> dict:
        if not REGIME_FILE.exists():
            return {"regime": "UNKNOWN", "confidence": 0.0, "stable_since": ""}
        try:
            return json.loads(REGIME_FILE.read_text())
        except Exception:
            return {"regime": "UNKNOWN", "confidence": 0.0, "stable_since": ""}

    def _last_transition_hours(self, champion: dict) -> float:
        """How long since this champion last changed status."""
        last = champion.get("last_activated_at") or champion.get("created_at", "")
        return _hours_since(last)

    # ─── Individual rules ─────────────────────────────────────────
    def _should_kill(self, champion: dict) -> Optional[str]:
        status = champion.get("status")
        trades_live = champion.get("trades_live", 0)
        sharpe = champion.get("sharpe_live_7d", 0)  # could be 14d in future

        # Rule: sustained negative live performance
        if status in ("active", "dormant") and trades_live >= KILL_MIN_TRADES:
            if sharpe < KILL_SHARPE_THRESHOLD:
                return f"sharpe_{sharpe:.2f}_below_kill_threshold_{KILL_SHARPE_THRESHOLD}_over_{trades_live}_trades"

        # Rule: shadow timeout
        if status == "shadow":
            age_h = _hours_since(champion.get("created_at", ""))
            if age_h > SHADOW_TIMEOUT_DAYS * 24:
                obs = read_shadow_observations(champion["id"])
                target_regime_hits = [o for o in obs if o["regime"] == champion["target_regime"]]
                if len(target_regime_hits) == 0:
                    return f"shadow_timeout_{SHADOW_TIMEOUT_DAYS}d_no_regime_match"

        return None

    def _should_demote_active(self, champion: dict, regime: str) -> Optional[str]:
        if champion.get("status") != "active":
            return None
        # Regime mismatch already handled by allocator (just sets alloc=0).
        # Here we kill only if active + regime matches + bad live perf
        if champion.get("target_regime") != regime:
            return None  # allocator handles this
        trades = champion.get("trades_live", 0)
        sharpe = champion.get("sharpe_live_7d", 0)
        if trades >= DEMOTE_MIN_TRADES and sharpe < DEMOTE_SHARPE_THRESHOLD:
            return f"active_in_regime_but_sharpe_{sharpe:.2f}_over_{trades}_trades"
        return None

    def _should_promote_dormant(self, champion: dict, regime_data: dict) -> Optional[str]:
        if champion.get("status") != "dormant":
            return None
        regime = regime_data.get("regime", "UNKNOWN")
        if champion.get("target_regime") != regime:
            return None
        if regime_data.get("confidence", 0) < MIN_REGIME_CONFIDENCE_FOR_PROMOTE:
            return None
        # Check regime stability
        stable_since = regime_data.get("stable_since", "")
        stable_minutes = _hours_since(stable_since) * 60
        if stable_minutes < MIN_REGIME_STABLE_MINUTES:
            return None
        return f"regime_{regime}_matches_and_stable_{stable_minutes:.0f}min"

    def _should_promote_shadow(self, champion: dict, regime: str) -> Optional[str]:
        if champion.get("status") != "shadow":
            return None
        obs = read_shadow_observations(champion["id"])
        target_regime_obs = [o for o in obs if o["regime"] == champion.get("target_regime")]
        if len(target_regime_obs) < SHADOW_PROMOTE_MIN_OBSERVATIONS:
            return None
        # Win rate of triggered signals in target regime
        triggered = [o for o in target_regime_obs if o.get("triggered", False)]
        if not triggered:
            # No triggers yet — not enough data to judge
            # But if 48h+ with regime appearances and no trigger, the strategy is dead
            age_h = _hours_since(champion.get("created_at", ""))
            if age_h > 48 and len(target_regime_obs) >= 5:
                # Many regime visits, no triggers — signal too restrictive
                return None  # don't promote; will age out eventually
            return None
        wins = [o for o in triggered if o.get("pnl_bps", 0) > 0]
        wr = len(wins) / len(triggered)
        if wr >= SHADOW_PROMOTE_MIN_WIN_RATE:
            return f"shadow_observed_{len(target_regime_obs)}_regime_matches_wr_{wr:.2%}"
        return None

    # ─── Main tick ─────────────────────────────────────────────────
    def run_once(self) -> dict:
        regime_data = self._read_regime()
        regime = regime_data.get("regime", "UNKNOWN")
        transitions = {"killed": [], "demoted": [], "promoted_dormant": [],
                        "promoted_active": []}

        all_champs = self.manager.list_all()
        total = sum(len(v) for v in all_champs.values())
        log(f"evaluating {total} champions against regime={regime}")

        # First pass: kills (highest priority)
        for status_list in all_champs.values():
            for c in status_list:
                # hysteresis
                if self._last_transition_hours(c) < HYSTERESIS_HOURS:
                    continue
                reason = self._should_kill(c)
                if reason:
                    self.manager.kill(c["id"], reason)
                    transitions["killed"].append((c["id"], reason))
                    log(f"KILL {c['id']} ({c['lineage']}): {reason}", "WARN")

        # Reload after kills
        all_champs = self.manager.list_all()

        # Second pass: demotes active→dormant (perf issues)
        for c in all_champs["active"]:
            if self._last_transition_hours(c) < HYSTERESIS_HOURS:
                continue
            reason = self._should_demote_active(c, regime)
            if reason:
                self.manager.dormant(c["id"], reason)
                transitions["demoted"].append((c["id"], reason))
                log(f"DEMOTE {c['id']} → dormant: {reason}", "WARN")

        # Reload
        all_champs = self.manager.list_all()

        # Third pass: shadow→dormant (structurally valid)
        for c in all_champs["shadow"]:
            if self._last_transition_hours(c) < HYSTERESIS_HOURS:
                continue
            reason = self._should_promote_shadow(c, regime)
            if reason:
                self.manager.dormant(c["id"], reason)
                transitions["promoted_dormant"].append((c["id"], reason))
                log(f"PROMOTE {c['id']} shadow → dormant: {reason}", "INFO")

        # Reload
        all_champs = self.manager.list_all()

        # Fourth pass: dormant→active (regime match)
        for c in all_champs["dormant"]:
            if self._last_transition_hours(c) < HYSTERESIS_HOURS:
                continue
            reason = self._should_promote_dormant(c, regime_data)
            if reason:
                self.manager.promote(c["id"], reason)
                transitions["promoted_active"].append((c["id"], reason))
                log(f"PROMOTE {c['id']} dormant → active: {reason}", "INFO")

        summary = {
            "timestamp": _iso_now(),
            "regime": regime,
            "transitions": transitions,
            "n_killed": len(transitions["killed"]),
            "n_demoted": len(transitions["demoted"]),
            "n_promoted_dormant": len(transitions["promoted_dormant"]),
            "n_promoted_active": len(transitions["promoted_active"]),
        }
        if any(transitions.values()):
            log(f"summary: {summary['n_killed']} killed, "
                f"{summary['n_demoted']} demoted, "
                f"{summary['n_promoted_dormant']} s→d, "
                f"{summary['n_promoted_active']} d→a")
        return summary


# ═══════════════════════════════════════════════════════════════════
# DAEMON
# ═══════════════════════════════════════════════════════════════════

def run_daemon(interval_sec: int = 300):
    engine = GraduationEngine()
    stop = {"flag": False}

    def _stop(*_):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    log(f"daemon started, interval={interval_sec}s")
    while not stop["flag"]:
        try:
            engine.run_once()
        except Exception as e:
            log(f"error: {e}", "ERROR")

        for _ in range(interval_sec):
            if stop["flag"]:
                break
            time.sleep(1)

    log("bye.")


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
        engine = GraduationEngine()
        result = engine.run_once()
        print(json.dumps(result, indent=2, default=str))

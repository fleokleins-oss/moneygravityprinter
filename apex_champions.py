#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════╗
║  apex_champions.py — Portfolio Manager (APEX v2 Core 2)             ║
╠══════════════════════════════════════════════════════════════════════╣
║                                                                      ║
║  Manages a directory-based champion ensemble:                        ║
║    champions/active/    — currently allocated capital                ║
║    champions/dormant/   — waiting for their regime to appear         ║
║    champions/shadow/    — being paper-tested, not yet qualified      ║
║    champions/graveyard/ — retired                                    ║
║                                                                      ║
║  All transitions are atomic (tmp + rename). Inter-process safety via ║
║  champions/.lock flock file.                                         ║
║                                                                      ║
║  Usage:                                                              ║
║    from apex_champions import ChampionManager                       ║
║    mgr = ChampionManager()                                           ║
║    mgr.list_active()                                                 ║
║    mgr.promote(genome_dict, target_regime="RANGE")                  ║
║    mgr.demote(champion_id, reason="sharpe_negative_7d")             ║
║                                                                      ║
║  CLI:                                                                ║
║    python3 apex_champions.py list                                   ║
║    python3 apex_champions.py bootstrap  # seeds from champion_genome.json║
║    python3 apex_champions.py status                                 ║
║                                                                      ║
╚══════════════════════════════════════════════════════════════════════╝
"""
from __future__ import annotations
import os
import sys
import json
import time
import fcntl
import uuid
import hashlib
import tempfile
import argparse
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional
from dataclasses import dataclass, asdict, field

STATE_DIR = Path(os.environ.get("CRISPR_STATE", "/root/crispr_state"))
CHAMPIONS_ROOT = STATE_DIR / "champions"
LOCK_FILE = CHAMPIONS_ROOT / ".lock"
HISTORY_FILE = STATE_DIR / "champion_history_v2.jsonl"

SUBDIRS = ["active", "dormant", "shadow", "graveyard"]


def _ensure_dirs():
    CHAMPIONS_ROOT.mkdir(parents=True, exist_ok=True)
    for sub in SUBDIRS:
        (CHAMPIONS_ROOT / sub).mkdir(exist_ok=True)
    LOCK_FILE.touch(exist_ok=True)


_ensure_dirs()


# ═══════════════════════════════════════════════════════════════════
# LOCKING (inter-process safety for champion state transitions)
# ═══════════════════════════════════════════════════════════════════

class ChampionLock:
    """Filesystem flock wrapper. Used by CRISPR when promoting/demoting
    while live_executor may be reading. Short-held (<100ms typical)."""
    def __init__(self, timeout_sec: float = 5.0):
        self.timeout = timeout_sec
        self._fd = None

    def __enter__(self):
        self._fd = open(LOCK_FILE, "w")
        start = time.time()
        while True:
            try:
                fcntl.flock(self._fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.time() - start > self.timeout:
                    self._fd.close()
                    raise TimeoutError(f"Could not acquire champion lock in {self.timeout}s")
                time.sleep(0.05)

    def __exit__(self, *exc):
        if self._fd:
            fcntl.flock(self._fd.fileno(), fcntl.LOCK_UN)
            self._fd.close()
            self._fd = None


def atomic_write_json(data: dict, path: Path):
    """POSIX atomic JSON write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".champ_tmp_",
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


# ═══════════════════════════════════════════════════════════════════
# CHAMPION OBJECT
# ═══════════════════════════════════════════════════════════════════

@dataclass
class Champion:
    # Identity
    id: str                              # "champ_XXXXXXXX" unique per instance
    genome_id: str                       # genome hash (may have duplicates across slots)
    lineage: str                         # strategy name (D_VWAP, B_LVRSQ, etc)
    symbol: str                          # target symbol

    # Regime targeting
    target_regime: str                   # RANGE | TRENDING_UP | TRENDING_DOWN | ANY
    regime_confidence: float             # how strongly it prefers this regime [0,1]

    # Performance (from Gauntlet/backtests)
    sharpe: float
    hermetic_quantum_score: float
    portals_passed: int
    n_trades_backtest: int
    historical_wr: float
    historical_avg_win_bps: float
    historical_avg_loss_bps: float

    # Genome parameters (passed through to live_executor signal compute)
    horizon_sec: int
    vwap_window_bars: int = 1440
    vwap_entry_threshold_bps: float = 8.0
    vwap_weight: float = 1.0
    lvr_min_persistence_bars: int = 12
    lvr_min_stale_bps: float = 2.0
    lvr_weight: float = 0.0
    bf_range_window_bars: int = 720
    bf_volume_weakness_threshold: float = 0.7
    bf_weight: float = 0.0
    entry_z_threshold: float = 1.5
    cooldown_bars: int = 360
    stop_loss_bps: float = 40.0
    time_stop_ratio: float = 1.0

    # Live stats (updated by executor)
    status: str = "shadow"               # active | dormant | shadow | graveyard
    created_at: str = ""
    last_activated_at: str = ""
    last_regime_match_at: str = ""
    trades_live: int = 0
    pnl_live_bps: float = 0.0
    wr_live: float = 0.0
    sharpe_live_7d: float = 0.0
    current_allocation: float = 0.0

    # Bookkeeping
    parent_ids: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    def __post_init__(self):
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).isoformat()
        if not self.id:
            self.id = "champ_" + hashlib.sha256(
                f"{self.genome_id}_{self.symbol}_{time.time_ns()}".encode()
            ).hexdigest()[:10]


# ═══════════════════════════════════════════════════════════════════
# MANAGER
# ═══════════════════════════════════════════════════════════════════

class ChampionManager:

    def __init__(self):
        _ensure_dirs()

    # ─── Listing ───────────────────────────────────────────────────
    def _list_dir(self, subdir: str) -> list[dict]:
        d = CHAMPIONS_ROOT / subdir
        results = []
        if not d.exists():
            return results
        for f in d.glob("champ_*.json"):
            try:
                results.append(json.loads(f.read_text()))
            except Exception:
                continue
        return results

    def list_active(self) -> list[dict]:
        return self._list_dir("active")

    def list_dormant(self) -> list[dict]:
        return self._list_dir("dormant")

    def list_shadow(self) -> list[dict]:
        return self._list_dir("shadow")

    def list_graveyard(self) -> list[dict]:
        return self._list_dir("graveyard")

    def list_all(self) -> dict:
        return {
            "active": self.list_active(),
            "dormant": self.list_dormant(),
            "shadow": self.list_shadow(),
            "graveyard": self.list_graveyard(),
        }

    # ─── Core operations ───────────────────────────────────────────
    def _find_file(self, champion_id: str) -> Optional[Path]:
        for sub in SUBDIRS:
            f = CHAMPIONS_ROOT / sub / f"{champion_id}.json"
            if f.exists():
                return f
        return None

    def get(self, champion_id: str) -> Optional[dict]:
        f = self._find_file(champion_id)
        if f is None:
            return None
        return json.loads(f.read_text())

    def _log_transition(self, event: str, champion: dict,
                         from_status: str, to_status: str, reason: str = ""):
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "champion_id": champion["id"],
            "lineage": champion["lineage"],
            "symbol": champion["symbol"],
            "target_regime": champion["target_regime"],
            "from_status": from_status,
            "to_status": to_status,
            "reason": reason,
            "sharpe": champion.get("sharpe", 0),
            "hermetic_quantum_score": champion.get("hermetic_quantum_score", 0),
        }
        with open(HISTORY_FILE, "a") as f:
            f.write(json.dumps(entry) + "\n")

    def _move(self, champion_id: str, to_subdir: str, reason: str = "") -> bool:
        with ChampionLock():
            src_file = self._find_file(champion_id)
            if src_file is None:
                return False
            from_subdir = src_file.parent.name

            # Read, update status, write to new location atomically
            champ_data = json.loads(src_file.read_text())
            old_status = champ_data.get("status", from_subdir)
            champ_data["status"] = to_subdir
            if to_subdir == "active":
                champ_data["last_activated_at"] = datetime.now(timezone.utc).isoformat()

            dst_file = CHAMPIONS_ROOT / to_subdir / f"{champion_id}.json"
            atomic_write_json(champ_data, dst_file)
            # Delete original
            try:
                src_file.unlink()
            except Exception:
                pass

            self._log_transition(
                event=f"{from_subdir}_to_{to_subdir}",
                champion=champ_data,
                from_status=old_status,
                to_status=to_subdir,
                reason=reason,
            )
            return True

    def add_shadow(self, champion: Champion) -> str:
        """Add new shadow champion (e.g. CRISPR survivor awaiting validation)."""
        champion.status = "shadow"
        with ChampionLock():
            f = CHAMPIONS_ROOT / "shadow" / f"{champion.id}.json"
            atomic_write_json(asdict(champion), f)
            self._log_transition("new_shadow", asdict(champion),
                                   "none", "shadow", "crispr_survivor")
        return champion.id

    def promote(self, champion_id: str, reason: str = "") -> bool:
        """shadow → active, dormant → active."""
        return self._move(champion_id, "active", reason)

    def dormant(self, champion_id: str, reason: str = "") -> bool:
        """active → dormant (bad regime), or shadow → dormant (good enough to wait)."""
        return self._move(champion_id, "dormant", reason)

    def kill(self, champion_id: str, reason: str = "") -> bool:
        """Any → graveyard (permanent retirement)."""
        return self._move(champion_id, "graveyard", reason)

    def update_live_stats(self, champion_id: str, stats: dict):
        """Called by executor to update live performance. Partial merge."""
        with ChampionLock():
            f = self._find_file(champion_id)
            if f is None:
                return False
            data = json.loads(f.read_text())
            for k, v in stats.items():
                if k in data:
                    data[k] = v
            atomic_write_json(data, f)
            return True

    # ─── Bootstrap ─────────────────────────────────────────────────
    def bootstrap_from_v1(self, v1_champion_path: Path = None):
        """Migrate old single champion_genome.json into v2 active/."""
        if v1_champion_path is None:
            v1_champion_path = STATE_DIR / "champion_genome.json"
        if not v1_champion_path.exists():
            print(f"[bootstrap] no v1 champion at {v1_champion_path}")
            return None

        v1 = json.loads(v1_champion_path.read_text())

        champion = Champion(
            id="",  # auto-generated
            genome_id=v1.get("genome_id", "unknown"),
            lineage=v1.get("lineage", "D_VWAP_seed"),
            symbol="ADAUSDT",  # known from multiverse
            target_regime="RANGE",  # D_VWAP is mean-reversion = range
            regime_confidence=0.8,
            sharpe=v1.get("sharpe", 0.82),
            hermetic_quantum_score=0.53,  # computed earlier
            portals_passed=v1.get("portals_passed", 3),
            n_trades_backtest=v1.get("n_trades", 12),
            historical_wr=v1.get("win_rate", 0.5),
            historical_avg_win_bps=50.0,  # estimated
            historical_avg_loss_bps=-40.0,
            horizon_sec=v1.get("horizon_sec", 3600),
            vwap_window_bars=v1.get("vwap_window_bars", 1440),
            vwap_entry_threshold_bps=v1.get("vwap_entry_threshold_bps", 8.0),
            vwap_weight=v1.get("vwap_weight", 1.0),
            entry_z_threshold=v1.get("entry_z_threshold", 1.5),
            cooldown_bars=v1.get("cooldown_bars", 360),
            stop_loss_bps=v1.get("stop_loss_bps", 40.0),
        )

        with ChampionLock():
            f = CHAMPIONS_ROOT / "active" / f"{champion.id}.json"
            atomic_write_json(asdict(champion), f)
            self._log_transition("v1_bootstrap", asdict(champion),
                                   "v1", "active", "migrated_from_v1")

        print(f"[bootstrap] migrated v1 → {champion.id} as ACTIVE (regime=RANGE)")
        return champion.id

    def bootstrap_shadows_from_multiverse(self, results_path: Path,
                                             max_shadows: int = 10):
        """Seed shadow champions from top-N Multiverse partials."""
        if not results_path.exists():
            print(f"[bootstrap] no results at {results_path}")
            return []

        import pandas as pd
        data = json.loads(results_path.read_text())
        rows = data.get("results", data) if isinstance(data, dict) else data
        df = pd.DataFrame(rows)

        # Take top-N PARTIAL by sharpe (structurally sound, just not 3/3)
        partials = df[df["verdict"] == "PARTIAL"].sort_values("sharpe", ascending=False)
        top_n = partials.head(max_shadows)

        created = []
        for _, row in top_n.iterrows():
            # Infer target regime from strategy lineage
            lineage_base = row["strategy"].split("@")[0]
            regime_guess = {
                "D_VWAP": "RANGE",
                "B_LVRSQ": "RANGE",
                "C_LiqDens": "RANGE",
                "E_BreakFail": "RANGE",
                "A_VEA": "RANGE",
                "F_CrossMom": "TRENDING_UP",
            }.get(lineage_base, "ANY")

            # Parse horizon
            horizon_str = row["strategy"].split("@")[-1] if "@" in row["strategy"] else "1h"
            horizon_map = {"15min": 900, "30min": 1800, "1h": 3600, "2h": 7200, "4h": 14400}
            horizon_sec = horizon_map.get(horizon_str, 3600)

            champion = Champion(
                id="",
                genome_id=f"mv_{row['strategy']}_{row['symbol']}"[:40],
                lineage=row["strategy"],
                symbol=row["symbol"],
                target_regime=regime_guess,
                regime_confidence=0.6,  # inferred, not measured
                sharpe=float(row["sharpe"]),
                hermetic_quantum_score=0.50,  # will be recomputed
                portals_passed=2,
                n_trades_backtest=int(row.get("n_trades", 0)),
                historical_wr=float(row.get("wr", 50)) / 100,
                historical_avg_win_bps=abs(float(row.get("pnl_bps", 0))) / max(1, int(row.get("n_trades", 1))) * 2,
                historical_avg_loss_bps=-abs(float(row.get("pnl_bps", 0))) / max(1, int(row.get("n_trades", 1))),
                horizon_sec=horizon_sec,
                vwap_window_bars=max(120, horizon_sec // 5),
                entry_z_threshold=1.5,
            )
            self.add_shadow(champion)
            created.append(champion.id)

        print(f"[bootstrap] seeded {len(created)} shadow champions from Multiverse partials")
        return created

    # ─── Summary ───────────────────────────────────────────────────
    def summary(self) -> dict:
        all_ = self.list_all()
        return {
            "active_count": len(all_["active"]),
            "dormant_count": len(all_["dormant"]),
            "shadow_count": len(all_["shadow"]),
            "graveyard_count": len(all_["graveyard"]),
            "active_total_allocation": sum(c.get("current_allocation", 0) for c in all_["active"]),
            "active_regimes": sorted(set(c["target_regime"] for c in all_["active"])),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }


# ═══════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["list", "bootstrap", "status", "summary"])
    ap.add_argument("--results", default="/root/results.json")
    ap.add_argument("--v1-path", default=None)
    ap.add_argument("--max-shadows", type=int, default=10)
    args = ap.parse_args()

    mgr = ChampionManager()

    if args.cmd == "bootstrap":
        mgr.bootstrap_from_v1(Path(args.v1_path) if args.v1_path else None)
        if Path(args.results).exists():
            mgr.bootstrap_shadows_from_multiverse(Path(args.results), args.max_shadows)

    elif args.cmd == "list":
        for sub in SUBDIRS:
            champs = mgr._list_dir(sub)
            print(f"\n── {sub.upper()} ({len(champs)}) ──")
            for c in champs:
                print(f"  {c['id']} · {c['lineage']} · {c['symbol']} · "
                      f"regime={c['target_regime']} · sharpe={c.get('sharpe', 0):.2f} · "
                      f"alloc={c.get('current_allocation', 0):.2%}")

    elif args.cmd in ("status", "summary"):
        print(json.dumps(mgr.summary(), indent=2))


if __name__ == "__main__":
    main()

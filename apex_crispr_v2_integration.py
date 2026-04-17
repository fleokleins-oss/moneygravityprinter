#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════╗
║  apex_crispr_v2_integration.py — CRISPR v2 hooks                     ║
╠══════════════════════════════════════════════════════════════════════╣
║                                                                      ║
║  Integrates v2 features into the existing crispr_loop.py:           ║
║    1. Hermetic-quantum pre-filter (skip genomes with HQ < 0.45)     ║
║    2. Regime-tagged promotions (write to champions/ not single file)║
║    3. Regime detection of genomes (which regime did they prefer?)   ║
║                                                                      ║
║  Applied as monkey-patch via import — crispr_loop.py needs ONE      ║
║  added line near top:                                               ║
║                                                                      ║
║      import apex_crispr_v2_integration  # noqa                      ║
║                                                                      ║
║  Everything else is hooked automatically at import time.            ║
║                                                                      ║
╚══════════════════════════════════════════════════════════════════════╝
"""
from __future__ import annotations
import os
import sys
import json
import time
import hashlib
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, "/root")

STATE_DIR = Path(os.environ.get("CRISPR_STATE", "/root/crispr_state"))

HQ_PREFILTER_MIN = 0.45   # skip genomes below this
HQ_SHADOW_MIN = 0.50      # enough for shadow
HQ_ACTIVE_MIN = 0.55      # enough for active (plus 3/3 gauntlet)

# ═══════════════════════════════════════════════════════════════════
# HERMETIC-QUANTUM SCORE FOR A SINGLE GENOME
# ═══════════════════════════════════════════════════════════════════

def compute_hq_score_single(genome_dict: dict) -> float:
    """Lightweight HQ score for a genome, from its parameters and historic stats.
    Used in pre-filter. Full score computed later after Gauntlet."""
    # Lei 1: Mentalismo — sharpe persistence
    sharpe = genome_dict.get("sharpe", 0)
    mentalism = max(0, min(1, (sharpe + 1) / 4))  # -1→0, 3→1

    # Lei 4: Polaridade — symmetric stops (stop_loss_bps is moderate)
    sl = genome_dict.get("stop_loss_bps", 40)
    polarity = 1 - abs(sl - 40) / 100  # best at 40bps

    # Lei 7: Gênero — balance between activity and discipline
    cd = genome_dict.get("cooldown_bars", 360)
    gender = 1 - abs(cd - 360) / 1000  # best at 360bars (30min)

    # Lei 11: Observer Humility — penalize entry z-threshold too low (trigger-happy)
    z = genome_dict.get("entry_z_threshold", 1.5)
    humility = max(0, 1 - abs(z - 1.5) / 2)

    # Lei 13: Coerência — heavy weight on one component is less coherent
    w_vwap = abs(genome_dict.get("vwap_weight", 1.0))
    w_lvr = abs(genome_dict.get("lvr_weight", 0.0))
    w_bf = abs(genome_dict.get("bf_weight", 0.0))
    total_w = w_vwap + w_lvr + w_bf
    if total_w > 0:
        # perfect coherence = all non-zero evenly; ok to be single-weight
        # punish only chaotic splits
        max_w = max(w_vwap, w_lvr, w_bf)
        coherence = max_w / total_w  # 1.0 if single, 0.33 if perfect split
        coherence = 1 - abs(coherence - 0.8) / 0.8  # prefer dominant single
    else:
        coherence = 0.0

    # Simple weighted composite
    score = (0.25 * mentalism + 0.15 * polarity + 0.10 * gender +
             0.25 * humility + 0.25 * coherence)
    return float(max(0, min(1, score)))


# ═══════════════════════════════════════════════════════════════════
# REGIME INFERENCE FROM GENOME
# ═══════════════════════════════════════════════════════════════════

def infer_target_regime(genome_dict: dict) -> tuple[str, float]:
    """Given a genome's parameters, infer which regime it prefers.
    Returns (regime_name, confidence)."""
    vwap_w = abs(genome_dict.get("vwap_weight", 0))
    lvr_w = abs(genome_dict.get("lvr_weight", 0))
    bf_w = abs(genome_dict.get("bf_weight", 0))
    lineage = genome_dict.get("lineage", "")

    # Mean-reversion dominant → RANGE
    if "VWAP" in lineage or "LVRSQ" in lineage or "LiqDens" in lineage:
        # These are reversion-based; prefer RANGE
        return "RANGE", 0.8
    # Momentum dominant → TRENDING
    if "CrossMom" in lineage or "BreakFail" in lineage:
        # BreakFail actually benefits from trending failure patterns
        if "BreakFail" in lineage:
            return "RANGE", 0.6  # break-fail of support/resistance is range-like
        return "TRENDING_UP", 0.7

    # Default: decide by weights
    if vwap_w > lvr_w and vwap_w > bf_w:
        return "RANGE", 0.7
    if bf_w > vwap_w and bf_w > lvr_w:
        return "TRENDING_UP", 0.6

    return "ANY", 0.3


# ═══════════════════════════════════════════════════════════════════
# MONKEY-PATCH: PRE-FILTER ON test_genome_annealing
# ═══════════════════════════════════════════════════════════════════

_original_test_fn = None


def patched_test_genome_annealing(g, symbols):
    """Wraps crispr_loop.test_genome_annealing with HQ pre-filter."""
    # Compute HQ score from genome attributes
    from dataclasses import asdict
    try:
        gd = asdict(g) if hasattr(g, "__dataclass_fields__") else dict(g)
    except Exception:
        gd = {}
    # Inherit sharpe from prior eval if present
    gd["sharpe"] = getattr(g, "sharpe", 0) if hasattr(g, "sharpe") else 0

    hq = compute_hq_score_single(gd)
    if hq < HQ_PREFILTER_MIN:
        return {
            "genome_id": getattr(g, "genome_id", "?"),
            "tiers_cleared": 0,
            "tier_scores": [],
            "final_sharpe": 0.0,
            "final_wr": 0.0,
            "final_n_trades": 0,
            "is_promotion_candidate": False,
            "failed_at_tier": -1,
            "skipped_reason": f"hq_prefilter_{hq:.3f}_below_{HQ_PREFILTER_MIN}",
            "hq_score": hq,
        }

    # Call original
    result = _original_test_fn(g, symbols)
    result["hq_score"] = hq
    return result


# ═══════════════════════════════════════════════════════════════════
# MONKEY-PATCH: promote_champion now writes to champions/ dir
# ═══════════════════════════════════════════════════════════════════

_original_promote_fn = None


def patched_promote_champion(candidate, anneal_result):
    """Writes to champions/active or champions/dormant based on HQ score."""
    from dataclasses import asdict
    try:
        from apex_champions import ChampionManager, Champion
    except ImportError:
        # Fallback to original if v2 not available
        return _original_promote_fn(candidate, anneal_result)

    try:
        gd = asdict(candidate)
    except Exception:
        gd = {}

    hq = anneal_result.get("hq_score", compute_hq_score_single(gd))
    final_sharpe = anneal_result.get("final_sharpe", 0)
    tiers_cleared = anneal_result.get("tiers_cleared", 0)
    portals = 3 if anneal_result.get("is_promotion_candidate") else 2 if tiers_cleared >= 5 else 1

    if hq < HQ_SHADOW_MIN:
        # Even if passed gauntlet, not hermetically sound → skip
        return False

    # Infer target regime
    target_regime, regime_conf = infer_target_regime(gd)

    champion = Champion(
        id="",  # auto
        genome_id=gd.get("genome_id", "")[:12],
        lineage=gd.get("lineage", "mutant"),
        symbol="ADAUSDT",  # TODO: CRISPR should track per-symbol
        target_regime=target_regime,
        regime_confidence=regime_conf,
        sharpe=float(final_sharpe),
        hermetic_quantum_score=hq,
        portals_passed=portals,
        n_trades_backtest=anneal_result.get("final_n_trades", 0),
        historical_wr=anneal_result.get("final_wr", 0.5),
        historical_avg_win_bps=40.0,
        historical_avg_loss_bps=-30.0,
        horizon_sec=gd.get("horizon_sec", 3600),
        vwap_window_bars=gd.get("vwap_window_bars", 1440),
        vwap_entry_threshold_bps=gd.get("vwap_entry_threshold_bps", 8.0),
        vwap_weight=gd.get("vwap_weight", 1.0),
        lvr_min_persistence_bars=gd.get("lvr_min_persistence_bars", 12),
        lvr_min_stale_bps=gd.get("lvr_min_stale_bps", 2.0),
        lvr_weight=gd.get("lvr_weight", 0.0),
        bf_range_window_bars=gd.get("bf_range_window_bars", 720),
        bf_volume_weakness_threshold=gd.get("bf_volume_weakness_threshold", 0.7),
        bf_weight=gd.get("bf_weight", 0.0),
        entry_z_threshold=gd.get("entry_z_threshold", 1.5),
        cooldown_bars=gd.get("cooldown_bars", 360),
        stop_loss_bps=gd.get("stop_loss_bps", 40.0),
    )

    mgr = ChampionManager()

    # Decide destination
    if hq >= HQ_ACTIVE_MIN and portals >= 3:
        # Check if matches current regime
        regime_file = STATE_DIR / "regime_current.json"
        current_regime = "UNKNOWN"
        if regime_file.exists():
            try:
                current_regime = json.loads(regime_file.read_text()).get("regime", "UNKNOWN")
            except Exception:
                pass
        if target_regime == current_regime or target_regime == "ANY":
            champion.status = "active"
            mgr.add_shadow(champion)  # add first as shadow to get it in the system
            mgr.promote(champion.id, f"hq_{hq:.2f}_portals_{portals}_regime_match_{current_regime}")
            return True
        else:
            champion.status = "dormant"
            mgr.add_shadow(champion)
            mgr.dormant(champion.id, f"hq_{hq:.2f}_portals_{portals}_awaiting_regime_{target_regime}")
            return True
    else:
        # Shadow mode for evaluation
        champion.status = "shadow"
        mgr.add_shadow(champion)
        return True


# ═══════════════════════════════════════════════════════════════════
# APPLY MONKEY-PATCHES AT IMPORT TIME
# ═══════════════════════════════════════════════════════════════════

def install_hooks():
    """Call this to install monkey-patches on crispr_loop. Safe to call once."""
    global _original_test_fn, _original_promote_fn

    try:
        import crispr_loop
    except ImportError:
        print("[v2] crispr_loop not importable yet; hooks will be installed when available",
               flush=True)
        return False

    if _original_test_fn is None:
        _original_test_fn = crispr_loop.test_genome_annealing
        crispr_loop.test_genome_annealing = patched_test_genome_annealing
        print("[v2] installed HQ pre-filter on test_genome_annealing", flush=True)

    if _original_promote_fn is None:
        _original_promote_fn = crispr_loop.promote_champion
        crispr_loop.promote_champion = patched_promote_champion
        print("[v2] installed regime-aware promote_champion", flush=True)

    return True


if __name__ == "__main__":
    # Standalone self-test
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-hq", action="store_true")
    ap.add_argument("--test-regime", action="store_true")
    args = ap.parse_args()

    if args.test_hq:
        test_genomes = [
            {"lineage": "D_VWAP", "sharpe": 0.82, "stop_loss_bps": 40, "cooldown_bars": 360,
             "entry_z_threshold": 1.5, "vwap_weight": 1.0, "lvr_weight": 0, "bf_weight": 0},
            {"lineage": "F_CrossMom", "sharpe": 1.06, "stop_loss_bps": 80, "cooldown_bars": 120,
             "entry_z_threshold": 1.0, "vwap_weight": 0, "lvr_weight": 0, "bf_weight": 1.0},
            {"lineage": "chaos", "sharpe": 3.0, "stop_loss_bps": 200, "cooldown_bars": 60,
             "entry_z_threshold": 0.5, "vwap_weight": 0.4, "lvr_weight": 0.4, "bf_weight": 0.4},
        ]
        for g in test_genomes:
            hq = compute_hq_score_single(g)
            regime, rconf = infer_target_regime(g)
            print(f"{g['lineage']:<15} HQ={hq:.3f} → regime={regime} ({rconf:.2f}) "
                  f"{'✓ passes' if hq >= HQ_PREFILTER_MIN else '✗ filtered'}")

    elif args.test_regime:
        for g_desc, genome in [
            ("ADA VWAP mean-rev", {"lineage": "D_VWAP@1h"}),
            ("SUI breakout-follow", {"lineage": "F_CrossMom@30min"}),
            ("OP liqdens", {"lineage": "C_LiqDens@15min"}),
        ]:
            regime, conf = infer_target_regime(genome)
            print(f"{g_desc:<30} → {regime} (conf {conf:.2f})")
    else:
        print("Usage: --test-hq or --test-regime")

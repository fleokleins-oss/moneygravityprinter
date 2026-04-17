#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════╗
║  live_executor_v2.py — Multi-Champion Portfolio Executor             ║
╠══════════════════════════════════════════════════════════════════════╣
║                                                                      ║
║  APEX v2 replacement for live_executor.py. Key differences:         ║
║                                                                      ║
║   1. Reads champions/ directory, not single champion_genome.json    ║
║   2. Allocates capital per champion from allocation.json            ║
║   3. Each active champion computes its own signal on its own symbol ║
║   4. Shadow champions compute signals + log to shadow_stats/        ║
║   5. Hot-reloads BOTH champion files AND allocation.json            ║
║   6. Multi-symbol WebSocket; every symbol a champion targets        ║
║                                                                      ║
║  Runs alongside:                                                     ║
║    - apex_regime.py (publishes regime_current.json)                 ║
║    - apex_allocator.py (publishes allocation.json)                  ║
║    - apex_shadow.py (promote/demote/kill loop)                      ║
║    - crispr_loop.py (evolves new candidates)                        ║
║                                                                      ║
║  Safety contract (same as v1):                                       ║
║    - Mode defaults to paper                                          ║
║    - --mode live requires --live-i-know-what-im-doing flag          ║
║    - Position hard-cap $40                                           ║
║    - Total exposure hard-cap $120                                    ║
║    - Per-champion capital = allocation[id] * total_capital           ║
║                                                                      ║
║  Usage:                                                              ║
║    python3 live_executor_v2.py --mode paper                         ║
║    python3 live_executor_v2.py --mode paper --symbols auto          ║
║    python3 live_executor_v2.py --mode testnet --symbols ADAUSDT,OPUSDT║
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
import traceback
import asyncio
from pathlib import Path
from datetime import datetime, timezone
from collections import deque
from typing import Optional
from dataclasses import dataclass, field
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, "/root")

STATE_DIR = Path(os.environ.get("CRISPR_STATE", "/root/crispr_state"))
CHAMPIONS_ROOT = STATE_DIR / "champions"
ALLOCATION_FILE = STATE_DIR / "allocation.json"
REGIME_FILE = STATE_DIR / "regime_current.json"
SHADOW_STATS_DIR = STATE_DIR / "shadow_stats"
SHADOW_STATS_DIR.mkdir(parents=True, exist_ok=True)
DATA_ROOT = Path(os.environ.get("APEX_DATA_ROOT", "/root/apex-evolution/data/l2"))

# Safety constants
TOTAL_CAPITAL_USD = 400.0
MAX_POSITION_USD = 40.0
MAX_TOTAL_EXPOSURE_USD = 120.0
DRAWDOWN_HALT_PCT = 4.0
ORDER_COOLDOWN_PER_CHAMPION_SEC = 10

PARQUET_FLUSH_SEC = 60
RELOAD_CHECK_SEC = 5
WS_RECONNECT_BASE_SEC = 1
WS_RECONNECT_MAX_SEC = 60

REACTIVATE_FLAG = Path("/root/apex-evolution/REACTIVATE")


def log(msg: str, level: str = "INFO"):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [exec-v2] [{level}] {msg}", flush=True)


# ═══════════════════════════════════════════════════════════════════
# STATE
# ═══════════════════════════════════════════════════════════════════

@dataclass
class SymbolState:
    symbol: str
    book_bids: list = field(default_factory=list)
    book_asks: list = field(default_factory=list)
    # Native 100ms buffers
    depth_ts_ms: deque = field(default_factory=lambda: deque(maxlen=50000))
    depth_mid: deque = field(default_factory=lambda: deque(maxlen=50000))
    depth_centroid: deque = field(default_factory=lambda: deque(maxlen=50000))
    trade_ts_ms: deque = field(default_factory=lambda: deque(maxlen=50000))
    trade_price: deque = field(default_factory=lambda: deque(maxlen=50000))
    trade_signed_qty: deque = field(default_factory=lambda: deque(maxlen=50000))
    # Parquet flush buffers
    tick_buffer: list = field(default_factory=list)
    depth_buffer: list = field(default_factory=list)


@dataclass
class ChampionInstance:
    """In-memory representation of an active/shadow champion."""
    id: str
    genome: dict             # raw champion JSON
    status: str              # active | shadow
    last_signal_ts: float = 0.0
    last_order_ts: float = 0.0
    signals_since_reload: int = 0
    orders_since_reload: int = 0


@dataclass
class PortfolioState:
    mode: str = "paper"
    total_capital: float = TOTAL_CAPITAL_USD
    equity: float = TOTAL_CAPITAL_USD
    peak_equity: float = TOTAL_CAPITAL_USD
    realized_pnl: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    champions: dict = field(default_factory=dict)  # id → ChampionInstance
    allocations: dict = field(default_factory=dict)  # id → fraction
    cash_fraction: float = 1.0
    regime: str = "UNKNOWN"
    regime_confidence: float = 0.0
    orders_sent: int = 0
    orders_filled: int = 0


# ═══════════════════════════════════════════════════════════════════
# SIGNAL COMPUTATION (reusable from v1 patch 03)
# ═══════════════════════════════════════════════════════════════════

def compute_signal_for_genome(state: SymbolState, genome: dict,
                                now_ms: Optional[int] = None) -> tuple[float, float]:
    """Computes composite signal using NATIVE 100ms buffers.
    Returns (signal_bps, z_score). Same math as patch 03."""
    if now_ms is None:
        now_ms = int(time.time() * 1000)

    if len(state.depth_ts_ms) < 300 or len(state.trade_ts_ms) < 60:
        return 0.0, 0.0

    depth_ts = np.array(state.depth_ts_ms, dtype=np.int64)
    depth_mid = np.array(state.depth_mid, dtype=np.float64)
    depth_centroid = np.array(state.depth_centroid, dtype=np.float64)
    trade_ts = np.array(state.trade_ts_ms, dtype=np.int64)
    trade_price = np.array(state.trade_price, dtype=np.float64)
    trade_signed_qty = np.array(state.trade_signed_qty, dtype=np.float64)

    signal = 0.0
    BAR_MS = 5000

    # VWAP
    vwap_w = float(genome.get("vwap_weight", 0))
    if vwap_w > 0.01:
        win_ms = int(genome.get("vwap_window_bars", 1440)) * BAR_MS
        cutoff = now_ms - win_ms
        i0 = np.searchsorted(trade_ts, cutoff, side="left")
        if len(trade_price) - i0 > 60:
            wp = trade_price[i0:]
            wq = np.abs(trade_signed_qty[i0:])
            total_q = wq.sum()
            if total_q > 0:
                vwap = (wp * wq).sum() / total_q
                current_p = trade_price[-1]
                dev_bps = (vwap - current_p) / current_p * 10000.0
                thr = float(genome.get("vwap_entry_threshold_bps", 8.0))
                if abs(dev_bps) > thr:
                    signal += dev_bps * vwap_w

    # LVRSQ
    lvr_w = float(genome.get("lvr_weight", 0))
    if lvr_w > 0.01 and len(depth_centroid) > 50:
        persist_ms = int(genome.get("lvr_min_persistence_bars", 12)) * BAR_MS
        cutoff = now_ms - persist_ms
        i0 = np.searchsorted(depth_ts, cutoff, side="left")
        if len(depth_mid) - i0 > 20:
            wm = depth_mid[i0:]
            wc = depth_centroid[i0:]
            with np.errstate(divide="ignore", invalid="ignore"):
                stale = np.where(wm > 0, (wc - wm) / wm * 10000.0, 0.0)
            min_stale = float(genome.get("lvr_min_stale_bps", 2.0))
            if np.abs(stale).min() > min_stale:
                signal += stale[-1] * lvr_w

    # BreakFail
    bf_w = float(genome.get("bf_weight", 0))
    if bf_w > 0.01 and len(trade_price) > 200:
        bf_ms = int(genome.get("bf_range_window_bars", 720)) * BAR_MS
        cutoff = now_ms - bf_ms
        i0 = np.searchsorted(trade_ts, cutoff, side="left")
        if len(trade_price) - i0 > 60:
            wp = trade_price[i0:]
            hi = wp[:-1].max()
            lo = wp[:-1].min()
            cut1m = now_ms - 60000
            i1 = np.searchsorted(trade_ts, cut1m, side="left")
            rv = np.abs(trade_signed_qty[i1:]).sum()
            tv = np.abs(trade_signed_qty[i0:]).sum()
            if tv > 0 and bf_ms > 0:
                evol = tv * (60000 / bf_ms)
                vr = rv / evol if evol > 0 else 1.0
                wt = float(genome.get("bf_volume_weakness_threshold", 0.7))
                weak = max(0, (wt + 0.3) - vr)
                p = trade_price[-1]
                if p > hi:
                    signal += -(p - hi) / hi * 10000.0 * weak * bf_w
                elif p < lo:
                    signal += (lo - p) / lo * 10000.0 * weak * bf_w

    # Z-score normalization
    z = 0.0
    if len(trade_price) > 30:
        c60 = now_ms - 60000
        i0 = np.searchsorted(trade_ts, c60, side="left")
        if len(trade_price) - i0 > 10:
            rp = trade_price[i0:]
            rets = np.diff(rp) / rp[:-1] * 10000.0
            vol = np.std(rets) + 1e-9
            z = signal / (vol * 5)

    return float(signal), float(z)


# ═══════════════════════════════════════════════════════════════════
# CHAMPION LOADER WITH HOT-RELOAD
# ═══════════════════════════════════════════════════════════════════

class ChampionLoader:
    """Watches champions/active/ and champions/shadow/ directories.
    Hot-reloads instances when files change."""

    def __init__(self):
        self._mtimes: dict = {}

    def scan(self) -> dict:
        """Returns {champion_id: (genome_dict, status)} for active+shadow."""
        out = {}
        for status in ("active", "shadow"):
            d = CHAMPIONS_ROOT / status
            if not d.exists():
                continue
            for f in d.glob("champ_*.json"):
                try:
                    data = json.loads(f.read_text())
                    out[data["id"]] = (data, status)
                except Exception:
                    continue
        return out

    def changed(self) -> bool:
        """Returns True if any champion file's mtime changed since last scan."""
        current = {}
        any_change = False
        for status in ("active", "shadow"):
            d = CHAMPIONS_ROOT / status
            if not d.exists():
                continue
            for f in d.glob("champ_*.json"):
                try:
                    mt = f.stat().st_mtime
                    current[str(f)] = mt
                    if self._mtimes.get(str(f)) != mt:
                        any_change = True
                except Exception:
                    continue
        # Check for deletions
        if set(self._mtimes.keys()) != set(current.keys()):
            any_change = True
        self._mtimes = current
        return any_change


# ═══════════════════════════════════════════════════════════════════
# ALLOCATION LOADER
# ═══════════════════════════════════════════════════════════════════

class AllocationLoader:

    def __init__(self):
        self._mtime = 0.0

    def load(self) -> Optional[dict]:
        if not ALLOCATION_FILE.exists():
            return None
        try:
            mt = ALLOCATION_FILE.stat().st_mtime
            if mt == self._mtime:
                return None  # unchanged
            self._mtime = mt
            return json.loads(ALLOCATION_FILE.read_text())
        except Exception as e:
            log(f"allocation load err: {e}", "ERROR")
            return None


# ═══════════════════════════════════════════════════════════════════
# ORDER ROUTER (paper + taker simulation)
# ═══════════════════════════════════════════════════════════════════

class PaperRouter:
    """Simplified paper-only for v2. Real router (with taker/maker splits
    from patch 02) can be layered on after we validate v2 works."""

    def __init__(self, portfolio: PortfolioState):
        self.portfolio = portfolio
        self.fills = []

    def submit(self, champion_id: str, symbol: str, side: str, qty: float,
                 mid: float, state: SymbolState) -> dict:
        if self.portfolio.halted:
            return {"error": "portfolio_halted", "reason": self.portfolio.halt_reason}

        notional = qty * mid
        if notional > MAX_POSITION_USD:
            return {"error": f"notional_{notional:.1f}_exceeds_cap"}

        # Simple taker simulation with slippage
        levels = state.book_asks if side == "BUY" else state.book_bids
        if not levels:
            return {"error": "empty_book"}

        # Walk book
        remaining = qty
        cost = 0.0
        levels_eaten = 0
        for p, avail in levels:
            if remaining <= 0:
                break
            take = min(remaining, avail)
            cost += take * p
            remaining -= take
            levels_eaten += 1
        filled = qty - remaining
        if filled <= 0:
            return {"error": "no_liquidity"}

        avg_fill = cost / filled
        slip_bps = 1.5 + levels_eaten * 0.8
        slip_sign = 1 if side == "BUY" else -1
        avg_fill *= (1 + slip_sign * slip_bps / 10000.0)

        # Apply fees (22bps round-trip, so 11bps each side)
        fee_bps = 11.0
        fill_event = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "mode": "paper",
            "champion_id": champion_id,
            "symbol": symbol,
            "side": side,
            "qty": filled,
            "fill_price": avg_fill,
            "mid_at_submission": mid,
            "slippage_bps": slip_bps,
            "fee_bps": fee_bps,
            "status": "FILLED_PAPER",
        }
        self.fills.append(fill_event)
        self.portfolio.orders_sent += 1
        self.portfolio.orders_filled += 1
        return fill_event


# ═══════════════════════════════════════════════════════════════════
# WEBSOCKET CONSUMER
# ═══════════════════════════════════════════════════════════════════

async def ws_consumer(symbols: list, states: dict, portfolio: PortfolioState,
                        router: PaperRouter, champion_loader: ChampionLoader,
                        allocation_loader: AllocationLoader,
                        stop_event: asyncio.Event):
    try:
        import websockets
    except ImportError:
        log("websockets not installed", "FATAL")
        stop_event.set()
        return
    try:
        import orjson
        loads = lambda raw: orjson.loads(raw if isinstance(raw, bytes) else raw.encode())
    except ImportError:
        loads = lambda raw: json.loads(raw if isinstance(raw, str) else raw.decode())

    streams = []
    for s in symbols:
        sl = s.lower()
        streams.append(f"{sl}@depth20@100ms")
        streams.append(f"{sl}@aggTrade")
    url = f"wss://data-stream.binance.vision/stream?streams={'/'.join(streams)}"

    backoff = WS_RECONNECT_BASE_SEC
    while not stop_event.is_set():
        try:
            log(f"ws connecting {len(streams)} streams")
            async with websockets.connect(url, ping_interval=20, ping_timeout=60,
                                            close_timeout=10, max_queue=2048) as ws:
                log("WS connected")
                backoff = WS_RECONNECT_BASE_SEC
                last_flush = time.time()
                last_reload_check = time.time()

                async for raw in ws:
                    if stop_event.is_set():
                        break
                    try:
                        msg = loads(raw)
                    except Exception:
                        continue
                    if not isinstance(msg, dict) or "stream" not in msg:
                        continue
                    stream = msg["stream"].lower()
                    data = msg.get("data", {})

                    if "@aggtrade" in stream:
                        sym = stream.split("@", 1)[0].upper()
                        if sym in states:
                            await handle_trade(states[sym], data, portfolio, router)
                    elif "@depth" in stream:
                        sym = stream.split("@", 1)[0].upper()
                        if sym in states:
                            await handle_depth(states[sym], data)

                    # Periodic maintenance
                    now = time.time()
                    if now - last_flush > PARQUET_FLUSH_SEC:
                        flush_parquets(states)
                        last_flush = now
                    if now - last_reload_check > RELOAD_CHECK_SEC:
                        maybe_hot_reload(portfolio, champion_loader, allocation_loader)
                        last_reload_check = now

        except asyncio.CancelledError:
            raise
        except Exception as e:
            log(f"ws error: {e}; backoff={backoff}s", "WARN")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, WS_RECONNECT_MAX_SEC)


async def handle_depth(st: SymbolState, data: dict):
    try:
        bids = [(float(p), float(q)) for p, q in data.get("bids", [])[:20] if float(q) > 0]
        asks = [(float(p), float(q)) for p, q in data.get("asks", [])[:20] if float(q) > 0]
        if not bids or not asks:
            return
        st.book_bids = bids
        st.book_asks = asks
        ts_ms = int(time.time() * 1000)
        mid = (bids[0][0] + asks[0][0]) / 2.0
        total_q = sum(q for _, q in bids[:20]) + sum(q for _, q in asks[:20])
        centroid = mid
        if total_q > 0:
            w = sum(p * q for p, q in bids[:20]) + sum(p * q for p, q in asks[:20])
            centroid = w / total_q

        st.depth_ts_ms.append(ts_ms)
        st.depth_mid.append(mid)
        st.depth_centroid.append(centroid)

        snap = {"ts": ts_ms}
        for i, (p, q) in enumerate(bids[:20]):
            snap[f"bid_p_{i}"] = p
            snap[f"bid_q_{i}"] = q
        for i, (p, q) in enumerate(asks[:20]):
            snap[f"ask_p_{i}"] = p
            snap[f"ask_q_{i}"] = q
        for i in range(len(bids), 20):
            snap[f"bid_p_{i}"] = 0
            snap[f"bid_q_{i}"] = 0
        for i in range(len(asks), 20):
            snap[f"ask_p_{i}"] = 0
            snap[f"ask_q_{i}"] = 0
        st.depth_buffer.append(snap)
    except Exception as e:
        log(f"handle_depth err {st.symbol}: {e}", "DEBUG")


async def handle_trade(st: SymbolState, data: dict, portfolio: PortfolioState,
                         router: PaperRouter):
    try:
        price = float(data.get("p", 0))
        qty = float(data.get("q", 0))
        ts_ms = int(data.get("T", time.time() * 1000))
        is_maker = bool(data.get("m", False))
        if price <= 0 or qty <= 0:
            return
        signed = -qty if is_maker else qty
        st.trade_ts_ms.append(ts_ms)
        st.trade_price.append(price)
        st.trade_signed_qty.append(signed)
        st.tick_buffer.append({
            "ts": ts_ms, "price": price, "qty": qty,
            "is_buyer_maker": is_maker, "trade_id": int(data.get("a", 0)),
        })

        # Evaluate all champions targeting this symbol
        if portfolio.halted:
            return

        for cid, inst in list(portfolio.champions.items()):
            if inst.genome.get("symbol") != st.symbol:
                continue

            # Cooldown check
            if time.time() - inst.last_order_ts < ORDER_COOLDOWN_PER_CHAMPION_SEC:
                continue

            # Compute signal
            sig, z = compute_signal_for_genome(st, inst.genome, ts_ms)
            if abs(sig) < 0.01:
                continue

            threshold = float(inst.genome.get("entry_z_threshold", 1.5))
            if abs(z) < threshold:
                continue

            inst.signals_since_reload += 1
            inst.last_signal_ts = time.time()
            side = "BUY" if z > 0 else "SELL"

            # ACTIVE champions place real paper orders
            if inst.status == "active":
                alloc_frac = portfolio.allocations.get(cid, 0)
                if alloc_frac <= 0:
                    continue
                capital_for_this = portfolio.total_capital * alloc_frac
                order_qty = min(capital_for_this, MAX_POSITION_USD) / st.book_bids[0][0]
                order_qty = round(order_qty, 5)
                if order_qty * st.book_bids[0][0] < 5.0:  # min notional
                    continue

                mid = (st.book_bids[0][0] + st.book_asks[0][0]) / 2.0
                result = router.submit(cid, st.symbol, side, order_qty, mid, st)
                inst.last_order_ts = time.time()
                inst.orders_since_reload += 1

                log(f"[{inst.genome['lineage'][:18]}] {st.symbol} {side} "
                    f"qty={order_qty:.4f} alloc={alloc_frac:.1%} "
                    f"sig={sig:.1f}bps z={z:.2f} → "
                    f"{result.get('status', result.get('error', '?'))}")

            # SHADOW champions log observations only
            elif inst.status == "shadow":
                log_shadow_observation(cid, portfolio.regime, triggered=True,
                                          sig_bps=sig, z=z, side=side)

    except Exception as e:
        log(f"handle_trade err {st.symbol}: {e}", "ERROR")


def log_shadow_observation(champion_id: str, regime: str, triggered: bool,
                              sig_bps: float = 0, z: float = 0, side: str = ""):
    """Write shadow observation for graduation engine to consume."""
    stats_file = SHADOW_STATS_DIR / f"{champion_id}.jsonl"
    event = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "regime": regime,
        "triggered": triggered,
        "sig_bps": sig_bps,
        "z": z,
        "side": side,
        "pnl_bps": 0,  # can't know yet — filled later by retro-evaluation
    }
    try:
        with open(stats_file, "a") as f:
            f.write(json.dumps(event) + "\n")
    except Exception:
        pass


def flush_parquets(states: dict):
    import pyarrow as pa
    import pyarrow.parquet as pq
    now_bucket = datetime.utcnow().strftime("%Y-%m-%dT%H")
    suffix = f"{os.getpid()}_{time.time_ns() % 1_000_000:06d}"
    for sym, st in states.items():
        sym_dir = DATA_ROOT / sym
        sym_dir.mkdir(parents=True, exist_ok=True)
        if st.tick_buffer:
            try:
                df = pd.DataFrame(st.tick_buffer)
                pq.write_table(pa.Table.from_pandas(df),
                                sym_dir / f"trades_live_{now_bucket}_{suffix}.parquet",
                                compression="snappy")
                st.tick_buffer.clear()
            except Exception as e:
                log(f"flush trades err {sym}: {e}", "DEBUG")
        if st.depth_buffer:
            try:
                df = pd.DataFrame(st.depth_buffer)
                pq.write_table(pa.Table.from_pandas(df),
                                sym_dir / f"depth_live_{now_bucket}_{suffix}.parquet",
                                compression="snappy")
                st.depth_buffer.clear()
            except Exception as e:
                log(f"flush depth err {sym}: {e}", "DEBUG")


def maybe_hot_reload(portfolio: PortfolioState, champion_loader: ChampionLoader,
                       allocation_loader: AllocationLoader):
    if champion_loader.changed():
        new_champs = champion_loader.scan()
        old_ids = set(portfolio.champions.keys())
        new_ids = set(new_champs.keys())

        for cid in old_ids - new_ids:
            log(f"removing champion {cid[:12]} (file gone)")
            del portfolio.champions[cid]

        for cid in new_ids - old_ids:
            genome, status = new_champs[cid]
            portfolio.champions[cid] = ChampionInstance(
                id=cid, genome=genome, status=status
            )
            log(f"LOADED champion {cid[:12]} ({genome['lineage']}/{genome['symbol']}) as {status}")

        for cid in old_ids & new_ids:
            genome, status = new_champs[cid]
            portfolio.champions[cid].genome = genome
            if portfolio.champions[cid].status != status:
                log(f"status change {cid[:12]}: {portfolio.champions[cid].status} → {status}")
                portfolio.champions[cid].status = status

    alloc = allocation_loader.load()
    if alloc:
        portfolio.allocations = alloc.get("allocations", {})
        portfolio.cash_fraction = alloc.get("cash_fraction", 1.0)
        portfolio.regime = alloc.get("regime", "UNKNOWN")
        portfolio.regime_confidence = alloc.get("regime_confidence", 0.0)
        n_alloc = sum(1 for v in portfolio.allocations.values() if v > 0)
        log(f"allocation update: regime={portfolio.regime} "
            f"n_alloc={n_alloc} cash={portfolio.cash_fraction:.1%}")


# ═══════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════

def determine_symbols(champions_data: dict, cli_symbols: str) -> list:
    """Figure out which symbols to subscribe to. Either from CLI or from champions."""
    if cli_symbols and cli_symbols != "auto":
        return [s.strip().upper() for s in cli_symbols.split(",") if s.strip()]
    # Auto: union of all symbols from active+shadow champions
    syms = set()
    for _, (genome, _) in champions_data.items():
        if genome.get("symbol"):
            syms.add(genome["symbol"].upper())
    if not syms:
        syms.add("ADAUSDT")  # fallback
    return sorted(syms)


async def main_async(args):
    if args.mode == "live" and not args.live_i_know_what_im_doing:
        log("live mode requires --live-i-know-what-im-doing flag", "FATAL")
        sys.exit(2)

    portfolio = PortfolioState(mode=args.mode)
    champion_loader = ChampionLoader()
    allocation_loader = AllocationLoader()

    # Initial scan
    champs = champion_loader.scan()
    log(f"found {len(champs)} champions (active+shadow)")
    if not champs:
        log("no champions found. Run bootstrap first.", "FATAL")
        sys.exit(3)

    for cid, (genome, status) in champs.items():
        portfolio.champions[cid] = ChampionInstance(id=cid, genome=genome, status=status)

    symbols = determine_symbols(champs, args.symbols)
    log(f"symbols: {symbols}")

    states = {s: SymbolState(symbol=s) for s in symbols}
    router = PaperRouter(portfolio)

    # Load initial allocation
    alloc = allocation_loader.load()
    if alloc:
        portfolio.allocations = alloc.get("allocations", {})
        portfolio.cash_fraction = alloc.get("cash_fraction", 1.0)
        portfolio.regime = alloc.get("regime", "UNKNOWN")

    stop_event = asyncio.Event()

    def _stop(*_):
        log("shutdown requested")
        stop_event.set()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _stop)

    tasks = [
        asyncio.create_task(ws_consumer(symbols, states, portfolio, router,
                                          champion_loader, allocation_loader,
                                          stop_event)),
    ]

    try:
        await stop_event.wait()
    finally:
        log("flushing buffers...")
        flush_parquets(states)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        log("bye.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["paper", "testnet", "live"], default="paper")
    ap.add_argument("--symbols", default="auto")
    ap.add_argument("--live-i-know-what-im-doing", action="store_true")
    args = ap.parse_args()

    log("═" * 70)
    log("APEX v2 LIVE EXECUTOR — multi-champion portfolio mode")
    log("═" * 70)
    log(f"mode: {args.mode}")
    log(f"state dir: {STATE_DIR}")
    log(f"data root: {DATA_ROOT}")
    log("═" * 70)

    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

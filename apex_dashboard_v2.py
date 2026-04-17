#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════════╗
║  apex_dashboard_v2.py — Ensemble Dashboard (APEX v2)                ║
╠══════════════════════════════════════════════════════════════════════╣
║                                                                      ║
║  Real-time TUI dashboard for APEX v2 with panels for:               ║
║    - Current regime + confidence + stability                        ║
║    - Active champions and their allocations                         ║
║    - Dormant champions waiting for their regime                     ║
║    - Shadow champions being evaluated                               ║
║    - Graveyard summary                                              ║
║    - Survivorship stats (dormants activated, actives demoted)       ║
║    - System health (unchanged from v1)                              ║
║    - Live logs                                                       ║
║                                                                      ║
║  Run in tmux:                                                        ║
║    tmux new -s dash 'python3 /root/apex_dashboard_v2.py'            ║
║                                                                      ║
╚══════════════════════════════════════════════════════════════════════╝
"""
from __future__ import annotations
import os
import json
import time
import subprocess
from pathlib import Path
from datetime import datetime, timezone

try:
    from rich.console import Console
    from rich.layout import Layout
    from rich.panel import Panel
    from rich.table import Table
    from rich.live import Live
    from rich.text import Text
    from rich.align import Align
    from rich.columns import Columns
    from rich import box
except ImportError:
    print("FATAL: rich not installed. Run: pip3 install --break-system-packages rich")
    raise SystemExit(1)


STATE_DIR = Path(os.environ.get("CRISPR_STATE", "/root/crispr_state"))
CHAMPIONS_ROOT = STATE_DIR / "champions"
DATA_ROOT = Path(os.environ.get("APEX_DATA_ROOT", "/root/apex-evolution/data/l2"))
REGIME_FILE = STATE_DIR / "regime_current.json"
ALLOCATION_FILE = STATE_DIR / "allocation.json"
HISTORY_FILE = STATE_DIR / "champion_history_v2.jsonl"
CRISPR_LOG = Path("/root/crispr.log")
EXECUTOR_LOG = Path("/root/executor.log")
REGIME_LOG = Path("/root/regime.log")
REFRESH_SEC = 2.0

console = Console()


# ═══════════════════════════════════════════════════════════════════
# DATA COLLECTORS
# ═══════════════════════════════════════════════════════════════════

def read_json_safe(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text())
    except Exception:
        return {}


def list_champions(subdir: str) -> list:
    d = CHAMPIONS_ROOT / subdir
    if not d.exists():
        return []
    out = []
    for f in d.glob("champ_*.json"):
        try:
            out.append(json.loads(f.read_text()))
        except Exception:
            continue
    return out


def get_system_health() -> dict:
    info = {"errors": []}
    try:
        with open("/proc/meminfo") as f:
            meminfo = {}
            for line in f:
                parts = line.split(":")
                if len(parts) == 2:
                    try:
                        meminfo[parts[0].strip()] = int(parts[1].strip().split()[0])
                    except Exception:
                        continue
        total_kb = meminfo.get("MemTotal", 1)
        avail_kb = meminfo.get("MemAvailable", 0)
        used_kb = total_kb - avail_kb
        info["ram_total_mb"] = total_kb / 1024
        info["ram_used_mb"] = used_kb / 1024
        info["ram_pct"] = (used_kb / total_kb) * 100
    except Exception as e:
        info["errors"].append(str(e))

    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()
        info["load_1m"] = float(parts[0])
    except Exception:
        pass

    try:
        r = subprocess.run(["df", "-BM", "/root"], capture_output=True, text=True, timeout=2)
        cols = r.stdout.strip().split("\n")[-1].split()
        info["disk_pct"] = int(cols[4].rstrip("%"))
        info["disk_avail"] = cols[3]
    except Exception:
        pass

    return info


def get_processes() -> list:
    out = []
    try:
        r = subprocess.run(["ps", "-eo", "pid,rss,pcpu,etime,comm,cmd"],
                             capture_output=True, text=True, timeout=3)
        for line in r.stdout.splitlines()[1:]:
            parts = line.split(None, 5)
            if len(parts) < 6:
                continue
            pid, rss, cpu, etime, comm, cmd = parts
            lower = cmd.lower()
            name = None
            if "crispr_loop" in lower:
                name = "crispr_loop"
            elif "live_executor" in lower:
                name = "executor"
            elif "apex_regime" in lower:
                name = "regime"
            elif "apex_allocator" in lower:
                name = "allocator"
            elif "apex_shadow" in lower:
                name = "shadow_eng"
            elif "apex_dashboard" in lower:
                name = "dashboard"
            if name:
                out.append({
                    "name": name, "pid": pid,
                    "rss_mb": int(rss) / 1024,
                    "cpu": float(cpu), "etime": etime,
                })
    except Exception:
        pass
    return out


def get_history_stats(lookback_hours: int = 24) -> dict:
    """Count transitions in last N hours."""
    stats = {
        "promotions_d_to_a": 0,
        "promotions_s_to_d": 0,
        "demotions": 0,
        "kills": 0,
        "total_transitions": 0,
    }
    if not HISTORY_FILE.exists():
        return stats
    cutoff = datetime.now(timezone.utc).timestamp() - lookback_hours * 3600
    try:
        for line in HISTORY_FILE.read_text().splitlines():
            if not line.strip():
                continue
            try:
                e = json.loads(line)
                ts = datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).timestamp()
                if ts < cutoff:
                    continue
                stats["total_transitions"] += 1
                ev = e.get("event", "")
                if "dormant_to_active" in ev:
                    stats["promotions_d_to_a"] += 1
                elif "shadow_to_dormant" in ev:
                    stats["promotions_s_to_d"] += 1
                elif "active_to_dormant" in ev:
                    stats["demotions"] += 1
                elif "to_graveyard" in ev or "killed" in ev:
                    stats["kills"] += 1
            except Exception:
                continue
    except Exception:
        pass
    return stats


def tail_log(path: Path, n: int = 6) -> list:
    if not path.exists():
        return [f"(no log at {path.name})"]
    try:
        r = subprocess.run(["tail", "-n", str(n), str(path)],
                             capture_output=True, text=True, timeout=2)
        return r.stdout.splitlines()
    except Exception:
        return []


# ═══════════════════════════════════════════════════════════════════
# RENDER PANELS
# ═══════════════════════════════════════════════════════════════════

def render_header() -> Panel:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    t = Text()
    t.append("APEX v2 ", style="bold gold3")
    t.append("Ensemble Dashboard ", style="bold")
    t.append("| ", style="dim")
    t.append(now, style="cyan")
    t.append(" | ", style="dim")
    t.append("Ctrl+C to exit", style="dim italic")
    return Panel(Align.center(t), border_style="gold3", padding=(0, 1))


def render_regime() -> Panel:
    r = read_json_safe(REGIME_FILE)
    if not r:
        return Panel("No regime data\nIs apex_regime running?",
                      title="[bold]Regime[/]", border_style="red")

    tbl = Table.grid(padding=(0, 2))
    tbl.add_column(style="cyan", no_wrap=True)
    tbl.add_column()

    regime = r.get("regime", "UNKNOWN")
    conf = r.get("confidence", 0.0)

    regime_colors = {
        "TRENDING_UP":   ("green",   "↑"),
        "TRENDING_DOWN": ("red",     "↓"),
        "RANGE":         ("blue",    "↔"),
        "UNKNOWN":       ("yellow",  "?"),
    }
    color, arrow = regime_colors.get(regime, ("white", "·"))

    tbl.add_row("current", f"[bold {color}]{arrow} {regime}[/]")

    # Confidence bar
    conf_bar_filled = int(conf * 20)
    conf_bar = "█" * conf_bar_filled + "░" * (20 - conf_bar_filled)
    conf_color = "green" if conf > 0.7 else "yellow" if conf > 0.4 else "red"
    tbl.add_row("confidence", f"[{conf_color}]{conf_bar}[/] {conf:.2f}")

    # Stable since
    stable = r.get("stable_since", "")
    if stable:
        try:
            dt = datetime.fromisoformat(stable.replace("Z", "+00:00"))
            age_min = (datetime.now(timezone.utc) - dt).total_seconds() / 60
            if age_min < 60:
                s_text = f"{age_min:.0f}min"
            else:
                s_text = f"{age_min/60:.1f}h"
            tbl.add_row("stable for", s_text)
        except Exception:
            pass

    # Features
    feats = r.get("features", {})
    tbl.add_row("", "")
    tbl.add_row("[bold]FEATURES[/]", "")
    for fname in ["hurst", "adx", "bb_width", "atr_pct"]:
        if fname in feats:
            v = feats[fname]
            tbl.add_row(f"  {fname}", f"{v:.3f}" if isinstance(v, (float, int)) else str(v))

    sym = r.get("symbol", "?")
    tbl.add_row("", "")
    tbl.add_row("symbol", sym)

    return Panel(tbl, title="[bold]Regime[/]", border_style=color)


def render_champions() -> Panel:
    active = list_champions("active")
    dormant = list_champions("dormant")
    shadow = list_champions("shadow")
    graveyard = list_champions("graveyard")

    alloc = read_json_safe(ALLOCATION_FILE)
    allocations = alloc.get("allocations", {})
    cash = alloc.get("cash_fraction", 1.0)

    tbl = Table.grid(padding=(0, 2))
    tbl.add_column(style="cyan", no_wrap=True)
    tbl.add_column()

    # Active champions
    tbl.add_row("[bold green]ACTIVE[/]", f"{len(active)}")
    for c in sorted(active, key=lambda x: -allocations.get(x["id"], 0))[:6]:
        alloc_pct = allocations.get(c["id"], 0)
        sharpe_live = c.get("sharpe_live_7d", 0)
        badge_color = "green" if alloc_pct > 0 else "dim"
        tbl.add_row(
            f"  [{badge_color}]{c['id'][:12]}[/]",
            f"{c['lineage'][:18]:<18} · {c['symbol']:<8} · "
            f"R={c['target_regime'][:5]:<5} · "
            f"alloc=[{badge_color}]{alloc_pct:.1%}[/] · "
            f"s={sharpe_live:.2f}"
        )

    if cash > 0.01:
        tbl.add_row("  [yellow]cash[/]", f"[yellow]{cash:.1%}[/]")

    # Dormant
    tbl.add_row("", "")
    tbl.add_row("[bold yellow]DORMANT[/]", f"{len(dormant)} waiting")
    for c in sorted(dormant, key=lambda x: -x.get("hermetic_quantum_score", 0))[:4]:
        tbl.add_row(
            f"  {c['id'][:12]}",
            f"{c['lineage'][:18]:<18} · {c['symbol']:<8} · "
            f"needs {c['target_regime']} · HQ={c.get('hermetic_quantum_score',0):.2f}"
        )
    if len(dormant) > 4:
        tbl.add_row("  ...", f"[dim]+ {len(dormant)-4} more[/]")

    # Shadow
    tbl.add_row("", "")
    tbl.add_row("[bold blue]SHADOW[/]", f"{len(shadow)} evaluating")
    for c in sorted(shadow, key=lambda x: -x.get("sharpe", 0))[:3]:
        age_h = "?"
        created = c.get("created_at", "")
        if created:
            try:
                dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
                age_h = f"{(datetime.now(timezone.utc) - dt).total_seconds()/3600:.1f}h"
            except Exception:
                pass
        tbl.add_row(
            f"  {c['id'][:12]}",
            f"{c['lineage'][:18]:<18} · s={c.get('sharpe',0):.2f} · age={age_h}"
        )
    if len(shadow) > 3:
        tbl.add_row("  ...", f"[dim]+ {len(shadow)-3} more[/]")

    # Graveyard count
    tbl.add_row("", "")
    tbl.add_row("[dim bold]GRAVEYARD[/]", f"[dim]{len(graveyard)} retired[/]")

    return Panel(tbl, title="[bold]Champion Ensemble[/]", border_style="magenta")


def render_survivorship() -> Panel:
    stats = get_history_stats(lookback_hours=24)

    tbl = Table.grid(padding=(0, 2))
    tbl.add_column(style="cyan", no_wrap=True)
    tbl.add_column()

    tbl.add_row("[bold]LAST 24h[/]", "")
    tbl.add_row("shadow→dormant", str(stats["promotions_s_to_d"]))
    pc = "green" if stats["promotions_d_to_a"] > 0 else "dim"
    tbl.add_row("dormant→active", f"[{pc}]{stats['promotions_d_to_a']}[/]")
    tbl.add_row("demoted", str(stats["demotions"]))
    kc = "yellow" if stats["kills"] > 0 else "dim"
    tbl.add_row("killed", f"[{kc}]{stats['kills']}[/]")
    tbl.add_row("total", str(stats["total_transitions"]))

    # Data ingestion
    tbl.add_row("", "")
    tbl.add_row("[bold]DATA[/]", "")
    n_files = 0
    total_mb = 0
    live_1h = 0
    if DATA_ROOT.exists():
        now = time.time()
        for f in DATA_ROOT.rglob("*.parquet"):
            try:
                n_files += 1
                total_mb += f.stat().st_size / 1024 / 1024
                if f.stat().st_mtime > now - 3600 and "live" in f.name:
                    live_1h += 1
            except Exception:
                continue
    tbl.add_row("  parquets", f"{n_files:,}")
    tbl.add_row("  size", f"{total_mb:.0f} MB")
    lc = "green" if live_1h > 0 else "red"
    tbl.add_row("  live 1h", f"[{lc}]{live_1h}[/]")

    return Panel(tbl, title="[bold]Survivorship[/]", border_style="cyan")


def render_system_health() -> Panel:
    h = get_system_health()
    procs = get_processes()

    tbl = Table.grid(padding=(0, 2))
    tbl.add_column(style="cyan", no_wrap=True)
    tbl.add_column()

    if "ram_pct" in h:
        ram_color = "green" if h["ram_pct"] < 60 else "yellow" if h["ram_pct"] < 85 else "red"
        bar_filled = int(h["ram_pct"] / 5)
        bar = "█" * bar_filled + "░" * (20 - bar_filled)
        tbl.add_row("RAM",
                      f"[{ram_color}]{bar}[/] "
                      f"{h['ram_used_mb']:.0f}/{h['ram_total_mb']:.0f}MB")

    if "load_1m" in h:
        lc = "green" if h["load_1m"] < 2 else "yellow" if h["load_1m"] < 4 else "red"
        tbl.add_row("Load 1m", f"[{lc}]{h['load_1m']:.2f}[/]")

    if "disk_pct" in h:
        dc = "green" if h["disk_pct"] < 70 else "yellow" if h["disk_pct"] < 90 else "red"
        tbl.add_row("Disk", f"[{dc}]{h['disk_pct']}%[/] ({h.get('disk_avail','?')} free)")

    tbl.add_row("", "")
    tbl.add_row("[bold]PROCS[/]", f"{len(procs)} apex")
    expected = {"crispr_loop", "executor", "regime", "allocator", "shadow_eng", "dashboard"}
    present = {p["name"] for p in procs}
    for name in sorted(expected):
        if name in present:
            p = [x for x in procs if x["name"] == name][0]
            tbl.add_row(f"  [green]●[/] {name}", f"{p['rss_mb']:.0f}MB {p['cpu']:.0f}%")
        else:
            tbl.add_row(f"  [red]○[/] {name}", "[red]DOWN[/]")

    return Panel(tbl, title="[bold]System[/]", border_style="green")


def render_logs() -> Panel:
    logs_to_show = [
        ("crispr_loop", CRISPR_LOG, "magenta"),
        ("executor",    EXECUTOR_LOG, "blue"),
        ("regime",      REGIME_LOG,   "cyan"),
    ]

    cols = []
    for label, path, color in logs_to_show:
        col = Text()
        col.append(f"── {label} ──\n", style=f"bold {color}")
        lines = tail_log(path, n=5)
        for line in lines[-5:]:
            style = "dim"
            if "[ERROR]" in line or "FATAL" in line or "Traceback" in line:
                style = "red"
            elif "PROMOTED" in line or "PROMOTE" in line or "✓" in line:
                style = "green bold"
            elif "KILL" in line or "DEMOTE" in line:
                style = "yellow"
            elif "HOT RELOAD" in line or "regime=" in line.lower():
                style = "cyan bold"
            col.append(line[:100] + "\n", style=style)
        cols.append(col)

    return Panel(Columns(cols, equal=True, expand=True),
                  title="[bold]Live Logs[/]", border_style="dim")


# ═══════════════════════════════════════════════════════════════════
# LAYOUT
# ═══════════════════════════════════════════════════════════════════

def make_layout() -> Layout:
    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="body", ratio=1),
        Layout(name="logs", size=12),
    )
    layout["body"].split_row(
        Layout(name="left", ratio=1),
        Layout(name="center", ratio=2),
        Layout(name="right", ratio=1),
    )
    layout["right"].split_column(
        Layout(name="right_top"),
        Layout(name="right_bot"),
    )
    return layout


def render_all() -> Layout:
    layout = make_layout()
    layout["header"].update(render_header())
    layout["left"].update(render_regime())
    layout["center"].update(render_champions())
    layout["right_top"].update(render_survivorship())
    layout["right_bot"].update(render_system_health())
    layout["logs"].update(render_logs())
    return layout


# ═══════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════

def main():
    try:
        with Live(render_all(), console=console, refresh_per_second=1/REFRESH_SEC,
                    screen=True, vertical_overflow="crop") as live:
            while True:
                time.sleep(REFRESH_SEC)
                try:
                    live.update(render_all())
                except Exception as e:
                    console.log(f"render err: {e}")
    except KeyboardInterrupt:
        console.print("\n[yellow]Dashboard stopped.[/]")


if __name__ == "__main__":
    main()

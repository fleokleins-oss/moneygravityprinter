#!/usr/bin/env bash
# ╔══════════════════════════════════════════════════════════════════════╗
# ║  deploy_v2.sh — APEX v2 Ensemble Deploy                              ║
# ╠══════════════════════════════════════════════════════════════════════╣
# ║                                                                      ║
# ║  Deploys the full APEX v2 stack on top of existing v1 deployment.   ║
# ║                                                                      ║
# ║  Required files in same dir:                                         ║
# ║    apex_regime.py                                                    ║
# ║    apex_champions.py                                                 ║
# ║    apex_allocator.py                                                 ║
# ║    apex_shadow.py                                                    ║
# ║    apex_crispr_v2_integration.py                                     ║
# ║    apex_dashboard_v2.py                                              ║
# ║    live_executor_v2.py                                               ║
# ║                                                                      ║
# ║  Actions performed:                                                  ║
# ║    1. Validate all 7 files present                                   ║
# ║    2. Install deps (polars already installed)                        ║
# ║    3. Stop v1 tmux sessions (apex_exec, apex_crispr, dash)          ║
# ║    4. Backup v1 state                                                ║
# ║    5. Bootstrap champions/ directory from v1 champion_genome.json   ║
# ║    6. Seed shadow champions from Multiverse results.json            ║
# ║    7. Patch crispr_loop.py to import v2 integration                 ║
# ║    8. Start all 6 v2 services in tmux                               ║
# ║    9. Show dashboard URL                                             ║
# ║                                                                      ║
# ║  Safety:                                                             ║
# ║    - v1 backed up before any change                                  ║
# ║    - All services start in PAPER mode by default                     ║
# ║    - Circuit breakers same as v1                                     ║
# ║                                                                      ║
# ║  Usage:                                                              ║
# ║    ./deploy_v2.sh                    # interactive                  ║
# ║    ./deploy_v2.sh --dry-run          # validate only                ║
# ║    ./deploy_v2.sh --force            # no prompts                   ║
# ║                                                                      ║
# ╚══════════════════════════════════════════════════════════════════════╝
set -euo pipefail

DRY=0
FORCE=0
for a in "$@"; do
    case "$a" in
        --dry-run) DRY=1 ;;
        --force) FORCE=1 ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "═══════════════════════════════════════════════════════════════════"
echo "APEX v2 ENSEMBLE DEPLOY"
echo "═══════════════════════════════════════════════════════════════════"

# ── 1. Validate files ──────────────────────────────────────────────
echo ""
echo "[1/9] Checking v2 files..."
V2_FILES=(apex_regime.py apex_champions.py apex_allocator.py apex_shadow.py
           apex_crispr_v2_integration.py apex_dashboard_v2.py live_executor_v2.py)
MISSING=0
for f in "${V2_FILES[@]}"; do
    if [ ! -f "$f" ]; then
        echo "  ✗ missing $f"
        MISSING=1
    else
        # validate syntax
        if python3 -c "import ast; ast.parse(open('$f').read())" 2>/dev/null; then
            echo "  ✓ $f"
        else
            echo "  ✗ $f has syntax errors!"
            MISSING=1
        fi
    fi
done
if [ "$MISSING" -eq 1 ]; then
    echo ""; echo "FATAL: missing or invalid files"; exit 2
fi

# ── 2. Check deps ──────────────────────────────────────────────────
echo ""
echo "[2/9] Checking Python deps..."
python3 -c "import polars, pandas, numpy, websockets, pyarrow, rich" 2>/dev/null && \
    echo "  ✓ all deps present" || {
        echo "  installing missing deps..."
        pip3 install --break-system-packages polars pandas numpy websockets \
                      pyarrow orjson rich 2>&1 | tail -3
    }

# ── 3. Check v1 state exists ───────────────────────────────────────
echo ""
echo "[3/9] Checking v1 deployment..."
STATE_DIR="/root/crispr_state"
V1_CHAMPION="$STATE_DIR/champion_genome.json"
if [ ! -f "$V1_CHAMPION" ]; then
    echo "  ✗ v1 champion not found at $V1_CHAMPION"
    echo "     Bootstrap v1 first or provide --skip-v1-check"
    exit 3
fi
echo "  ✓ v1 champion exists"

RESULTS_JSON=""
for p in /root/results.json /root/apex_multiverse/output/results.json \
          /root/Downloads/apex_multiverse/output/results.json ./results.json; do
    if [ -f "$p" ]; then
        RESULTS_JSON="$p"
        break
    fi
done
if [ -n "$RESULTS_JSON" ]; then
    echo "  ✓ Multiverse results found at $RESULTS_JSON"
else
    echo "  ⚠ Multiverse results.json not found — shadows will be empty"
fi

# ── 4. Stop v1 tmux (if present) ───────────────────────────────────
if [ "$DRY" -eq 0 ]; then
    echo ""
    echo "[4/9] Stopping v1 tmux sessions..."
    if [ "$FORCE" -eq 0 ]; then
        echo ""
        read -p "  Stop existing v1 apex_crispr, apex_exec, dash? [y/N] " -n 1 -r
        echo
        if [[ ! $REPLY =~ ^[Yy]$ ]]; then
            echo "  Aborted."; exit 1
        fi
    fi
    for s in apex_exec apex_crispr dash; do
        tmux kill-session -t "$s" 2>/dev/null && echo "  ✓ killed $s" || echo "  - $s not running"
    done
fi

# ── 5. Backup v1 state ─────────────────────────────────────────────
echo ""
echo "[5/9] Backup v1 state..."
if [ "$DRY" -eq 0 ]; then
    BACKUP="$STATE_DIR/backup_v1_$(date +%Y%m%d_%H%M%S)"
    mkdir -p "$BACKUP"
    cp -a "$STATE_DIR"/*.json "$BACKUP/" 2>/dev/null || true
    cp -a "$STATE_DIR/generations" "$BACKUP/" 2>/dev/null || true
    cp -a "$STATE_DIR/survivors" "$BACKUP/" 2>/dev/null || true
    echo "  ✓ v1 state backed up to $BACKUP"
else
    echo "  (dry run — no backup created)"
fi

# ── 6. Bootstrap champions ─────────────────────────────────────────
echo ""
echo "[6/9] Bootstrap champions/ from v1..."
if [ "$DRY" -eq 0 ]; then
    if [ -n "$RESULTS_JSON" ]; then
        python3 apex_champions.py bootstrap --results "$RESULTS_JSON" --max-shadows 10
    else
        python3 apex_champions.py bootstrap
    fi
    python3 apex_champions.py list
else
    echo "  (dry run — no bootstrap)"
fi

# ── 7. Patch crispr_loop.py to load v2 integration ────────────────
echo ""
echo "[7/9] Patching crispr_loop.py to load v2 integration..."
if [ "$DRY" -eq 0 ]; then
    if [ -f /root/crispr_loop.py ]; then
        if grep -q "apex_crispr_v2_integration" /root/crispr_loop.py; then
            echo "  ⚠ already patched, skipping"
        else
            # Insert after first set of imports
            python3 << 'PYEOF'
from pathlib import Path
p = Path("/root/crispr_loop.py")
src = p.read_text()
if "apex_crispr_v2_integration" not in src:
    lines = src.splitlines(keepends=True)
    # Find end of initial imports (first line that isn't import/from/comment/blank)
    inject_at = 0
    for i, line in enumerate(lines[:60]):
        s = line.strip()
        if s and not (s.startswith("import ") or s.startswith("from ") or
                       s.startswith("#") or s.startswith('"""') or s == ""):
            inject_at = i
            break
    # Also ensure we're past any docstring
    insert = ('\n# APEX v2 integration (pre-filter + regime-aware promotions)\n'
              'try:\n'
              '    import sys; sys.path.insert(0, "/root")\n'
              '    import apex_crispr_v2_integration\n'
              '    apex_crispr_v2_integration.install_hooks()\n'
              'except Exception as _e:\n'
              '    print(f"[crispr_loop] v2 integration not loaded: {_e}")\n\n')
    lines.insert(inject_at, insert)
    p.write_text("".join(lines))
    print("  ✓ patched crispr_loop.py")
PYEOF
        fi
    else
        echo "  ⚠ /root/crispr_loop.py not found; v2 integration not attached"
    fi
    # Copy v2 integration to /root so it's on sys.path
    cp apex_crispr_v2_integration.py /root/ 2>/dev/null || true
    cp apex_champions.py /root/ 2>/dev/null || true
else
    echo "  (dry run — no patching)"
fi

# ── 8. Start v2 services ──────────────────────────────────────────
if [ "$DRY" -eq 0 ]; then
    echo ""
    echo "[8/9] Starting v2 services..."

    # Copy all files to /root for runtime access
    cp apex_regime.py apex_champions.py apex_allocator.py apex_shadow.py \
       apex_crispr_v2_integration.py apex_dashboard_v2.py live_executor_v2.py \
       /root/

    # Kill any existing v2 sessions
    for s in apex_regime apex_allocator apex_shadow apex_exec_v2 apex_crispr_v2 dash_v2; do
        tmux kill-session -t "$s" 2>/dev/null || true
    done

    # Start regime detector
    tmux new-session -d -s apex_regime \
        "cd /root && python3 apex_regime.py --daemon --symbol ADAUSDT --interval 30 2>&1 | tee -a /root/regime.log"
    echo "  ✓ apex_regime started"

    # Small delay to let regime write first file
    sleep 3

    # Start allocator
    tmux new-session -d -s apex_allocator \
        "cd /root && python3 apex_allocator.py --daemon --interval 60 2>&1 | tee -a /root/allocator.log"
    echo "  ✓ apex_allocator started"

    # Start shadow runner / graduation engine
    tmux new-session -d -s apex_shadow \
        "cd /root && python3 apex_shadow.py --daemon --interval 300 2>&1 | tee -a /root/shadow.log"
    echo "  ✓ apex_shadow started"

    # Start CRISPR v1 (now with v2 hooks via patched imports)
    tmux new-session -d -s apex_crispr_v2 \
        "cd /root && python3 crispr_loop.py --dry 2>&1 | tee -a /root/crispr.log"
    echo "  ✓ apex_crispr_v2 started (with v2 hooks)"

    # Start v2 executor
    tmux new-session -d -s apex_exec_v2 \
        "cd /root && python3 live_executor_v2.py --mode paper --symbols auto 2>&1 | tee -a /root/executor.log"
    echo "  ✓ apex_exec_v2 started (paper mode)"

    # Start dashboard
    tmux new-session -d -s dash_v2 \
        "cd /root && python3 apex_dashboard_v2.py"
    echo "  ✓ dash_v2 started"
else
    echo ""
    echo "[8/9] (dry run — not starting services)"
fi

# ── 9. Summary ─────────────────────────────────────────────────────
echo ""
echo "[9/9] ═══════════════════════════════════════════════════════════════"
if [ "$DRY" -eq 1 ]; then
    echo "DRY RUN COMPLETE — no changes applied"
else
    echo "APEX v2 DEPLOY COMPLETE"
fi
echo "═══════════════════════════════════════════════════════════════"
echo ""
echo "Monitor:"
echo "  tmux attach -t dash_v2         # THE MAIN DASHBOARD"
echo "  tmux attach -t apex_regime     # regime log"
echo "  tmux attach -t apex_allocator  # allocation decisions"
echo "  tmux attach -t apex_shadow     # promotion/demotion/kill"
echo "  tmux attach -t apex_exec_v2    # order execution"
echo "  tmux attach -t apex_crispr_v2  # evolution"
echo ""
echo "Logs (tail -f):"
echo "  /root/regime.log"
echo "  /root/allocator.log"
echo "  /root/shadow.log"
echo "  /root/executor.log"
echo "  /root/crispr.log"
echo ""
echo "State (read-only):"
echo "  cat /root/crispr_state/regime_current.json"
echo "  cat /root/crispr_state/allocation.json"
echo "  ls  /root/crispr_state/champions/active/"
echo "  ls  /root/crispr_state/champions/dormant/"
echo "  ls  /root/crispr_state/champions/shadow/"
echo "  tail /root/crispr_state/champion_history_v2.jsonl"
echo ""
echo "Stop everything:"
echo "  for s in apex_regime apex_allocator apex_shadow apex_exec_v2 apex_crispr_v2 dash_v2; do"
echo "    tmux kill-session -t \$s; done"
echo ""

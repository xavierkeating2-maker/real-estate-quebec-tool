#!/usr/bin/env bash
# Weekly refresh of the auxiliary data feeds — invoked by launchd (see the
# com.qc-screener.weekly plist). These change slowly, so they run weekly rather
# than nightly to avoid wasting requests:
#
#   - rents fetch          market rent comps (Kijiji) → Analyseur "loyers marché"
#   - schl refresh --force vacancy + rent-growth (StatCan) → projection defaults
#   - macro refresh --force land-registry sales/mortgages/distress (Registre
#                           foncier) → macro tab + regional appreciation defaults
#
# NOTE the --force: `schl`/`macro refresh` SKIP the download when a cache file
# already exists, so without --force they silently re-read the stale CSV. The
# whole point of this job is to re-download, so --force is mandatory here.
#
# Like nightly.sh: deliberately NOT set -e — each step runs even if a prior one
# failed, so one dead source doesn't skip the others. Exit status = fail count.

set -uo pipefail

# Keep the Mac awake for the run so idle sleep can't freeze a fetch mid-flight
# (same rationale + caveats as nightly.sh: caffeinate blocks *idle* sleep only;
# a closed lid still sleeps unless clamshell — leave it plugged in, lid open).
if [ -z "${QCS_CAFFEINATED:-}" ] && command -v caffeinate >/dev/null 2>&1; then
    export QCS_CAFFEINATED=1
    exec caffeinate -i "$0" "$@"
fi

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR"

# Load secrets (NTFY_TOPIC). launchd does not source ~/.zshrc.
if [ -f "$HOME/.qc-screener.env" ]; then
    set -a
    # shellcheck source=/dev/null
    source "$HOME/.qc-screener.env"
    set +a
fi

LOG_DIR="$PROJECT_DIR/data/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/weekly-$(date +%Y-%m-%d).log"

# Redirect stdout+stderr to log file AND stdout (so launchd stderr log stays useful).
exec > >(tee -a "$LOG_FILE") 2>&1

# Rotate: drop weekly logs older than 90 days (weekly cadence → keep more).
find "$LOG_DIR" -maxdepth 1 -name "weekly-*.log" -type f -mtime +90 -delete 2>/dev/null || true

QCS="$PROJECT_DIR/.venv/bin/qc-screener"
if [ ! -x "$QCS" ]; then
    echo "[FATAL] $QCS not found or not executable. Run: pip install -e ."
    exit 2
fi

echo "==================================================="
echo "qc-screener weekly — $(date -u +%Y-%m-%dT%H:%M:%SZ)"
echo "==================================================="

failed_steps=()

run_step() {
    local name="$1"; shift
    echo ""
    echo "[$name] START — $(date +%H:%M:%S)"
    if "$@"; then
        echo "[$name] OK — $(date +%H:%M:%S)"
    else
        local rc=$?
        echo "[$name] FAILED (exit $rc) — $(date +%H:%M:%S)"
        failed_steps+=("$name")
    fi
}

run_step rents "$QCS" rents fetch --source kijiji
# Secondary-market cohorts: auto-target in-radius cities with <5 comps and fill
# them from LogisQuébec (Kijiji above is province-wide and starves small towns,
# where our actual passers are). Self-maintaining via --target-gaps.
run_step rents-gaps "$QCS" rents fetch --source logisquebec --target-gaps --max-listings 300
run_step schl  "$QCS" schl refresh --force
run_step macro "$QCS" macro refresh --force

echo ""
echo "==================================================="
if [ ${#failed_steps[@]} -eq 0 ]; then
    echo "Weekly OK — all steps succeeded — $(date +%H:%M:%S)"
    exit 0
fi

echo "Weekly FAILED — ${#failed_steps[@]} step(s) errored: ${failed_steps[*]}"
# Push a failure notification if NTFY_TOPIC is configured. Silent on curl failure.
if [ -n "${NTFY_TOPIC:-}" ]; then
    curl -s -X POST "https://ntfy.sh/$NTFY_TOPIC" \
        -H "Title: qc-screener weekly refresh failed" \
        -H "Priority: default" \
        -H "Tags: warning" \
        -d "Failed steps: ${failed_steps[*]}. Log: $LOG_FILE" \
        > /dev/null || true
fi
exit 1

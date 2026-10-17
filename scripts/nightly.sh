#!/usr/bin/env bash
# Nightly pipeline for qc-screener — invoked by launchd (see plist).
#
# Runs the four-step refresh (crawl --full → prune → extract → notify) and logs to
# data/logs/nightly-YYYY-MM-DD.log. Deliberately NOT set -e: we want each step to
# run even if a previous one failed, so a broken scraper doesn't silence the notify.
# Overall exit status = failure count.

set -uo pipefail

# Keep the Mac awake for the whole run so idle sleep can't freeze the crawl
# mid-flight. A frozen crawl drops its network connections and, on wake, throws
# RemoteProtocolError/ReadTimeout — which is how a ~90-min run got smeared across
# ~15h of hourly DarkWakes on 2026-08-19. Re-exec once under caffeinate.
# -s (PreventSystemSleep, honoured on AC power only) is required, not just -i:
# the scheduled `pmset repeat wake` is a DarkWake, and on 2026-10-14 the Mac
# went back to "Idle Sleep" 5 s after the job started despite `caffeinate -i`,
# smearing the crawl over 11 h. Closing the lid still sleeps unless the Mac is
# in clamshell mode (external display + power).
if [ -z "${QCS_CAFFEINATED:-}" ] && command -v caffeinate >/dev/null 2>&1; then
    export QCS_CAFFEINATED=1
    exec caffeinate -s -i "$0" "$@"
fi

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PROJECT_DIR"

# Load secrets (NTFY_TOPIC, ANTHROPIC_API_KEY). launchd does not source ~/.zshrc.
if [ -f "$HOME/.qc-screener.env" ]; then
    set -a
    # shellcheck source=/dev/null
    source "$HOME/.qc-screener.env"
    set +a
fi

LOG_DIR="$PROJECT_DIR/data/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/nightly-$(date +%Y-%m-%d).log"

# Redirect stdout+stderr to log file AND stdout (so launchd stderr log stays useful).
exec > >(tee -a "$LOG_FILE") 2>&1

# Rotate: drop logs older than 30 days.
find "$LOG_DIR" -maxdepth 1 -name "nightly-*.log" -type f -mtime +30 -delete 2>/dev/null || true

QCS="$PROJECT_DIR/.venv/bin/qc-screener"
if [ ! -x "$QCS" ]; then
    echo "[FATAL] $QCS not found or not executable. Run: pip install -e ."
    exit 2
fi

echo "==================================================="
echo "qc-screener nightly — $(date -u +%Y-%m-%dT%H:%M:%SZ)"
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

run_step crawl   "$QCS" crawl --source all --full
run_step prune   "$QCS" prune --days 7
# Rent comps: the 15 newest Kijiji result pages (~690 rentals, ~1 min) every
# night — results are newest-first, so a weekly 3-page pull missed almost all
# ads. Comps are kept (INSERT OR REPLACE); market.py only counts the last 365 d.
run_step rents   "$QCS" rents fetch --source kijiji --max-pages 15
# Cap new LLM extractions per night at 400 (~$1.10 max on Haiku @ ~$0.0027/call).
# Normal churn is ~20-50 new listings/night, so this only bites on a runaway
# (e.g. a prompt-version bump that invalidates the whole cache) — a hard spend
# guard, not a throughput limit. A deliberate large backfill: run `extract --all`
# by hand with a known budget.
run_step extract "$QCS" extract --all --limit 400
run_step notify  "$QCS" notify --scan
# Reclaim disk: delete cached HTML for listings delisted >60j or orphaned.
# Keeps DB rows + price_history (tiny, preserves sold-price comps). The HTML
# cache has no TTL and grows ~5 GB otherwise.
run_step cache-prune "$PROJECT_DIR/.venv/bin/python" scripts/prune_cache.py

echo ""
echo "==================================================="
if [ ${#failed_steps[@]} -eq 0 ]; then
    echo "Nightly OK — all steps succeeded — $(date +%H:%M:%S)"
    exit 0
fi

echo "Nightly FAILED — ${#failed_steps[@]} step(s) errored: ${failed_steps[*]}"
# Push a failure notification if NTFY_TOPIC is configured. Silent on curl failure —
# we're already failing, no need to cascade.
if [ -n "${NTFY_TOPIC:-}" ]; then
    curl -s -X POST "https://ntfy.sh/$NTFY_TOPIC" \
        -H "Title: qc-screener nightly failed" \
        -H "Priority: high" \
        -H "Tags: warning" \
        -d "Failed steps: ${failed_steps[*]}. Log: $LOG_FILE" \
        > /dev/null || true
fi
exit 1

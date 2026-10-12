"""Prune stale cached HTML — reclaim disk from delisted/orphaned listings.

The per-listing HTML cache (data/cache/{centris,duproprio,proprio_direct}/) has
NO TTL and grows forever (~5 GB and climbing). This removes the heavy HTML for
listings no longer worth re-parsing:
  - delisted (is_active=0) for >= --days, OR
  - orphaned (no DB row references the file at all).

KEEPS: every active listing's HTML, and recently-delisted ones (< --days) in
case they come back. Does NOT touch DB rows or price_history — those are tiny
(~40 MB total) and preserve the final asking price of sold listings (useful for
transaction-cap comps later). Rent caches (kijiji/logisquebec) are left alone;
they aren't per-listing and are small.

Usage:
    .venv/bin/python scripts/prune_cache.py --dry-run     # preview
    .venv/bin/python scripts/prune_cache.py [--days 60]   # apply
"""
from __future__ import annotations

import argparse
import glob
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from qc_screener.models import Listing

BUYING_SOURCES = ("centris", "duproprio", "proprio_direct")
DB_PATH = Path("data/screener.db")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=60,
                    help="Keep cache for listings delisted within this many days (default 60).")
    ap.add_argument("--dry-run", action="store_true", help="Preview; delete nothing.")
    args = ap.parse_args()

    if not DB_PATH.exists():
        print(f"[FATAL] {DB_PATH} introuvable", file=sys.stderr)
        return 2

    conn = sqlite3.connect(str(DB_PATH))
    now = datetime.now(timezone.utc)

    # Safeguard: refuse to prune against a stale/empty DB (would nuke everything).
    n_active = conn.execute("SELECT COUNT(*) FROM listings WHERE is_active=1").fetchone()[0]
    if n_active < 100:
        print(f"[ABORT] seulement {n_active} annonces actives — refus de purger le cache "
              "(base peut-etre vide/corrompue).", file=sys.stderr)
        return 2

    # Build the keep-set of HTML paths: active always; inactive only if recent.
    keep: set[str] = set()
    for payload, is_active, last_seen in conn.execute(
        "SELECT payload, is_active, last_seen_at FROM listings"
    ):
        try:
            L = Listing.model_validate_json(payload)
        except Exception:
            continue
        if not L.raw_html_path:
            continue
        p = os.path.abspath(L.raw_html_path)
        if is_active:
            keep.add(p)
            continue
        if last_seen:
            try:
                if (now - datetime.fromisoformat(last_seen)).days < args.days:
                    keep.add(p)  # recently delisted — keep in case it returns
            except Exception:
                pass
        # else: old inactive → not kept → eligible for deletion

    deleted = 0
    freed = 0
    for source in BUYING_SOURCES:
        for f in glob.glob(f"data/cache/{source}/*.html"):
            if os.path.abspath(f) in keep:
                continue
            try:
                size = os.path.getsize(f)
            except OSError:
                continue
            if not args.dry_run:
                try:
                    os.remove(f)
                except OSError:
                    continue
            deleted += 1
            freed += size

    verb = "[dry-run] supprimerait" if args.dry_run else "supprimé"
    print(f"{verb} {deleted} fichiers cache · {freed/1e9:.2f} GB "
          f"(garde actifs + délistés < {args.days}j)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

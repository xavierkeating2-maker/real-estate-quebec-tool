"""Backfill — récupère taxes, dépenses déclarées et évaluation municipale
Centris depuis le cache.

2026-10-17 : l'évaluation municipale avait le même problème de markup BEM
(`financial-details-table__row--total`) : 59 / 5 261 fiches actives seulement.

Contexte : `_tax_yearly` ne matchait que l'ANCIEN markup Centris
(`financial-details-table-yearly`). Centris a migré vers une structure BEM
(`financial-details-table--yearly`) sur ~92% des fiches, donc les taxes
n'étaient plus extraites. Le parser corrigé (`centris._taxes` /
`_bem_yearly_rows`) gère les deux, et ajoute `declared_expenses`.

Ce script re-parse UNIQUEMENT ces champs depuis le HTML déjà en cache
(`raw_html_path`) — aucun recrawl réseau — et patche le payload en place.
Il ne touche PAS `fetched_at`, `notified_at`, ni les autres colonnes.
Ne clobbe jamais une taxe existante avec None.

Usage:
    .venv/bin/python scripts/backfill_centris_financials.py [--dry-run]
"""
from __future__ import annotations

import argparse
import shutil
import sqlite3
import sys
from datetime import date
from pathlib import Path

from qc_screener import centris
from qc_screener.models import Listing

DB_PATH = Path("data/screener.db")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="Ne rien écrire; juste compter.")
    args = ap.parse_args()

    if not DB_PATH.exists():
        print(f"[FATAL] {DB_PATH} introuvable", file=sys.stderr)
        return 2

    if not args.dry_run:
        bak = DB_PATH.with_suffix(f".db.bak-{date.today():%Y%m%d}-financials")
        if bak.exists():
            bak = bak.with_name(bak.name + "-2")
        shutil.copy2(DB_PATH, bak)
        print(f"Sauvegarde: {bak}")

    conn = sqlite3.connect(str(DB_PATH))
    rows = conn.execute(
        "SELECT source_id, payload FROM listings WHERE source='centris'"
    ).fetchall()
    print(f"{len(rows)} fiches Centris à re-parser depuis le cache")

    n_parsed = n_tax_new = n_dep = n_updated = n_no_cache = n_desc = n_eval = 0
    for source_id, payload in rows:
        try:
            old = Listing.model_validate_json(payload)
        except Exception:
            continue
        if not old.raw_html_path or not Path(old.raw_html_path).exists():
            n_no_cache += 1
            continue
        try:
            html_text = Path(old.raw_html_path).read_text(encoding="utf-8", errors="ignore")
        except Exception:
            n_no_cache += 1
            continue
        new = centris.parse_detail(str(old.url), html_text)
        n_parsed += 1

        updates: dict[str, object] = {}
        # Ne jamais écraser une taxe existante avec None.
        if new.municipal_tax is not None and new.municipal_tax != old.municipal_tax:
            updates["municipal_tax"] = new.municipal_tax
        if new.school_tax is not None and new.school_tax != old.school_tax:
            updates["school_tax"] = new.school_tax
        if new.declared_expenses and new.declared_expenses != old.declared_expenses:
            updates["declared_expenses"] = new.declared_expenses
        # Description: le selecteur Centris a migre vers div.remarks-text; on
        # remplit quand le nouveau parse en trouve une et l'ancienne manquait
        # (ou differe). Prerequis pour l'extraction LLM (revenue_basis/flags).
        if new.description and new.description != old.description:
            updates["description"] = new.description
        # Évaluation municipale (+ terrain/bâtiment, année du rôle) : jamais
        # écrasée par None.
        for f in ("municipal_evaluation", "eval_land", "eval_building", "evaluation_year"):
            v = getattr(new, f)
            if v is not None and v != getattr(old, f):
                updates[f] = v
        if old.municipal_evaluation is None and new.municipal_evaluation is not None:
            n_eval += 1

        if (old.municipal_tax is None and new.municipal_tax is not None) or (
            old.school_tax is None and new.school_tax is not None
        ):
            n_tax_new += 1
        if new.declared_expenses:
            n_dep += 1
        if new.description and not (old.description and len(old.description) >= 50):
            n_desc += 1

        if not updates:
            continue
        patched = old.model_copy(update=updates)
        if not args.dry_run:
            conn.execute(
                "UPDATE listings SET payload=? WHERE source='centris' AND source_id=?",
                (patched.model_dump_json(), source_id),
            )
        n_updated += 1

    if not args.dry_run:
        conn.commit()
    conn.close()

    print(f"parsés={n_parsed}  sans cache={n_no_cache}")
    print(f"taxes nouvellement récupérées={n_tax_new}")
    print(f"fiches avec dépenses déclarées={n_dep}")
    print(f"descriptions récupérées={n_desc}")
    print(f"évaluations municipales récupérées={n_eval}")
    print(f"payloads {'à mettre à jour' if args.dry_run else 'mis à jour'}={n_updated}")
    if args.dry_run:
        print("(dry-run — rien écrit)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

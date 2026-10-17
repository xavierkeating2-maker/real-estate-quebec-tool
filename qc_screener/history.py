"""Historique des prix DEMANDÉS par annonce : premier prix vu, dernier prix,
baisses, jours en ligne — base des benchmarks de négociation par cohorte.

Fiabilité : avant le 2026-10-13, Centris et DuProprio relisaient le prix dans
des fiches en cache, donc presque aucune baisse n'était enregistrée (Centris :
5 changements de juin à septembre, 1 313 en octobre). ProprioDirect lit son
prix dans une API live depuis toujours. Une annonce retirée n'a donc un
« dernier prix » fiable que si elle vient de ProprioDirect ou a été vue après
`LIVE_PRICE_TRACKING_SINCE`. Retirée ≠ vendue (expirée, retirée, relistée).
"""
import sqlite3

LIVE_PRICE_TRACKING_SINCE = "2026-10-13"
# Premier crawl : une annonce vue dès ce jour était peut-être en ligne avant —
# ses jours en ligne sont un minimum (« ≥ »).
FIRST_CRAWL_DATE = "2026-06-22"
ALWAYS_LIVE_SOURCES = frozenset({"propriodirect"})


def listing_price_stats(conn: sqlite3.Connection) -> list[dict]:
    """Une ligne par annonce présente dans `price_history` : first_seen,
    first_price, last_price, max_price, n_cuts, n_raises."""
    rows = conn.execute(
        """
        WITH h AS (
            SELECT source, source_id, seen_at, asking_price,
                   LAG(asking_price) OVER w AS prev,
                   ROW_NUMBER() OVER w AS rn,
                   ROW_NUMBER() OVER (PARTITION BY source, source_id
                                      ORDER BY seen_at DESC) AS rn_desc
            FROM price_history
            WINDOW w AS (PARTITION BY source, source_id ORDER BY seen_at)
        )
        SELECT source, source_id, MIN(seen_at),
               MAX(CASE WHEN rn = 1 THEN asking_price END),
               MAX(CASE WHEN rn_desc = 1 THEN asking_price END),
               MAX(asking_price),
               SUM(prev IS NOT NULL AND asking_price < prev),
               SUM(prev IS NOT NULL AND asking_price > prev)
        FROM h GROUP BY source, source_id
        """
    ).fetchall()
    keys = ("source", "source_id", "first_seen", "first_price", "last_price",
            "max_price", "n_cuts", "n_raises")
    return [dict(zip(keys, r)) for r in rows]


def price_reliable(source: str, is_active: bool, last_seen_at) -> bool:
    """Le dernier prix connu reflète-t-il vraiment le marché ?"""
    if source in ALWAYS_LIVE_SOURCES:
        return True
    return isinstance(last_seen_at, str) and last_seen_at[:10] >= LIVE_PRICE_TRACKING_SINCE

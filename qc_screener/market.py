"""Lookup des loyers du marche par cohorte (ville canonique, chambres)."""
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from statistics import median

from .cities import normalize_city
from .geo import haversine_km

# Cohorte trop mince dans la ville → on élargit aux villes voisines (centroïde
# à ≤ NEIGHBOR_RADIUS_KM), la plus proche d'abord, jusqu'à min_samples.
# Ex. Sainte-Thérèse 2 ch : 1 comparable → + Blainville / Rosemère / Boisbriand.
NEIGHBOR_RADIUS_KM = 15.0
# Les comparables ne sont jamais supprimés (historique), mais seuls ceux vus
# dans les 365 derniers jours comptent : `fetched_at` est restampé à chaque
# fois que l'annonce est revue, c'est donc « dernière fois vue en ligne ».
COMPS_MAX_AGE_DAYS = 365


def _comps_cutoff() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=COMPS_MAX_AGE_DAYS)).isoformat()
_MIN_LISTINGS_FOR_CENTROID = 3


def default_unit_mix(units: int | None, *size_lists: list[str] | None) -> list[int]:
    """Mix de chambres par défaut : la première liste de tailles (« 4 1/2 »,
    « studio »…) dont le compte == units, sinon tout en 2 ch (4 1/2).
    N 1/2 → N−2 chambres (bornées 0..4), comme les cohortes de loyer."""
    n = units or 0
    for sizes in size_lists:
        if not sizes or len(sizes) != n:
            continue
        mix = []
        for s in sizes:
            m = re.match(r"\s*(\d)", s or "")
            if m:
                mix.append(max(0, min(4, int(m.group(1)) - 2)))
            elif "studio" in (s or "").lower():
                mix.append(0)
            else:
                break
        else:
            return mix
    return [2] * n


def estimate_monthly_rent(
    conn: sqlite3.Connection,
    city: str | None,
    bedrooms: int,
    min_samples: int = 3,
) -> tuple[float | None, int]:
    """Retourne (mediane_loyer_mensuel, n_echantillons) pour la cohorte.

    None si la cohorte a moins de `min_samples` comparables.
    """
    canon = normalize_city(city)
    if not canon:
        return None, 0
    rows = conn.execute(
        "SELECT monthly_rent FROM rent_comps "
        "WHERE city = ? AND bedrooms = ? AND monthly_rent IS NOT NULL "
        "AND fetched_at >= ?",
        (canon, bedrooms, _comps_cutoff()),
    ).fetchall()
    rents = sorted(r[0] for r in rows)
    n = len(rents)
    if n < min_samples:
        return None, n
    median = rents[n // 2] if n % 2 else (rents[n // 2 - 1] + rents[n // 2]) / 2
    return median, n


def city_centroids(conn: sqlite3.Connection) -> dict[str, tuple[float, float]]:
    """Centroïde (lat, lon médians) par ville canonique, depuis les annonces
    géolocalisées — les comparables LogisQuébec n'ont pas de coordonnées."""
    pts: dict[str, list[tuple[float, float]]] = {}
    for city, lat, lon in conn.execute(
        "SELECT json_extract(payload,'$.city'), json_extract(payload,'$.lat'), "
        "json_extract(payload,'$.lon') FROM listings "
        "WHERE json_extract(payload,'$.lat') IS NOT NULL"
    ):
        canon = normalize_city(city)
        if canon:
            pts.setdefault(canon, []).append((lat, lon))
    return {
        c: (median(p[0] for p in v), median(p[1] for p in v))
        for c, v in pts.items() if len(v) >= _MIN_LISTINGS_FOR_CENTROID
    }


def neighbor_cities(
    canon: str, centroids: dict[str, tuple[float, float]],
    radius_km: float = NEIGHBOR_RADIUS_KM,
) -> list[str]:
    """Villes canoniques voisines (hors `canon`), de la plus proche à la plus loin."""
    if canon not in centroids:
        return []
    lat, lon = centroids[canon]
    near = [
        (haversine_km(lat, lon, clat, clon), c)
        for c, (clat, clon) in centroids.items() if c != canon
    ]
    return [c for d, c in sorted(near) if d <= radius_km]


def _rents(conn: sqlite3.Connection, canon: str, bedrooms: int) -> list[float]:
    return [r[0] for r in conn.execute(
        "SELECT monthly_rent FROM rent_comps "
        "WHERE city = ? AND bedrooms = ? AND monthly_rent IS NOT NULL "
        "AND fetched_at >= ?",
        (canon, bedrooms, _comps_cutoff()),
    )]


def estimate_market_revenue(
    conn: sqlite3.Connection,
    city: str | None,
    unit_mix: list[int],
    min_samples: int = 3,
    centroids: dict[str, tuple[float, float]] | None = None,
) -> tuple[float | None, list[tuple[int, float | None, int]], str | None]:
    """Calcule le revenu brut annuel projete au loyer du marche.

    Retourne (revenu_annuel_total, ventilation_par_logt, ville_canonique).
    Une cohorte (ville, chambres) trop mince est élargie aux villes voisines;
    `ville_canonique` devient alors « Ville + Voisine, … » (pour affichage).
    revenu_annuel_total est None si AU MOINS UN logement n'a pas assez de
    comparables même après élargissement.
    ventilation_par_logt = [(chambres, loyer_mensuel_ou_none, n_echantillons), ...]
    `centroids` : `city_centroids(conn)` précalculé, pour les appels en lot.
    """
    canon = normalize_city(city)
    breakdown: list[tuple[int, float | None, int]] = []
    total = 0.0
    complete = True
    neighbors: list[str] | None = None   # calculé paresseusement
    borrowed: list[str] = []             # villes voisines effectivement utilisées
    for br in unit_mix:
        rent, n = estimate_monthly_rent(conn, city, br, min_samples)
        if rent is None and canon:
            if neighbors is None:
                neighbors = neighbor_cities(
                    canon, centroids if centroids is not None else city_centroids(conn)
                )
            pool = _rents(conn, canon, br)
            for nb in neighbors:
                if len(pool) >= min_samples:
                    break
                extra = _rents(conn, nb, br)
                if extra:
                    pool += extra
                    if nb not in borrowed:
                        borrowed.append(nb)
            if len(pool) >= min_samples:
                rent, n = median(pool), len(pool)
            else:
                n = len(pool)
        breakdown.append((br, rent, n))
        if rent is None:
            complete = False
        else:
            total += rent
    label = canon
    if canon and borrowed:
        label = f"{canon} + {', '.join(borrowed)}"
    return ((total * 12) if complete else None), breakdown, label

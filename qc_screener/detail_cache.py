"""Fraicheur des fiches detail en cache, partagee par les crawlers.

Les fiches etaient reutilisees indefiniment : description, taxes, loyers et
evaluation figes au premier crawl (733834 : cache de juillet, loyers et taxes
changes depuis). Une fiche plus vieille que DETAIL_TTL_DAYS est rechargee,
plafonnee par nuit et par source. Le plafond etale le rattrapage initial; une
fois rechargees, les fiches ont des ages decales, d'ou ~1/N du stock par nuit.
"""
import time
from pathlib import Path

DETAIL_TTL_DAYS = 30
# Centris ≈ 4 000 fiches / 30 j ≈ 133 par nuit en regime ; 150 laisse de la
# marge (≈ 10 min au throttle de 4 s) sans exploser le budget temps du crawl.
DETAIL_TTL_MAX_PER_RUN = 150


def cache_age_h(path: Path) -> float:
    try:
        return (time.time() - path.stat().st_mtime) / 3600
    except OSError:
        return float("inf")


class TtlRefresher:
    """Decide, fiche par fiche, si le cache est perime et doit etre recharge."""

    def __init__(self, tag: str, ttl_days: float = DETAIL_TTL_DAYS,
                 max_per_run: int = DETAIL_TTL_MAX_PER_RUN):
        self.tag = tag
        self.ttl_h = ttl_days * 24
        self.max_per_run = max_per_run
        self.count = 0

    def due(self, path: Path) -> bool:
        """True si la fiche en cache a depasse le TTL et que le plafond de la
        nuit le permet (compte alors un rechargement). Fiche absente → False :
        elle sera telechargee de toute facon."""
        if self.count >= self.max_per_run or not path.exists():
            return False
        if cache_age_h(path) <= self.ttl_h:
            return False
        self.count += 1
        if self.count == self.max_per_run:
            print(f"[{self.tag}] TTL fiches : plafond de {self.max_per_run} "
                  "rechargements atteint pour cette nuit.")
        return True

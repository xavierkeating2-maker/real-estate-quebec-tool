"""Jumeaux cross-postes propriodirect → Centris.

propriodirect syndique ses annonces vers Centris sous le MEME identifiant
numerique. Deux lignes (source, source_id) distinctes decrivent alors le meme
immeuble physique. On les reconnait via une cle (source_id, ville normalisee) —
la ville sert de garde-fou contre une hypothetique collision d'ID entre deux
annonces non liees.

Utilise par `notify` (ne pas alerter deux fois) et par les vues catalogue
(`run`, `value`, Streamlit) pour ne pas compter un immeuble deux fois dans les
totaux et les medianes de cohorte.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Callable, Iterable, TypeVar

T = TypeVar("T")

# Rang de preference d'une source quand deux jumeaux sont candidats: Centris
# d'abord (donnees plus completes : depenses ventilees, taxes).
SOURCE_PRIORITY = {"centris": 0}


def city_key(city: str | None) -> str:
    """Ville normalisee pour le garde-fou: accents replies (é→e, œ→oe) puis
    alphanumerique seul — « Saint-Jérôme » et « saint-jerome » coincident."""
    s = (city or "").lower().replace("œ", "oe").replace("æ", "ae")
    s = "".join(
        c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn"
    )
    return re.sub(r"[^0-9a-z]", "", s)


def phys_key(source_id: str, city: str | None) -> tuple[str, str]:
    """Cle d'identite physique pour collapser les cross-postings pd/centris."""
    return (source_id, city_key(city))


class PhysKeys:
    """Ensemble de cles physiques. Deux cles coincident si meme source_id et
    villes egales OU l'une prefixe de l'autre — Centris suffixe parfois la
    region au slug (« saint-donat-lanaudiere » vs « Saint-Donat » chez PD)."""

    def __init__(self, keys: Iterable[tuple[str, str]] = ()) -> None:
        self._by_id: dict[str, set[str]] = {}
        for k in keys:
            self.add(k)

    def add(self, key: tuple[str, str]) -> None:
        self._by_id.setdefault(key[0], set()).add(key[1])

    def __contains__(self, key: tuple[str, str]) -> bool:
        sid, city = key
        return any(
            c.startswith(city) or city.startswith(c)
            for c in self._by_id.get(sid, ())
        )


def collapse(
    items: Iterable[T],
    describe: Callable[[T], tuple[str, str, str | None, bool]],
) -> tuple[list[T], dict[tuple[str, str], str]]:
    """Garde un seul representant par immeuble.

    `describe(item)` → (source, source_id, city, is_active). Preference :
    annonce active, puis Centris, puis ordre d'origine. Retourne
    (items_gardes, {(source, source_id) garde: source du jumeau ecarte}).
    """
    items = list(items)
    order = sorted(
        range(len(items)),
        key=lambda i: (
            not describe(items[i])[3],
            SOURCE_PRIORITY.get(describe(items[i])[0], 1),
            i,
        ),
    )
    # source_id → [(ville normalisee, source gardee)] des representants retenus.
    kept_by_id: dict[str, list[tuple[str, str]]] = {}
    keep: set[int] = set()
    twin_of: dict[tuple[str, str], str] = {}
    for i in order:
        source, sid, city, _ = describe(items[i])
        ck = city_key(city)
        match = next(
            (src for c, src in kept_by_id.get(sid, ())
             if c.startswith(ck) or ck.startswith(c)),
            None,
        )
        if match is not None:
            twin_of[(match, sid)] = source
            continue
        kept_by_id.setdefault(sid, []).append((ck, source))
        keep.add(i)
    return [items[i] for i in sorted(keep)], twin_of

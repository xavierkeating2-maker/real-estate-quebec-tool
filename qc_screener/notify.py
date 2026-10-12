"""Push notifications via ntfy.sh pour les Lepine passers + baisses de prix.

Scanne la DB pour deux types d'evenements:
  1. NEW: annonce active passant Lepine (`status in {pass, pass_partial}`) qui
     n'a jamais ete notifiee (`notified_at IS NULL`).
  2. DROP: annonce passante dont le prix a baisse de >= `drop_threshold_pct`
     vs. la derniere valeur notifiee (`last_price_notified`).

Une fois notifiee, une annonce est gated par (`notified_at`, `last_price_notified`).
Un `crawl --full` ulterieur qui la ressuscite ne re-notifie pas.
"""
from __future__ import annotations

import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

import httpx

from .config import LepineCriteria, LocationFilter, NotifyConfig
from .geo import haversine_km
from .lepine import screen, _monthly_mortgage_payment
from .models import Listing

NotificationKind = Literal["new", "drop", "watch"]

# propriodirect syndique ses annonces vers Centris sous le MEME identifiant
# numerique. Deux lignes (source, source_id) distinctes decrivent alors le meme
# immeuble physique. On les dedoublonne au moment de notifier via une cle
# (source_id, ville normalisee) — la ville sert de garde-fou contre une
# hypothetique collision d'ID entre deux annonces non liees. Quand plusieurs
# jumeaux sont candidats, on prefere Centris (donnees plus completes).
_SOURCE_PRIORITY = {"centris": 0}


def _city_key(city: str | None) -> str:
    """Ville normalisee pour le garde-fou: accents replies (é→e, œ→oe) puis
    alphanumerique seul — « Saint-Jérôme » et « saint-jerome » coincident."""
    s = (city or "").lower().replace("œ", "oe").replace("æ", "ae")
    s = "".join(
        c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn"
    )
    return re.sub(r"[^0-9a-z]", "", s)


def _phys_key(source_id: str, city: str | None) -> tuple[str, str]:
    """Cle d'identite physique pour collapser les cross-postings pd/centris."""
    return (source_id, _city_key(city))


class _PhysKeys:
    """Ensemble de cles physiques. Deux cles coincident si meme source_id et
    villes egales OU l'une prefixe de l'autre — Centris suffixe parfois la
    region au slug (« saint-donat-lanaudiere » vs « Saint-Donat » chez PD)."""

    def __init__(self, keys=()) -> None:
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


@dataclass
class Notification:
    kind: NotificationKind
    listing: Listing
    title: str
    body: str
    priority: str  # ntfy: min/low/default/high/urgent
    tags: list[str]
    click_url: str
    # Prix a stocker dans last_price_notified apres envoi reussi.
    price_to_record: float


def _format_new(listing: Listing, verdict) -> Notification:
    m = verdict.metrics
    status_emoji = "✅" if verdict.status == "pass" else "⚠️"
    label_status = "Pass" if verdict.status == "pass" else "Partiel"
    units = listing.units or "?"
    city = listing.city or "?"
    price = f"{listing.asking_price:,.0f}$" if listing.asking_price else "?"
    title = f"{status_emoji} Nouveau Lépine ({label_status}) · {city} {units}-plex {price}"
    parts = []
    if m.mrb:
        parts.append(f"MRB {m.mrb:.1f}")
    if m.price_per_door:
        parts.append(f"{m.price_per_door/1000:,.0f}k$/porte")
    if m.estimated_cashflow_per_door_month is not None:
        parts.append(f"CF {m.estimated_cashflow_per_door_month:,.0f}$/porte/mois")
    if m.price_to_eval:
        parts.append(f"prix/éval {m.price_to_eval:.2f}")
    body = " · ".join(parts) if parts else "Métriques indisponibles"
    return Notification(
        kind="new",
        listing=listing,
        title=title,
        body=body,
        priority="default",
        tags=["house", listing.source, verdict.status],
        click_url=str(listing.url),
        price_to_record=listing.asking_price or 0.0,
    )


def _format_drop(
    listing: Listing, verdict, previous_price: float, current_price: float
) -> Notification:
    drop_pct = (previous_price - current_price) / previous_price * 100
    drop_abs = previous_price - current_price
    units = listing.units or "?"
    city = listing.city or "?"
    title = (
        f"📉 Baisse {drop_pct:.1f}% · {city} {units}-plex "
        f"{current_price:,.0f}$"
    )
    m = verdict.metrics
    parts = [f"{previous_price:,.0f}$ → {current_price:,.0f}$ ({drop_abs:+,.0f}$)"]
    if m.mrb:
        parts.append(f"MRB {m.mrb:.1f}")
    if m.price_to_eval:
        parts.append(f"prix/éval {m.price_to_eval:.2f}")
    parts.append("passe Lépine" if verdict.status == "pass" else "Lépine partiel")
    body = " · ".join(parts)
    priority = "high" if drop_pct >= 5.0 else "default"
    return Notification(
        kind="drop",
        listing=listing,
        title=title,
        body=body,
        priority=priority,
        tags=["chart_with_downwards_trend", listing.source, verdict.status],
        click_url=str(listing.url),
        price_to_record=current_price,
    )


def _is_near_miss(verdict, criteria: LepineCriteria, band: float) -> bool:
    """Vrai si l'annonce est un « quasi-passer » du tier watchlist: elle passe
    tous les criteres SAUF le plancher TGA, et de peu — cap dans
    [min_cap_rate - band, min_cap_rate). Bon actif au rendement juste sous la
    cible, a surveiller pour une baisse de prix. MRB doit etre evaluable."""
    if verdict.status != "fail":
        return False
    false_checks = {k for k, ok in verdict.checks.items() if ok is False}
    if false_checks != {"cap_rate"}:
        return False
    if verdict.checks.get("mrb") is not True:
        return False
    cap = verdict.metrics.cap_rate
    return cap is not None and (criteria.min_cap_rate - band) <= cap < criteria.min_cap_rate


def _target_cap_price(verdict, criteria: LepineCriteria) -> float | None:
    """Prix demande auquel le TGA atteindrait le plancher cible. Le NOI est
    independant du prix: cap = NOI/prix => prix_cible = NOI / min_cap_rate.
    C'est le prix de « graduation » (a viser en negociation)."""
    noi = verdict.metrics.estimated_noi
    if noi is None or noi <= 0 or criteria.min_cap_rate <= 0:
        return None
    return noi / criteria.min_cap_rate


def _format_watch(listing: Listing, verdict, criteria: LepineCriteria) -> Notification:
    m = verdict.metrics
    units = listing.units or "?"
    city = listing.city or "?"
    price = f"{listing.asking_price:,.0f}$" if listing.asking_price else "?"
    title = f"👀 Quasi-cible · {city} {units}-plex {price}"
    parts = []
    if m.cap_rate is not None:
        parts.append(f"TGA {m.cap_rate:.1%} (cible {criteria.min_cap_rate:.1%})")
    if m.mrb:
        parts.append(f"MRB {m.mrb:.1f}")
    if m.price_to_eval:
        parts.append(f"prix/éval {m.price_to_eval:.2f}")
    tp = _target_cap_price(verdict, criteria)
    if tp and listing.asking_price:
        disc = tp / listing.asking_price - 1
        parts.append(f"TGA {criteria.min_cap_rate:.1%} à ~{tp:,.0f}$ ({disc*100:+.0f}%)")
    body = " · ".join(parts) if parts else "Quasi-passer (TGA legerement sous la cible)"
    return Notification(
        kind="watch",
        listing=listing,
        title=title,
        body=body,
        priority="low",
        tags=["eyes", listing.source],
        click_url=str(listing.url),
        price_to_record=listing.asking_price or 0.0,
    )


def scan(
    conn: sqlite3.Connection,
    *,
    criteria: LepineCriteria | None = None,
    loc: LocationFilter | None = None,
    notify_cfg: NotifyConfig | None = None,
    max_km: float | None = None,
    include_partial: bool = True,
    include_watchlist: bool = True,
) -> list[Notification]:
    """Balaye les listings actifs et retourne les notifications a envoyer.

    Ne modifie pas la DB — c'est `mark_notified()` qui persiste apres envoi reussi.
    """
    criteria = criteria or LepineCriteria()
    loc = loc or LocationFilter()
    notify_cfg = notify_cfg or NotifyConfig()
    max_km = max_km if max_km is not None else loc.max_km

    rows = conn.execute(
        "SELECT source, source_id, payload, notified_at, last_price_notified, watchlisted_at "
        "FROM listings WHERE is_active = 1"
    ).fetchall()

    parsed = []
    for source, source_id, payload, notified_at, last_price_notified, watchlisted_at in rows:
        try:
            listing = Listing.model_validate_json(payload)
        except Exception:
            continue
        parsed.append((listing, source_id, notified_at, last_price_notified, watchlisted_at))

    # On prefere Centris quand deux jumeaux sont tous deux candidats: en le
    # placant en tete, c'est lui qui remplit `seen_keys` en premier.
    parsed.sort(key=lambda p: _SOURCE_PRIORITY.get(p[0].source, 1))

    # Cles d'immeubles deja notifiees sous n'importe quelle source: un jumeau
    # cross-poste (pd/centris partagent source_id) ne doit pas re-alerter.
    notified_keys = _PhysKeys(
        _phys_key(sid, listing.city)
        for (listing, sid, notified_at, _, _) in parsed
        if notified_at is not None
    )
    watchlisted_keys = _PhysKeys(
        _phys_key(sid, listing.city)
        for (listing, sid, _, _, watchlisted_at) in parsed
        if watchlisted_at is not None
    )

    notifications: list[Notification] = []
    seen_keys = _PhysKeys()
    passing_statuses = {"pass", "pass_partial"} if include_partial else {"pass"}

    for listing, source_id, notified_at, last_price_notified, watchlisted_at in parsed:
        # Filtre distance (meme convention que run/value).
        if max_km > 0:
            if listing.lat is None or listing.lon is None:
                continue
            if haversine_km(loc.home_lat, loc.home_lon, listing.lat, listing.lon) > max_km:
                continue

        verdict = screen(listing, criteria)
        key = _phys_key(source_id, listing.city)

        if verdict.status in passing_statuses:
            if notified_at is None:
                # NEW — jamais notifiee. On saute si un jumeau a deja ete notifie
                # (autre source) ou deja emis dans ce meme scan.
                if key in notified_keys or key in seen_keys:
                    continue
                seen_keys.add(key)
                notifications.append(_format_new(listing, verdict))
            elif (
                last_price_notified is not None
                and listing.asking_price is not None
                and listing.asking_price < last_price_notified
            ):
                drop_pct = (last_price_notified - listing.asking_price) / last_price_notified * 100
                if drop_pct >= notify_cfg.drop_threshold_pct:
                    # Un jumeau peut aussi baisser: ne pas dupliquer le drop.
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    notifications.append(_format_drop(
                        listing, verdict, last_price_notified, listing.asking_price,
                    ))
        elif include_watchlist and _is_near_miss(verdict, criteria, notify_cfg.watchlist_cap_band):
            # WATCHLIST — quasi-passer (echoue seulement sur le plancher TGA, de peu).
            # On ne watchliste pas une annonce deja notifiee comme passer (elle
            # a « regresse » — ne pas re-pinger) ni deja watchlistee. La
            # graduation en vrai pass re-alertera via la branche NEW (notified_at
            # reste NULL).
            if notified_at is not None or watchlisted_at is not None:
                continue
            if key in notified_keys or key in watchlisted_keys or key in seen_keys:
                continue
            seen_keys.add(key)
            notifications.append(_format_watch(listing, verdict, criteria))
    return notifications


# ntfy: les priorites nommees ne sont valides qu'en header; l'API JSON attend
# un entier 1-5. On passe par le JSON pour supporter l'UTF-8 (accents + emoji)
# dans le titre, qu'un header HTTP (latin-1 uniquement) ne peut pas transporter.
_PRIORITY_TO_INT = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5}


def send(
    notif: Notification, topic: str, base_url: str = "https://ntfy.sh",
    client: httpx.Client | None = None,
) -> None:
    """Envoie via l'API JSON de ntfy.sh (UTF-8 natif). Leve en cas d'echec."""
    _client = client or httpx.Client(timeout=15)
    try:
        payload = {
            "topic": topic,
            "title": notif.title,
            "message": notif.body,
            "priority": _PRIORITY_TO_INT.get(notif.priority, 3),
            "tags": notif.tags,
            "click": notif.click_url,
        }
        r = _client.post(base_url, json=payload)
        r.raise_for_status()
    finally:
        if client is None:
            _client.close()


def mark_notified(conn: sqlite3.Connection, notif: Notification) -> None:
    """Persiste la notification comme envoyee — apres send() reussi.

    Marque aussi tout jumeau cross-poste (meme `source_id`, autre source — le
    meme immeuble syndique sur l'autre portail) pour qu'il ne re-alerte jamais.
    """
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE listings SET notified_at = ?, last_price_notified = ? "
        "WHERE source_id = ?",
        (now, notif.price_to_record, notif.listing.source_id),
    )
    conn.commit()


def mark_watchlisted(conn: sqlite3.Connection, notif: Notification) -> None:
    """Persiste une notif watchlist comme envoyee — apres send() reussi. Marque
    aussi les jumeaux cross-postes (meme source_id). Ne touche PAS notified_at:
    une graduation ulterieure en vrai pass doit encore declencher la branche NEW."""
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE listings SET watchlisted_at = ? WHERE source_id = ?",
        (now, notif.listing.source_id),
    )
    conn.commit()


def _mark(conn: sqlite3.Connection, notif: Notification) -> None:
    """Persiste une notif selon son type: watch → watchlisted_at,
    new/drop → notified_at + last_price_notified."""
    if notif.kind == "watch":
        mark_watchlisted(conn, notif)
    else:
        mark_notified(conn, notif)


def scan_and_send(
    conn: sqlite3.Connection, topic: str, *,
    notify_cfg: NotifyConfig | None = None,
    max_km: float | None = None,
    include_partial: bool = True,
    include_watchlist: bool = True,
    throttle_s: float = 0.2,
    dry_run: bool = False,
) -> tuple[list[Notification], list[tuple[Notification, Exception]]]:
    """Scan + envoi + persistance. Retourne (envoyees, erreurs)."""
    notify_cfg = notify_cfg or NotifyConfig()
    notifs = scan(
        conn, notify_cfg=notify_cfg, max_km=max_km, include_partial=include_partial,
        include_watchlist=include_watchlist,
    )
    if dry_run:
        return notifs, []
    sent: list[Notification] = []
    errors: list[tuple[Notification, Exception]] = []
    with httpx.Client(timeout=15) as client:
        for i, n in enumerate(notifs):
            if i > 0 and throttle_s > 0:
                time.sleep(throttle_s)
            try:
                send(n, topic, base_url=notify_cfg.base_url, client=client)
                _mark(conn, n)
                sent.append(n)
            except Exception as e:
                errors.append((n, e))
    return sent, errors

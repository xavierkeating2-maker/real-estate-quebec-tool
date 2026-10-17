"""Streamlit — vitrine du screener Lepine.

A lancer depuis la racine du projet:
    streamlit run streamlit_app.py

Lit la meme base SQLite que le CLI (`data/screener.db`).
"""
from __future__ import annotations

import dataclasses
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

from qc_screener.analyzer import (
    TAL_BASE_RATE, DealInputs, analyze, estimate_expense_ratio,
    is_tal_exempt, sensitivity, stabilized_noi,
)
from qc_screener.cities import normalize_city
from qc_screener.config import LepineCriteria, LocationFilter
from qc_screener.geo import haversine_km
from qc_screener.lepine import compute_metrics, screen, vacancy_for
from qc_screener.market import city_centroids, default_unit_mix, estimate_market_revenue
from qc_screener.models import Listing
from qc_screener import history, regions as regions_mod, registre_foncier, schl, twins, valuation

DB_PATH = Path("data/screener.db")

st.set_page_config(
    page_title="Lépine Screener QC",
    page_icon="🏠",
    layout="wide",
)


# ─────────────────────────────  Helpers  ─────────────────────────────


@st.cache_resource
def get_conn(path: str) -> sqlite3.Connection:
    return sqlite3.connect(path, check_same_thread=False)


def db_present() -> bool:
    return DB_PATH.exists() and DB_PATH.stat().st_size > 0


def db_mtime() -> str:
    if not db_present():
        return "—"
    ts = datetime.fromtimestamp(DB_PATH.stat().st_mtime, tz=timezone.utc).astimezone()
    return ts.strftime("%Y-%m-%d %H:%M")


# Plafond de revenus/porte pour détecter les immeubles mixtes (commercial +
# résidentiel) : > 42 000 $/porte/an (≈ 3 500 $/mois) est atypique pour du
# résidentiel québécois et fausse le cap médian. Garde-fou quand le drapeau LLM
# `commercial_mixed_use` n'est pas disponible (annonce non extraite).
_MAX_RESID_REV_PER_DOOR = 42_000


# Financement de session : les curseurs de l'Analyseur écrivent ces clés, et le
# catalogue (cashflow, statut Lépine) est recalculé avec. Défauts : config.py.
_FIN_DEFAULT = LepineCriteria()
FIN_KEYS = {
    "fin_down_pct": _FIN_DEFAULT.down_payment_ratio * 100,
    "fin_rate": _FIN_DEFAULT.mortgage_rate * 100,
    "fin_am_years": _FIN_DEFAULT.amortization_years,
}
for _k, _v in FIN_KEYS.items():
    # Réassigner à chaque run garde la valeur même quand l'Analyseur n'affiche
    # pas ses curseurs (Streamlit efface l'état d'un widget non rendu).
    st.session_state[_k] = st.session_state.get(_k, _v)


def session_criteria() -> LepineCriteria:
    return dataclasses.replace(
        _FIN_DEFAULT,
        down_payment_ratio=st.session_state["fin_down_pct"] / 100,
        mortgage_rate=st.session_state["fin_rate"] / 100,
        amortization_years=int(st.session_state["fin_am_years"]),
    )


def load_listings() -> pd.DataFrame:
    return _load_listings(session_criteria())


@st.cache_data(ttl=60)
def _load_listings(crit: LepineCriteria) -> pd.DataFrame:
    conn = get_conn(str(DB_PATH))
    rows = conn.execute(
        "SELECT source, payload, is_active, last_seen_at FROM listings"
    ).fetchall()
    records = []
    loc = LocationFilter()
    # Revenu au loyer du marché (même calcul que l'Analyseur : cohorte ville ×
    # chambres, élargie aux voisines). Mémoïsé par (ville, mix) : ~2 300 combos.
    centroids = city_centroids(conn)
    market_memo: dict = {}
    for source, payload, is_active, last_seen_at in rows:
        try:
            L = Listing.model_validate_json(payload)
        except Exception:
            continue
        m = compute_metrics(L, crit)
        v = screen(L, crit)
        # ── Valorisation : MÊMES hypothèses que le screen (une seule vacance,
        # celle de la SCHL pour la ville; ratio de dépenses par nb logts + âge;
        # plancher taxes). « Cap impl. » == le cap qui décide pass/fail.
        vac = vacancy_for(L.city, crit)
        std_taxes = (L.municipal_tax or 0) + (L.school_tax or 0) or None
        std_noi = m.estimated_noi
        implied_cap = m.cap_rate
        # Cap « fondé » : opex souscripteur à partir des dépenses déclarées +
        # taxes réelles (None si l'annonce n'en déclare pas). Benchmark seulement.
        grounded_noi = valuation.grounded_noi(
            L.annual_gross_revenue, L.units, std_taxes, L.declared_expenses, vac
        )
        grounded_cap = valuation.grounded_cap_rate(
            L.asking_price, L.annual_gross_revenue, L.units, std_taxes,
            L.declared_expenses, vac,
        )
        # NOI « vendeur » (revenus − taxes − dépenses déclarées) : sert au pont
        # vendeur → souscripteur et au coussin typique de la cohorte.
        bridge = valuation.noi_bridge(
            L.annual_gross_revenue, L.units, std_taxes, L.declared_expenses, vac
        )
        market_rev, market_note = None, None
        if L.units:
            mix = tuple(default_unit_mix(L.units, L.unit_sizes, L.per_unit_sizes))
            key = (normalize_city(L.city), mix)
            if key not in market_memo:
                market_memo[key] = estimate_market_revenue(
                    conn, L.city, list(mix), centroids=centroids
                )
            market_rev, _, cohort_label = market_memo[key]
            if market_rev:
                mix_known = any(
                    sz and len(sz) == L.units for sz in (L.unit_sizes, L.per_unit_sizes)
                )
                market_note = f"{cohort_label} · mix {'annoncé' if mix_known else 'supposé (2 ch)'}"
        rev_per_door = (
            L.annual_gross_revenue / L.units
            if (L.annual_gross_revenue and L.units) else None
        )
        # Usage mixte (commercial + résidentiel) → ses métriques par porte sont
        # faussées par le loyer commercial, donc exclu des cohortes résidentielles.
        # Priorité au drapeau LLM (lu dans la description); sinon l'heuristique
        # revenus/porte sert de garde-fou (annonces non extraites + outliers).
        is_mixed_use = (
            "commercial_mixed_use" in (L.deal_flags or [])
            or (rev_per_door is not None and rev_per_door > _MAX_RESID_REV_PER_DOOR)
        )
        records.append({
            "source": source,
            "source_id": L.source_id,
            "url": str(L.url),
            "title": L.title,
            "city": L.city,
            # Région administrative normalisée : les sources écrivent « montreal »,
            # « Montréal (Île) », « monteregie-rive-sud-montreal »… — sans ça une
            # même région se fragmente en plusieurs cohortes.
            "region": regions_mod.normalize_region(L.region, L.city) or L.region,
            "units": L.units,
            "year_built": L.year_built,
            "asking_price": L.asking_price,
            "municipal_evaluation": L.municipal_evaluation,
            "annual_gross_revenue": L.annual_gross_revenue,
            "mrb": m.mrb,
            # Usage mixte : `units` ne compte que le résidentiel (Centris
            # « Résidentiel (1) » + un commerce) — le loyer de marché ignore le
            # local commercial, donc pas de revenu/MRB marché comparable.
            "market_revenue": None if is_mixed_use else market_rev,
            "market_note": (
                "🏬 usage mixte — loyer commercial non estimé"
                if is_mixed_use and market_rev else market_note
            ),
            "mrb_market": (
                round(L.asking_price / market_rev, 2)
                if (market_rev and L.asking_price and not is_mixed_use) else None
            ),
            "price_per_door": m.price_per_door,
            "price_to_eval": m.price_to_eval,
            "cf_per_door_month": m.estimated_cashflow_per_door_month,
            "score": v.score,
            "status": v.status,
            "fetched_at": L.fetched_at,
            "lat": L.lat,
            "lon": L.lon,
            "distance_km": (
                round(haversine_km(loc.home_lat, loc.home_lon, L.lat, L.lon), 1)
                if (L.lat is not None and L.lon is not None) else None
            ),
            "per_unit_rents": L.per_unit_rents,
            "unit_sizes": L.unit_sizes,
            "per_unit_sizes": L.per_unit_sizes,
            "evaluation_year": L.evaluation_year,
            "renovations_done": L.renovations_done,
            "renovations_needed": L.renovations_needed,
            "rent_reset_potential": L.rent_reset_potential,
            "revenue_basis": L.revenue_basis,
            "deal_flags": L.deal_flags,
            "seller_motivation": L.seller_motivation,
            # Loyers LLM utilisés comme revenu seulement s'ils couvrent TOUS les
            # logements : un loyer cité sur 4 (« le 4 1/2 se loue 1 100 $ »)
            # donnait 13 200 $/an au lieu des 45 360 $ annoncés.
            "extracted_revenue": (
                sum(L.per_unit_rents) * 12
                if L.per_unit_rents and len(L.per_unit_rents) == L.units else None
            ),
            "extraction_confidence": L.extraction_confidence,
            "municipal_tax": L.municipal_tax,
            "school_tax": L.school_tax,
            "taxes_total": (L.municipal_tax or 0) + (L.school_tax or 0) or None,
            "declared_expenses": L.declared_expenses,
            "eval_land": L.eval_land,
            "eval_building": L.eval_building,
            "land_share": (L.eval_land / L.municipal_evaluation)
                if (L.eval_land and L.municipal_evaluation) else None,
            "date_posted": L.date_posted,
            "is_active": bool(is_active) if is_active is not None else True,
            "last_seen_at": last_seen_at,
            "std_noi": std_noi,
            "vacancy": vac,
            "implied_cap": implied_cap,
            "grounded_noi": grounded_noi,
            "grounded_cap": grounded_cap,
            "noi_haircut": bridge.haircut if bridge else None,
            "unit_bucket": valuation.unit_bucket(L.units),
            "rev_per_door": rev_per_door,
            "is_mixed_use": is_mixed_use,
        })
    # Jumeaux cross-postés pd → Centris (même immeuble, même source_id) : un
    # seul représentant, sinon l'immeuble compte double dans les totaux et les
    # médianes de cohorte. Préférence : active, puis Centris.
    records, twin_of = twins.collapse(
        records, lambda r: (r["source"], r["source_id"], r["city"], r["is_active"])
    )
    for r in records:
        r["twin_source"] = twin_of.get((r["source"], r["source_id"]))
    df = pd.DataFrame(records)
    if df.empty:
        return df
    df = _attach_fundamental_value(df)
    df = _attach_history(df)
    return df


# Une baisse < 0,5 % est du bruit d'arrondi (ex. 399 900 → 399 000), pas une
# vraie baisse de prix.
CUT_THRESHOLD = -0.005
HISTORY_MIN_N = 8


def _attach_history(df: pd.DataFrame) -> pd.DataFrame:
    """Historique des prix demandés (`history`) + benchmarks de négociation de
    la cohorte région × taille :

    - days_listed / days_truncated : jours en ligne (≥ si vue dès le 1er crawl)
    - change_pct : prix actuel (dernier connu si retirée) / 1er prix vu − 1
    - price_reliable : dernier prix suivi en live (cf. history.py)
    - coh_cut_share / coh_median_cut / coh_median_days : sur les annonces
      fiables de la cohorte (actives + retirées), hors usage mixte
    - target_price / nego_room : 1er prix × (1 + baisse médiane de la cohorte),
      et l'écart restant vs le prix actuel (≤ 0) — actives seulement
    """
    stats = pd.DataFrame(history.listing_price_stats(get_conn(str(DB_PATH))))
    if stats.empty:
        return df
    df = df.merge(stats, on=["source", "source_id"], how="left")
    now = pd.Timestamp.now(tz="UTC")
    first = pd.to_datetime(df["first_seen"], utc=True, errors="coerce", format="ISO8601")
    posted = pd.to_datetime(df["date_posted"], utc=True, errors="coerce", format="ISO8601")
    start = posted.where(posted.notna() & (posted < first), first)
    last = pd.to_datetime(df["last_seen_at"], utc=True, errors="coerce", format="ISO8601")
    end = last.where(~df["is_active"].astype(bool), now)
    df["days_listed"] = (end - start).dt.days
    df["days_truncated"] = posted.isna() & (
        first <= pd.Timestamp(history.FIRST_CRAWL_DATE, tz="UTC") + pd.Timedelta(days=1)
    )
    current = df["asking_price"].where(df["is_active"].astype(bool), df["last_price"])
    df["change_pct"] = current / df["first_price"] - 1
    df["price_reliable"] = [
        history.price_reliable(src, bool(act), ls)
        for src, act, ls in zip(df["source"], df["is_active"], df["last_seen_at"])
    ]

    pool = df[df["price_reliable"] & df["change_pct"].notna()
              & ~df["is_mixed_use"].fillna(False)]

    def _bench(sub: pd.DataFrame) -> dict:
        cuts = sub.loc[sub["change_pct"] < CUT_THRESHOLD, "change_pct"]
        return {
            "n": len(sub),
            "cut_share": len(cuts) / len(sub) if len(sub) else None,
            "median_cut": cuts.median() if len(cuts) >= 3 else None,
            "n_cuts": len(cuts),
            "median_days": sub.loc[sub["is_active"].astype(bool), "days_listed"].median(),
        }

    by_cohort = {k: _bench(g) for k, g in pool.groupby(["region", "unit_bucket"])}
    by_region = {k: _bench(g) for k, g in pool.groupby("region")}
    province = _bench(pool)

    def _for(region, bucket) -> tuple[dict, str]:
        b = by_cohort.get((region, bucket))
        if b and b["n_cuts"] >= HISTORY_MIN_N:
            return b, "cohorte"
        b = by_region.get(region)
        if b and b["n_cuts"] >= HISTORY_MIN_N:
            return b, "région"
        return province, "province"

    rows = [_for(r, u) for r, u in zip(df["region"], df["unit_bucket"])]
    df["coh_level"] = [lvl for _, lvl in rows]
    df["coh_cut_share"] = [b["cut_share"] for b, _ in rows]
    df["coh_median_cut"] = [b["median_cut"] for b, _ in rows]
    df["coh_n_cuts"] = [b["n_cuts"] for b, _ in rows]
    df["coh_median_days"] = [b["median_days"] for b, _ in rows]
    df["target_price"] = df["first_price"] * (1 + df["coh_median_cut"])
    room = (df["target_price"] / df["asking_price"] - 1).clip(upper=0)
    df["nego_room"] = room.where(df["is_active"].astype(bool))
    return df


def _attach_fundamental_value(df: pd.DataFrame) -> pd.DataFrame:
    """Ajoute cohort_cap (médiane du cap implicite par région×tranche),
    fundamental_value (NOI std / cohort_cap) et val_vs_price (%).

    Le benchmark n'utilise que des annonces « propres » : cap implicite dans
    les bornes de plausibilité et revenus/porte résidentiels (pas de mixte).
    Médiane robuste; retombe sur la région, puis la province, si la cohorte
    région×tranche est mince (< 8 obs).
    """
    clean = df[
        df["implied_cap"].notna()
        & ~df["is_mixed_use"].fillna(False)
    ]

    def _median_caps(sub: pd.DataFrame) -> float | None:
        stats = valuation.cap_stats(sub["implied_cap"].tolist())
        return stats.median if stats else None

    prov_cap = _median_caps(clean)
    region_cap = {
        reg: _median_caps(sub) for reg, sub in clean.groupby("region", dropna=True)
    }
    MIN_COHORT = 8
    cohort_cap: dict[tuple, float] = {}
    cohort_n: dict[tuple, int] = {}
    for key, sub in clean.groupby(["region", "unit_bucket"], dropna=True):
        cohort_n[key] = len(sub)
        if len(sub) >= MIN_COHORT:
            cohort_cap[key] = _median_caps(sub)

    def _cap_for(row) -> tuple[float | None, str | None, str | None]:
        reg, bucket = row.get("region"), row.get("unit_bucket")
        key = (reg, bucket)
        if key in cohort_cap and cohort_cap[key]:
            return cohort_cap[key], f"{reg} · {bucket} lgt (n={cohort_n[key]})", "cohorte"
        if reg in region_cap and region_cap[reg]:
            return region_cap[reg], f"{reg} (toutes tailles)", "région"
        if prov_cap:
            return prov_cap, "Québec (toutes)", "province"
        return None, None, None

    caps, labels, tiers, fvals, vvp = [], [], [], [], []
    for _, row in df.iterrows():
        cap, label, tier = _cap_for(row)
        caps.append(cap)
        labels.append(label)
        tiers.append(tier)
        fv = (
            valuation.direct_cap_value(row["std_noi"], cap)
            if (cap and pd.notna(row["std_noi"])) else None
        )
        fvals.append(fv)
        price = row.get("asking_price")
        vvp.append(
            (fv / price - 1) if (fv and price and price > 0) else None
        )
    df["cohort_cap"] = caps
    df["cohort_cap_label"] = labels
    df["cohort_cap_tier"] = tiers
    df["fundamental_value"] = fvals
    df["val_vs_price"] = vvp
    return df


def cohort_subset(df: pd.DataFrame, region, bucket, min_n: int = 8,
                  cap_col: str = "implied_cap"):
    """Sous-ensemble « propre » de la cohorte région×tranche pour les stats de
    valorisation (même filtre que le benchmark : cap calculable + non-mixte).
    Retombe sur région puis province si < min_n obs. `cap_col` choisit le cap
    requis (« implied_cap » standardisé ou « grounded_cap » fondé).
    """
    base = df[
        df[cap_col].notna()
        & ~df["is_mixed_use"].fillna(False)
    ]
    if region and bucket:
        sub = base[(base["region"] == region) & (base["unit_bucket"] == bucket)]
        if len(sub) >= min_n:
            return sub, "cohorte"
    if region:
        sub = base[base["region"] == region]
        if len(sub) >= min_n:
            return sub, "région"
    return base, "province"


def cohort_median(sub: pd.DataFrame, col: str, lo=None, hi=None):
    """Médiane robuste d'une colonne de cohorte, bornée à [lo, hi] pour écarter
    les valeurs aberrantes. None si vide."""
    s = sub[col].dropna()
    if lo is not None:
        s = s[s >= lo]
    if hi is not None:
        s = s[s <= hi]
    if s.empty:
        return None
    return float(s.median())


@st.cache_data(ttl=60)
def load_recent_drops(days: int = 30) -> pd.DataFrame:
    """Baisses de prix sur les N derniers jours, cle = (source, source_id)."""
    from qc_screener.storage import recent_price_drops
    conn = get_conn(str(DB_PATH))
    rows = recent_price_drops(conn, since_days=days, min_drop_pct=0.0, active_only=False)
    if not rows:
        return pd.DataFrame(columns=[
            "source", "source_id", "previous_price", "current_price",
            "drop_pct", "drop_abs", "current_seen",
        ])
    return pd.DataFrame(rows)[[
        "source", "source_id", "previous_price", "current_price",
        "drop_pct", "drop_abs", "current_seen",
    ]]


@st.cache_data(ttl=60)
def load_price_history(source: str, source_id: str) -> pd.DataFrame:
    from qc_screener.storage import price_history
    conn = get_conn(str(DB_PATH))
    rows = price_history(conn, source, source_id)
    if not rows:
        return pd.DataFrame(columns=["seen_at", "asking_price"])
    df = pd.DataFrame(rows, columns=["seen_at", "asking_price"])
    df["seen_at"] = pd.to_datetime(df["seen_at"])
    return df


@st.cache_data(ttl=60)
def load_rent_comps() -> pd.DataFrame:
    conn = get_conn(str(DB_PATH))
    rows = conn.execute(
        "SELECT source, source_id, city, bedrooms, monthly_rent FROM rent_comps "
        "WHERE monthly_rent IS NOT NULL"
    ).fetchall()
    return pd.DataFrame(rows, columns=["source", "source_id", "city", "bedrooms", "monthly_rent"])


def percentile(series, p):
    return float(series.quantile(p))


def fmt_money(v) -> str:
    if v is None or pd.isna(v):
        return "—"
    return f"{v:,.0f} $"


def fmt_pct(v) -> str:
    if v is None or pd.isna(v):
        return "—"
    return f"{v:.2%}"


# Deux définitions du revenu → deux MRB. « Annoncé » = revenus déclarés par le
# vendeur (base du screen Lépine); « marché » = loyers de cohorte (Analyseur).
MRB_DEFS = {"MRB (revenus annoncés)": "mrb", "MRB (loyers du marché)": "mrb_market"}
MRB_COLUMNS = {
    "mrb": st.column_config.NumberColumn(
        "MRB annoncé", format="%.1f",
        help="Prix / revenus bruts déclarés par le vendeur. Base du screen Lépine.",
    ),
    "market_revenue": st.column_config.NumberColumn(
        "Revenus marché", format="%.0f $",
        help="Loyers médians de cohorte (ville × chambres, élargie aux villes "
             "voisines si mince) × 12 — même calcul que l'Analyseur. Le mix vient "
             "des tailles annoncées, sinon supposé 2 ch par logement.",
    ),
    "mrb_market": st.column_config.NumberColumn(
        "MRB marché", format="%.1f",
        help="Prix / revenus au loyer du marché. Sous le MRB annoncé = loyers en "
             "place sous le marché (potentiel de rattrapage); au-dessus = loyers "
             "en place au-dessus du marché, ou mix supposé trop petit.",
    ),
    "market_note": st.column_config.TextColumn(
        "Cohorte marché",
        help="Villes des comparables utilisés, et si le mix de chambres vient de "
             "l'annonce ou est supposé (2 ch par logement).",
    ),
}


# ─────────────────────────────  Sidebar  ─────────────────────────────


with st.sidebar:
    st.title("🏠 Lépine Screener")
    st.caption("Outils d'analyse multi-logement Québec")
    st.metric("Dernière mise à jour", db_mtime())

    if not db_present():
        st.warning("Aucune donnée. Lancer:\n```\nqc-screener crawl --source all --max-pages 15\nqc-screener rents fetch --max-pages 15\nqc-screener rents fetch --source logisquebec --max-listings 250\n```")
    else:
        ldf = load_listings()
        rdf = load_rent_comps()
        n_active = int(ldf["is_active"].sum()) if "is_active" in ldf.columns else len(ldf)
        st.metric("Annonces actives au Québec (avant le filtre géographique)", f"{n_active:,}",
                  help=f"{len(ldf):,} au total (incl. {len(ldf) - n_active:,} retirées "
                       "du marché, conservées pour l'historique de prix).")
        st.metric("Comparables de loyer pour supporter l'analyse", f"{len(rdf):,}")
        st.caption(
            f"💰 Financement du cashflow : MdF {st.session_state['fin_down_pct']:.1f} % · "
            f"{st.session_state['fin_rate']:.2f} % · {int(st.session_state['fin_am_years'])} ans "
            "— ajustable dans l'onglet Analyseur, s'applique à tous les onglets."
        )

    st.divider()
    st.subheader("📍 Filtre géographique")
    loc_default = LocationFilter()
    max_km = st.slider(
        "Distance max de la maison (km, vol d'oiseau)",
        min_value=10, max_value=800,
        value=int(loc_default.max_km), step=10,
        help=f"Centre: {loc_default.home_lat:.3f}, {loc_default.home_lon:.3f} "
             f"(éditer dans qc_screener/config.py). "
             f"≈ 2h de route ≈ 150 km en ligne droite.",
    )
    include_no_coords = st.checkbox(
        "Inclure annonces sans coordonnées", value=False,
        help="Listings dont la latitude/longitude n'a pu être extraite.",
    )
    include_inactive = st.checkbox(
        "Inclure annonces retirées du marché", value=False,
        help="Annonces soft-deletées par `qc-screener prune` (plus vues au dernier crawl --full).",
    )

    st.divider()
    st.markdown(
        "**Mise à jour:** relancer `qc-screener crawl ...` puis recharger cette page. "
        "L'app lit la même base SQLite que le CLI."
    )

if not db_present():
    st.title("Aucune donnée disponible")
    st.write("Voir la barre latérale pour les commandes d'initialisation.")
    st.stop()


def filter_by_distance(df: pd.DataFrame) -> pd.DataFrame:
    """Applique les filtres globaux de la barre latérale (distance + is_active)."""
    if include_no_coords:
        mask = df["distance_km"].isna() | (df["distance_km"] <= max_km)
    else:
        mask = df["distance_km"].notna() & (df["distance_km"] <= max_km)
    if not include_inactive and "is_active" in df.columns:
        mask &= df["is_active"]
    return df[mask].copy()


def _days_label(days, truncated) -> str:
    if days is None or pd.isna(days):
        return "—"
    return f"{'≥ ' if truncated else ''}{int(days)} j"


def _history_panel(row) -> None:
    """Analyseur : jours en ligne, baisses déjà faites et marge de négociation
    typique de la cohorte (prix demandés — pas des prix de vente)."""
    if pd.isna(row.get("first_price")):
        return
    med_cut = row.get("coh_median_cut")
    lvl = {"cohorte": f"{row.get('region')} · {row.get('unit_bucket')} lgt",
           "région": f"{row.get('region')} (toutes tailles)",
           "province": "Québec (toutes)"}.get(row.get("coh_level"), "—")
    with st.expander("💬 Historique & négociation", expanded=True):
        h1, h2, h3, h4 = st.columns(4)
        coh_days = row.get("coh_median_days")
        h1.metric(
            "En ligne depuis", _days_label(row.get("days_listed"), row.get("days_truncated")),
            help="Depuis la 1re fois vue (≥ : déjà en ligne à notre 1er crawl, 2026-06-21)"
                 + (f". Médiane des actives de la cohorte : {int(coh_days)} j."
                    if pd.notna(coh_days) else "."),
        )
        chg = row.get("change_pct")
        n_cuts = int(row.get("n_cuts") or 0)
        h2.metric(
            "Depuis le 1er prix vu", fmt_pct(chg) if pd.notna(chg) else "—",
            help=f"1er prix vu {fmt_money(row.get('first_price'))} → actuel "
                 f"{fmt_money(row.get('asking_price'))} · {n_cuts} baisse(s) enregistrée(s).",
        )
        share = row.get("coh_cut_share")
        h3.metric(
            "Baisse typique (cohorte)", fmt_pct(med_cut) if pd.notna(med_cut) else "—",
            help=f"Médiane des baisses (1er prix → actuel ou dernier) parmi les annonces "
                 f"de « {lvl} » qui ont baissé (n={int(row.get('coh_n_cuts') or 0)}); "
                 + (f"{share:.0%} des annonces suivies ont baissé. " if pd.notna(share) else "")
                 + "Prix suivis en live depuis le 2026-10-13 (ProprioDirect : toujours).",
        )
        tgt, room = row.get("target_price"), row.get("nego_room")
        h4.metric(
            "Prix cible (négo)", fmt_money(tgt) if pd.notna(tgt) else "—",
            delta=(f"{room:+.1%} vs demandé" if pd.notna(room) and room < 0
                   else ("déjà sous la baisse typique" if pd.notna(room) else None)),
            delta_color="off",
            help="1er prix vu × (1 + baisse typique de la cohorte). Point de départ "
                 "de négociation, pas une valeur : les prix de vente réels ne sont pas "
                 "dans nos données.",
        )
        st.caption(
            f"Cohorte : {lvl}. Prix **demandés** seulement — une annonce retirée n'est "
            "pas forcément vendue (expirée, retirée, relistée). Échantillon encore mince : "
            "les baisses ne sont suivies fiablement que depuis le 2026-10-13."
        )


# ─────────────────────────────  Tabs  ─────────────────────────────


tab_apercu, tab_annonces, tab_carte, tab_aubaines, tab_historique, tab_analyse, tab_loyers, tab_macro, tab_methode = st.tabs([
    "🏠 Aperçu",
    "🔍 Annonces",
    "🗺️ Carte",
    "💎 Aubaines",
    "📉 Historique",
    "📊 Analyseur de deal",
    "🏘️ Loyers",
    "📡 Signal régional",
    "📖 Méthode",
])


# ─────────────────────────────  Aperçu  ─────────────────────────────


with tab_apercu:
    st.header("Vue d'ensemble du catalogue")
    df_all = load_listings()
    df = filter_by_distance(df_all)
    # Dénominateur = même statut que le filtre (actives, ou toutes si on inclut
    # les retirées) — sinon on compare des actives en rayon à un total incl. retirées.
    pool = df_all if include_inactive else df_all[df_all["is_active"]]
    kind = "annonces (actives + retirées)" if include_inactive else "actives"
    st.caption(
        f"📍 {len(df):,} {kind} dans un rayon de {max_km} km "
        f"(sur {len(pool):,} au Québec · {len(pool) - len(df):,} hors rayon"
        f"{'' if include_no_coords else ' ou sans coordonnées'})."
    )

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Annonces", f"{len(df):,}")
    c2.metric("Avec évaluation municipale", int(df["price_to_eval"].notna().sum()))
    c3.metric("Avec revenus divulgués", int(df["mrb"].notna().sum()))
    c4.metric("✅ Passent Lépine", int((df["status"] == "pass").sum()))
    c5.metric("⚠️ Partiels (revenu inconnu)", int((df["status"] == "pass_partial").sum()))

    st.divider()

    cA, cB = st.columns(2)
    with cA:
        st.subheader("Top 5 par prix/évaluation")
        top_eval = df.dropna(subset=["price_to_eval"]).nsmallest(5, "price_to_eval")
        st.dataframe(
            top_eval[["source_id", "city", "units", "asking_price", "price_to_eval", "mrb"]],
            hide_index=True,
            use_container_width=True,
        )
    with cB:
        st.subheader("Top 5 par MRB (cashflow)")
        top_mrb = df.dropna(subset=["mrb"]).nsmallest(5, "mrb")
        st.dataframe(
            top_mrb[["source_id", "city", "units", "asking_price", "mrb", "cf_per_door_month"]],
            hide_index=True,
            use_container_width=True,
        )

    st.divider()
    st.subheader("Répartition par source")
    src_counts = df.groupby("source").size().reset_index(name="annonces")
    if not src_counts.empty:
        fig = px.bar(src_counts, x="source", y="annonces", text="annonces")
        fig.update_traces(textposition="outside")
        st.plotly_chart(fig, use_container_width=True)


# ─────────────────────────────  Annonces  ─────────────────────────────


with tab_annonces:
    st.header("Toutes les annonces multilogement")
    df = filter_by_distance(load_listings())

    f1, f2, f3, f4 = st.columns(4)
    sources = sorted(df["source"].dropna().unique().tolist())
    f_src = f1.multiselect("Source", sources, default=sources)
    units_range = (int(df["units"].min() or 0), int(df["units"].max() or 0))
    f_units = f2.slider("Nombre de logements", *units_range, units_range)
    price_max = float(df["asking_price"].max() or 0)
    f_price = f3.slider("Prix max ($)", 0.0, price_max, price_max, step=50000.0)
    only_eval = f4.checkbox("Seulement avec évaluation municipale", value=False)
    only_cheap = f4.checkbox(
        "Sous le marché de cohorte", value=False,
        help="Ne garder que les annonces dont le prix demandé est sous la valeur "
             "au cap médian de leur cohorte (écart vs marché > 0).",
    )

    mask = (
        df["source"].isin(f_src)
        & df["units"].between(*f_units)
        & (df["asking_price"].fillna(0) <= f_price)
    )
    if only_eval:
        mask &= df["price_to_eval"].notna()
    if only_cheap:
        mask &= df["val_vs_price"] > 0
    view = df[mask].copy().sort_values("price_to_eval")

    st.caption(f"{len(view)} annonces correspondent aux filtres")
    # Merge recent price drops (30j) — pas de match pour les annonces sans changement.
    drops = load_recent_drops(days=30)
    if not drops.empty:
        view = view.merge(
            drops[["source", "source_id", "drop_pct", "drop_abs"]],
            on=["source", "source_id"], how="left",
        )
    else:
        view["drop_pct"] = None
        view["drop_abs"] = None
    STATUS_BADGE = {"pass": "✅ Pass", "pass_partial": "⚠️ Partiel", "fail": "❌"}
    view = view.assign(status_badge=view["status"].map(STATUS_BADGE).fillna("—"))

    # 🚩 Situation — drapeaux LLM (terrain/projet/sinistre/mixte). Rend visible
    # pourquoi une annonce au "cap" alléchant est en réalité exclue.
    _FLAG_EMOJI = {
        "fire_damage": "🔥", "teardown": "🏚️", "land_value_only": "🌳",
        "project_to_complete": "🚧", "under_construction": "🚧",
        "new_construction": "🆕", "major_renovation_required": "🔧",
        "not_habitable": "⛔", "commercial_mixed_use": "🏬",
    }
    def _situation(row):
        flags = row.get("deal_flags") or []
        s = " ".join(f"{_FLAG_EMOJI.get(f,'🚩')}{f}" for f in flags)
        rb = row.get("revenue_basis")
        if rb in ("none", "potential"):
            s = f"⚠️revenu:{rb} " + s
        return s.strip()
    view = view.assign(situation=view.apply(_situation, axis=1))
    cols = [
        "source", "source_id", "city", "distance_km", "units", "year_built",
        "asking_price", "drop_pct", "days_listed", "change_pct", "nego_room",
        "municipal_evaluation", "price_to_eval",
        "annual_gross_revenue", "mrb", "market_revenue", "mrb_market", "market_note",
        "implied_cap", "grounded_cap", "val_vs_price",
        "cf_per_door_month",
        "taxes_total", "land_share", "date_posted", "status_badge", "situation", "url",
    ]
    st.dataframe(
        view[cols],
        column_config={
            "url": st.column_config.LinkColumn("URL"),
            "distance_km": st.column_config.NumberColumn("Distance (km)", format="%.0f"),
            "asking_price": st.column_config.NumberColumn("Prix", format="%.0f $"),
            "drop_pct": st.column_config.NumberColumn(
                "Δ prix 30j",
                format="↓ %.1f%%",
                help="Baisse en % vs le prix observe precedemment (30 derniers jours). Vide = pas de baisse.",
            ),
            "days_listed": st.column_config.NumberColumn(
                "Jours en ligne", format="%d",
                help="Depuis la 1re fois vue. Un minimum pour les annonces déjà en "
                     "ligne à notre 1er crawl (2026-06-21)."),
            "change_pct": st.column_config.NumberColumn(
                "Δ depuis 1er prix", format="percent",
                help="Prix actuel / 1er prix vu − 1. Baisses suivies fiablement "
                     "depuis le 2026-10-13."),
            "nego_room": st.column_config.NumberColumn(
                "Marge négo", format="percent",
                help="Écart entre le prix actuel et le prix cible : 1er prix × (1 + "
                     "baisse médiane des annonces de la cohorte région × taille qui "
                     "ont baissé). 0 % = déjà au niveau de la baisse typique. Prix "
                     "demandés, pas de vente."),
            "municipal_evaluation": st.column_config.NumberColumn("Éval", format="%.0f $"),
            "annual_gross_revenue": st.column_config.NumberColumn("Revenus an.", format="%.0f $"),
            "price_to_eval": st.column_config.NumberColumn("Prix/éval", format="%.2f"),
            **MRB_COLUMNS,
            "implied_cap": st.column_config.NumberColumn(
                "Cap impl.", format="percent",
                help="Cap au prix demandé = NOI / prix, le même qui décide le "
                     "statut Lépine (vacance SCHL de la ville, dépenses par taille "
                     "et âge, plancher taxes). Plus haut = moins cher pour ses revenus.",
            ),
            "grounded_cap": st.column_config.NumberColumn(
                "Cap fondé", format="percent",
                help="Cap au prix demandé sur un opex souscripteur : taxes réelles + "
                     "dépenses déclarées + gestion/entretien/réserve modélisés. "
                     "Vide = l'annonce ne déclare pas de dépenses ventilées + taxes.",
            ),
            "val_vs_price": st.column_config.NumberColumn(
                "Écart vs marché", format="percent",
                help="Valeur au cap médian de la cohorte (région × taille) ÷ prix "
                     "demandé − 1. Positif = sous le marché de cohorte. Signal "
                     "RELATIF, pas une valeur transactionnelle.",
            ),
            "cf_per_door_month": st.column_config.NumberColumn("CF/porte/mois", format="%.0f $"),
            "taxes_total": st.column_config.NumberColumn("Taxes/an", format="%.0f $"),
            "land_share": st.column_config.NumberColumn("% Terrain", format="percent"),
            "date_posted": st.column_config.DatetimeColumn("Affichée"),
            "status_badge": st.column_config.TextColumn(
                "Lépine",
                help="✅ Pass = MRB + prix/éval OK · ⚠️ Partiel = prix/éval OK mais revenu non divulgué (MRB incalculable) · ❌ Fail",
            ),
            "situation": st.column_config.TextColumn(
                "🚩 Situation",
                help="Drapeaux LLM lus dans la description: terrain/à démolir, "
                     "projet à compléter, sinistre, usage mixte, etc. "
                     "« revenu:none/potential » = le revenu affiché n'est pas réel "
                     "→ l'annonce est exclue des passers.",
            ),
        },
        hide_index=True,
        use_container_width=True,
        height=600,
    )


# ─────────────────────────────  Carte  ─────────────────────────────


with tab_carte:
    st.header("Carte des annonces multi-logement")
    df = filter_by_distance(load_listings())
    geo = df.dropna(subset=["lat", "lon"]).copy()
    st.caption(f"{len(geo)} / {len(df)} annonces géolocalisées")

    colA, colB, colC = st.columns(3)
    color_by = colA.selectbox(
        "Coloration",
        ["Prix/éval", *MRB_DEFS, "Cashflow/porte", "Source", "Passe Lépine"],
    )
    only_with_eval = colB.checkbox("Seulement avec évaluation", value=False)
    min_units = colC.slider("Min logements", 2, 8, 2)

    plot = geo[geo["units"].fillna(0) >= min_units].copy()
    if only_with_eval:
        plot = plot.dropna(subset=["price_to_eval"])

    # Limite haut pour rendre la coloration lisible (clip outliers).
    color_kwargs: dict = {}
    if color_by == "Prix/éval":
        plot = plot.dropna(subset=["price_to_eval"])
        plot["color"] = plot["price_to_eval"].clip(upper=2.5)
        color_kwargs = dict(color="color", color_continuous_scale="RdYlGn_r",
                            range_color=(0.7, 2.5))
    elif color_by in MRB_DEFS:
        plot = plot.dropna(subset=[MRB_DEFS[color_by]])
        plot["color"] = plot[MRB_DEFS[color_by]].clip(upper=30)
        color_kwargs = dict(color="color", color_continuous_scale="RdYlGn_r",
                            range_color=(5, 25))
    elif color_by == "Cashflow/porte":
        plot = plot.dropna(subset=["cf_per_door_month"])
        plot["color"] = plot["cf_per_door_month"].clip(lower=-1500, upper=500)
        color_kwargs = dict(color="color", color_continuous_scale="RdYlGn",
                            range_color=(-1000, 200))
    elif color_by == "Source":
        color_kwargs = dict(color="source")
    elif color_by == "Passe Lépine":
        plot["color"] = plot["status"].map({
            "pass": "✅ Pass",
            "pass_partial": "⚠️ Partiel",
            "fail": "❌ Fail",
        }).fillna("❌ Fail")
        color_kwargs = dict(color="color",
                            color_discrete_map={
                                "✅ Pass": "#2ecc71",
                                "⚠️ Partiel": "#f1c40f",
                                "❌ Fail": "#e74c3c",
                            })

    if plot.empty:
        st.info("Aucune annonce à afficher avec ces filtres.")
    else:
        # Bornes carte: centroïde + zoom auto.
        center = {"lat": float(plot["lat"].mean()), "lon": float(plot["lon"].mean())}
        size_col = plot["asking_price"].fillna(plot["asking_price"].median()).clip(
            lower=200_000, upper=1_500_000
        )
        plot["size_norm"] = size_col
        fig = px.scatter_mapbox(
            plot,
            lat="lat", lon="lon",
            size="size_norm",
            hover_data={
                "title": True,
                "asking_price": ":,.0f",
                "units": True,
                "mrb": ":.1f",
                "mrb_market": ":.1f",
                "price_to_eval": ":.2f",
                "cf_per_door_month": ":.0f",
                "url": True,
                "lat": False, "lon": False, "size_norm": False, "color": False,
            },
            zoom=6,
            center=center,
            height=650,
            **color_kwargs,
        )
        fig.update_layout(mapbox_style="open-street-map",
                          margin={"r": 0, "t": 0, "l": 0, "b": 0})
        st.plotly_chart(fig, use_container_width=True)
        st.caption(
            "Astuce: cliquer-glisser pour panner, molette pour zoomer. "
            "Survoler un point pour voir les détails."
        )


# ─────────────────────────────  Aubaines  ─────────────────────────────


with tab_aubaines:
    st.header("Aubaines — bottom-X% par prix/évaluation")
    df = filter_by_distance(load_listings())
    eligibles = df.dropna(subset=["price_to_eval"]).copy()
    st.caption(f"{len(eligibles)} annonces ont une évaluation municipale dans la base")

    pct = st.slider("Percentile du bas à montrer (%)", 1, 50, 10)
    min_units = st.slider("Min de logements", 2, 8, 2)
    eligibles = eligibles[eligibles["units"].fillna(0) >= min_units]
    n_show = max(3, round(len(eligibles) * pct / 100))
    view = eligibles.nsmallest(n_show, "price_to_eval")

    # On clippe les valeurs aberrantes (eval-placeholder côté vendeur, MRB
    # explose, etc.) pour que le nuage soit lisible — sans toucher au DataFrame
    # sous-jacent. Les vraies aubaines sont dans le coin bas-gauche.
    mrb_label = st.radio(
        "Définition du MRB (axe vertical)", list(MRB_DEFS), horizontal=True,
        key="aubaines_mrb_def",
    )
    mrb_col = MRB_DEFS[mrb_label]
    chart = eligibles.copy()
    chart = chart[(chart["price_to_eval"] > 0) & (chart["price_to_eval"] < 5)]
    # Sans revenu (annoncé ou cohorte) → pas de MRB, donc pas de point.
    n_no_mrb = int(chart[mrb_col].isna().sum())
    chart = chart[chart[mrb_col] < 40]

    x_lo, x_hi = 0.5, 2.5
    y_lo, y_hi = 0, 25
    n_shown = len(chart)
    n_clipped = len(eligibles) - n_shown - n_no_mrb

    fig = px.scatter(
        chart,
        x="price_to_eval",
        y=mrb_col,
        size="asking_price",
        color="source",
        hover_data={
            "source_id": True, "city": True, "units": True,
            "asking_price": ":,.0f", "mrb": ":.1f", "mrb_market": ":.1f",
            "market_note": True, "url": True,
        },
        title=f"Prix/éval vs {mrb_label} — {n_shown} annonces (taille = prix)",
        range_x=[x_lo, x_hi],
        range_y=[y_lo, y_hi],
    )
    # Zone "sweet spot Lépine": prix <= éval ET MRB <= 8.
    fig.add_shape(
        type="rect", x0=x_lo, y0=y_lo, x1=1.0, y1=8.0,
        fillcolor="rgba(46,204,113,0.10)", line_width=0, layer="below",
    )
    fig.add_vline(x=1.0, line_dash="dot", line_color="gray",
                  annotation_text="Prix = Éval", annotation_position="top")
    fig.add_hline(y=8.0, line_dash="dot", line_color="gray",
                  annotation_text="MRB 8 (cible Lépine)", annotation_position="right")
    fig.update_layout(xaxis_title="Prix / Évaluation municipale", yaxis_title=mrb_label)
    st.plotly_chart(fig, use_container_width=True)
    if n_clipped:
        st.caption(
            f"Note: {n_clipped} annonces hors plage (prix/éval > 5 ou MRB > 40) "
            "ont été clippées du nuage — souvent des valeurs placeholder côté vendeur."
        )
    if n_no_mrb:
        st.caption(
            f"{n_no_mrb} annonces sans « {mrb_label} » ne sont pas dans le nuage : "
            "revenus non déclarés, ou comparables de loyer insuffisants."
        )

    st.subheader(f"Top {n_show}")
    st.dataframe(
        view[["source_id", "city", "units", "asking_price", "municipal_evaluation",
              "price_to_eval", "mrb", "market_revenue", "mrb_market",
              "implied_cap", "grounded_cap", "val_vs_price",
              "cf_per_door_month", "url"]],
        column_config={
            "url": st.column_config.LinkColumn("URL"),
            "asking_price": st.column_config.NumberColumn("Prix", format="%.0f $"),
            "municipal_evaluation": st.column_config.NumberColumn("Éval", format="%.0f $"),
            "price_to_eval": st.column_config.NumberColumn("Prix/éval", format="%.2f"),
            **MRB_COLUMNS,
            "implied_cap": st.column_config.NumberColumn(
                "Cap impl.", format="percent",
                help="Cap au prix demandé = NOI / prix, le même qui décide le "
                     "statut Lépine.",
            ),
            "grounded_cap": st.column_config.NumberColumn(
                "Cap fondé", format="percent",
                help="Cap au prix demandé sur un opex souscripteur : taxes réelles + "
                     "dépenses déclarées + gestion/entretien/réserve modélisés. "
                     "Vide = l'annonce ne déclare pas de dépenses ventilées + taxes.",
            ),
            "val_vs_price": st.column_config.NumberColumn(
                "Écart vs marché", format="percent",
                help="Valeur au cap médian de cohorte ÷ prix − 1. Positif = sous "
                     "le marché de cohorte. Signal relatif.",
            ),
            "cf_per_door_month": st.column_config.NumberColumn("CF/porte/mois", format="%.0f $"),
        },
        hide_index=True,
        use_container_width=True,
    )


# ─────────────────────────────  Historique  ─────────────────────────────


with tab_historique:
    st.header("Historique des prix demandés — baisses, délais, retraits")
    st.caption(
        "Prix **demandés**, pas de vente. Une annonce retirée n'est pas forcément "
        "vendue (expirée, retirée, relistée ailleurs). Les baisses ne sont suivies "
        "fiablement que depuis le **2026-10-13** (ProprioDirect : depuis toujours) — "
        "les retraits plus anciens n'ont qu'un 1er prix fiable. Les jours « ≥ » "
        "signifient : déjà en ligne à notre 1er crawl (2026-06-21)."
    )
    hall = load_listings()
    if include_no_coords:
        geo_mask = hall["distance_km"].isna() | (hall["distance_km"] <= max_km)
    else:
        geo_mask = hall["distance_km"].notna() & (hall["distance_km"] <= max_km)
    hdf = hall[geo_mask & hall["first_price"].notna()
               & ~hall["is_mixed_use"].fillna(False)].copy()
    hdf["status_txt"] = hdf["is_active"].map({True: "active", False: "retirée"})
    reliable = hdf[hdf["price_reliable"] & hdf["change_pct"].notna()]

    c1, c2, c3, c4 = st.columns(4)
    act = reliable[reliable["is_active"]]
    gone = reliable[~reliable["is_active"]]
    c1.metric("Actives suivies", f"{len(act):,}")
    c2.metric("Ont baissé (actives)",
              f"{(act['change_pct'] < CUT_THRESHOLD).mean():.0%}" if len(act) else "—")
    cut_act = act.loc[act["change_pct"] < CUT_THRESHOLD, "change_pct"]
    c3.metric("Baisse médiane (si baisse)",
              fmt_pct(cut_act.median()) if len(cut_act) else "—")
    c4.metric("Retirées au prix fiable", f"{len(gone):,}",
              help=f"Sur {int((~hdf['is_active']).sum()):,} retirées dans le rayon.")

    st.subheader("Par cohorte (région × taille)")
    def _cohort_row(g: pd.DataFrame) -> pd.Series:
        a, r = g[g["is_active"]], g[~g["is_active"]]
        cuts = g.loc[g["change_pct"] < CUT_THRESHOLD, "change_pct"]
        return pd.Series({
            "actives": len(a),
            "pct_baisse": (a["change_pct"] < CUT_THRESHOLD).mean() if len(a) else None,
            "baisse_mediane": cuts.median() if len(cuts) >= 3 else None,
            "n_baisses": len(cuts),
            "jours_medians_actives": a["days_listed"].median() if len(a) else None,
            "retirees": len(r),
            "jours_medians_retirees": r["days_listed"].median() if len(r) else None,
            "variation_mediane_retirees": r["change_pct"].median() if len(r) else None,
        })
    by = (reliable.groupby(["region", "unit_bucket"]).apply(_cohort_row, include_groups=False)
          .reset_index().sort_values("actives", ascending=False))
    st.dataframe(
        by,
        column_config={
            "region": "Région", "unit_bucket": "Logements",
            "actives": st.column_config.NumberColumn("Actives", format="%d"),
            "pct_baisse": st.column_config.NumberColumn("% actives ayant baissé", format="percent"),
            "baisse_mediane": st.column_config.NumberColumn(
                "Baisse médiane", format="percent",
                help="Parmi les annonces (actives + retirées) qui ont baissé; vide si < 3."),
            "n_baisses": st.column_config.NumberColumn("n baisses", format="%d"),
            "jours_medians_actives": st.column_config.NumberColumn("Jours en ligne (actives)", format="%.0f"),
            "retirees": st.column_config.NumberColumn("Retirées fiables", format="%d"),
            "jours_medians_retirees": st.column_config.NumberColumn("Jours avant retrait", format="%.0f"),
            "variation_mediane_retirees": st.column_config.NumberColumn(
                "Variation au retrait", format="percent",
                help="1er prix vu → dernier prix avant retrait (médiane)."),
        },
        hide_index=True, use_container_width=True,
    )

    hist_cols = ["source_id", "city", "units", "status_txt", "first_price", "asking_price",
                 "last_price", "change_pct", "n_cuts", "days_listed", "days_truncated",
                 "last_seen_at", "mrb", "price_reliable", "url"]
    hist_cfg = {
        "url": st.column_config.LinkColumn("URL"),
        "status_txt": "Statut",
        "first_price": st.column_config.NumberColumn("1er prix vu", format="%.0f $"),
        "asking_price": st.column_config.NumberColumn("Prix actuel", format="%.0f $"),
        "last_price": st.column_config.NumberColumn("Dernier prix suivi", format="%.0f $"),
        "change_pct": st.column_config.NumberColumn("Variation", format="percent"),
        "n_cuts": st.column_config.NumberColumn("Baisses", format="%d"),
        "days_listed": st.column_config.NumberColumn("Jours en ligne", format="%d"),
        "days_truncated": st.column_config.CheckboxColumn(
            "≥", help="Déjà en ligne à notre 1er crawl : jours = minimum."),
        "last_seen_at": st.column_config.DatetimeColumn("Vue la dernière fois", format="YYYY-MM-DD"),
        "mrb": st.column_config.NumberColumn("MRB annoncé", format="%.1f"),
        "price_reliable": st.column_config.CheckboxColumn("Prix fiable"),
    }

    st.subheader("Actives qui ont le plus baissé — vendeurs motivés ?")
    movers = hdf[hdf["is_active"] & (hdf["change_pct"] < CUT_THRESHOLD)].sort_values("change_pct")
    st.dataframe(movers[hist_cols].head(100), column_config=hist_cfg,
                 hide_index=True, use_container_width=True)

    st.subheader("Annonces retirées")
    only_rel = st.checkbox("Seulement celles au dernier prix fiable", value=True,
                           key="hist_only_reliable")
    gone_view = hdf[~hdf["is_active"]]
    if only_rel:
        gone_view = gone_view[gone_view["price_reliable"]]
    st.caption(f"{len(gone_view):,} annonces retirées dans le rayon.")
    st.dataframe(gone_view.sort_values("last_seen_at", ascending=False)[hist_cols],
                 column_config=hist_cfg, hide_index=True, use_container_width=True)


# ─────────────────────────────  Analyseur  ─────────────────────────────


with tab_analyse:
    st.header("Analyseur de deal")
    df = filter_by_distance(load_listings())
    if df.empty:
        st.info("Aucune annonce.")
    else:
        df_idx = df.set_index("source_id")
        choices = [
            f"{sid} · {row['source']} · {row['city'] or '?'} · {row['units']}lgt · {fmt_money(row['asking_price'])}"
            for sid, row in df_idx.iterrows()
        ]
        idx = st.selectbox("Choisir une annonce", range(len(choices)),
                            format_func=lambda i: choices[i])
        sid = df_idx.index[idx]
        listing_row = df_idx.iloc[idx]
        twin_src = listing_row.get("twin_source")
        if isinstance(twin_src, str) and twin_src:
            st.caption(
                f"🔁 Aussi publiée sur **{twin_src}** sous le même numéro (même "
                f"immeuble) — affichée une seule fois, version **{listing_row['source']}**."
            )

        # Bandeau: annonce sans revenu réel (terrain/projet/sinistre) → exclue
        # du screen; ses cap/MRB ne veulent rien dire tels quels.
        _rb = listing_row.get("revenue_basis")
        _flags = listing_row.get("deal_flags") or []
        _DISQ = {"fire_damage", "teardown", "land_value_only",
                 "project_to_complete", "under_construction", "not_habitable"}
        if _rb in ("none", "potential") or (set(_flags) & _DISQ):
            st.error(
                f"🚩 **Pas un immeuble à revenus « clé en main ».** Drapeaux : "
                f"{', '.join(_flags) or _rb}. Le revenu affiché n'est pas réel "
                f"(base : {_rb}) — **cap/MRB/cashflow ci-dessous ne sont pas fiables** "
                "et cette annonce est exclue des passers Lépine. À traiter comme "
                "terrain/projet (sortie de valorisation différente)."
            )
        # Bandeau: usage mixte (commercial + résidentiel) — PAS exclu, mais ses
        # métriques par porte incluent le loyer commercial donc sont gonflées.
        # Affiché si le LLM le flag, OU si l'heuristique revenus/porte se déclenche
        # ET qu'on n'a PAS d'extraction LLM (sinon on ne contredit pas le LLM qui
        # a lu « résidentiel »). Le filtre de cohorte, lui, exclut toujours les
        # outliers par revenus/porte (hygiène du cap médian).
        elif "commercial_mixed_use" in _flags or (
            listing_row.get("is_mixed_use") and _rb is None
        ):
            why = ("drapeau LLM « commercial_mixed_use »"
                   if "commercial_mixed_use" in _flags
                   else f"revenus/porte élevés (~{listing_row.get('rev_per_door') or 0:,.0f}$/an, non vérifié)")
            st.warning(
                f"🏬 **Usage mixte probable** ({why}). Les métriques par porte "
                "(cap, CF/porte, prix/porte) incluent le loyer commercial et sont "
                "donc **gonflées** — sous-écris le bail commercial séparément "
                "(durée, taux, risque de vacance) et ne te fie pas aux chiffres "
                "résidentiels par porte. Exclu des cohortes de valorisation."
            )

        # Historique & négociation : où en est cette annonce vs sa cohorte.
        _history_panel(listing_row)

        # Panneau historique de prix (si >1 point observe)
        ph = load_price_history(listing_row["source"], sid)
        if len(ph) >= 2:
            first_price = ph["asking_price"].iloc[0]
            last_price = ph["asking_price"].iloc[-1]
            delta_pct = (last_price - first_price) / first_price * 100
            delta_abs = last_price - first_price
            color = "🔻" if delta_abs < 0 else ("🔺" if delta_abs > 0 else "➡️")
            with st.expander(
                f"📉 Historique de prix — {len(ph)} observations · "
                f"{color} {delta_pct:+.1f}% ({delta_abs:+,.0f} $) depuis la 1ère",
                expanded=True,
            ):
                fig = px.line(
                    ph, x="seen_at", y="asking_price", markers=True,
                    labels={"seen_at": "Date", "asking_price": "Prix demandé ($)"},
                )
                fig.update_layout(height=250, margin=dict(l=0, r=0, t=10, b=0))
                st.plotly_chart(fig, use_container_width=True)
                st.dataframe(
                    ph.assign(asking_price=ph["asking_price"].map(lambda v: f"{v:,.0f} $")),
                    hide_index=True, use_container_width=True,
                )

        # Panneau extraction LLM (si dispo)
        if pd.notna(listing_row.get("extraction_confidence")):
            with st.expander("🤖 Faits extraits de la description (LLM)", expanded=True):
                lc1, lc2 = st.columns(2)
                with lc1:
                    rents = listing_row.get("per_unit_rents") or []
                    if rents:
                        n_units = listing_row.get("units")
                        if n_units and len(rents) != n_units:
                            st.metric(
                                "Loyers extraits (partiels)",
                                f"{len(rents)} / {int(n_units)} logements",
                                help="La description ne cite pas le loyer de chaque "
                                     "logement : la somme n'est pas un revenu total et "
                                     "n'est pas utilisée comme revenu par défaut.",
                            )
                        else:
                            st.metric("Revenus extraits", f"{sum(rents)*12:,.0f} $/an")
                        st.write("**Loyers par logement:**", ", ".join(f"{r:,.0f} $" for r in rents))
                    reset = listing_row.get("rent_reset_potential")
                    if reset:
                        emoji = {"high": "🔥", "medium": "📈", "low": "📊", "unknown": "❓"}.get(reset, "")
                        st.write(f"**Potentiel rent-reset:** {emoji} {reset}")
                with lc2:
                    reno_done = listing_row.get("renovations_done") or []
                    reno_need = listing_row.get("renovations_needed") or []
                    if reno_done:
                        st.write("**Renos faites:**", ", ".join(reno_done))
                    if reno_need:
                        st.write("**Renos à faire:**", ", ".join(reno_need))
                    seller = listing_row.get("seller_motivation")
                    if seller:
                        st.write("**Motivation vendeur:**", seller)
                st.caption(f"Confiance LLM: {listing_row['extraction_confidence']:.2f}")

        # Panneau dépenses déclarées (Centris — ventilées, partielles)
        decl = listing_row.get("declared_expenses")
        if isinstance(decl, dict) and decl:
            decl_total = sum(decl.values())
            rev = listing_row.get("annual_gross_revenue")
            ratio_txt = (
                f" · {decl_total / rev * 100:.0f}% des revenus" if rev else ""
            )
            with st.expander(
                f"🧾 Dépenses déclarées par le vendeur — {fmt_money(decl_total)}/an{ratio_txt}",
                expanded=False,
            ):
                st.caption(
                    "⚠️ **Partielles** : le vendeur ne déclare typiquement que "
                    "l'énergie / assurances / déneigement / entretien. **Exclut les "
                    "taxes** (champs séparés ci-dessous), la gestion et les réserves "
                    "— d'où un total bien sous un vrai ratio d'exploitation (~35-45%). "
                    "Ce sont des composantes vérifiables, pas le total des dépenses."
                )
                ddf = pd.DataFrame(
                    [{"Poste": k, "Montant/an": v} for k, v in sorted(
                        decl.items(), key=lambda kv: kv[1], reverse=True)]
                )
                st.dataframe(
                    ddf,
                    column_config={"Montant/an": st.column_config.NumberColumn(format="%.0f $")},
                    hide_index=True, use_container_width=True,
                )
                tx = listing_row.get("taxes_total")
                if tx:
                    st.caption(
                        f"➕ Taxes (municipales + scolaires) : **{fmt_money(tx)}/an** — "
                        "déjà intégrées au NOI via le plancher taxes."
                    )

        with st.expander("Détails de l'annonce", expanded=False):
            st.json({
                "Titre": listing_row.get("title"),
                "Ville": listing_row.get("city"),
                "Région": listing_row.get("region"),
                "Logements": int(listing_row["units"]) if pd.notna(listing_row["units"]) else None,
                "Année": int(listing_row["year_built"]) if pd.notna(listing_row["year_built"]) else None,
                "Prix demandé": listing_row.get("asking_price"),
                "Évaluation": listing_row.get("municipal_evaluation"),
                "Éval Terrain": listing_row.get("eval_land"),
                "Éval Bâtiment": listing_row.get("eval_building"),
                "Année du rôle d'éval.": listing_row.get("evaluation_year"),
                "Revenus annoncés": listing_row.get("annual_gross_revenue"),
                "Taxes municipales": listing_row.get("municipal_tax"),
                "Taxes scolaires": listing_row.get("school_tax"),
                "Affichée": str(listing_row.get("date_posted")) if pd.notna(listing_row.get("date_posted")) else None,
                "URL": listing_row.get("url"),
            })

        units = int(listing_row["units"]) if pd.notna(listing_row["units"]) else 2

        col1, col2, col3 = st.columns(3)
        offer = col1.number_input(
            "Prix d'offre ($)", min_value=0,
            value=int(listing_row["asking_price"]) if pd.notna(listing_row["asking_price"]) else 500_000,
            step=10_000,
        )
        unit_mix_str = col2.text_input(
            "Mix de chambres (séparé par virgule)",
            value=",".join(str(b) for b in default_unit_mix(
                units, listing_row.get("unit_sizes"), listing_row.get("per_unit_sizes"))),
            help="Ex pour un 4-plex avec deux 4½ et deux 3½: '2,2,1,1'. Défaut : "
                 "tailles déclarées par le portail (sinon lues par le LLM), sinon 2 ch.",
        )
        use_market = col3.toggle("Auto-remplir avec loyers du marché", value=True)

        try:
            unit_mix = [int(x.strip()) for x in unit_mix_str.split(",") if x.strip()]
        except ValueError:
            st.error("Mix invalide. Utiliser des entiers séparés par des virgules.")
            unit_mix = [2] * units
        if len(unit_mix) != units:
            st.warning(f"Le mix devrait avoir {units} valeurs (a {len(unit_mix)}).")

        conn = get_conn(str(DB_PATH))
        market_rev, breakdown, canon = (None, [], None)
        if use_market and len(unit_mix) == units:
            market_rev, breakdown, canon = estimate_market_revenue(
                conn, listing_row.get("city"), unit_mix
            )

        # Revenus EN PLACE (ce que paient les locataires actuels) : revenus
        # annoncés, sinon loyers LLM complets. La projection part toujours de là.
        # Cible STABILISÉE par défaut : le plus élevé de (en place, marché) — un
        # marché sous l'annonce vient surtout d'un mix de chambres supposé ou de
        # revenus non résidentiels (stationnement, commerce), pas de loyers
        # au-dessus du marché : on ne projette pas de baisse.
        extracted = listing_row.get("extracted_revenue")
        extracted = float(extracted) if (extracted and not pd.isna(extracted)) else None
        listed_rev_val = listing_row.get("annual_gross_revenue")
        listed_rev_val = (
            float(listed_rev_val)
            if (listed_rev_val and not pd.isna(listed_rev_val)) else None
        )
        in_place_base = listed_rev_val or extracted
        in_place_label = "annoncés" if listed_rev_val else "loyers extraits par LLM"
        use_market_rev = bool(market_rev) and (
            not in_place_base or market_rev > in_place_base
        )

        col4, col5 = st.columns(2)
        if use_market_rev:
            default_revenue = int(market_rev)
        elif in_place_base:
            default_revenue = int(in_place_base)
        else:
            default_revenue = 0
            col4.warning("Pas de revenus disponibles — entrer manuellement.")
        if in_place_base:
            col4.info(
                f"En place ({in_place_label}) : **{fmt_money(in_place_base)}/an**"
                + (f"  ·  marché ({canon}) : **{fmt_money(market_rev)}/an** "
                   f"({(market_rev / in_place_base - 1) * 100:+.0f} %)" if market_rev else "")
                + ("  →  cible stabilisée = marché; la projection part des revenus en "
                   "place et rejoint le marché au fil du roulement."
                   if use_market_rev else
                   "  →  cible stabilisée = revenus en place"
                   + (" (marché plus bas : mix de chambres supposé ou revenus non "
                      "résidentiels probables)." if market_rev else "."))
            )
        elif market_rev:
            col4.success(f"Loyer marché ({canon}) : **{fmt_money(market_rev)}/an** "
                         "(aucun revenu en place connu).")

        stabilized_revenue = col4.number_input(
            "Revenus stabilisés ($/an)", min_value=0, value=default_revenue, step=1000
        )
        capex = col5.number_input("Capex initial ($)", min_value=0, value=0, step=5000)

        st.subheader("Financement")
        f1, f2, f3, f4, f5 = st.columns(5)
        # Clés partagées avec le catalogue (voir FIN_KEYS) : bouger ces curseurs
        # recalcule aussi le cashflow et le statut Lépine des autres onglets.
        down_pct = f1.slider("Mise de fonds (%)", 5.0, 50.0, step=0.5, key="fin_down_pct")
        rate = f2.slider("Taux hypo (%)", 1.0, 12.0, step=0.05, key="fin_rate")
        am_years = f3.slider("Amortissement (ans)", 15, 30, key="fin_am_years")
        vtb_pct = f4.slider("Balance vente (%)", 0.0, 30.0, 0.0, step=1.0)
        vtb_rate = f5.slider("Taux balance (%)", 0.0, 12.0, 7.0, step=0.5)

        # ─── Hypothèses de projection (défauts dérivés des sources) ───
        # Convertir NaN → None avant les lookups (unicodedata refuse les floats).
        raw_city = listing_row.get("city")
        raw_region = listing_row.get("region")
        listing_city = raw_city if isinstance(raw_city, str) and raw_city else None
        listing_region = raw_region if isinstance(raw_region, str) and raw_region else None
        canon_region = regions_mod.normalize_region(listing_region, listing_city)

        # Défauts dynamiques
        # Appréciation de projection : YoY régional rétréci vers le long terme
        # (composer un YoY 12 mois sur 10 ans gonflerait la valeur de sortie).
        appr_default, appr_source = registre_foncier.projection_appreciation_estimate(
            canon_region
        )

        try:
            vac_lookup = schl.vacancy_rate_estimate(listing_city)
        except Exception:
            vac_lookup = None
        vac_default = vac_lookup[0] if vac_lookup else 0.05
        vac_source = vac_lookup[1] if vac_lookup else "défaut 5%"

        # Loyers du marché (logements reloués) : CAGR SCHL 3 ans rétréci vers le
        # long terme. Les baux en place, eux, montent au taux TAL.
        rg_default, rg_source = schl.projection_rent_growth_estimate(listing_city)

        yb = int(listing_row["year_built"]) if pd.notna(listing_row.get("year_built")) else None
        exp_default, exp_source = estimate_expense_ratio(units, yb)

        with st.expander("🎛️ Hypothèses de projection (défauts dérivés)", expanded=False):
            st.caption(
                "Chaque curseur est initialisé à un défaut spécifique à la ville/région. "
                "Ajuste manuellement pour tester des scénarios."
            )
            # Nonces basées sur le listing pour recréer les sliders quand on change
            # source + id : un jumeau cross-poste (pd/centris, meme source_id)
            # ne doit pas partager l'etat des curseurs.
            k = f"assumptions_{listing_row['source']}_{sid}"
            hp1, hp2 = st.columns(2)
            appr_slider = hp1.slider(
                "Appréciation (%/an)", -5.0, 15.0, float(appr_default * 100), step=0.1,
                key=f"appr_{k}", help=f"Défaut: {appr_source}",
            )
            hp1.caption(f"📊 {appr_source}")
            vac_slider = hp2.slider(
                "Vacance (%)", 0.0, 15.0, float(vac_default * 100), step=0.1,
                key=f"vac_{k}", help=f"Défaut: {vac_source}",
            )
            hp2.caption(f"📊 {vac_source}")
            hp3, hp4 = st.columns(2)
            rg_slider = hp3.slider(
                "Croissance loyers du marché (%/an)", 0.0, 15.0, float(rg_default * 100),
                step=0.1, key=f"rg_{k}",
                help=f"Défaut: {rg_source}. S'applique aux logements reloués "
                     "(roulement); les baux en place montent au taux TAL.",
            )
            hp3.caption(f"📊 {rg_source}")
            exp_slider = hp4.slider(
                "Ratio dépenses/revenus (%)", 25.0, 60.0, float(exp_default * 100), step=0.5,
                key=f"exp_{k}", help=f"Défaut: {exp_source}",
            )
            hp4.caption(f"📊 {exp_source}")

            # Baux en place (TAL) vs loyers du marché au roulement.
            tal_exempt = is_tal_exempt(yb, datetime.now().year)
            hp5, hp6 = st.columns(2)
            tal_slider = hp5.slider(
                "Hausse des baux en place (%/an)", 0.0, 10.0, TAL_BASE_RATE * 100,
                step=0.1, key=f"tal_{k}", disabled=tal_exempt,
                help="Taux de base TAL 2026 (IPC moyen 3 ans). Un locataire qui refuse "
                     "une hausse plus forte la fait fixer par le TAL; les ajustements "
                     "taxes/assurances/travaux majeurs ne sont pas modélisés.",
            )
            hp5.caption(
                f"🆕 Immeuble de {datetime.now().year - yb} an(s) : exempté de la fixation "
                "TAL (si inscrit au bail) — les baux en place suivent le marché."
                if tal_exempt else
                f"📊 Taux de base TAL 2026 : {TAL_BASE_RATE*100:.1f} %"
            )
            turnover_default, turnover_source = schl.turnover_rate_estimate(listing_city)
            turnover_slider = hp6.slider(
                "Roulement des locataires (%/an)", 0.0, 100.0,
                round(turnover_default * 100, 1), step=0.5, key=f"turnover_{k}",
                help="Part des logements reloués chaque année, au loyer du marché. "
                     "100 % = tout au marché dès l'an 1 (ancien calcul).",
            )
            # Revenus en place : seulement si les stabilisés dépassent l'annonce
            # (hausse seulement) — sinon le parc part au loyer stabilisé.
            in_place_rev = (
                in_place_base
                if in_place_base and float(stabilized_revenue) > in_place_base
                else None
            )
            hp6.caption(
                f"📊 En place {fmt_money(in_place_rev)}/an → marché "
                f"{fmt_money(stabilized_revenue)}/an "
                f"({(stabilized_revenue / in_place_rev - 1) * 100:+.0f} %) : l'écart se "
                "comble au fil du roulement."
                if in_place_rev else
                f"📊 {turnover_source}"
            )

        appr_frac = appr_slider / 100
        vac_frac = vac_slider / 100
        rg_frac = rg_slider / 100
        exp_frac = exp_slider / 100

        if breakdown:
            with st.expander("Ventilation par logement (marché)", expanded=False):
                rows = []
                for i, (br, rent, n) in enumerate(breakdown, 1):
                    rows.append({
                        "Logt": i, "Chambres": br,
                        "Loyer mois": rent if rent else None,
                        "n comparables": n,
                    })
                st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)

        if offer > 0 and stabilized_revenue > 0 and len(unit_mix) == units:
            known_taxes = None
            mt = listing_row.get("municipal_tax") or 0
            st_tax = listing_row.get("school_tax") or 0
            if (mt + st_tax) > 0:
                known_taxes = float(mt + st_tax)

            inputs = DealInputs(
                purchase_price=float(offer),
                units=units,
                gross_annual_revenue=float(stabilized_revenue),
                known_taxes=known_taxes,
                down_payment_pct=down_pct / 100,
                mortgage_rate=rate / 100,
                amortization_years=int(am_years),
                vtb_pct=vtb_pct / 100,
                vtb_rate=vtb_rate / 100,
                initial_capex=float(capex),
                annual_appreciation=appr_frac,
                vacancy_rate=vac_frac,
                annual_rent_growth=rg_frac,
                expense_ratio=exp_frac,
                in_place_revenue=in_place_rev,
                turnover_rate=turnover_slider / 100,
                in_place_rent_growth=tal_slider / 100,
                tal_exempt=tal_exempt,
            )
            if known_taxes:
                st.caption(
                    f"✓ Taxes connues: {known_taxes:,.0f} $/an "
                    "(municipales + scolaires) — incluses dans le calcul des dépenses."
                )
            res = analyze(inputs, horizon=10)

            st.divider()
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("TGA (Année 1)", fmt_pct(res.year_1.cap_rate),
                      help="NOI de l'an 1 / prix d'offre — même définition que le "
                           "catalogue (qui utilise le prix demandé).")
            m2.metric("MRB (Année 1)", f"{res.year_1.mrb:.1f}",
                      help="Prix d'offre / revenus bruts de l'an 1 (en place + logements "
                           "reloués au marché la 1re année). Voir MRB annoncé / marché "
                           "ci-dessous.")
            m3.metric("Cashflow/porte/mois", fmt_money(res.year_1.cashflow_per_door_month),
                      help="An 1, avec le financement des curseurs (appliqué aussi au "
                           "catalogue).")
            irr_str = fmt_pct(res.irr_5_year) if res.irr_5_year is not None else "n/a"
            m4.metric("IRR 5 ans (incl. sortie)", irr_str)
            mrb_bits = []
            if in_place_base:
                mrb_bits.append(f"MRB annoncé **{offer / in_place_base:.1f}**")
            if market_rev:
                mrb_bits.append(f"MRB marché **{offer / market_rev:.1f}**")
            if mrb_bits:
                st.caption(
                    " · ".join(mrb_bits) + f" — au prix d'offre {fmt_money(offer)} "
                    "(les colonnes du catalogue utilisent le prix demandé)."
                )

            st.subheader("Capital requis")
            cap_rows = [
                {"Élément": "Mise de fonds", "Montant": offer * down_pct / 100},
                {"Élément": "Taxe de bienvenue", "Montant": res.welcome_tax},
                {"Élément": f"Autres frais ({inputs.other_closing_pct*100:.1f}%)",
                 "Montant": offer * inputs.other_closing_pct},
                {"Élément": "Capex initial", "Montant": capex},
            ]
            if res.cmhc_premium > 0:
                cap_rows.append({"Élément": "Prime SCHL (dans hypo)", "Montant": res.cmhc_premium})
            cap_rows.append({"Élément": "Total capital comptant", "Montant": res.cash_invested})
            cap_df = pd.DataFrame(cap_rows)
            st.dataframe(
                cap_df,
                column_config={"Montant": st.column_config.NumberColumn(format="%.0f $")},
                hide_index=True, use_container_width=True,
            )

            st.subheader("Projection annuelle")
            yearly = pd.DataFrame([{
                "Année": s.year,
                "Revenus effectifs": s.effective_revenue,
                "NOI": s.noi,
                "TGA s/ prix": s.cap_rate,
                "Cashflow annuel": s.annual_cashflow,
                "$/porte/mois": s.cashflow_per_door_month,
                "Valeur": s.property_value,
                "Avoir net": s.equity,
            } for s in res.yearly])
            st.dataframe(
                yearly,
                column_config={
                    "Revenus effectifs": st.column_config.NumberColumn(format="%.0f $"),
                    "NOI": st.column_config.NumberColumn(format="%.0f $"),
                    "TGA s/ prix": st.column_config.NumberColumn(
                        format="percent", help="NOI de l'année / prix d'achat.",
                    ),
                    "Cashflow annuel": st.column_config.NumberColumn(format="%.0f $"),
                    "$/porte/mois": st.column_config.NumberColumn(format="%.0f $"),
                    "Valeur": st.column_config.NumberColumn(format="%.0f $"),
                    "Avoir net": st.column_config.NumberColumn(format="%.0f $"),
                },
                hide_index=True, use_container_width=True,
            )

            fig = px.line(yearly, x="Année", y=["$/porte/mois"],
                          title="Cashflow par porte par mois sur 10 ans")
            fig.add_hline(y=0, line_dash="dot", line_color="gray")
            st.plotly_chart(fig, use_container_width=True)

            st.subheader("Retours 5 ans")
            r1, r2, r3 = st.columns(3)
            r1.metric("Cashflow cumulé 5 ans", fmt_money(res.five_year_cf_cumulative))
            r2.metric("Rendement total 5 ans", fmt_pct(res.five_year_total_return))
            r3.metric("Avoir net An.5", fmt_money(res.year_5.equity))

            # ─────────────────────────  Valorisation  ─────────────────────────
            st.divider()
            st.subheader("🏷️ Valorisation")
            subj_noi = stabilized_noi(inputs)  # == NOI an 1 sauf rattrapage TAL étalé
            cohort_sub, cohort_tier = cohort_subset(
                load_listings(), listing_row.get("region"), listing_row.get("unit_bucket")
            )
            caps_pop = [
                c for c in cohort_sub["implied_cap"].tolist()
                if c is not None and valuation.CAP_MIN <= c <= valuation.CAP_MAX
            ]
            cstats = valuation.cap_stats(caps_pop)

            st.markdown("**1 · Valeur fondamentale — capitalisation du revenu**")
            st.caption(
                f"NOI stabilisé (mêmes hypothèses que la projection) : "
                f"**{fmt_money(subj_noi)}/an**. Rappel : la valeur par cap est très "
                "sensible au taux (±1 pt ≈ ±15-20 %) — d'où une fourchette."
            )
            if cstats:
                cohort_label = (
                    f"{listing_row.get('region')} · {listing_row.get('unit_bucket')} lgt"
                    if cohort_tier == "cohorte"
                    else (f"{listing_row.get('region')} (toutes tailles)"
                          if cohort_tier == "région" else "Québec (toutes)")
                )
                v_med = valuation.direct_cap_value(subj_noi, cstats.median)
                v_high = valuation.direct_cap_value(subj_noi, cstats.p25)  # cap bas → valeur haute
                v_low = valuation.direct_cap_value(subj_noi, cstats.p75)
                vc1, vc2, vc3 = st.columns(3)
                vc1.metric(
                    f"Valeur @ cap médian {fmt_pct(cstats.median)}",
                    fmt_money(v_med),
                    help=f"Cohorte : {cohort_label} (n={cstats.n})",
                )
                vc2.metric("Fourchette marché (p75→p25)",
                           f"{fmt_money(v_low)} – {fmt_money(v_high)}")
                subj_cap = listing_row.get("implied_cap")
                if subj_cap is not None:
                    prank = valuation.percentile_rank(subj_cap, caps_pop)
                    vc3.metric(
                        f"Cap implicite au prix demandé {fmt_pct(subj_cap)}",
                        f"{prank:.0f}ᵉ pct" if prank is not None else "—",
                        help="Percentile du cap de cette annonce dans sa cohorte "
                             "(cap plus haut = moins cher). Hypothèses standardisées.",
                    )
                st.caption(
                    f"⚠️ La fourchette marché est **cohérente avec les prix *demandés*** "
                    f"de la cohorte {cohort_label} (cap médian {fmt_pct(cstats.median)}) — "
                    "ce n'est **pas** une valeur transactionnelle. Au QC actuel les prix "
                    "demandés sont chers (MRB médian élevé ⇒ caps bas), donc valoriser au "
                    "cap médian ≈ reproduire le prix demandé. Pour un prix *discipliné*, "
                    "fixe ton TGA cible ci-dessous."
                )
            else:
                st.info("Cohorte insuffisante pour un cap de marché. Utilise le TGA cible.")

            # Repère fondé : même cohorte, mais cap calculé sur un opex
            # souscripteur (taxes réelles + dépenses déclarées + gestion /
            # entretien / réserve modélisés) — n'est plus une transformée du MRB.
            g_sub, g_tier = cohort_subset(
                load_listings(), listing_row.get("region"),
                listing_row.get("unit_bucket"), cap_col="grounded_cap",
            )
            g_pop = [
                c for c in g_sub["grounded_cap"].tolist()
                if c is not None and valuation.CAP_MIN <= c <= valuation.CAP_MAX
            ]
            gstats = valuation.cap_stats(g_pop)
            if gstats:
                g_label = (
                    f"{listing_row.get('region')} · {listing_row.get('unit_bucket')} lgt"
                    if g_tier == "cohorte"
                    else (f"{listing_row.get('region')} (toutes tailles)"
                          if g_tier == "région" else "Québec (toutes)")
                )
                gc1, gc2, gc3 = st.columns(3)
                gc1.metric(
                    f"Cap fondé médian {fmt_pct(gstats.median)}",
                    f"{fmt_pct(gstats.p75)} – {fmt_pct(gstats.p25)}",
                    help=f"Fourchette p75→p25. Cohorte : {g_label} (n={gstats.n}), "
                         "annonces avec dépenses déclarées + taxes réelles seulement.",
                )
                subj_gnoi = listing_row.get("grounded_noi")
                subj_gcap = listing_row.get("grounded_cap")
                if pd.notna(subj_gnoi) and subj_gnoi and subj_gnoi > 0:
                    gc2.metric(
                        "Valeur @ cap fondé médian",
                        fmt_money(valuation.direct_cap_value(subj_gnoi, gstats.median)),
                        help=f"NOI souscripteur de l'annonce ({fmt_money(subj_gnoi)}/an, "
                             "prix demandé, revenus annoncés) ÷ cap fondé médian.",
                    )
                if pd.notna(subj_gcap) and subj_gcap:
                    gprank = valuation.percentile_rank(subj_gcap, g_pop)
                    gc3.metric(
                        f"Cap fondé au prix demandé {fmt_pct(subj_gcap)}",
                        f"{gprank:.0f}ᵉ pct" if gprank is not None else "—",
                    )
                else:
                    gc2.caption(
                        "L'annonce ne déclare pas de dépenses ventilées + taxes — "
                        "pas de NOI souscripteur, repère de cohorte seulement."
                    )
                st.caption(
                    "🧾 **Cap fondé** : opex = taxes réelles + dépenses déclarées + "
                    f"assurance imputée si absente ({valuation.GROUNDED_INSURANCE_PER_DOOR:,.0f} $/porte) "
                    f"+ gestion {valuation.GROUNDED_MGMT_PCT*100:.0f} % des revenus effectifs "
                    f"+ entretien {valuation.GROUNDED_MAINT_PER_DOOR:,.0f} $/porte "
                    f"+ réserve {valuation.GROUNDED_RESERVE_PER_DOOR:,.0f} $/porte "
                    "(gestion/entretien déclarés remplacent le modèle). Dépenses ancrées "
                    "dans les données, mais toujours sur prix **demandés** — pas un cap "
                    "transactionnel."
                )

            # Pont NOI vendeur → NOI souscripteur : ce que le vendeur présente
            # (revenus − taxes − ses dépenses) vs ce que Lépine souscrit (avec
            # vacance, gestion, entretien, réserve). L'écart = coussin à négocier.
            decl_b = listing_row.get("declared_expenses")
            bridge = valuation.noi_bridge(
                listing_row.get("annual_gross_revenue"), listing_row.get("units"),
                listing_row.get("taxes_total"),
                decl_b if isinstance(decl_b, dict) else None,
                listing_row.get("vacancy") or valuation.GROUNDED_VACANCY,
            )
            ask_b = listing_row.get("asking_price")
            if bridge and ask_b:
                st.markdown("**NOI vendeur vs NOI souscripteur — le coussin à négocier**")
                bc1, bc2, bc3 = st.columns(3)
                bc1.metric(
                    f"NOI vendeur · cap {fmt_pct(bridge.broker_noi / ask_b)}",
                    fmt_money(bridge.broker_noi),
                    help="Revenus bruts − taxes − dépenses déclarées. Ce que la "
                         "fiche laisse calculer : sans vacance, gestion ni réserve.",
                )
                bc2.metric(
                    f"NOI souscripteur · cap {fmt_pct(bridge.underwriter_noi / ask_b)}",
                    fmt_money(bridge.underwriter_noi),
                    delta=f"{-bridge.haircut * 100:+.0f}% vs vendeur",
                    delta_color="inverse",
                    help="Même NOI que le cap fondé ci-dessus.",
                )
                p_fair = bridge.price_at_broker_cap(ask_b)
                bc3.metric(
                    "Prix justifié au cap du vendeur",
                    fmt_money(p_fair),
                    delta=f"{p_fair - ask_b:+,.0f} $ vs prix demandé",
                    help="NOI souscripteur ÷ cap que le prix demandé implique sur le "
                         "NOI vendeur. Si le vendeur défend « c'est un X % cap », "
                         "c'est le prix que ce X % vaut une fois souscrit.",
                )
                bridge_rows = [{"Poste": "NOI vendeur", "Montant/an": bridge.broker_noi}]
                bridge_rows += [{"Poste": f"− {k}", "Montant/an": -v} for k, v in bridge.steps]
                bridge_rows.append({"Poste": "= NOI souscripteur",
                                    "Montant/an": bridge.underwriter_noi})
                st.dataframe(
                    pd.DataFrame(bridge_rows),
                    column_config={"Montant/an": st.column_config.NumberColumn(format="%.0f $")},
                    hide_index=True, use_container_width=True,
                )
                cohort_h = g_sub["noi_haircut"].dropna() if "noi_haircut" in g_sub else pd.Series()
                if len(cohort_h) >= 8:
                    st.caption(
                        f"Coussin typique de la cohorte : **−{cohort_h.median() * 100:.0f} %** "
                        f"du NOI vendeur (p25 −{cohort_h.quantile(0.25) * 100:.0f} % / "
                        f"p75 −{cohort_h.quantile(0.75) * 100:.0f} %, n={len(cohort_h)}). "
                        "Un écart plus faible que la cohorte = fiche plus honnête "
                        "(gestion/entretien déjà déclarés)."
                    )

            tc1, tc2 = st.columns([1, 2])
            target_cap = tc1.number_input(
                "TGA cible (%)", min_value=3.0, max_value=15.0, value=7.0, step=0.25,
                help="Le rendement que TU exiges. Lépine vise ≥ 7 % en marché "
                     "secondaire québécois (cf. onglet Méthode).",
            ) / 100
            v_target = valuation.direct_cap_value(subj_noi, target_cap)
            if v_target:
                disc = v_target / offer - 1 if offer else None
                tc2.metric(
                    f"Prix cible @ TGA {fmt_pct(target_cap)}",
                    fmt_money(v_target),
                    delta=(f"{disc*100:+.0f}% vs prix demandé" if disc is not None else None),
                    delta_color="normal",
                    help="Prix à payer pour obtenir ton rendement exigé sur le NOI "
                         "stabilisé. En-dessous du prix demandé = l'annonce est chère "
                         "pour ta cible.",
                )

            st.markdown("**2 · Valeur bancable — test de couverture (DSCR)**")
            dc1, dc2, dc3 = st.columns(3)
            dscr = dc1.number_input(
                "DSCR cible", min_value=1.0, max_value=1.6, value=1.20, step=0.05,
                help="Ratio NOI / service de dette exigé par le prêteur. ~1.10-1.20 "
                     "résidentiel, ~1.20-1.30 commercial (5+ logts).",
            )
            v_bank = valuation.dscr_supported_value(
                subj_noi, dscr, rate / 100, int(am_years), down_pct / 100
            )
            if v_bank:
                bdisc = v_bank / offer - 1 if offer else None
                dc2.metric(
                    "Valeur bancable",
                    fmt_money(v_bank),
                    delta=(f"{bdisc*100:+.0f}% vs prix demandé" if bdisc is not None else None),
                    help=f"Prix max finançable à MdF {down_pct:.0f} %, taux {rate:.2f} %, "
                         f"amort {int(am_years)} ans, DSCR {dscr:.2f}.",
                )
                # Inversion : mise de fonds requise pour passer le DSCR au prix demandé.
                k = valuation._annual_debt_constant(rate / 100, int(am_years))
                max_loan = (subj_noi / dscr / k) if k > 0 else 0
                req_down_pct = max(0.0, 1 - max_loan / offer) if offer else None
                if req_down_pct is not None:
                    dc3.metric(
                        "MdF requise @ prix demandé",
                        f"{req_down_pct*100:.0f} %",
                        help="Mise de fonds minimale pour que le prêt passe le test "
                             "DSCR au prix demandé (le reste doit être en comptant).",
                    )

            st.markdown("**3 · Comparables — multiplicateurs médians de la cohorte**")
            comp_rows = []
            listed_rev = listing_row.get("annual_gross_revenue")
            comp_mrb = cohort_median(cohort_sub, "mrb", 3, 40)
            if comp_mrb and listed_rev:
                comp_rows.append(("MRB médian × revenus annoncés",
                                  f"{comp_mrb:.1f} × {fmt_money(listed_rev)}",
                                  comp_mrb * listed_rev))
            comp_ppd = cohort_median(cohort_sub, "price_per_door", 1, None)
            if comp_ppd and units:
                comp_rows.append(("Prix/porte médian × logements",
                                  f"{fmt_money(comp_ppd)} × {units}",
                                  comp_ppd * units))
            subj_eval = listing_row.get("municipal_evaluation")
            comp_pte = cohort_median(cohort_sub, "price_to_eval", 0.3, 3)
            if comp_pte and subj_eval:
                comp_rows.append(("Prix/éval médian × évaluation",
                                  f"{comp_pte:.2f} × {fmt_money(subj_eval)}",
                                  comp_pte * subj_eval))
            if comp_rows:
                cdf = pd.DataFrame(
                    [{"Comparable": n, "Calcul": c, "Valeur": v} for n, c, v in comp_rows]
                )
                st.dataframe(
                    cdf,
                    column_config={"Valeur": st.column_config.NumberColumn(format="%.0f $")},
                    hide_index=True, use_container_width=True,
                )
            else:
                st.caption("Pas assez de données de cohorte (revenus/éval) pour les comparables.")

            # ── Réconciliation ──
            st.markdown("**Réconciliation**")
            recon = [("Prix demandé / d'offre", float(offer), 0.0)]
            def _add(name, val):
                if val:
                    recon.append((name, float(val), val / offer - 1 if offer else 0.0))
            if cstats:
                _add(f"Cap médian cohorte ({fmt_pct(cstats.median)})",
                     valuation.direct_cap_value(subj_noi, cstats.median))
            _add(f"Prix cible @ TGA {fmt_pct(target_cap)}", v_target)
            _add("Valeur bancable (DSCR)", v_bank)
            for n, _c, v in comp_rows:
                _add(n, v)
            rdf = pd.DataFrame(
                [{"Méthode": n, "Valeur": v, "Écart vs prix": e} for n, v, e in recon]
            )
            st.dataframe(
                rdf,
                column_config={
                    "Valeur": st.column_config.NumberColumn(format="%.0f $"),
                    "Écart vs prix": st.column_config.NumberColumn(format="percent"),
                },
                hide_index=True, use_container_width=True,
            )
            vals_only = [v for _, v, _ in recon[1:]]
            if vals_only:
                lo, hi = min(vals_only), max(vals_only)
                mid = sorted(vals_only)[len(vals_only) // 2]
                verdict = (
                    "🟢 sous les estimations" if offer < lo
                    else "🔴 au-dessus de toutes les estimations" if offer > hi
                    else "🟡 dans la fourchette des estimations"
                )
                st.caption(
                    f"Fourchette des méthodes : **{fmt_money(lo)} – {fmt_money(hi)}** "
                    f"(médiane {fmt_money(mid)}). Prix demandé {fmt_money(offer)} → {verdict}."
                )

            with st.expander("📊 Sensibilité prix × revenus stabilisés", expanded=False):
                step_price = st.slider("Pas prix ($)", 5_000, 50_000, 25_000, step=5_000)
                step_rev = st.slider("Pas revenus ($)", 1_000, 10_000, 3_000, step=1_000)
                prices = [offer + i * step_price for i in range(-3, 4)]
                revs = [stabilized_revenue + i * step_rev for i in range(-3, 4)]
                grid = sensitivity(inputs, prices, revs)
                metric = st.selectbox("Métrique", ["IRR 5 ans", "Cashflow/porte/mois", "TGA"])
                rows = []
                for i, p in enumerate(prices):
                    row = {"Prix": p}
                    for j, r in enumerate(revs):
                        cell = grid[i][j]
                        if metric == "IRR 5 ans":
                            v = cell["irr"]
                            row[f"{r:,.0f}"] = round(v * 100, 2) if v is not None else None
                        elif metric == "Cashflow/porte/mois":
                            row[f"{r:,.0f}"] = round(cell["cf_door_mo"])
                        else:
                            row[f"{r:,.0f}"] = round(cell["tga"] * 100, 2)
                    rows.append(row)
                sdf = pd.DataFrame(rows).set_index("Prix")
                fmt_pct_cell = "{:.2f}%" if metric != "Cashflow/porte/mois" else "{:.0f} $"
                st.dataframe(
                    sdf.style.background_gradient(cmap="RdYlGn", axis=None).format(fmt_pct_cell, na_rep="—"),
                    use_container_width=True,
                )
        else:
            st.info("Renseigner prix d'offre + revenus stabilisés pour lancer l'analyse.")


# ─────────────────────────────  Loyers  ─────────────────────────────


with tab_loyers:
    st.header("Loyers du marché par cohorte")
    rdf = load_rent_comps()
    if rdf.empty:
        st.info("Aucun comparable. Lancer `qc-screener rents fetch ...`.")
    else:
        min_n = st.slider("Min d'échantillons", 1, 30, 5)
        st.caption(f"{len(rdf):,} comparables au total — sources: {', '.join(sorted(rdf['source'].unique()))}")

        agg = (
            rdf.groupby(["city", "bedrooms"])
            .agg(n=("monthly_rent", "size"),
                 p25=("monthly_rent", lambda s: percentile(s, 0.25)),
                 mediane=("monthly_rent", lambda s: percentile(s, 0.50)),
                 p75=("monthly_rent", lambda s: percentile(s, 0.75)))
            .reset_index()
        )
        agg = agg[agg["n"] >= min_n].sort_values(["city", "bedrooms"])

        st.dataframe(
            agg,
            column_config={
                "p25": st.column_config.NumberColumn("P25", format="%.0f $"),
                "mediane": st.column_config.NumberColumn("Médiane", format="%.0f $"),
                "p75": st.column_config.NumberColumn("P75", format="%.0f $"),
            },
            hide_index=True,
            use_container_width=True,
        )

        st.subheader("Distribution des loyers (top villes)")
        top_cities = agg.groupby("city")["n"].sum().nlargest(8).index.tolist()
        plot_df = rdf[rdf["city"].isin(top_cities)].copy()
        plot_df = plot_df[plot_df["bedrooms"].notna() & plot_df["monthly_rent"].notna()]
        plot_df["bedrooms"] = plot_df["bedrooms"].astype(int).astype(str) + " ch"
        if not plot_df.empty:
            fig = px.box(
                plot_df, x="city", y="monthly_rent", color="bedrooms",
                category_orders={"city": top_cities},
                labels={"monthly_rent": "Loyer mensuel ($)", "city": ""},
            )
            st.plotly_chart(fig, use_container_width=True)


# ─────────────────────────────  Signal régional  ─────────────────────────────


@st.cache_data(ttl=3600)
def load_region_stats(months: int) -> pd.DataFrame:
    rows = registre_foncier.region_stats(months=months)
    return pd.DataFrame(rows)


with tab_macro:
    st.header("Signal macro régional — Registre foncier QC")
    st.caption(
        "Données ouvertes du gouvernement du Québec (CC-BY 4.0) — agrégés par "
        "région administrative et par mois. Pas de détail par propriété."
    )
    months = st.slider("Fenêtre (mois)", 3, 24, 12)
    try:
        rdf = load_region_stats(months)
    except Exception as e:
        st.error(f"Téléchargement des CSV échoué: {e}")
        st.info("Lancer `qc-screener macro refresh` une fois pour amorcer le cache disque.")
        rdf = pd.DataFrame()

    if not rdf.empty:
        window = f"{rdf.iloc[0]['fenetre_debut']} → {rdf.iloc[0]['fenetre_fin']}"
        st.caption(f"Fenêtre: **{window}**")

        rdf_sorted = rdf.dropna(subset=["ratio_distress"]).sort_values(
            "ratio_distress", ascending=False
        )

        st.subheader("Classement par ratio distress + plages de prix")
        st.dataframe(
            rdf_sorted[[
                "region", "transferts_recents", "transferts_yoy_pct",
                "ratio_distress", "share_band1", "share_band2", "share_band3",
                "price_yoy_pct", "projection_appreciation_pct",
                "hypotheques_recents", "difficulte_recents",
            ]],
            column_config={
                "region": "Région",
                "transferts_recents": st.column_config.NumberColumn("Transferts", format="%d"),
                "transferts_yoy_pct": st.column_config.NumberColumn("YoY %", format="%+.1f%%"),
                "ratio_distress": st.column_config.NumberColumn("Distress %", format="percent"),
                "share_band1": st.column_config.NumberColumn("% < 250K", format="percent"),
                "share_band2": st.column_config.NumberColumn("% 250-500K", format="percent"),
                "share_band3": st.column_config.NumberColumn("% > 500K", format="percent"),
                "price_yoy_pct": st.column_config.NumberColumn(
                    "Prix YoY", format="%+.1f%%",
                    help="Proxy d'appréciation 12 mois (dérive des parts de plages de "
                         "prix, ±1 pp). Suit le Teranet-BN revente à ~1-3 pp près.",
                ),
                "projection_appreciation_pct": st.column_config.NumberColumn(
                    "Appréc. proj.", format="%+.1f%%",
                    help=f"Défaut de l'Analyseur pour la projection 5-10 ans : "
                         f"{registre_foncier.PROJECTION_RECENT_WEIGHT:.0%} × Prix YoY + "
                         f"{1 - registre_foncier.PROJECTION_RECENT_WEIGHT:.0%} × long terme "
                         f"{registre_foncier.LONG_RUN_APPRECIATION*100:.1f} %.",
                ),
                "hypotheques_recents": st.column_config.NumberColumn("Hypothèques", format="%d"),
                "difficulte_recents": st.column_config.NumberColumn("Difficulté", format="%d"),
            },
            hide_index=True,
            use_container_width=True,
        )

        c1, c2 = st.columns(2)
        with c1:
            fig = px.bar(
                rdf_sorted.head(12), x="region", y="ratio_distress",
                title="Ratio distress (difficulté/transferts) — top 12",
            )
            fig.update_yaxes(tickformat=".2%")
            st.plotly_chart(fig, use_container_width=True)
        with c2:
            rdf_yoy = rdf.dropna(subset=["transferts_yoy_pct"]).sort_values(
                "transferts_yoy_pct", ascending=False
            )
            fig = px.bar(
                rdf_yoy, x="region", y="transferts_yoy_pct",
                color="transferts_yoy_pct", color_continuous_scale="RdYlGn",
                title="Croissance YoY des transferts (%)",
            )
            st.plotly_chart(fig, use_container_width=True)

        st.info(
            "**Lecture Lépine** — un ratio distress élevé + une croissance des "
            "transferts faible/négative = davantage de vendeurs motivés et moins "
            "de concurrence à l'achat. Montréal est typiquement en tête."
        )


# ─────────────────────────────  Méthode  ─────────────────────────────


with tab_methode:
    st.header("Méthode Lépine — comment lire ces chiffres")
    st.markdown("""
**MRB — Multiplicateur de Revenu Brut**
Prix demandé ÷ revenus bruts annuels. Lépine cible **≤ 7-8** pour les petits multilogements.
Un MRB de 12+ signifie qu'on paie plus que la "valeur économique" du bâtiment.

**TGA — Taux Global d'Actualisation** (équivalent du *cap rate*)
NOI ÷ valeur. **≥ 7%** est l'objectif en marché secondaire québécois.

**Cashflow par porte par mois**
Revenu net après dépenses et service de la dette, divisé par le nombre de logements.
Lépine veut **positif dès le jour 1** — minimum 50-100 $/porte/mois selon le marché.

**Prix / Évaluation municipale**
Le ratio entre prix demandé et évaluation municipale. **< 1.0** = sous l'évaluation.
À nuancer: les évaluations municipales sont mises à jour aux 3 ans et peuvent retarder le marché.

**Mise de fonds**
- 4 logements et moins: 20% minimum (résidentiel)
- 5 logements et plus: 25%+ (commercial CMHC ou financement privé)

**Balance de vente (vendor take-back)**
Le vendeur finance une portion du prix d'achat. Permet de réduire la mise de fonds réelle
et le service de la dette principale.

---

### Valorisation — les deux méthodes de Lépine

L'Analyseur propose une section **Valorisation** qui reprend les deux grandes approches.

**1. Valeur fondamentale (revenu) — capitalisation directe**
`Valeur = NOI ÷ TGA`. Extrêmement sensible au taux (±1 pt de cap ≈ ±15-20 % de
valeur), donc présentée en **fourchette**, jamais en point unique.
- *Fourchette marché* : valeur aux caps p25/médiane/p75 de la **cohorte**
  (région × taille). ⚠️ C'est cohérent avec les prix **demandés** de la
  cohorte, pas une valeur transactionnelle : au QC actuel les prix demandés
  sont chers (MRB médian ~19 à Montréal ⇒ caps demandés de ~3 %), donc
  valoriser au cap médian ≈ reproduire le prix demandé. C'est un signal
  **relatif** ("cette annonce est-elle chère pour sa classe ?").
- *Prix cible @ TGA cible* : le prix à payer pour obtenir **ton** rendement
  exigé (défaut 7 %, la cible Lépine). C'est le prix **discipliné** — souvent
  bien sous le prix demandé, et c'est le message.
- *Valeur bancable (DSCR)* : prix max qu'un prêteur finance sur ce NOI
  (contrainte qui *lie* souvent en pratique), plus la mise de fonds requise
  pour passer le test au prix demandé.

**2. Comparables — multiplicateurs de cohorte**
MRB médian, prix/porte médian et prix/éval médian de la cohorte appliqués au
sujet. Une triangulation, pas une vérité.

**Cap implicite & « Écart vs marché » (onglets Annonces / Aubaines)**
Chaque annonce affiche son **cap implicite** au prix demandé (NOI ÷ prix — le
même cap que le screen Lépine) et son **écart vs marché** (valeur au cap médian
de cohorte ÷ prix − 1, positif = sous le marché). Le NOI utilise les mêmes
hypothèses partout : ratio de dépenses par taille/âge, vacance SCHL de la ville
(sinon Québec 10 000+), plancher taxes si connues. Les dépenses totales ne sont
jamais divulguées — le cap reste un outil de prix *relatif*, à valider avec les
vrais états financiers du vendeur.

---

### Comment fonctionne le screener

1. **Crawl** — récupère les annonces multi-logement de DuProprio (HTML scrape) et ProprioDirect (API JSON).
2. **Loyers du marché** — récupère les loyers de location de Kijiji (JSON Apollo) et LogisQuébec (sitemap + parse HTML).
3. **Screener** — applique les seuils Lépine et classe par score.
4. **Analyseur** — projette TGA / cashflow / valeur sur 5 ans pour une annonce donnée.

### Limites connues

- Les annonces FSBO (DuProprio/ProprioDirect) ne couvrent qu'**une fraction du marché** — Centris reste à intégrer.
- Les loyers du marché sont **plus solides à Montréal/Québec/Gatineau** qu'en région.
- Les chiffres reposent sur ce que le vendeur déclare; valider toujours sur place.
- Cette outil **ne remplace pas** un courtier, un inspecteur et un comptable.
""")

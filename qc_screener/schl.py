"""Taux d'inoccupation SCHL/CMHC via StatCan Web Data Service.

Sources:
- StatCan 34-10-0127-01: taux d'inoccupation par RMR (Montreal, Quebec, etc.)
- StatCan 34-10-0132-01: taux d'inoccupation par agglomeration (AR) plus petite

Ensemble: ~36 centres du QC. Mises a jour annuelles (~mars) par CMHC via
leur "Rapport sur le marche locatif". Public, gratuit, CSV bulk download.

Retourne le taux en pourcentage (ex: 2.5 = 2.5% de vacance) et une fraction
pour usage direct dans DealInputs.vacancy_rate.
"""
from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
import zipfile
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import httpx

from .cities import normalize_city
from .http_retry import send_with_retry

USER_AGENT = "qc-screener/0.1 (personal real-estate research)"
CACHE_DIR = Path("data/cache/schl")
META_NAME = "vacancy.meta"                    # simple timestamp file

# Deux tables complementaires (RMR + AR) — merge en une seule dict city→rate.
TABLES = {
    "34100127": "vacancy_cma.csv",            # RMR: Montreal, Quebec, Gatineau, etc.
    "34100131": "vacancy_ca50.csv",           # AR 50 000+ : Drummondville, Granby, Saint-Hyacinthe…
    "34100132": "vacancy_ca.csv",             # AR 10 000-49 999 : Rimouski, Alma, Val-d'Or…
    "34100133": "rents.csv",                  # Loyer moyen par centre × type de logt (Bachelor/1BR/2BR/3BR)
}
WDS_URL = "https://www150.statcan.gc.ca/t1/wds/rest/getFullTableDownloadCSV/{tid}/en"

# Nombre d'annees pour calculer un CAGR de croissance de loyer (lisse le pic).
RENT_CAGR_YEARS = 3

# Croissance des loyers de PROJECTION (5-10 ans). Composer le CAGR 3 ans
# (2022-2025 : +9 a +12 %/an selon la RMR) sur 10 ans extrapole le choc
# d'inflation. Meme retrecissement que l'appreciation (registre_foncier) :
#     projection = POIDS × CAGR_3ans + (1 − POIDS) × ANCRAGE
# Ancrage tire de cette meme table SCHL (2 ch) : CAGR 30 ans 1995-2025 de
# 3.1-3.4 %/an (Montreal 3.4, Quebec 3.1, Sherbrooke 3.1, Trois-Rivieres 3.1),
# 20 ans 2005-2025 de 3.7-4.0 %. 3.5 % ≈ milieu.
LONG_RUN_RENT_GROWTH = 0.035
PROJECTION_RECENT_WEIGHT = 0.5


def _client() -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=60
    )


# Un centre dont la derniere valeur publiee date de plus de 2 ans avant
# l'enquete la plus recente est ecarte : Saint-Jean-sur-Richelieu s'arrete en
# 2016 (absorbe par la RMR de Montreal), Drummondville en 2022 (0.4 %). Mieux
# vaut sa RMR/AR ou le repli provincial qu'un taux perime.
MAX_STALENESS_YEARS = 2


def _drop_stale(by_city: dict[str, tuple[int, float]], latest_year: int) -> dict[str, tuple[int, float]]:
    return {k: v for k, v in by_city.items() if v[0] >= latest_year - MAX_STALENESS_YEARS}


def _cache_paths() -> dict[str, Path]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return {tid: CACHE_DIR / name for tid, name in TABLES.items()}


def refresh(force: bool = False) -> dict[str, int]:
    """Telecharge (ou re-telecharge) les deux tables StatCan.

    Retourne {table_id: lignes_du_csv}.
    """
    counts: dict[str, int] = {}
    paths = _cache_paths()
    with _client() as c:
        for tid, path in paths.items():
            if path.exists() and not force:
                counts[tid] = sum(1 for _ in path.read_text(encoding="utf-8").splitlines())
                continue
            wds = send_with_retry(lambda: c.get(WDS_URL.format(tid=tid)),
                                  what=f"table {tid}", tag="schl").json()
            r = send_with_retry(lambda: c.get(wds["object"]), what=f"zip {tid}", tag="schl")
            r.raise_for_status()
            z = zipfile.ZipFile(io.BytesIO(r.content))
            csv_name = next(
                (n for n in z.namelist() if n.endswith(".csv") and "MetaData" not in n),
                None,
            )
            if not csv_name:
                raise RuntimeError(f"CSV introuvable dans le zip StatCan {tid}.")
            with z.open(csv_name) as f:
                text = f.read().decode("utf-8-sig")
            path.write_text(text, encoding="utf-8")
            counts[tid] = sum(1 for _ in text.splitlines())
    (CACHE_DIR / META_NAME).write_text(
        datetime.now(timezone.utc).isoformat(), encoding="utf-8"
    )
    return counts


def last_refresh_at() -> str | None:
    meta = CACHE_DIR / META_NAME
    if not meta.exists():
        return None
    return meta.read_text(encoding="utf-8").strip()


# Villes-satellites qui n'ont pas leur propre entree StatCan mais qui font
# partie d'une RMR. Mappe vers le nom-clef normalise (accents-strippes, lowercase).
SATELLITE_TO_CMA = {
    # RMR Montreal — banlieues + arrondissements
    "laval": "montreal",
    "longueuil": "montreal",
    "brossard": "montreal",
    "terrebonne": "montreal",
    "mascouche": "montreal",
    "repentigny": "montreal",
    "boucherville": "montreal",
    "saint-hubert": "montreal",
    "saint-bruno-de-montarville": "montreal",
    "sainte-julie": "montreal",
    "chateauguay": "montreal",
    "mirabel": "montreal",
    "blainville": "montreal",
    "vaudreuil-dorion": "montreal",
    "saint-eustache": "montreal",
    "saint-lambert": "montreal",
    "saint-jean-sur-richelieu": "montreal",
    "candiac": "montreal",
    "la prairie": "montreal",
    "beloeil": "montreal",
    "montreal-nord": "montreal",
    "saint-leonard": "montreal",
    "verdun": "montreal",
    "lasalle": "montreal",
    "anjou": "montreal",
    "montreal-est": "montreal",
    "westmount": "montreal",
    "outremont": "montreal",
    # RMR Quebec
    "levis": "quebec",
    "sainte-foy": "quebec",
    "beauport": "quebec",
    "charlesbourg": "quebec",
    # RMR Ottawa-Gatineau (partie QC)
    "gatineau": "ottawa-gatineau",
    "hull": "ottawa-gatineau",
    "aylmer": "ottawa-gatineau",
    # RMR Saguenay
    "chicoutimi": "saguenay",
    "jonquiere": "saguenay",
    # RMR Sherbrooke
    "lennoxville": "sherbrooke",
}


def _strip_accents_lower(s: str | None) -> str:
    """Normalise pour matching robuste: accents strippes, lowercase, espaces
    reduits, on garde uniquement le nom de ville (avant la virgule)."""
    if not isinstance(s, str) or not s:
        return ""
    head = s.split(",")[0].strip()
    stripped = "".join(
        c for c in unicodedata.normalize("NFD", head)
        if unicodedata.category(c) != "Mn"
    )
    return stripped.lower()


# Municipalité → RMR/AR officielle (StatCan, CSS 2021), générée par
# scripts/build_csd_cma.py. `SATELLITE_TO_CMA` reste prioritaire : il couvre
# les arrondissements/secteurs (Verdun, Sainte-Foy…) qui ne sont pas des
# municipalités.
_CSD_CMA_PATH = Path(__file__).with_name("csd_cma_2021.json")


def _norm_cma(name: str) -> str:
    """« Ottawa - Gatineau » → « ottawa-gatineau » (forme des clés SCHL)."""
    return re.sub(r"\s*-\s*", "-", _strip_accents_lower(name))


@lru_cache(maxsize=1)
def csd_to_cma() -> dict[str, str]:
    """{municipalité normalisée: RMR/AR normalisée}. Un nom porté par deux
    municipalités de RMR/AR différentes est écarté (ambigu)."""
    try:
        data = json.loads(_CSD_CMA_PATH.read_text(encoding="utf-8"))["csd"]
    except (OSError, ValueError, KeyError):
        return {}
    out: dict[str, str] = {}
    ambiguous: set[str] = set()
    for v in data.values():
        k, cma = _strip_accents_lower(v["csd"]), _norm_cma(v["cma"])
        if k in out and out[k] != cma:
            ambiguous.add(k)
        out[k] = cma
    for k in ambiguous:
        out.pop(k)
    return out


def _slug(name: str) -> str:
    """« L'Assomption », « la prairie », « Saint-Lin--Laurentides » → forme
    comparable : lettres/chiffres reliés par un seul tiret."""
    return "-".join(re.findall(r"[a-z0-9]+", _strip_accents_lower(name)))


@lru_cache(maxsize=1)
def _parent_by_slug() -> dict[str, str]:
    """{slug municipalité/secteur: RMR/AR} — table officielle, surchargée par
    `SATELLITE_TO_CMA` (arrondissements et secteurs)."""
    out = {_slug(k): v for k, v in csd_to_cma().items()}
    out.update({_slug(k): v for k, v in SATELLITE_TO_CMA.items()})
    return out


@lru_cache(maxsize=4096)
def _city_slugs(city: str) -> tuple[str, ...]:
    """Slugs candidats d'une ville, du plus précis au plus large : nom brut,
    municipalité normalisée, puis RMR/AR de l'un ou l'autre."""
    names = [n for n in dict.fromkeys([_slug(city), _slug(normalize_city(city))]) if n]
    parents = [_slug(_parent_by_slug()[n]) for n in names if n in _parent_by_slug()]
    return tuple(dict.fromkeys(names + parents))


def _lookup(city: str | None, table: dict):
    """(libellé du centre, valeur) pour une ville : nom brut, puis municipalité
    normalisée (« laval-auteuil » → Laval, « le-plateau-mont-royal » → Montréal),
    puis sa RMR/AR. Libellé = « Montreal (le-plateau-mont-royal) » quand le taux
    vient d'un autre nom que la ville affichée. None si rien ne correspond."""
    if not city:
        return None
    raw = _strip_accents_lower(city)
    by_slug = {_slug(k): k for k in table}
    hit = next((by_slug[n] for n in _city_slugs(city) if n in by_slug), None)
    if hit is None:
        return None
    label = city if hit == raw else f"{hit.title()} ({city})"
    return label, table[hit]


@lru_cache(maxsize=1)
def load_rates() -> tuple[dict[str, tuple[int, float]], float | None]:
    """Charge {ville_normalisee: (annee, taux_pct)} pour tous les centres du QC.

    Mis en cache (lru_cache) — `compute_metrics` l'appelle par annonce (des
    milliers de fois) via `vacancy_rate_estimate`; sans cache la lecture CSV
    repetee rend le screen/Streamlit trop lent. `schl refresh` ecrit de
    nouveaux CSV mais un processus deja lance garde l'ancien cache jusqu'au
    redemarrage — acceptable (les taux changent ~annuellement).

    Fusionne les deux tables StatCan (RMR + AR). Pour chaque ville,
    garde la valeur la plus recente disponible.
    Retourne aussi la moyenne provinciale QC (moyenne des taux les plus
    recents disponibles pour l'annee la plus recente).
    """
    latest_by_city: dict[str, tuple[int, float]] = {}
    vacancy_tables = {"34100127", "34100131", "34100132"}
    for tid, path in _cache_paths().items():
        if tid not in vacancy_tables or not path.exists():
            continue
        text = path.read_text(encoding="utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        for row in reader:
            geo = row.get("GEO", "")
            if ", Quebec" not in geo and "Quebec/Ontario" not in geo:
                continue
            raw_val = (row.get("VALUE") or "").strip()
            if not raw_val:
                continue
            try:
                value = float(raw_val)
                year = int(row["REF_DATE"])
            except (ValueError, KeyError):
                continue
            key = _strip_accents_lower(geo)
            prev = latest_by_city.get(key)
            if prev is None or year > prev[0]:
                latest_by_city[key] = (year, value)
    if not latest_by_city:
        return {}, None
    latest_year = max(y for y, _ in latest_by_city.values())
    latest_by_city = _drop_stale(latest_by_city, latest_year)
    same_year = [v for y, v in latest_by_city.values() if y == latest_year]
    qc_avg = sum(same_year) / len(same_year) if same_year else None
    return latest_by_city, qc_avg


@lru_cache(maxsize=1)
def load_rent_growth() -> tuple[dict[str, tuple[int, float]], float | None]:
    """Charge {ville_normalisee: (annee_terminale, cagr_3ans)} de la croissance
    des loyers moyens (aggregation Bachelor + 1BR + 2BR + 3BR par ville pour
    lisser le mix).

    Retourne aussi la mediane provinciale QC comme fallback.
    """
    rent_path = _cache_paths().get("34100133")
    if rent_path is None or not rent_path.exists():
        return {}, None

    text = rent_path.read_text(encoding="utf-8-sig")
    # {(city, year): [rent_values_all_unit_types]}
    accum: dict[tuple[str, int], list[float]] = {}
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        geo = row.get("GEO", "")
        if ", Quebec" not in geo and "Quebec/Ontario" not in geo:
            continue
        # On garde uniquement les structures multi-loger (3+ units) — c'est ce qui matche Lepine.
        if "three units and over" not in (row.get("Type of structure") or ""):
            continue
        raw_val = (row.get("VALUE") or "").strip()
        if not raw_val:
            continue
        try:
            value = float(raw_val)
            year = int(row["REF_DATE"])
        except (ValueError, KeyError):
            continue
        key = _strip_accents_lower(geo)
        accum.setdefault((key, year), []).append(value)

    # Loyer moyen par ville×annee = moyenne des types disponibles
    avg_rent: dict[tuple[str, int], float] = {
        k: sum(v) / len(v) for k, v in accum.items() if v
    }
    # CAGR sur RENT_CAGR_YEARS pour chaque ville — utilise la fenetre la plus recente disponible.
    cagr_by_city: dict[str, tuple[int, float]] = {}
    cities = {c for c, _ in avg_rent}
    for c in cities:
        years = sorted(y for cc, y in avg_rent if cc == c)
        if len(years) < RENT_CAGR_YEARS + 1:
            continue
        end_year = years[-1]
        start_year = end_year - RENT_CAGR_YEARS
        if (c, start_year) not in avg_rent:
            continue
        r_end = avg_rent[(c, end_year)]
        r_start = avg_rent[(c, start_year)]
        if r_start <= 0:
            continue
        cagr = (r_end / r_start) ** (1 / RENT_CAGR_YEARS) - 1
        cagr_by_city[c] = (end_year, cagr)

    if not cagr_by_city:
        return {}, None
    latest_year = max(y for y, _ in cagr_by_city.values())
    cagr_by_city = _drop_stale(cagr_by_city, latest_year)
    same_year = [g for y, g in cagr_by_city.values() if y == latest_year]
    qc_median = sorted(same_year)[len(same_year) // 2] if same_year else None
    return cagr_by_city, qc_median


def rent_growth_estimate(city: str | None) -> tuple[float, str] | None:
    """Retourne (fraction, source_label) pour la croissance annuelle des loyers.

    Matching via `_lookup` (ville → municipalité → RMR/AR), sinon mediane QC.
    """
    rates, qc_median = load_rent_growth()
    if not rates:
        return None
    found = _lookup(city, rates)
    if found:
        where, (year, val) = found
        return val, f"SCHL {where} CAGR {RENT_CAGR_YEARS}a ({year}, {val*100:.1f}%)"
    if qc_median is not None:
        latest_year = max(y for y, _ in rates.values())
        return qc_median, f"SCHL mediane QC CAGR {RENT_CAGR_YEARS}a ({latest_year})"
    return None


def projection_rent_growth_estimate(city: str | None) -> tuple[float, str]:
    """(fraction, label) — croissance annuelle des loyers du MARCHE pour une
    projection multi-annees : CAGR SCHL 3 ans retreci vers LONG_RUN_RENT_GROWTH.
    Sans signal SCHL, retourne l'ancrage seul."""
    try:
        recent = rent_growth_estimate(city)
    except Exception:
        recent = None
    if recent is None:
        return LONG_RUN_RENT_GROWTH, f"ancrage long terme QC {LONG_RUN_RENT_GROWTH*100:.1f}%"
    val, label = recent
    w = PROJECTION_RECENT_WEIGHT
    return w * val + (1 - w) * LONG_RUN_RENT_GROWTH, (
        f"{label} × {w:.0%} + long terme {LONG_RUN_RENT_GROWTH*100:.1f}% × {1-w:.0%}"
    )


# Taux de roulement (part des logements relouee dans l'annee), Enquete sur les
# logements locatifs SCHL oct. 2025, tableau 3.1.6 « Private Row and Apartment
# Turnover Rates, Total » du classeur rmr-quebec-2025-en.xlsx (Rental Market
# Report data tables). Seuls les centres de qualite a/b/c sont retenus (d =
# « use with caution », ** = supprime) → repli provincial. Pas d'equivalent
# StatCan/WDS : instantane a remettre a jour chaque annee avec le rapport.
TURNOVER_SOURCE_YEAR = 2025
TURNOVER_QC = 0.104   # Québec 10 000+ (tableau 1.0, appartements), 2024 : 11.6 %
# Inoccupation Québec 10 000+ (meme tableau 1.0, oct. 2025; 2024 : 1.8 %) —
# repli de `vacancy_rate_estimate` pour les villes sans taux propre.
VACANCY_QC = 0.027
TURNOVER_RATES = {
    "montreal": 0.094, "quebec": 0.130, "sherbrooke": 0.120,
    "trois-rivieres": 0.102, "saguenay": 0.124, "drummondville": 0.109,
    "granby": 0.084, "joliette": 0.134, "rimouski": 0.121,
    "saint-hyacinthe": 0.123, "shawinigan": 0.087, "victoriaville": 0.123,
    "alma": 0.110, "cowansville": 0.126, "dolbeau-mistassini": 0.123,
    "lachute": 0.175, "matane": 0.097, "riviere-du-loup": 0.106,
    "rouyn-noranda": 0.095, "sainte-agathe-des-monts": 0.085,
    "saint-georges": 0.122, "sainte-marie": 0.100, "sorel-tracy": 0.071,
    "thetford mines": 0.150, "val-d'or": 0.105, "farnham": 0.097,
    "gaspe": 0.151, "montmagny": 0.129, "marieville": 0.071,
    "sainte-adele": 0.088,
}


def turnover_rate_estimate(city: str | None) -> tuple[float, str]:
    """(fraction, label) — taux de roulement SCHL de la ville, de sa RMR, sinon
    la moyenne Québec 10 000+."""
    found = _lookup(city, TURNOVER_RATES)
    if found:
        where, val = found
        return val, f"SCHL {where} {TURNOVER_SOURCE_YEAR}"
    return TURNOVER_QC, f"SCHL moyenne Québec {TURNOVER_SOURCE_YEAR}"


def vacancy_rate_estimate(city: str | None) -> tuple[float, str] | None:
    """Retourne (taux_fraction, source_label) pour une ville.

    Matching via `_lookup` : ville brute, municipalité normalisée, puis sa
    RMR/AR; sinon le taux SCHL Québec 10 000+.
    """
    rates, _ = load_rates()
    found = _lookup(city, rates)
    if found:
        where, (year, val) = found
        return val / 100.0, f"SCHL {where} {year}"
    # Repli provincial : le taux SCHL pondere Québec 10 000+, pas `qc_avg`
    # (moyenne NON ponderee de ~40 centres, tiree vers 1.7 % par les petites
    # villes a ~0-1 % alors que la SCHL publie 2.7 % pour 2025).
    return VACANCY_QC, f"SCHL Québec 10 000+ {TURNOVER_SOURCE_YEAR}"

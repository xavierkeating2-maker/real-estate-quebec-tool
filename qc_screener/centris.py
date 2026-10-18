"""Scraper Centris — catalogue le plus complet pour le multilogement QC.

Decouverte: contrairement aux peurs sur la protection Akamai, le site repond
en plain HTML aux requetes httpx avec un UA navigateur, sans defi. La
pagination utilise l'endpoint XHR /Property/GetInscriptions (POST JSON)
qui retourne un fragment HTML par page. Les pages detail sont aussi
accessibles directement.

Catalogue: ~4400 plex (vs 482 DuProprio + 238 ProprioDirect — 6x notre
volume actuel combine).

Conduite: User-Agent identifiable comme navigateur recent, throttling 4s,
cache disque par defaut.
"""
import hashlib
import html
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import httpx
from selectolax.parser import HTMLParser

from .detail_cache import TtlRefresher, cache_age_h
from .http_retry import send_with_retry
from .models import Listing

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
THROTTLE_SECONDS = 4.0
# Borne du temps de marche Centris. Quand Centris est degrade/limite (reponses
# proches du timeout de 30s), un walk complet peut trainer sur des heures et
# empieter sur le run suivant. Au-dela de ce budget on arrete de paginer et on
# finit le pipeline avec ce qui est deja crawle; le prochain run rattrape le reste.
CENTRIS_TIME_BUDGET_S = 90 * 60  # 90 min

CACHE_DIR = Path("data/cache/centris")
BASE = "https://www.centris.ca"
SEARCH_URL = f"{BASE}/fr/plex~a-vendre"
INSCRIPTIONS_API = f"{BASE}/Property/GetInscriptions"
PAGE_SIZE = 20
# Centris ne sert que les 5 000 premiers résultats d'une recherche (page 251 →
# HTTP 500). Au-delà, on parcourt par prix croissant jusqu'au plafond, puis par
# prix décroissant pour le reste (les plus chers).
MAX_RESULTS = 5000

# Specification du filtre (gzip+base64 decode du parametre q sur la page).
SEARCH_QUERY: dict = {
    "mls": "0",
    "brokerCode": "",
    "officeKey": "",
    "useGeographyShapes": 0,
    "shapeViews": [],
    "searchName": "",
    "filters": [],
    "fieldsValues": [
        {"fieldId": "Category", "value": "Residential"},
        {"fieldId": "SellingType", "value": "Sale"},
        {"fieldId": "PropertyType", "value": "Plex"},
    ],
}

# Type-slug dans l'URL → nombre de logements (override possible par le DOM).
_UNITS_FROM_TYPE = {
    "duplex": 2,
    "triplex": 3,
    "quadruplex": 4,
    "quintuplex": 5,
}

# Regex regex de capture: "Résidentiel (2)" → 2.
_NB_UNITES_RE = re.compile(r"\((\d+)\)")


def _client() -> httpx.Client:
    return httpx.Client(
        headers={
            "User-Agent": USER_AGENT,
            "Accept-Language": "fr-CA,fr;q=0.9",
            "Accept": "text/html,application/xhtml+xml",
        },
        follow_redirects=True,
        timeout=30,
    )


# Une fiche dont le prix diffère de la vignette live n'est rechargée que si
# son cache a plus de ~20 h : si l'écart persiste après rechargement (format
# de prix différent), on ne la recharge pas en boucle chaque nuit.
STALE_REFETCH_MIN_AGE_H = 20.0
# Plafond de rechargements par crawl : le prix vient de la vignette quoi qu'il
# arrive; le rechargement (description/taxes) n'est qu'un bonus. Évite que le
# rattrapage initial (~15 % des fiches périmées) n'épuise le budget de temps.
STALE_REFETCH_MAX_PER_RUN = 250



def _cache_path(url: str) -> Path:
    h = hashlib.sha1(url.encode()).hexdigest()[:16]
    return CACHE_DIR / f"{h}.html"


def _fetch_html(client: httpx.Client, url: str, *, use_cache: bool = True,
                throttle: bool = True) -> str:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = _cache_path(url)
    if use_cache and cached.exists():
        return cached.read_text(encoding="utf-8")
    if throttle:
        time.sleep(THROTTLE_SECONDS)
    r = send_with_retry(lambda: client.get(url), what=f"GET {url}", tag="centris")
    r.raise_for_status()
    cached.write_text(r.text, encoding="utf-8")
    return r.text


def _prime_session(client: httpx.Client) -> tuple[int, int]:
    """Etablit les cookies + recupere sortSeed et itemsCount."""
    text = _fetch_html(client, SEARCH_URL)
    sort_seed_match = re.search(r'id="sortSeed">(\d+)<', text)
    sort_seed = int(sort_seed_match.group(1)) if sort_seed_match else 0
    count_match = re.search(r"itemsCount:\s*(\d+)", text)
    count = int(count_match.group(1)) if count_match else 0
    return sort_seed, count


def _fetch_search_page(client: httpx.Client, page: int, sort_seed: int,
                       sort: str = "None") -> str:
    """Recupere la liste d'annonces de la page N via l'API XHR.

    Retourne le fragment HTML (chaine vide si echec)."""
    time.sleep(THROTTLE_SECONDS)
    payload = {
        "mode": "Result",
        "searchView": "Thumbnail",
        "sortSeed": sort_seed,
        "sort": sort,
        "pageSize": PAGE_SIZE,
        "page": page,
        "query": SEARCH_QUERY,
        "region": "Quebec",
    }
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/json; charset=utf-8",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": SEARCH_URL,
    }
    r = send_with_retry(
        lambda: client.post(INSCRIPTIONS_API, json=payload, headers=headers),
        what=f"page {page}",
        tag="centris",
    )
    r.raise_for_status()
    data = r.json()
    if not data.get("d", {}).get("Succeeded"):
        return ""
    return data["d"]["Result"].get("html") or ""


def _extract_listing_urls(fragment: str) -> list[str]:
    """Extrait les URLs de detail depuis le fragment HTML de la page de resultats."""
    pattern = r'href="(/fr/[a-z0-9~\-]+~a-vendre~[a-z0-9~\-]+/\d{6,})"'
    return list(dict.fromkeys(re.findall(pattern, fragment)))


def _extract_card_prices(fragment: str) -> dict[str, float]:
    """{chemin détail: prix} depuis les vignettes de résultats (live). Chaque
    vignette porte <meta itemprop="price" content="209900"> avant ses liens."""
    prices: dict[str, float] = {}
    for card in fragment.split("property-thumbnail-item")[1:]:
        href = re.search(r'href="(/fr/[a-z0-9~\-]+~a-vendre~[a-z0-9~\-]+/\d{6,})"', card)
        price = re.search(r'itemprop="price"\s+content="(\d+(?:\.\d+)?)"', card)
        if href and price and float(price.group(1)) > 0:
            prices.setdefault(href.group(1), float(price.group(1)))
    return prices


def _parse_money(s: str | None) -> float | None:
    if not s:
        return None
    s = s.replace("\xa0", " ").replace("&#xA0;", " ")
    digits = "".join(ch for ch in s if ch.isdigit())
    return float(digits) if digits else None


def _parse_url(url: str) -> tuple[str | None, str | None, str | None]:
    """Retourne (type_slug, city_slug, source_id)."""
    m = re.match(r"^/?fr/([a-z\-]+)~a-vendre~([a-z0-9~\-]+)/(\d+)$", url)
    if not m:
        return None, None, None
    return m.group(1), m.group(2), m.group(3)


def _carac_value(tree, label: str) -> str | None:
    """Retourne la valeur d'une boite carac dont .carac-title matche `label`."""
    for box in tree.css(".carac-container"):
        title_node = box.css_first(".carac-title")
        if not title_node:
            continue
        if label.lower() not in title_node.text(strip=True).lower():
            continue
        value_node = box.css_first(".carac-value span")
        if value_node:
            return value_node.text(strip=True)
    return None


def _decode(s: str) -> str:
    """Decode HTML entities; Centris emit &#xE2; au lieu de â p.ex."""
    return html.unescape(s)


_EVAL_SECTION_RE = re.compile(
    r"valuation municipale(?:\s*\((\d{4})\))?\s*</h4>([\s\S]{0,4000}?)</table>"
)
_EVAL_ROW_RE = re.compile(
    r'<tr class="financial-details-table__row([^"]*)">\s*'
    r'<td class="financial-details-table__label">\s*([^<]+?)\s*</td>\s*'
    r'<td class="financial-details-table__value">\s*([^<]+?)\s*</td>'
)


def _eval_bem(html_text: str) -> tuple[dict[str, float], int | None]:
    """Nouveau markup BEM (2026) de la table « Évaluation municipale (AAAA) » :
    ({"Terrain"|"Bâtiment"|"Total": $}, année du rôle). L'ancien markup
    (`financial-details-table-total`) ne matchait plus — même migration que
    les taxes en 2026-08 — d'où ~12 % seulement de couverture."""
    m = _EVAL_SECTION_RE.search(_decode(html_text))
    if not m:
        return {}, None
    rows: dict[str, float] = {}
    for mod, label, value in _EVAL_ROW_RE.findall(m.group(2)):
        amount = _parse_money(value)
        if amount:
            rows["Total" if "--total" in mod else label] = amount
    return rows, int(m.group(1)) if m.group(1) else None


def _eval_total(html_text: str) -> float | None:
    """Extrait le Total de la table Évaluation municipale."""
    m = re.search(
        r"valuation municipale[\s\S]{0,2000}?financial-details-table-total"
        r"[\s\S]{0,200}?text-right\">\s*([^<]+?)\s*</td>",
        _decode(html_text),
    )
    return _parse_money(m.group(1)) if m else None


def _eval_part(html_text: str, label: str) -> float | None:
    """Terrain ou Bâtiment dans la section Évaluation municipale."""
    m = re.search(
        r"valuation municipale[\s\S]{0,1500}?<td>\s*"
        + label
        + r"\s*</td>\s*<td[^>]*>\s*([^<]+?)\s*</td>",
        _decode(html_text),
    )
    return _parse_money(m.group(1)) if m else None


def _tax_yearly(html_text: str, label: str) -> float | None:
    """ANCIEN markup (financial-details-table-yearly). Fallback — Centris a
    migré vers la structure BEM (`financial-details-table--yearly`) sur ~92%
    des fiches; voir `_bem_yearly_rows`."""
    m = re.search(
        r"financial-details-table-yearly[\s\S]{0,2000}?<td>\s*"
        + label
        + r"\s*\([^)]+\)\s*</td>\s*<td[^>]*>\s*([^<]+?)\s*</td>",
        _decode(html_text),
    )
    return _parse_money(m.group(1)) if m else None


_BEM_SECTION_TITLE = 'financial-details-table-section-title">'
_BEM_ROW_RE = re.compile(
    r'__label">\s*([^<]+?)\s*</td>\s*'
    r'<td class="financial-details-table__value">\s*([^<]+?)\s*</td>'
)


def _bem_yearly_rows(html_text: str, section_label: str) -> dict[str, float]:
    """Parse le tableau ANNUEL d'une section financière BEM (nouveau markup
    Centris). `section_label` est un motif regex du titre (ex. 'Taxes',
    r'D[ée]penses'). Retourne {libellé: montant_annuel}. {} si absent.

    On borne la section au prochain en-tête de section (ou à l'évaluation
    municipale), on cible le bloc `--yearly` (pas `--monthly`, caché), et on
    ne lit que le <tbody> (la ligne Total du <tfoot> est ignorée). Les valeurs
    sont stockées brutes; le clipping se fait à la consommation.
    """
    d = _decode(html_text)
    m = re.search(_BEM_SECTION_TITLE + r"\s*" + section_label + r"\s*</h4>", d)
    if not m:
        return {}
    start = m.end()
    nxt = d.find("financial-details-table-section-header", start)
    ev = d.find("valuation municipale", start)
    stop = min(x for x in (
        nxt if nxt > 0 else len(d),
        ev if ev > 0 else len(d),
        start + 4000,
    ))
    section = d[start:stop]
    yi = section.find("financial-details-table--yearly")
    if yi < 0:
        return {}
    body = section[yi:]
    end_tbody = body.find("</tbody>")
    if end_tbody > 0:
        body = body[:end_tbody]
    rows: dict[str, float] = {}
    for lm in _BEM_ROW_RE.finditer(body):
        label = lm.group(1).strip()
        if label.lower() == "total":
            continue
        val = _parse_money(lm.group(2))
        if val is not None:
            rows[label] = float(val)
    return rows


def _taxes(html_text: str) -> tuple[float | None, float | None]:
    """(taxes municipales, scolaires) annuelles. Essaie le nouveau markup BEM,
    retombe sur l'ancien. Ignore les valeurs-placeholder < 10 $ (des vendeurs
    saisissent « 1 » quand la taxe n'est pas divulguée)."""
    rows = _bem_yearly_rows(html_text, "Taxes")
    muni = school = None
    for label, val in rows.items():
        ll = label.lower()
        if ll.startswith("municipal"):
            muni = val
        elif ll.startswith("scolaire"):
            school = val
    if muni is None and school is None:
        muni = _tax_yearly(html_text, "Municipales")
        school = _tax_yearly(html_text, "Scolaires")
    muni = muni if (muni is not None and muni >= 10) else None
    school = school if (school is not None and school >= 10) else None
    return muni, school


def parse_detail(url: str, page_html: str) -> Listing:
    full_url = url if url.startswith("http") else BASE + url
    type_slug, city_slug, source_id = _parse_url(url if not url.startswith("http") else url[len(BASE):])
    tree = HTMLParser(page_html)

    # Prix demande
    price_meta = tree.css_first('meta[itemprop="price"]')
    asking_price = _parse_money(price_meta.attributes.get("content")) if price_meta else None

    # Annee de construction
    year_built: int | None = None
    yc = _carac_value(tree, "Année de construction") or _carac_value(tree, "Annee de construction")
    if yc:
        digits = "".join(ch for ch in yc if ch.isdigit())
        if len(digits) >= 4:
            year_built = int(digits[:4])

    # Nombre de logements (override sur le slug si dispo)
    units = _UNITS_FROM_TYPE.get(type_slug or "")
    nb_unites_raw = _carac_value(tree, "Nombre d") or _carac_value(tree, "unite")
    if nb_unites_raw:
        m = _NB_UNITES_RE.search(nb_unites_raw)
        if m:
            units = int(m.group(1))

    # Revenus bruts
    revenue_raw = _carac_value(tree, "Revenus bruts")
    revenue = _parse_money(revenue_raw)
    if revenue is not None and revenue < 5000:
        revenue = None

    # Eval municipale (Total + breakdown Terrain/Bâtiment)
    bem_eval, eval_year = _eval_bem(page_html)
    eval_total = bem_eval.get("Total") or _eval_total(page_html)
    eval_land = bem_eval.get("Terrain") or _eval_part(page_html, "Terrain")
    eval_building = bem_eval.get("Bâtiment") or _eval_part(page_html, "Bâtiment")
    if not eval_total and eval_land and eval_building:
        eval_total = eval_land + eval_building

    # Taxes annuelles (nouveau markup BEM, fallback ancien)
    municipal_tax, school_tax = _taxes(page_html)

    # Dépenses d'exploitation déclarées (ventilées, PARTIELLES — excl. taxes)
    declared_expenses = _bem_yearly_rows(page_html, r"D[ée]penses")

    # Caractéristiques flexibles
    characteristics: dict[str, str] = {}
    for box in tree.css(".carac-container"):
        title_node = box.css_first(".carac-title")
        value_node = box.css_first(".carac-value span") or box.css_first(".carac-value")
        if title_node and value_node:
            characteristics[title_node.text(strip=True)] = value_node.text(strip=True)

    # Description complete (la meta SEO est tronquee). Centris a migre le
    # conteneur vers `div.remarks-text` (#property-public-remarks-container);
    # l'ancien `itemprop="description"` sert de fallback (~4% des fiches).
    description: str | None = None
    desc_node = (
        tree.css_first("div.remarks-text")
        or tree.css_first('div[itemprop="description"]')
    )
    if desc_node:
        description = desc_node.text(strip=True) or None

    # Lat/lon — Centris injecte `var latitude = X; var longitude = Y;` dans le JS.
    lat: float | None = None
    lon: float | None = None
    lat_m = re.search(r"\blatitude\s*=\s*(-?\d+\.\d+)", page_html)
    lon_m = re.search(r"\blongitude\s*=\s*(-?\d+\.\d+)", page_html)
    if lat_m and lon_m:
        lat = float(lat_m.group(1))
        lon = float(lon_m.group(1))

    # Adresse + ville
    addr_node = tree.css_first('h2[itemprop="address"]')
    address = addr_node.text(strip=True) if addr_node else None
    city_human = city_slug.replace("-", " ").title() if city_slug else None

    # Region extraite de la balise <title>:
    # "Duplex à vendre à Dégelis, Bas-Saint-Laurent, 523 - 525, ..." → index 1 = region.
    region: str | None = None
    title_node = tree.css_first("title")
    if title_node:
        parts = [p.strip() for p in title_node.text().split(",")]
        # Parts: ["Type à vendre à City", "Region", "Address...", "ID - Centris.ca"]
        if len(parts) >= 2:
            region = parts[1] or None

    # Titre
    type_human = type_slug.replace("-", " ").title() if type_slug else "Plex"
    loc_parts = [p for p in (address, city_human) if p]
    title = f"{type_human} — {', '.join(loc_parts)}" if loc_parts else type_human

    return Listing(
        source="centris",
        source_id=source_id or full_url.rsplit("/", 1)[-1],
        url=full_url,
        title=title,
        address=address,
        city=city_slug,
        region=region,
        asking_price=asking_price,
        municipal_evaluation=eval_total,
        annual_gross_revenue=revenue,
        units=units,
        year_built=year_built,
        fetched_at=datetime.now(timezone.utc),
        raw_html_path=str(_cache_path(full_url)),
        lat=lat,
        lon=lon,
        eval_land=eval_land,
        eval_building=eval_building,
        evaluation_year=eval_year,
        municipal_tax=municipal_tax,
        school_tax=school_tax,
        declared_expenses=declared_expenses,
        characteristics=characteristics,
        description=description,
    )


def crawl_listings(
    max_pages: int = 5,
    region: str | None = None,
    time_budget_s: float | None = CENTRIS_TIME_BUDGET_S,
) -> Iterator[Listing]:
    """Iter les Listing Centris. `region` non utilise (filtre fait coté query si on veut).

    `time_budget_s` borne la duree totale du walk: au-dela, on cesse de paginer
    et on rend le partiel (0 ou None = pas de borne). Verifie avant chaque page
    ET avant chaque fiche, donc le depassement max = la duree d'une seule fiche.
    """
    start = time.monotonic()

    def _over_budget() -> bool:
        return bool(time_budget_s) and (time.monotonic() - start) > time_budget_s

    def _walk(c: httpx.Client, sort: str, n_pages: int) -> Iterator[Listing]:
        nonlocal refetched
        for page in range(1, n_pages + 1):
            if _over_budget():
                mins = time_budget_s / 60
                print(f"[centris] budget temps ({mins:.0f}min) depasse a la page "
                      f"{page} — arret de la pagination (crawl partiel).")
                return
            fragment = _fetch_search_page(c, page, sort_seed, sort)
            urls = _extract_listing_urls(fragment) if fragment else []
            if not urls:
                break
            card_prices = _extract_card_prices(fragment)
            for path in urls:
                if path in seen:
                    continue
                seen.add(path)
                if _over_budget():
                    mins = time_budget_s / 60
                    print(f"[centris] budget temps ({mins:.0f}min) depasse en page "
                          f"{page} — arret (crawl partiel).")
                    return
                full = BASE + path
                try:
                    html_text = _fetch_html(
                        c, full, use_cache=not ttl.due(_cache_path(full))
                    )
                except Exception as e:
                    print(f"[centris] echec detail {full}: {e}")
                    continue
                try:
                    listing = parse_detail(path, html_text)
                    card_price = card_prices.get(path)
                    if card_price and listing.asking_price != card_price:
                        if (cache_age_h(_cache_path(full)) > STALE_REFETCH_MIN_AGE_H
                                and refetched < STALE_REFETCH_MAX_PER_RUN):
                            refetched += 1
                            # Vignette (live) ≠ fiche en cache ⇒ fiche périmée.
                            print(f"[centris] prix {listing.asking_price} -> {card_price}, "
                                  f"fiche rechargee: {full}")
                            listing = parse_detail(path, _fetch_html(c, full, use_cache=False))
                        if listing.asking_price != card_price:
                            listing = listing.model_copy(update={"asking_price": card_price})
                    yield listing
                except Exception as e:
                    print(f"[centris] parse echec {full}: {e}")


    refetched = 0
    ttl = TtlRefresher("centris")
    with _client() as c:
        sort_seed, total = _prime_session(c)
        cap_pages = MAX_RESULTS // PAGE_SIZE
        if total > MAX_RESULTS:
            extra = -(-(total - MAX_RESULTS) // PAGE_SIZE) + 2  # marge: annonces ajoutées en cours de walk
            passes = [("PriceAsc", min(max_pages, cap_pages)), ("PriceDesc", min(max_pages, extra))]
            print(f"[centris] {total} annonces > plafond {MAX_RESULTS}: walk prix croissant "
                  f"puis {extra} pages prix décroissant.")
        else:
            passes = [("None", min(max_pages, cap_pages))]
        seen: set[str] = set()
        for sort, n_pages in passes:
            yield from _walk(c, sort, n_pages)


def dump_html(url: str, path: str | Path) -> Path:
    with _client() as c:
        text = _fetch_html(c, url, use_cache=False)
    p = Path(path)
    p.write_text(text, encoding="utf-8")
    return p

"""Scraper DuProprio — categorie multiplex.

Les selecteurs CSS marques `TODO` doivent etre verifies contre le DOM courant.
Utiliser `qc-screener dump <url>` pour ecrire le HTML brut a inspecter.

Conduite : un User-Agent identifiable, throttling 3s, cache disque par defaut.
Le scraping enfreint les ToS de DuProprio mais usage personnel non-redistribue
a faible debit est l'usage que l'on accepte ici.
"""
import hashlib
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from selectolax.parser import HTMLParser

from .http_retry import send_with_retry
from .models import Listing

USER_AGENT = "qc-screener/0.1 (personal real-estate research)"
THROTTLE_SECONDS = 3.0
CACHE_DIR = Path("data/cache/duproprio")
BASE = "https://duproprio.com"
SEARCH_URL = f"{BASE}/fr/multiplex-a-vendre"
_ID_RE = re.compile(r"-(\d{5,})/?$")


def _client() -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": USER_AGENT, "Accept-Language": "fr-CA,fr;q=0.9"},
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


def _cache_age_h(path: Path) -> float:
    try:
        return (time.time() - path.stat().st_mtime) / 3600
    except OSError:
        return float("inf")


def _cache_path(url: str) -> Path:
    h = hashlib.sha1(url.encode()).hexdigest()[:16]
    return CACHE_DIR / f"{h}.html"


def fetch(url: str, *, use_cache: bool = True) -> str:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = _cache_path(url)
    if use_cache and cached.exists():
        return cached.read_text(encoding="utf-8")
    time.sleep(THROTTLE_SECONDS)
    with _client() as c:
        r = send_with_retry(lambda: c.get(url), what=f"GET {url}", tag="duproprio")
        r.raise_for_status()
        cached.write_text(r.text, encoding="utf-8")
        return r.text


def search_listings(max_pages: int = 1, region: str | None = None) -> list[tuple[str, float | None]]:
    """[(url, prix de la carte)] — les pages de résultats sont TOUJOURS live
    (jamais le cache) : c'est la seule source fraîche du prix et des nouvelles
    annonces (les fiches détail, elles, sont en cache)."""
    urls: list[tuple[str, float | None]] = []
    for page in range(1, max_pages + 1):
        page_url = SEARCH_URL + (f"?pageNumber={page}" if page > 1 else "")
        if region:
            sep = "&" if "?" in page_url else "?"
            page_url += f"{sep}regions={region}"
        html = fetch(page_url, use_cache=False)
        tree = HTMLParser(html)
        page_urls: list[tuple[str, float | None]] = []
        for li in tree.css("li.search-results-listings-list__item"):
            a = li.css_first('a[property="significantLink"]')
            if a is None:
                a = li.css_first("a[href]")
            if a is None:
                continue
            href = a.attributes.get("href")
            if not href:
                continue
            # Ignore les fiches "vendu" (annonces de temoignages reaffichees).
            if "-vendu-" in href:
                continue
            price_node = li.css_first(".search-results-listings-list__item-description__price")
            price = _parse_money(price_node.text(strip=True)) if price_node else None
            page_urls.append((href if href.startswith("http") else BASE + href, price))
        if not page_urls:
            break  # fin des resultats — evite de continuer sur des pages vides
        urls.extend(page_urls)
    return list(dict.fromkeys(urls))


def _extract_id(url: str) -> str:
    m = _ID_RE.search(url)
    if m:
        return m.group(1)
    return url.rstrip("/").rsplit("/", 1)[-1]


def _parse_money(s: str | None) -> float | None:
    if not s:
        return None
    # DuProprio formats: "534 900 $" or "27 500,00 $" — keep digits, drop cents.
    cleaned = s.replace("\xa0", " ").split(",")[0]
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    return float(digits) if digits else None


# Type-slug → nombre de logements (multiplex = 6+ inconnu, fallback None).
_UNITS_FROM_TYPE = {
    "duplex": 2,
    "triplex": 3,
    "quadruplex": 4,
    "quintuplex": 5,
}


def _parse_url_parts(url: str) -> tuple[str | None, str | None, str | None]:
    """(region_slug, city_slug, type_slug) from a DuProprio listing URL."""
    parts = url.split("/fr/", 1)
    if len(parts) != 2:
        return None, None, None
    segments = parts[1].split("/")
    if len(segments) < 4:
        return None, None, None
    region, city, type_seg = segments[0], segments[1], segments[2]
    type_slug = type_seg.replace("-a-vendre", "")
    return region, city, type_slug


def parse_listing(url: str, html: str) -> Listing:
    tree = HTMLParser(html)

    def first_text(sel: str) -> str | None:
        node = tree.css_first(sel)
        return node.text(strip=True) if node else None

    def meta(prop: str) -> str | None:
        node = tree.css_first(f'meta[property="{prop}"]')
        return node.attributes.get("content") if node else None

    # Type de propriete depuis le <a> du h1 (innerText p.ex. "Duplex à vendre"
    # → on droppe le " à vendre" pour garder "Duplex").
    property_type: str | None = None
    type_node = tree.css_first("h1.listing-main__title a")
    if type_node:
        type_node_text = type_node.text(strip=True)
        property_type = re.sub(
            r"\s+(?:à|a)\s+vendre$", "", type_node_text, flags=re.I
        ).strip() or None

    # Adresse civique depuis le premier span de p.listing-location__address.
    first_addr_span: str | None = None
    addr_node_top = tree.css_first("p.listing-location__address")
    if addr_node_top:
        first = addr_node_top.css_first("span")
        if first:
            first_addr_span = first.text(strip=True) or None

    asking_price = _parse_money(first_text(".listing-price__amount"))

    # Latitude / longitude — DuProprio embeds dans un JSON dans la page.
    lat: float | None = None
    lon: float | None = None
    lat_m = re.search(r'"latitude"\s*:\s*(-?\d+\.\d+)', html)
    lon_m = re.search(r'"longitude"\s*:\s*(-?\d+\.\d+)', html)
    if lat_m and lon_m:
        lat = float(lat_m.group(1))
        lon = float(lon_m.group(1))

    # Description — le texte complet du vendeur (« commentaires du
    # propriétaire »). Le "description" JSON-LD est tronqué (~400 car.) et
    # coupe souvent les loyers; il ne sert plus que de repli.
    description: str | None = None
    desc_node = tree.css_first(".listing-owners-comments__description")
    if desc_node:
        description = desc_node.text(separator=" ", strip=True) or None
    if not description:
        desc_m = re.search(r'"description"\s*:\s*"([^"]{50,5000})"', html)
        if desc_m:
            import html as html_mod
            description = html_mod.unescape(desc_m.group(1).replace("\\n", " "))

    addr_node = tree.css_first("p.listing-location__address")
    if addr_node:
        spans = [s.text(strip=True) for s in addr_node.css("span") if s.text(strip=True)]
        address = ", ".join(spans) if spans else addr_node.text(strip=True)
    else:
        address = None

    region, city, type_slug = _parse_url_parts(url)
    units = _UNITS_FROM_TYPE.get(type_slug or "")

    # Titre propre: "Duplex — 858-860 rue Hardy, St-Roch-De-Richelieu"
    descriptor = property_type or (type_slug.replace("-", " ").title() if type_slug else None)
    city_human = city.title() if city else None
    loc_parts = [p for p in (first_addr_span, city_human) if p]
    if descriptor and loc_parts:
        title = f"{descriptor} — {', '.join(loc_parts)}"
    elif descriptor:
        title = descriptor
    else:
        title = meta("og:title") or first_text("h1.listing-main__title a")

    revenue: float | None = None
    eval_: float | None = None
    eval_land: float | None = None
    eval_building: float | None = None
    evaluation_year: int | None = None
    unit_sizes: list[str] = []
    year_built: int | None = None
    characteristics: dict[str, str] = {}
    for row in tree.css(".listing-box__dotted-row"):
        # selectolax's `row.css("div")` retourne aussi le row lui-meme +
        # le separateur vide; on prend [1] comme label et [-1] comme valeur.
        divs = row.css("div")
        if len(divs) < 3:
            continue
        label = divs[1].text(strip=True).lower()
        value = divs[-1].text(strip=True)
        if not value or value == label:
            continue
        if "évaluation municipale" in label or "evaluation municipale" in label:
            # Trois libellés : « Année de l'évaluation municipale » (20150701),
            # « … du bâtiment », « … du terrain ». Le total n'est pas affiché :
            # on le reconstruit (terrain + bâtiment) après la boucle.
            if "année" in label or "annee" in label:
                digits = "".join(ch for ch in value if ch.isdigit())
                if len(digits) >= 4 and 1980 <= int(digits[:4]) <= 2100:
                    evaluation_year = int(digits[:4])
                continue
            parsed_eval = _parse_money(value)
            # Garde-fou: des vendeurs entrent "369 $" comme placeholder.
            if parsed_eval is None or parsed_eval < 1_000:
                continue
            if "terrain" in label:
                eval_land = parsed_eval
            elif "bâtiment" in label or "batiment" in label:
                eval_building = parsed_eval
            elif parsed_eval >= 20_000:
                eval_ = parsed_eval
        elif re.fullmatch(r"\d 1/2( et plus)?", label):
            # « 4 1/2 » → « 1 » : nombre de logements de cette taille.
            count = int(value) if value.isdigit() else 0
            unit_sizes += [label.replace(" et plus", "")] * min(count, 50)
        elif "revenus annuels" in label or ("revenu" in label and "brut" in label):
            parsed = _parse_money(value)
            # Garde-fou: certains vendeurs entrent "44 $" comme placeholder.
            # Tout revenu annuel realiste pour un multilog est >= 5000 $.
            revenue = parsed if (parsed is not None and parsed >= 5000) else None
        elif "année de construction" in label or "annee de construction" in label:
            digits = "".join(ch for ch in value if ch.isdigit())
            if len(digits) >= 4:
                year_built = int(digits[:4])
        elif "logement" in label or "nombre d'unit" in label:
            digits = "".join(ch for ch in value if ch.isdigit())
            if digits:
                units = int(digits)
        else:
            # On garde les autres caracteristiques utiles (chauffage, parking,
            # superficie du terrain, certificat de localisation, etc.).
            label_text = divs[1].text(strip=True)
            if 2 < len(label_text) < 60:
                characteristics[label_text] = value

    if eval_ is None and eval_building is not None:
        total = eval_building + (eval_land or 0)
        # Bâtiment seul sans terrain sous-estime le total : on ne le promeut
        # en total que si le terrain est connu.
        eval_ = total if (eval_land is not None and total >= 20_000) else None

    # Taxes annuelles depuis le tableau "Sommaire des depenses" (Desjardins calc).
    municipal_tax: float | None = None
    school_tax: float | None = None
    for row in tree.css(".mortgage-data__table__row"):
        cells = row.css(".mortgage-data__table__row__item")
        if len(cells) < 3:
            continue
        label = cells[0].text(strip=True).lower()
        yearly = _parse_money(cells[2].text(strip=True))
        if not yearly:
            continue
        if "municipal" in label:
            municipal_tax = yearly
        elif "scolaire" in label:
            school_tax = yearly

    return Listing(
        source="duproprio",
        source_id=_extract_id(url),
        url=url,
        title=title,
        address=address,
        city=city,
        region=region,
        asking_price=asking_price,
        municipal_evaluation=eval_,
        eval_land=eval_land,
        eval_building=eval_building,
        evaluation_year=evaluation_year,
        unit_sizes=unit_sizes,
        annual_gross_revenue=revenue,
        units=units,
        year_built=year_built,
        fetched_at=datetime.now(timezone.utc),
        raw_html_path=str(_cache_path(url)),
        lat=lat,
        lon=lon,
        municipal_tax=municipal_tax,
        school_tax=school_tax,
        characteristics=characteristics,
        description=description,
    )


def fetch_listing(url: str) -> Listing:
    return parse_listing(url, fetch(url))


def crawl_listings(max_pages: int = 1, region: str | None = None):
    """Iterateur de Listing — interface uniforme pour la commande `crawl`."""
    refetched = 0
    for url, card_price in search_listings(max_pages=max_pages, region=region):
        try:
            listing = fetch_listing(url)
            if card_price and listing.asking_price != card_price:
                if (_cache_age_h(_cache_path(url)) > STALE_REFETCH_MIN_AGE_H
                        and refetched < STALE_REFETCH_MAX_PER_RUN):
                    refetched += 1
                    # Prix de la carte (live) ≠ fiche en cache ⇒ fiche périmée :
                    # on la recharge (description, taxes, loyers ont pu changer).
                    print(f"[duproprio] prix {listing.asking_price} -> {card_price}, "
                          f"fiche rechargee: {url}")
                    listing = parse_listing(url, fetch(url, use_cache=False))
                if listing.asking_price != card_price:
                    listing = listing.model_copy(update={"asking_price": card_price})
            yield listing
        except Exception as e:
            # Yield None; le caller log/skip.
            print(f"[duproprio] echec {url}: {e}")


def dump_html(url: str, path: str | Path) -> Path:
    p = Path(path)
    p.write_text(fetch(url, use_cache=False), encoding="utf-8")
    return p

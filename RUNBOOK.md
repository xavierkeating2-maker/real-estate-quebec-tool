# RUNBOOK — qc-screener

Quick reference for running, refreshing, and operating the Lépine screener.
**Update this file whenever a CLI command, source, or workflow changes.**

Related docs:
- `IDEAS.md` — parking lot for unpursued ideas / future polish
- `streamlit_app.py` — UI for everything, runs locally

---

## 0. Setup (one time)

```bash
cd ~/projects/real-estate-quebec-tool
python3 -m venv .venv
.venv/bin/pip install -e .
```

After this, all commands below run from `~/projects/real-estate-quebec-tool/` with `.venv/bin/qc-screener`.

---

## Refresh protocol — cheatsheet

Several independent pipelines feed the tool; each has its own cadence. **Most are now automated by launchd** (nightly + weekly — see §11); the commands below are for manual / on-demand runs.

> ⚠️ **`macro refresh` and `schl refresh` need `--force`.** Without it they SKIP the download when a cache CSV already exists — printing "ok" + row counts from the *stale* file, so it looks like it worked but nothing changed. The weekly launchd job hard-codes `--force`; use it in manual runs too.

| # | Pipeline                | Command (prefix `.venv/bin/qc-screener`)                                    | Cadence                              | Wall-time        | 
|---|-------------------------|-----------------------------------------------------------------------------|--------------------------------------|------------------|
| A | Listings — quick        | `crawl --source all --max-pages 20`                                         | On demand                             | ~5 min           |
| A′| Listings — full walk ⭐ | `crawl --source all --full`                                                 | **Automated nightly** (§11)          | ~20 min          |
| B | Rent comps — Kijiji     | `rents fetch --source kijiji --max-pages 15 && rents renormalize`           | **Automated nightly** (15 pages, live) | ~1 min           |
| B′| Rent comps — LogisQC    | `rents fetch --source logisquebec --max-listings 250 && rents renormalize`  | Monthly (manual — slow)              | ~12 min          |
| C | Registre foncier        | `macro refresh --force`                                                     | **Automated weekly** (§11, Sun)      | ~30 s            |
| D | SCHL / StatCan          | `schl refresh --force`                                                      | **Automated weekly** (§11, Sun)      | ~30 s            |
| E | LLM extraction          | `extract --all`  *(requires `ANTHROPIC_API_KEY`)*                           | **Automated nightly** (§11)          | ~$0.10 / 100 new |
| F | Prune stale listings ⭐ | `prune --days 7`                                                            | **Automated nightly** (§11)          | <1 s             |
| G | Price history ⭐        | *(auto — populated on every `crawl`)*  · inspect with `price-drops --days 7`| Auto                                 | 0 s              |
| H | Push notifications ⭐   | `notify --scan`  *(requires `NTFY_TOPIC` env var — see §2.1)*               | **Automated nightly** (§11)          | ~15 s            |

Details for each cadence in §1–§3 below.

---

## 1. Daily / on-demand — "what's new today?"

```bash
cd ~/projects/real-estate-quebec-tool
.venv/bin/qc-screener crawl --source all --max-pages 20   # pipeline A
.venv/bin/streamlit run streamlit_app.py                  # browser opens at http://localhost:8501
```

Catches new listings surfacing at the top of each portal. Prices come from the live search cards, and cached detail pages refresh on a 30-day TTL (see §6). Does NOT produce a reliable pruning signal (§2 is required for that).

---

## 2. Full-refresh sequence (now automated — see §11)

**This whole sequence runs automatically** (crawl→prune→extract→notify nightly at 03:00; rents/macro/schl weekly Sunday 04:00 — §11). The commands below are the manual equivalent, for an on-demand catch-up (e.g. after a network outage) or to run a step by hand:

```bash
.venv/bin/qc-screener crawl --source all --full           # pipeline A′: walks every page, auto-stops on empty
.venv/bin/qc-screener prune --days 7                      # pipeline F: soft-delete listings not seen in 7 days
.venv/bin/qc-screener rents fetch --source kijiji
.venv/bin/qc-screener rents renormalize                   # pipeline B: fresh rent cohorts
.venv/bin/qc-screener extract --all                       # pipeline E: fill per-unit rents on new listings
.venv/bin/qc-screener notify --scan                       # pipeline H: push new Lépine passers + drops + watchlist
```

To reproduce exactly what launchd runs, just invoke the scripts: `bash scripts/nightly.sh` or `bash scripts/weekly.sh`.

Why `--full` matters:
- Every listing seen is stamped `last_seen_at = now()`. Anything NOT seen becomes prune-eligible (`prune` will flip `is_active = 0`).
- Ceiling is `FULL_CRAWL_MAX_PAGES = 200`, but each source stops early on the first empty results page — no runaway.
- `--max-pages 20` was walking only ~20 % of Centris; the full walk brings the DB to full coverage (~4,500 listings vs. 861 previously).

Price-history notes:
- **Populated automatically** — every `crawl` compares the incoming `asking_price` against the last observation in `price_history` (per source_id). Only inserts a new row when the price actually changed. No config needed.
- **Baseline seed** — on schema migration, one row per existing listing is inserted with `seen_at = fetched_at`. So drops become detectable immediately, not just after two crawls.
- **Inspect:** `qc-screener price-history <source_id>` shows the timeline; `qc-screener price-drops --days 7` lists recent drops sorted by biggest % first.
- **Streamlit:** the Annonces tab has a "Δ prix 30j" column (empty for stable prices); the Analyseur tab shows a mini line-chart when a listing has ≥2 price points.

### 2.1 Notification setup (one-time, then automatic)

`notify --scan` pushes to your phone/browser via [ntfy.sh](https://ntfy.sh) — free, no signup, no app-store account needed.

**One-time setup:**

1. Pick a private topic slug (must be hard to guess — ntfy.sh topics are public):
   ```bash
   echo "export NTFY_TOPIC=qc-screener-$(openssl rand -hex 6)" >> ~/.zshrc
   source ~/.zshrc
   ```
2. Subscribe on your phone: install the **ntfy** app (iOS / Android), tap `+`, paste your topic slug. OR just open `https://ntfy.sh/<your-topic>` in a browser tab.
3. Absorb the current backlog (one-time — otherwise the first real scan floods you with ~50 existing Lépine passers):
   ```bash
   .venv/bin/qc-screener notify --mark-only
   ```
   This marks every current passer as `notified_at = now()` without sending anything. From now on you only get pings for genuinely new listings and price drops.

**Verify it works before automating:**

```bash
.venv/bin/qc-screener notify --dry-run                    # preview candidates (no send)
.venv/bin/qc-screener notify --dry-run --limit 3          # narrow preview
.venv/bin/qc-screener notify --scan --limit 1             # send one real ping to your phone
```

**What "passes" means (screen criteria, `LepineCriteria` in `config.py`):** a listing passes when it clears MRB ≤ 12, prix/éval ≤ 1.20, units ≥ 2, **cap-rate (TGA) ≥ 5.5%** (leverage-independent asset-yield floor — the primary quality filter), and cashflow ≥ 0 at the reference financing (**25% down / 5.0% / 30yr**). NOI uses dynamic per-listing assumptions — expense ratio by units/age, SCHL vacancy by city, real taxes when known — the same NOI the Analyseur shows. Note: at that financing the cashflow-breakeven cap (4.83%) is below the 5.5% cap floor, so the cap floor is the binding quality gate. Tune any of these in `config.py`; the Analyseur has its own independent sliders.

**Non-income exclusion (LLM):** listings the LLM flags as not a real income property — `revenue_basis` in {`none`,`potential`} or a disqualifying `deal_flag` (fire_damage, teardown, land_value_only, project_to_complete, under_construction, not_habitable) — are **excluded from passers and notifications** (their cap/MRB are computed on fictional revenue). They stay visible in Streamlit with a 🚩 flag. Not-yet-extracted listings are never disqualified on missing data; `commercial_mixed_use` / `new_construction` / `major_renovation_required` are flagged but not excluded. This depends on descriptions being scraped (see §7) + `extract` having run.

**Notification triggers (three tiers):**
- 🆕 **NEW** — active listing passing Lépine that has never been notified (`notified_at IS NULL`). Sent at **default** priority.
- 📉 **DROP** — Lépine passer whose `asking_price < last_price_notified` by ≥ `--drop-threshold-pct` (default 1 %). Sent at **high** priority when drop ≥ 5 %.
- 👀 **WATCH (watchlist)** — a *near-miss*: passes every criterion **except the cap-rate (TGA) floor**, and only just — cap in `[min_cap_rate − watchlist_cap_band, min_cap_rate)` (band = 0.5 pt in `NotifyConfig`). Good assets whose yield is just under your bar, to watch for a price cut. Sent at **low** priority. Body shows the **target-cap price** (`TGA 5.5% à ~X$, −Y%`) — the price that would hit your yield floor, i.e. the negotiate target (NOI is price-independent, so a lower price only raises the cap).

**Gates:**
- `notified_at` (set on first NEW/DROP send, never cleared) suppresses re-notification of existing passers.
- `last_price_notified` (updated on each send) is the reference for future drop detection.
- `watchlisted_at` (set on first WATCH send) is a **separate** gate — so a near-miss that later graduates to a full pass still fires its real NEW alert (`notified_at` stays NULL). Marking is dispatched by kind so a WATCH never sets `notified_at`.
- Resurrection of a soft-deleted listing does NOT re-notify — the gates stay set (preserved across crawls by the upsert's `ON CONFLICT DO UPDATE`).

**Common flags:**
- `--watchlist` / `--no-watchlist` — include/exclude the 👀 tier (default: on)
- `--only-full-pass` — skip `pass_partial` (revenue undisclosed), notify only on `pass`
- `--limit N` — cap number of notifications per invocation (safety valve)
- `--max-km N` — override the default radius from `LocationFilter`
- `--drop-threshold-pct 2.5` — only notify drops ≥ 2.5 %

Pruning notes:
- Order matters: **prune must run after `--full`**, otherwise a partial crawl would prune everything Centris didn't cover.
- Soft-delete only: `is_active = 0`. A future `crawl --full` automatically resurrects a listing that returns.
- Safeguard: `prune` refuses if >50 % of active rows have `last_seen_at = NULL` (signals no full-crawl has run yet after the schema migration).
- Preview first with `prune --dry-run` before applying, especially the first time.
- CLI screener (`run`, `value`) already excludes pruned listings; add `--include-inactive` to include them.
- Streamlit hides pruned listings by default; toggle **"Inclure annonces retirées du marché"** in the sidebar to include them.

Verify cohort medians shifted:

```bash
.venv/bin/qc-screener rents medians --min-samples 5
```

---

## 3. Macro inputs to the analyzer

**`macro refresh` + `schl refresh` are now automated weekly** (§11, Sunday 04:00) — both with `--force`. Only LogisQuébec rents remain manual (slow, monthly). Manual/on-demand:

```bash
.venv/bin/qc-screener macro refresh --force                                        # pipeline C — --force is mandatory (see §cheatsheet)
.venv/bin/qc-screener schl refresh --force                                         # pipeline D — --force is mandatory
.venv/bin/qc-screener rents fetch --source logisquebec --max-listings 250          # pipeline B′ (manual, monthly)
.venv/bin/qc-screener rents renormalize

# sanity checks
.venv/bin/qc-screener macro regions --months 12
.venv/bin/qc-screener schl lookup Montréal
```

Where each feeds the analyzer:
- **Registre foncier** → per-region appreciation default in `analyze-deal` / Analyseur + `value --top` macro scoring. The *projection* default is shrunk: `50% × 12-mo regional YoY + 50% × 3.5% long-run anchor` (`registre_foncier.LONG_RUN_APPRECIATION` / `PROJECTION_RECENT_WEIGHT`) so a hot 12-mo print isn't compounded over 10 years into the exit value. `macro regions` shows both (`Prix YoY`, `Appréc. proj.`).
- **SCHL** → per-city vacancy + 3-year rent-growth CAGR defaults in `analyze-deal`
- **LogisQuébec** → rent comps for cities Kijiji covers poorly (Saguenay, Rimouski, small-town Estrie)

---

## 4. Geographic filter (distance from home)

A global **distance-from-home filter** scopes the catalog to listings within driving range. Configured in `qc_screener/config.py` → `LocationFilter`:

```python
home_lat = 45.5019    # Grand Montréal centroid — edit to your address
home_lon = -73.5674
max_km   = 100.0      # haversine (straight-line); 100 km ≈ 1.5 h drive
```

**To pin to your actual address:** Google Maps → right-click your house → "What's here?" → copy lat/lon into the config file. Restart Streamlit afterward.

**Reference distances from the default centroid (current radius = 100 km):**

| City             | km  | In default (100 km) |
|------------------|----:|:-------------------:|
| Laval            |  14 | ✓                   |
| Saint-Hyacinthe  |  50 | ✓                   |
| Joliette         |  58 | ✓                   |
| Granby           |  66 | ✓                   |
| Drummondville    |  94 | ✓                   |
| Trois-Rivières   | 122 | ✗                   |
| Sherbrooke       | 131 | ✗                   |
| Gatineau         | 166 | ✗                   |
| Québec ville     | 233 | ✗                   |
| Saguenay         | 377 | ✗                   |
| Rimouski         | 504 | ✗                   |

Note: the radius was shortened from 175 km → 100 km (2026-08) so alerts stay within ~1.5 h drive. Widen it in the sidebar slider or `config.py` if you'll manage further out — the notify funnel roughly doubles per +50 km (100→150 km ≈ 2× the passers).

**Where it applies:**
- **Streamlit** — sidebar slider (📍 Filtre géographique) overrides the config default; every tab (Aperçu, Annonces, Carte, Aubaines, Analyseur) respects it.
- **CLI** — `run` and `value` accept `--max-km N` (use `--max-km 0` to disable).
- Listings without lat/lon are excluded by default (toggle in sidebar to include them).

---

## 5. Cheatsheet — common runs

```bash
# Browse the screener results in the terminal
.venv/bin/qc-screener run --top 15                      # Lépine-screened table (default --max-km from config.py)
.venv/bin/qc-screener run --top 15 --max-km 200         # widen radius
.venv/bin/qc-screener run --top 15 --max-km 0           # disable distance filter entirely
.venv/bin/qc-screener value --top 15                    # macro-weighted by default (distress + YoY tail-wind/headwind)
.venv/bin/qc-screener value --top 10 --percentile 3     # tighter bottom 3%
.venv/bin/qc-screener value --no-macro --top 15         # raw prix/eval, ignore region heat
.venv/bin/qc-screener value --distress-weight 2.0       # tune macro weighting

# Analyze a specific listing (dynamic defaults: apprec/vacance/loyer/dépenses per city)
.venv/bin/qc-screener analyze-deal 22564119                          # all auto: region → apprec, city → vac + rent growth, units+age → expense ratio
.venv/bin/qc-screener analyze-deal 22564119 --offer 350000           # custom offer
.venv/bin/qc-screener analyze-deal 22564119 --unit-mix 2,2,1         # custom unit mix
.venv/bin/qc-screener analyze-deal 22564119 --vtb-pct 10 --vtb-rate 6.5  # vendor balance
.venv/bin/qc-screener analyze-deal 22564119 --no-market              # use listing's reported revenue, skip cohort lookup
.venv/bin/qc-screener analyze-deal 22564119 --rent-reset-years 5     # TAL: ramp listed → stabilized revenue over 5 yrs (upside only; default 1 = immediate)

# Override dynamic assumptions (each defaults to -1 = auto)
.venv/bin/qc-screener analyze-deal 22564119 --appreciation 3.0       # override the (shrunk) regional appreciation default
.venv/bin/qc-screener analyze-deal 22564119 --source propriodirect   # ID cross-posted PD→Centris (same building): defaults to centris; pick the other row
.venv/bin/qc-screener analyze-deal 22564119 --vacancy 4.0            # override SCHL vacancy
.venv/bin/qc-screener analyze-deal 22564119 --rent-growth 3.0        # override SCHL rent CAGR
.venv/bin/qc-screener analyze-deal 22564119 --expense-ratio 45       # override Lépine tiered ratio

# Price history + recent drops
.venv/bin/qc-screener price-history 22564119                          # timeline of a listing's asking prices
.venv/bin/qc-screener price-drops --days 7 --min-drop-pct 1           # every drop >=1% in last 7 days
.venv/bin/qc-screener price-drops --days 30                           # widen window
.venv/bin/qc-screener price-drops --days 7 --include-inactive         # include soft-deleted listings

# Inspect rent comps
.venv/bin/qc-screener rents medians --city Montréal --min-samples 5

# Fill rent cohorts for specific/thin cities (LogisQuébec)
.venv/bin/qc-screener rents fetch --source logisquebec --cities "drummondville,sorel,granby"
.venv/bin/qc-screener rents fetch --source logisquebec --target-gaps   # auto-target in-radius cities with <5 comps
# Note: normalize_city converges slug/title/borough forms (sorel-tracy==Sorel-Tracy;
# Rosemont/Plateau/Chomedey→Montréal/Laval). Re-apply to stored comps after a change:
.venv/bin/qc-screener rents renormalize

# Macro / regional heat
.venv/bin/qc-screener macro regions --months 6                       # tighter window

# LLM extraction (requires ANTHROPIC_API_KEY env var)
export ANTHROPIC_API_KEY=sk-ant-...                                  # set once per shell
.venv/bin/qc-screener extract 22564119                               # one listing
.venv/bin/qc-screener extract --all --source centris --limit 50      # batch: --limit caps PAID API calls; cached extractions are always re-applied (free)
.venv/bin/qc-screener extract --all                                  # everything not yet extracted (~$1 for ~700 listings on Haiku 4.5)
.venv/bin/qc-screener extract 22564119 --refresh                     # re-run, ignore cache

# Notifications (see §2.1 for setup + tiers)
.venv/bin/qc-screener notify --dry-run                               # preview NEW + DROP + 👀 watchlist, no send
.venv/bin/qc-screener notify --scan                                  # send (nightly does this)
.venv/bin/qc-screener notify --scan --no-watchlist                   # skip the 👀 near-miss tier
.venv/bin/qc-screener notify --mark-only                             # absorb backlog silently (no send)

# Dump raw HTML of one URL (useful when a scraper breaks)
.venv/bin/qc-screener dump 'https://www.centris.ca/fr/...../12345678' --out scratch.html

# Re-parse Centris taxes + declared expenses from cached HTML (no recrawl)
.venv/bin/python scripts/backfill_centris_financials.py --dry-run    # count first
.venv/bin/python scripts/backfill_centris_financials.py              # apply (backs up DB)
```

---

## 6. Cache management

Caches are URL-hashed files under `data/cache/<source>/`. Search pages are always fetched live; the asking price is taken from the live search card, and a card/detail price mismatch re-fetches that detail page (max 250/source/night). Detail pages also have a **30-day TTL** (`qc_screener/detail_cache.py`): an older page is re-fetched, capped at **150/source/night**, so about 1/30 of the stock refreshes each night. Bust the cache manually only to force everything at once.

Nuking cache files does NOT touch the SQLite DB. The next crawl re-parses the fresh HTML and upserts back into `listings` (preserving `notified_at` per §5 of storage.py).

### Bust everything (force full re-fetch on next crawl)

```bash
rm -rf data/cache/*/
.venv/bin/qc-screener crawl --source all --full           # ~20 min — re-fetches every page + every listing
```

Pair with `--full` (not `--max-pages 20`): if you're paying the cost of nuking the cache, you want a full walk so every listing gets fresh data AND `last_seen_at` gets stamped.

### Bust one source

```bash
rm -rf data/cache/duproprio/
.venv/bin/qc-screener crawl --source duproprio --full
```

### Bust one listing (targeted — for price-change check on a specific ID)

```bash
.venv/bin/python -c "
import hashlib
url = 'https://duproprio.com/...full-url-here...'
print(hashlib.sha1(url.encode()).hexdigest()[:16])
"
rm data/cache/duproprio/<that-hash>.html
.venv/bin/qc-screener crawl --source duproprio --max-pages 1   # search page 1 will re-fetch the listing detail
```

Note: this only works if the listing is still on page 1 of the search results. If it has scrolled off, run `crawl --source duproprio --full` after the `rm` instead.

---

## 7. Sources & cadence

| Source         | Type            | Catalog size       | Throttle | Cadence (auto unless noted) |
|----------------|-----------------|--------------------|----------|-----------------------------|
| DuProprio      | HTML scrape     | ~456 plex          | 3 s      | nightly (§11)               |
| ProprioDirect  | JSON API + HTML | ~225 multiplex     | 3 s      | nightly (§11)               |
| Centris        | XHR + HTML      | ~4,000 plex        | 4 s      | nightly (§11)               |
| Kijiji rents   | NEXT_DATA scrape| ~11,400 rentals/QC | 4 s      | weekly (§11, Sun)           |
| LogisQuébec    | sitemap + HTML  | ~8,200 apartments  | 3 s      | monthly (manual)            |
| Registre foncier| CC-BY CSV       | ~15K rows agrégés  | n/a      | weekly (§11, Sun; `--force`)|
| SCHL / StatCan | CSV (StatCan)   | 40 QC centres      | n/a      | weekly (§11, Sun; `--force`)|

Source modules: `qc_screener/{duproprio,proprio_direct,centris,kijiji,logisquebec,registre_foncier,schl}.py`.

**Centris parser fixes (2026-08/09) — audit after each Centris redesign:** two selectors had silently broken and were re-fixed from cached HTML (no recrawl) via `scripts/backfill_centris_financials.py`:
- **Taxes** (Aug): matched only the *old* markup → now BEM-aware (`_taxes` / `_bem_yearly_rows`), ~97% coverage; feeds the `known_taxes` NOI branch. Also captures `Listing.declared_expenses` (itemized *partial* opex — energy/insurance/snow, excludes taxes/mgmt/reserves; **not** a total, shown in the Analyseur).
- **Descriptions** (Sep): `div[itemprop="description"]` → `div.remarks-text`; was captured on only 4% of Centris → now 94%. This is the **prerequisite for the LLM extraction** (`revenue_basis` / `deal_flags`) — no description, no flags.

---

## 8. Streamlit — tabs and what they do

`.venv/bin/streamlit run streamlit_app.py` → http://localhost:8501

**Sidebar global filter:** the "📍 Filtre géographique" slider (default from `LocationFilter.max_km` in `config.py`, currently 100 km) applies to every tab. Toggle "Inclure annonces sans coordonnées" to include listings whose lat/lon couldn't be extracted. The sidebar "Annonces actives" metric shows active count (delisted total in its tooltip). See §4 for full details.

| Tab                  | What it shows                                                   |
|----------------------|-----------------------------------------------------------------|
| 🏠 Aperçu            | Catalog totals (in-radius), top-5 by prix/éval and MRB          |
| 🔍 Annonces          | Filterable table (source, units, price, distance), Lépine badge, Δ prix 30j, **cap implicite + cap fondé + écart vs marché** cols, **🚩 Situation** col (LLM deal-flags), "sous le marché de cohorte" filter |
| 🗺️ Carte             | OpenStreetMap with all geolocated listings, colorable by metric |
| 💎 Aubaines          | Scatter prix/éval × MRB, Lépine sweet-spot shaded; same cap/écart cols |
| 📊 Analyseur de deal | Pick a listing (PD→Centris cross-posted twins appear once, Centris preferred — see `twins.py`), slide offer/financing/unit-mix → live projection (incl. **Rattrapage des loyers** TAL ramp slider when stabilized > listed revenue); mini price-history chart; **🏷️ Valorisation** section (fundamental cap band + **cap fondé** cohort benchmark on underwriter opex + **NOI vendeur vs souscripteur** bridge (seller-style NOI → vacancy/mgmt/maintenance/reserve → underwriter NOI, "prix justifié au cap du vendeur", cohort cushion; also a panel in `analyze-deal`) + prix cible @ TGA + DSCR "valeur bancable" + comparables + reconciliation); **🧾 Dépenses déclarées** panel (Centris itemized partial opex); **🚩 red banner** when the listing is a teardown/project/pro-forma (excluded, metrics unreliable) |
| 🏘️ Loyers            | Cohort medians + box-plots                                      |
| 📡 Signal régional   | Registre foncier: ratio distress + YoY transfers per region + price YoY / projection appreciation |
| 📖 Méthode           | Lépine vocabulary explainer, incl. the two valuation methods    |

Data refreshes when the SQLite file changes. Reload the browser tab after a crawl.

---

## 9. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `qc-screener: command not found` | venv not active or not installed | `cd ~/projects/real-estate-quebec-tool && .venv/bin/pip install -e .` |
| `Annonce <id> introuvable` from `analyze-deal` | Listing not in DB | Run `crawl` first |
| Aubaines chart axes look broken | Garbage placeholder values in DB | Look in §6 to bust the offending source's cache, then re-crawl |
| Streamlit shows old data after crawl | Browser cached the page | Hard refresh (⌘⇧R on macOS) |
| Kijiji crawler returns 0 listings | They updated their Next.js shape | `dump` a search URL and inspect `__NEXT_DATA__` |
| Centris returns 429 | Throttled by their server | Wait 10+ min, drop max-pages |
| Aucun comparable pour cette ville | No rent-comp cohort meets `min_samples` | Lower `--min-samples` or crawl more rents |
| Tabs show 0 listings but DB has many | Distance filter excluding everything | Bump sidebar "Distance max" slider, or edit `home_lat`/`home_lon` in `qc_screener/config.py` |

---

## 10. Adding a new scraper source

Checklist (so the new source plugs into everything cleanly):

1. New module `qc_screener/<source>.py` exposing `crawl_listings(max_pages, region=None) -> Iterator[Listing]` (and `dump_html`).
2. Register in `cli.py` → `SOURCES` dict.
3. If the source has lat/lon, populate `Listing.lat` / `Listing.lon`.
4. Add a row to the **Sources & cadence** table above.
5. Update the **Daily flow** example if cadence needs adjusting.
6. If it's a NEW *kind* of data (e.g. rent comps from a new portal), also register under `RENT_SOURCES` and expose via `rents fetch --source <name>`.

---

## 11. Automated jobs (launchd)

Two agents run the whole refresh pipeline without you touching anything. Each sends an ntfy.sh push if any step fails.

| Agent | Schedule | Runs | Script |
|-------|----------|------|--------|
| `com.qc-screener.nightly` | Daily **03:00** | crawl `--full` → prune → extract → notify | `scripts/nightly.sh` |
| `com.qc-screener.weekly`  | Sunday **04:00** | rents fetch + `schl refresh --force` + `macro refresh --force` | `scripts/weekly.sh` |

(Weekly is at 04:00 so it never overlaps the 03:00 nightly on the DB.)

### One-time install

```bash
# 1. Create the secrets file (launchd doesn't source ~/.zshrc)
cat > ~/.qc-screener.env <<'EOF'
export NTFY_TOPIC=qc-screener-<your-random-slug>
export ANTHROPIC_API_KEY=sk-ant-...
EOF
chmod 600 ~/.qc-screener.env

# 2. Install BOTH launchd agents
./scripts/install-launchd.sh
```

The installer renders `scripts/com.qc-screener.{nightly,weekly}.plist.template` into `~/Library/LaunchAgents/`, substituting the project path, then `launchctl load`s each. Idempotent — re-run to pick up path or plist changes. It refuses to install if `.venv/bin/qc-screener` is missing or `~/.qc-screener.env` doesn't exist.

### What they run

`scripts/nightly.sh`:
```
crawl --source all --full   # ~20 min (awake); prune, extract, notify follow
prune --days 7              # <1 s
extract --all               # ~15 s + LLM cost
notify --scan               # ~15 s  (includes the 👀 watchlist tier)
```

`scripts/weekly.sh`:
```
rents fetch --source kijiji                                  # market rent comps (province-wide)
rents fetch --source logisquebec --target-gaps --max-listings 300  # fill thin secondary-market cohorts
schl refresh --force          # StatCan vacancy + rent growth  (--force is mandatory)
macro refresh --force         # Registre foncier sales/mortgages/distress  (--force is mandatory)
```
`--target-gaps` auto-finds in-radius cities that have active listings but <5 rent comps and fetches only those from LogisQuébec — self-maintaining, so the secondary markets where the passers actually live (Valleyfield, Sorel, Drummondville…) stay covered. Kijiji is province-wide and starves small towns.

Each step runs independently — a failed step doesn't skip the rest (silent failure is worse than a slightly stale downstream). Overall exit code = failure count.

### Verify + test-run

```bash
# Confirm launchd registered both
launchctl list | grep qc-screener

# Fire one manually right now (does NOT wait for the schedule)
launchctl start com.qc-screener.nightly
launchctl start com.qc-screener.weekly

# Watch the logs
tail -f data/logs/nightly-$(date +%Y-%m-%d).log
tail -f data/logs/weekly-$(date +%Y-%m-%d).log
```

### ⚡ Power conditions (important — this is the #1 failure mode)

The scheduled run only completes cleanly if, at the fire time, the Mac is: powered on, **logged into the GUI session** (locked screen OK; logged out is NOT — agents don't load), and **awake + staying awake** for the run. `nightly.sh`/`weekly.sh` re-exec under `caffeinate -i` to block *idle* sleep once started — but **`caffeinate` cannot override a closed lid** (that sleeps unless in clamshell mode with external display + power), and on **battery** the machine still deep-sleeps in ~45 s cycles. A sleep-fragmented crawl smears a ~20-min run across many hours with a `RemoteProtocolError`/`ReadTimeout` retry storm.
- **For a reliable run: leave the Mac plugged in with the lid open overnight.** A scheduled wake (`sudo pmset repeat wake MTWRFSU 02:55:00`) helps the machine be awake at 03:00.
- Diagnose after the fact with `pmset -g log | grep -E 'Wake|Sleep|DarkWake'` around the run window — repeated DarkWake→Sleep pairs on `Using BATT` = it slept through it.

### Failure notification

If any step fails AND `NTFY_TOPIC` is set, the runner pushes a **high-priority** ntfy notification titled *"qc-screener nightly failed"* listing which steps errored and where the log is. You'll know immediately even if you're not watching.

### Log rotation

`nightly.sh` deletes `data/logs/nightly-*.log` files older than 30 days on each run. `launchd-stdout.log` and `launchd-stderr.log` (launchd's own capture) are append-only and NOT rotated — truncate them manually if they grow (they should stay tiny — everything real goes to the dated log).

### Missed runs (laptop asleep at 03:00)

launchd's `StartCalendarInterval` fires at the next wake-up if the Mac was asleep at the scheduled time. Only one catch-up run happens even if you missed several days. Each step is idempotent so this is safe.

### Disable / uninstall

```bash
./scripts/uninstall-launchd.sh     # unload + remove BOTH plists; keeps ~/.qc-screener.env and logs

# Or temporarily pause one without removing:
launchctl unload ~/Library/LaunchAgents/com.qc-screener.weekly.plist
# Resume:
launchctl load ~/Library/LaunchAgents/com.qc-screener.weekly.plist
```

### Still manual (not in either agent)

- `rents fetch --source logisquebec --max-listings 250` — LogisQuébec rent comps (slow, ~12 min; run monthly by hand — §3). Everything else is now covered by the nightly or weekly agent.

# IDEAS — parking lot for unpursued directions

Suggestions and side-paths surfaced during work but not pursued in the turn they came up. Revisit when picking the next thing to build.

Each entry: a *filed date* (when the idea came up) and, if pursued, a *done date* + one-line of what shipped.

---

## 🔲 To do

### HTTP-layer retry/backoff for transient timeouts *(filed 2026-08-15, Centris done 2026-08-17)*

Transient network drops kept losing work: the 2026-08-15 nightly died mid-crawl on a `ReadTimeout` and skipped ~292 extractions with `Connection error` (Mac asleep); the 2026-08-17 nightly aborted the whole Centris walk on "Server disconnected without sending a response". **Centris retry shipped** (commit `36e3d74`): `_send_with_retry()` wraps both Centris fetches (3 attempts, 2s/4s backoff, transient httpx errors only). Validated on the 2026-08-17 full backfill — 3 `RemoteProtocolError` drops, all recovered, crawl completed (4,005 active).

**Still deferred (no evidence they need it):** DuProprio, ProprioDirect, and `llm_extract` have no retry. They've crawled/extracted cleanly every night — the per-source and per-listing guards already contain their blips, and the launchd job catches up on wake. Add retry there only if one starts failing repeatedly.

### Enable prompt caching on the LLM extractor *(filed 2026-09-21)*

Measured 2026-09-21: extraction costs **~$0.00274/call** on Haiku 4.5, and **prompt caching is not working** — every call shows `cache_read=0`/`cache_write=0`, paying the full ~1,990-token system prompt each time. Cause: **Haiku's minimum cacheable prefix is 2,048 tokens** and our system prompt (`llm_extract.SYSTEM_PROMPT`) is just under it (~1,990). If it cached, per-call drops to ~$0.0011 (~60% off) → recurring ~$1-2/mo instead of ~$2-4/mo. **Do NOT just pad the prompt now** — any prompt edit bumps `SYSTEM_PROMPT_VERSION`, invalidating the ~4,700 already-paid extractions (~$17) and re-charging them all. Only worth doing bundled with a *deliberate* prompt revision we're already paying to re-run: at that point, push the prompt over 2,048 tokens AND add `cache_control` so the batch benefits. Until then, the `--limit 400` nightly guard caps runaway spend. (Also verify the cache_control is actually structured right once over the threshold — `usage.cache_read_input_tokens` should be >0 on calls 2+.)

### Personal Tax Considerations (ex. mortgage payment deductions)


### Polish on existing tools

- **Rent-comp coverage — residual: zero-inventory towns** *(filed 2026-06-19, mostly done 2026-10-12)*
  **Mostly done** (see Done 2026-10-12): normalization fixed + targeted LogisQuébec fill brought every top deal-city to ≥5 comps. **Residual:** ~19 tiny deal-towns (Louiseville, Val-Morin, Saint-Cuthbert, Saint-Gabriel, Yamaska, Massueville…) have **zero LogisQuébec rental inventory** — unreachable from that source. Options: (a) Kijiji city-targeting (needs location-ID discovery — Kijiji URLs are `/b-apartments-condos/<slug>/<locationID>`); (b) cross-city interpolation (nearest-covered-town cohort as fallback); (c) accept the listed-revenue fallback (fine — these are 1-3 deals each). Low priority — the fallback works.


- **Reconcile the two "cap" numbers** *(filed 2026-09-15)*
  Post cap-floor screen, there are two implied caps: the screen's `Metrics.cap_rate` (dynamic SCHL vacancy per city) and the Annonces/Aubaines "Cap impl." column from `valuation.implied_cap_rate` (flat 5% vacancy, standardized). Same listing can show slightly different caps in the table vs. what pass/fail used. Options: (a) switch the catalog column to the screen's `cap_rate` for consistency; (b) keep valuation standardized (it's deliberately assumption-flat for cohort comparability) but label them distinctly. Low stakes, but confusing if noticed.

- **Value-add / rent-reset floor in the screen** *(filed 2026-09-15)*
  Lépine permits value-add plays (buy sub-market rents, reset on turnover). The screen is static-revenue; a listing with high `rent_reset_potential` (LLM-extracted) but a cap just under the floor could be worth surfacing on projected stabilized rents, not current. Overlaps the TAL/régie item (phased reset). Would let the cap floor "see" upside.

- **Deal-analyzer — TAL/régie constraints** *(filed 2026-06-21)*
  Quebec's Tribunal administratif du logement caps rent increases at ~2-4%/year and renters have strong tenure; the rent-reset thesis can only realize as units turn over. Add a `--rent-reset-years` flag (default 1 = immediate, 5 = phased over turnover horizon) that ramps stabilized revenue linearly from listing-reported to target. Refines PAT 1128857-style cases.

### New tools / sources

- **Wire declared expenses into the NOI model (underwriter opex)** *(filed 2026-07-02, premise corrected + partially done 2026-08-20)*
  **PREMISE CORRECTION (2026-08-20):** the original idea assumed listings declare a *total* `annual_expenses` we could drop into the NOI model. They don't. Looked at the actual Centris data: the "Dépenses" section is an **itemized PARTIAL** (Assurances / Électricité / Déneigement / Pelouse / Entretien / Gestion…) that **excludes property taxes** (0/1372 sections contained a tax line — taxes are a separate table), management and reserves. Median declared total ≈ **8% of revenue** (p25 5%, p75 12%) vs. a real operating ratio of ~35-45%. Writing that into `Listing.annual_expenses` (whose contract in `estimate_base_expenses` is *total* opex, first-priority branch) would **inflate NOI by ~30% of revenue** — actively harmful for a buying tool. So we did NOT do that.
  **What shipped instead (see Done 2026-08-20):** the itemized partial is now scraped into a new `Listing.declared_expenses: dict` (Centris; 1,371 listings), displayed in the Analyseur as verifiable components with a "partielles — excluent taxes/gestion/réserves" warning. And the far bigger win in the same data — the Centris **tax** regex was silently broken (matched only the old markup) — was fixed, recovering taxes on ~4,868 listings (coverage 1,148 → 6,016).
  **STILL OPEN — the NOI formula change (needs a user decision, changes their numbers):** build an "underwriter opex" in `valuation.estimate_base_expenses` (single source) = taxes + declared partial + modeled management (% of EGI) + per-door reserve, floored vs. the current ratio. **Double-count trap:** some `declared_expenses` dicts already contain "Gestion/Administration" and "Entretien", so a modeled management/maintenance allowance on top would count them twice — reconcile the declared line labels against the modeled add-ons. Pairs with "Underwriter-NOI normalization" below (same math).

- **StatCan / Teranet HPI for cleaner appreciation** *(filed 2026-07-02)*
  Current Registre foncier appreciation uses weighted band-midpoints (±1pp noise from the >500K band being unbounded). A cleaner alternative: pull the New Housing Price Index (StatCan Table 18-10-0205) or Teranet-NBC HPI by CMA. Would give a proper monthly HPI YoY per CMA. Adds ~1h of work for meaningfully lower noise. Only worth doing if the current signal proves too jumpy in practice.
  **Cross-ref (2026-08-20):** appreciation also feeds the 5/10-yr projection and exit value in the Valorisation reconciliation — cleaner HPI tightens the IRR/exit numbers, not just the macro tab. Same ingestion pattern as the shipped SCHL tables (`schl.py`), so this slots in next to `rent_growth_estimate`/`vacancy_rate_estimate`.

- **Empirical cap-rate benchmark (grounded, absolute)** *(filed 2026-08-20)*
  Follow-on to the Valorisation section. Today `valuation.implied_cap_rate` / `cohort_cap` are computed on *asking* prices under standardized expense assumptions, so the cohort cap ≈ reproduces asking (Montréal median MRB ~19 ⇒ ~2.8% asking caps) — a relative ranking, not a market cap. Two independent upgrades to make it absolute: (a) once real `annual_expenses` land (above), the per-listing cap stops being a monotone transform of MRB and the cohort median becomes a genuine expense-grounded asking cap; (b) a **transaction** cap needs sold-price × revenue on the *same* property — see next item. Until (a) or (b), keep labeling it "signal relatif" as the UI already does.

- **Transaction-cap benchmark — join Registre foncier sales to listing revenue** *(filed 2026-08-20)*
  The only path to a *true* market cap rate (NOI ÷ actual sale price, not asking). Registre foncier has sale prices but no revenue; our listings have revenue but only asking. Join them on the property: match a sold record to its most recent listing by address/lot number + close date shortly after delist. Even a few hundred matches/yr would yield real transaction caps by region×size, which would (1) anchor the Valorisation "fundamental value" to something transactional and (2) quantify the asking-vs-sale gap (how much QC multiplexes actually trade below ask). Hard part is the address/lot fuzzy join; `registre_foncier.py` + `Listing.address`/`postal_code` are the raw material. High value, multi-day effort.

- **Underwriter-NOI normalization (broker NOI vs real NOI)** *(filed 2026-08-20)*
  Sellers quote NOI excluding management and capex reserves; Lépine underwrites *with* them. Add a normalization layer that, from declared revenue/expenses, produces an "underwriter NOI" = declared − (management % of EGI) − (per-door annual reserve), surfaced next to the seller's implied NOI in the Analyseur. Directly strengthens Valorisation: the gap between broker-NOI cap and underwriter-NOI cap is exactly the padding to negotiate out. Cheap once real `annual_expenses` exist; until then it's applied on top of the ratio estimate. Related to the mixed-use `market_undercounts` flag already in the Analyseur.

- **Parse the *itemized* financial detail table, not just the total** *(filed 2026-08-20, Centris capture done 2026-08-20)*
  **Done for Centris:** `Listing.declared_expenses: dict` now stores the itemized line items (Assurances / Électricité / Déneigement / Pelouse / Entretien / Gestion…) from the BEM financial table, shown in the Analyseur. **Still open:** (a) ProprioDirect — its expenses aren't in a structured table (the "dépense" hits were nav artifacts / prose), so needs a different extraction or LLM pass; (b) the *use* of the line items — per-line sanity checks (flag when a seller total omits insurance/management), and feeding them into NOI. Both (b) items overlap with "Wire declared expenses into the NOI model" and "Underwriter-NOI normalization" above.

- **General assistant — the third tool** *(filed 2026-06-18)*
  Q&A surface that knows Lépine's method and the user's deal context. Useful once enough structured data flows through the screener and analyzer to ground answers.

- **Densification / zoning-arbitrage angle** *(filed 2026-06-18)*
  Scan municipal urbanism documents to identify properties where zoning changes could unlock value. Off-target for vanilla Lépine but a genuinely different alpha source. Stack reference: `rhanka/radar-immobilier`.

---

## ✅ Done

### 2026-10-12

- **Mixed-use: LLM flag instead of the >$42k/door heuristic** *(filed 2026-09-21, done 2026-10-12)*
  The valuation cohort filters and the Analyseur now detect mixed-use (commercial + residential) via the LLM `commercial_mixed_use` deal_flag, with the >$42k/door heuristic kept as a fallback/outlier guard. New `is_mixed_use` column = flag OR heuristic. The flag catches **26** genuine mixed-use buildings with modest commercial rent that the heuristic missed (<$42k/door); the heuristic still guards 143 rev/door outliers (un-extracted + data errors, e.g. the $2.6M/$3.2M "deals" with no description). Added an Analyseur 🏬 banner — mixed-use is NOT excluded from passers, but its per-door metrics include commercial rent (inflated), so underwrite the commercial lease separately. Banner respects the LLM (shown on the flag, or on the heuristic only when un-extracted — never contradicts a "résidentiel" read). Commit `541a160`.

- **Rent-comp coverage for secondary markets** *(filed 2026-06-19, done 2026-10-12)*
  The market-rent auto-fill was blind for non-Montréal deals — the passers live in Valleyfield/Sorel/Drummondville, which had 0-2 comps. Root causes were TWO normalization bugs, not just scarcity: (1) `normalize_city` only canonicalized ~60 hardcoded cities and returned everything else RAW, so a Centris slug (`sorel-tracy`) and a comp title (`Sorel-Tracy`) never converged — comps missed even where they existed. Fixed with St-/Ste-→Saint-/Sainte- expansion + a deterministic fallback (accent-strip + title-case + lowercased connectors). (2) **149 in-radius listings** normalized to an empty MTL/Laval **borough** cohort (Rosemont, Mercier-Hochelaga, Plateau, Chomedey…) instead of the parent city's 486 comps — added a borough→city map (commit `3eb8525`). Then a **targeted LogisQuébec crawl**: new `crawl_rent_comps(cities=…)` + `rents fetch --cities <slugs>` (filter sitemap by city slug, fetch all not a sample) + `--target-gaps` (auto-find in-radius cities with <5 comps; self-maintaining). Wired `--target-gaps` into `weekly.sh` so cohorts stay fresh. **Result: comps 882 → 1,062; every top-7 deal-city now ≥5 comps** (Drummondville 1→8, Valleyfield 2→12, Sorel 2→15, Saint-Hyacinthe 4→22, Granby 7→57, Saint-Jérôme 2→24). Commits `76599db`, `3eb8525`. Residual (tiny zero-inventory towns) filed in To-do.

### 2026-10-11

- **Cache-prune — reclaim disk from delisted/orphaned listing HTML** *(filed + done 2026-10-11)*
  The per-listing HTML cache (`data/cache/{centris,duproprio,proprio_direct}/`) has no TTL and had grown to ~5 GB (4 GB Centris). `scripts/prune_cache.py` deletes HTML for listings delisted ≥60 days or orphaned (no DB row references them), keeping all active + recently-delisted. **Deliberately keeps DB rows + `price_history`** (tiny ~40 MB, and preserves the final asking price of sold listings — the raw material for the transaction-cap benchmark idea). `--dry-run` + a <100-active-listings safeguard. Wired into `nightly.sh` after notify. First run reclaimed 0.97 GB (1,562 files; 4.9 → 4.0 GB). Commit `a03ec4b`. (Also note: the earlier `extract --limit 400` nightly spend-guard, commit `4cc9fe6`, after the ~$17 cache-bust re-extraction surprise.)

### 2026-09-21

- **LLM flags non-income listings (teardown / project / pro-forma) → excluded from screen** *(filed + done 2026-09-21)*
  Fire-damaged teardowns and unfinished projects carry a nominal `annual_gross_revenue` that's fiction, so they topped the cap ranking (the 12-14% "deals" were all artifacts). The LLM extraction now reads the description and returns `revenue_basis` (actual/potential/none/unknown) + `deal_flags` (fire_damage, teardown, land_value_only, project_to_complete, under_construction, new_construction, major_renovation_required, not_habitable, commercial_mixed_use). `screen()` gained an `income_real` gate: revenue_basis in {none,potential} or a disqualifying flag ⇒ excluded from pass (kept visible + flagged, not notified); not-yet-extracted stays eligible; mixed_use/new_construction/major_reno are flagged but NOT auto-excluded. `apply_to_listing` no longer promotes pro-forma revenue into `annual_gross_revenue`. Streamlit: 🚩 Situation column (Annonces) + red banner (Analyseur). Verified live on Haiku (19815324 fire, 12581613 project, 25371019 teardown all → revenue_basis=none).
  **PREREQUISITE FIX (was the real blocker):** the Centris **description** selector had silently broken — captured on only **4%** of listings (183/4,339); Centris moved `div[itemprop=description]` → `div.remarks-text`. Without descriptions the LLM had nothing to read. Fixed the selector (old as fallback) and backfilled from cache (no recrawl): **4% → 94%** (6,033 recovered). Same failure pattern as the tax-markup bug — worth a periodic audit of Centris selectors after their redesigns.

### 2026-09-15

- **Screen on asset quality: cap-rate floor + real-financing gate** *(filed 2026-08-29, done 2026-09-15)*
  Reworked the screen for a capital-unconstrained buyer (user has $6M+, can flex down payment — so a cashflow-per-door gate is gameable by delevering). Added a **leverage-independent `min_cap_rate` floor** (TGA = NOI/price, 5.5%) as the primary quality filter, tuned the reference financing to the real profile (down 20→25%, rate 5.5→5.0%, amort 25→30yr), and made `compute_metrics` use **dynamic per-listing** assumptions (expense ratio by units/age, SCHL vacancy by city, taxes-floor NOI via `valuation.estimate_noi` — single-source). `schl.load_rates`/`load_rent_growth` memoized (lru_cache) since compute_metrics now runs per-listing (was timing out without it). In-radius pass 24 → 57, now filtered on yield ≥5.5%. **Rate decision:** screen at a stable 5.0% (not live-prime 4.45% — you don't borrow amortizing multi-unit at bare prime); flagged CMHC MLI Select (~4%, 40-50yr amort, low down) as a real portfolio lever, deal-specific so not the default. **Watchlist redefined** cap-based: since the 5.5% floor > 4.83% cashflow-breakeven cap, the old cashflow near-miss band went empty; now 👀 = passes all but the TGA floor, cap in [floor−0.5pt, floor) (~28), body shows the target-cap price. Remaining open (see To-do): value-add/rent-reset floor; reconciling the two "cap" numbers (screen `cap_rate` uses dynamic vacancy; the Annonces `implied_cap` column from `valuation` uses flat 5%).

### 2026-08-29

- **Watchlist notification tier (👀 near-miss Lépine)** *(filed 2026-08-29, done 2026-08-29)*
  Second low-priority ntfy channel for listings within radius that pass MRB + prix/éval + units but fail ONLY on cashflow, marginally (cashflow in [floor, 0), `NotifyConfig.watchlist_cashflow_floor = -75` $/door/mo → 12 candidates @ 100km on 2026-08-29). Body shows the **break-even price** (`CF≥0 à ~X$, -Y%`), which is the graduation/negotiate price since MRB & prix/éval only improve as price drops. Separate `watchlisted_at` gate (schema migration; survives crawls via the existing ON CONFLICT DO UPDATE — verified) so a graduation to full pass still fires the real NEW alert (`notified_at` stays NULL); mark-by-kind (`_mark`) so a watch never sets `notified_at`. `notify --watchlist/--no-watchlist` (default on → nightly unchanged). Graduation test (near-miss→watch→re-crawl-survives→price↓→NEW→silent) all green. Motivated by the funnel analysis in the To-do item "Tune the notify cashflow gate". Backlog of 12 left for the nightly to send (user's call). Also fixed the Streamlit sidebar to show "Annonces actives" (4,927) with total (6,524) in tooltip — was showing raw total incl. delisted.

- **Automate the weekly auxiliary refreshes** *(filed 2026-07-31, done 2026-08-29)*
  Added a second launchd agent `com.qc-screener.weekly` (Sunday 04:00, after the 03:00 nightly so they never contend on the DB) running new `scripts/weekly.sh`: `rents fetch` + `schl refresh --force` + `macro refresh --force`. Mirrors `nightly.sh` (caffeinate re-exec, env sourcing, per-step guards, `weekly-YYYY-MM-DD.log` with 90-day rotation, ntfy failure alert at default priority). `install-launchd.sh` / `uninstall-launchd.sh` generalized to loop over both labels; new `scripts/com.qc-screener.weekly.plist.template`. Test-ran end-to-end via `launchctl start` → "Weekly OK — all steps succeeded". Chose weekly (not monthly) for all three per user; the feeds are cheap (a few CSVs + 3 Kijiji pages).
  **⚠️ `--force` gotcha (the reason these were silently stale):** `schl refresh` and `macro refresh` SKIP the download when the cache CSV already exists (`if path.exists() and not force`) — they print "ok" + row counts from the *stale* file, so a plain `refresh` looks like it worked but changes nothing. `--force` is mandatory to actually re-download; `weekly.sh` hard-codes it (documented in its header). Found because a manual refresh reported success but the CSV mtimes stayed at 2026-06-21 / 07-02.

### 2026-08-20

- **Fix silently-broken Centris tax extraction + scrape declared expenses** *(filed 2026-07-02, done 2026-08-20)*
  While starting the `annual_expenses` scrape, found the Centris **tax** parser had been silently failing: `_tax_yearly` matched only the OLD markup (`financial-details-table-yearly`, 418 fixtures) but Centris migrated to a BEM structure (`financial-details-table--yearly` under `<h4 class="financial-details-table-section-title">`, 4,988 fixtures, 0 overlap). New `centris._bem_yearly_rows` slices a financial section (Taxes / Dépenses) and reads its yearly table; `_taxes()` tries BEM then falls back to the old regex, with a <10$ placeholder floor (sellers enter "1"). Offline backfill (`scripts/backfill_centris_financials.py`) re-parsed all 5,398 Centris pages from `raw_html_path` cache (no recrawl), patching only tax + expense fields, DB backed up to `screener.db.bak-20260820-financials`. **Result: taxes 1,148 → 6,016 (97%); grounded-NOI tier (revenue+taxes+units) 948 → 5,752 (6×).** Directly strengthens Valorisation — nearly every listing now uses the tested `known_taxes` branch in `estimate_noi` instead of a flat ratio guess. Also added `Listing.declared_expenses: dict` (itemized partial opex, 1,371 listings) surfaced in an Analyseur expander. NOI-formula wiring of the declared partial deliberately deferred (see To-do — needs a user call). Premise correction logged there too.

- **Deal-analyzer — Valorisation section (fundamental + comps)** *(filed 2026-08-20, done 2026-08-20)*
  New "🏷️ Valorisation" block in the Analyseur implementing Lépine's two valuation methods (commit `3aa52aa`). **(1) Fundamental / income:** direct-cap `V = NOI/TGA` shown as a *band* across the cohort's p25/median/p75 cap (region × unit-bucket), plus a "prix cible @ TGA cible" (default 7%) for the disciplined buy price, plus a DSCR "valeur bancable" with the inversion "mise de fonds requise au prix demandé", plus "cap implicite au prix demandé" with cohort percentile. **(2) Comparables:** median MRB / prix-porte / prix-éval of the cohort applied to the subject. Plus a reconciliation table (asking vs each method, % écart, fourchette verdict). **Catalog-wide:** `Cap impl.` + `Écart vs marché` columns in Annonces & Aubaines, and a "sous le marché de cohorte" filter. **Architecture:** new `qc_screener/valuation.py` is the single source of truth for NOI (`estimate_noi`/`estimate_base_expenses`); `analyzer._snapshot` now calls it, so projection year-1 NOI == valuation NOI (prevents a repeat of the Aubaines-vs-Analyseur split-brain bug). Implied cap returned raw, clipped once in `cap_stats` ([1%,15%]) for countable truncation; mixed-use (>42k$/door) excluded from cohorts. **Honest limitation that drove the follow-on ideas:** all caps are on *asking* prices under standardized expense ratios (no real expenses), so it's a **relative** cohort signal, not transactional value — see the raised-priority `annual_expenses` scrape + the new empirical/transaction cap-benchmark items in To-do.

### 2026-08-16

- **Automation initiative — nightly refresh + push notifications (went live)** *(filed 2026-07-02, code shipped 2026-07-31, live 2026-08-16)*
  All 6 steps of the automation initiative shipped and the nightly is now installed and running. Steps: schema (`is_active`/`last_seen_at`/`notified_at`/`last_price_notified` + `price_history` table), `crawl --full`, `prune`, price-history/drop-detection, `notify --scan` (ntfy.sh push for NEW passers + DROP events), and launchd nightly wiring (`scripts/nightly.sh` + `com.qc-screener.nightly.plist.template` + `install-launchd.sh` + `uninstall-launchd.sh` + RUNBOOK §11). Nightly at 03:00 runs `crawl --full && prune --days 7 && extract --all && notify --scan`, continuing past step failures so a broken crawl doesn't silence the notify. (`--full` = 200-page budget per source, auto-stopping on the first empty page, so it walks each source's *entire* catalog nightly — ~456 DuProprio, superseding the old "15-page crawl" limitation.) Secrets sourced from `~/.qc-screener.env`; logs to `data/logs/nightly-YYYY-MM-DD.log` (30-day rotation); failure alert pushed via ntfy.sh (high priority). Missed runs (Mac asleep) catch up on next wake — every step is idempotent.
  **Go-live setup (2026-08-16):** private ntfy topic generated (`openssl rand -hex 8`) + subscribed on phone; `~/.qc-screener.env` written (`chmod 600`) with topic + `ANTHROPIC_API_KEY` (verified valid + billing active via a minimal messages call); backlog absorbed with `notify --mark-only` (54 listings) so only genuinely-new listings/drops fire; launchd agent loaded + verified (`launchctl print`, scheduled 03:00). The first test-fire ran end-to-end and surfaced **4 bugs, all fixed + pushed**: (1) `17745a4` ntfy crash on accented/emoji titles — HTTP headers are latin-1 only → switched to ntfy's UTF-8 JSON API; (2) `a92ed9b` launchd installer false-FATAL — `launchctl list | grep -q` gave launchctl a SIGPIPE (141) that `pipefail` turned into failure → query the label directly; (3+4) `0de3237` extract aborting the whole batch on `float(None)` (apply/persist were outside the loop's try) and crawl aborting all sources on one `ReadTimeout` → per-listing and per-source guards. Real-path proof: the run delivered 4 correct notifications (1 drop + 3 new passers, accents/emoji intact). Final sign-off = first fully clean scheduled run (watch `nightly-2026-08-17.log`).

- **Automate deletion of sold / no-longer-available listings (now fully automated)** *(filed 2026-07-02, storage+pruner 2026-07-30, automated 2026-08-16)*
  Storage layer + pruner shipped. `listings` gained `is_active` + `last_seen_at`; `crawl` (esp. `--full`) stamps `last_seen_at` on every seen listing; `qc-screener prune --days 7` soft-deletes actives whose `last_seen_at` is stale, with two safeguards (refuses if >50 % of actives have NULL `last_seen_at`, or if the most recent crawl itself is older than the window). CLI screener (`run`, `value`) excludes pruned rows by default (`--include-inactive` to include); Streamlit hides them by default (sidebar toggle). Resurrection is automatic — a listing reappearing in a later `crawl --full` flips back to `is_active = 1`. **Now runs untouched** via the launchd nightly (Step 6, above).

- **Detect sold / off-market listings — investigated, common case already handled** *(filed 2026-08-15, closed 2026-08-16)*
  Filed after a "sold" sainte-marguerite listing pinged the phone. Investigation showed the filed premise (a sold listing "stays published with a sold badge") was wrong for the actual listing, and the common case is already covered:
  - **The real culprit was `centris/18658459`** (not `15343216`, a different, active sainte-marguerite-du-lac listing that got conflated). Its DB row: `is_active=0`, `last_seen_at=None` — i.e. **already pruned**.
  - **A sold Centris listing delists**: it drops out of search → crawl stops seeing it → `prune --days 7` marks `is_active=0`. Its detail page 302-redirects to `…?listingnotfound=<id>` showing "Cette propriété n'est plus disponible."
  - **The nightly ordering already protects notify**: crawl → prune → extract → notify, and `notify --scan` only scans `is_active=1`, so a sold/delisted listing is deactivated *before* notify runs. The observed ping was a **one-time backlog artifact** — 18658459 was pre-automation backlog, notified by a manual `notify --scan --limit 1` test *before* the first crawl/prune cycle removed it. Won't recur in steady state.
  - **Residual gap (small, deferred):** a listing *sold-but-still-listed* (conditional sale / accepted offer still shown). Centris renders that badge client-side via JS (`badge-sold`/`badge-under-agreement` exist only in CSS; the server-rendered `badges-container` carries just a `d-none` hidden badge). Detecting it would need reverse-engineering Centris's status XHR — brittle, rare payoff. Cheap fallback if it ever matters: a manual `mark-sold <id>` CLI flag setting `is_active=0`. DuProprio already filters sold at search (`-vendu-` URL skip, `duproprio.py:74`).

### 2026-07-02

- **Streamlit Analyseur — expander with the 4 dynamic-default sliders** *(filed 2026-07-02, done 2026-07-02)*
  Added a "🎛️ Hypothèses de projection (défauts dérivés)" expander INSIDE the Analyseur tab (not the sidebar — sliders need per-listing dynamic defaults to work coherently). Four sliders (apprec, vacance, rent growth, expense ratio), each seeded from the same lookup as the CLI (`registre_foncier.region_appreciation_estimate`, `schl.vacancy_rate_estimate`, `schl.rent_growth_estimate`, `analyzer.estimate_expense_ratio`), with the source label shown as caption ("SCHL Montréal 2025", "Registre foncier Laurentides 12mo", etc.). Slider keys are namespaced by `sid` so switching listing resets the values to the new listing's regional defaults.

- **Smarter expense ratio (Lépine tiered + age adjustment)** *(filed 2026-07-02, done 2026-07-02)*
  New `analyzer.estimate_expense_ratio(units, year_built) -> (ratio, label)` implementing Lépine's own book progression: ≤6 units 40%, 7–12 35%, 13–24 30%, 25+ 27%, plus small age adjustments (pre-1980 +3pp, post-2010 −2pp), capped [25%, 50%]. CLI `analyze-deal` gained `--expense-ratio` (–1 = auto, positive % = override); Hypotheses panel prints the source. Also fixed a coherence bug: the "taxes + 25%" branch had a hardcoded 25% that was tied to the old 40% default — now derives non-tax portion from `expense_ratio - 15pp`, so the two branches move together when the ratio changes. **Not pursued: empirical from DB** (was the original plan). 0 of 861 listings have `annual_expenses` populated by our scrapers, so the empirical cohort has no data. Filed separately (below) as a prerequisite.

- **Dynamic rent growth from SCHL rents (analyzer)** *(filed 2026-07-02, done 2026-07-02)*
  Extended `qc_screener/schl.py` to also ingest StatCan Table 34-10-0133 (average rent by centre × bedroom × structure type). Filtered to "Row and apartment structures of 3 units and over" (matches Lépine multi-loger scope), averaged across bedroom types per (city, year), then computed a 3-year CAGR per city — smooths the 2024–2025 QC rent-shortage spike into something projectable. Function `rent_growth_estimate(city)` reuses the same satellite→CMA mapping as vacancy. Current CAGRs: Montréal +9.5%, Sherbrooke +9.6%, Trois-Rivières +15.5% (fastest CMA), Saguenay +2.8%, provincial median +8.5% (vs. old flat 2.5%). CLI `analyze-deal` gained `--rent-growth`; Hypotheses panel prints the source. **Bug caught & fixed:** initial `load_rates()` iterated every cached CSV including rents.csv (dollars), mixing rent $ into the vacancy dict — split by table_id.

- **Dynamic vacancy rate from SCHL/StatCan (analyzer)** *(filed 2026-07-02, done 2026-07-02)*
  New source module `qc_screener/schl.py` pulling StatCan Table 34-10-0127 (vacancy by RMR — Montréal 3.3%, Québec 2.6%, Sherbrooke 2.5%, Trois-Rivières 2.7%, Ottawa-Gatineau 4.6%, Saguenay 2.6%) and Table 34-10-0132 (vacancy by AR — 30 smaller centres). Both tables merged into a single `{city_norm: (year, rate)}` map covering 40 QC centres, plus a `SATELLITE_TO_CMA` table so Laval/Longueuil/Brossard inherit Montréal's rate, Lévis inherits Québec's, etc. Function `vacancy_rate_estimate(city)` returns `(fraction, source_label)` with fallback to province-wide average (~1.69%). CLI `analyze-deal` gained `--vacancy` (–1 = auto, positive % = override), Hypotheses panel shows the source. Deal 22564119 Saint-Hippolyte (no direct entry) now uses 1.69% instead of 5% — cashflow gains ~$1.5K/yr just from that change.

- **Dynamic appreciation from Registre foncier (analyzer)** *(filed 2026-07-02, done 2026-07-02)*
  Replaces the hardcoded `annual_appreciation=2.5%` with a region-specific YoY derived from `ventes_par_prix` band-share drift. Method: weighted midpoint per (region, 12-mo window) using band midpoints ($175K / $375K / $700K), YoY change = appreciation proxy. Added `price_proxy_recent`, `price_proxy_prior`, `price_yoy_pct` to `region_stats()` and a `region_appreciation_estimate(region_name)` helper. CLI `analyze-deal` now accepts `--appreciation` (–1 = auto-detect regional; positive % = override), and the Hypotheses panel prints which source was used. Current 12-mo signal: Mauricie +10.2%, Abitibi +8.1%, Laurentides +6.4%, Montréal +3.1% (vs. the old flat 2.5%). Deal 22564119 Saint-Hippolyte (Laurentides) now uses +6.4% instead of +2.5%. **Known limitation**: band 3 (>500K) is unbounded, so the midpoint anchor of $700K is a heuristic — the YoY has ±1pp of noise. See "SL slider for override" (below in To do). Reason we didn't use a cleaner source (StatCan HPI / Teranet): keeps everything from data we already ingest; can upgrade later.

### 2026-06-22

- **LLM extraction of structured fields from description** *(filed 2026-06-18, done 2026-06-22)*
  `qc_screener/llm_extract.py` calls Claude Haiku 4.5 (`claude-haiku-4-5-20251001`) with a French few-shot system prompt (cached via `cache_control: ephemeral`) and extracts: `per_unit_rents`, `per_unit_sizes`, `total_annual_revenue`, `renovations_done`, `renovations_needed`, `units_occupied`, `vacant_unit_notes`, `seller_motivation`, `rent_reset_potential` (low/medium/high/unknown), plus a `confidence` score. Results cache to `data/cache/llm_extract/<sha-of-desc>.json` so re-runs are free. CLI: `qc-screener extract <id>`, `extract --all --source centris --limit N`, `--refresh` to bust. `analyze-deal` and the Streamlit Analyseur tab now auto-prefer the LLM-extracted rents (rents × 12) over cohort medians when available. Streamlit Analyseur tab shows a "🤖 Faits extraits" panel with per-unit rents, rent-reset potential emoji, renos done/needed, seller motivation, and the confidence score. Requires `ANTHROPIC_API_KEY` env var. Estimated cost: <$1 for the full ~700-listing catalog.

- **Listing description extraction** *(filed 2026-06-22)*
  Added `Listing.description` and wired the full text capture across all three sources. DuProprio + ProprioDirect pull from the JSON-LD `description` field (unescaped); Centris from `div[itemprop="description"]`. Coverage: DuProprio 159/159, ProprioDirect 236/238, Centris 284/306. Useful for Streamlit display and as the input for the future LLM-based per-unit-rent extraction.

- **Characteristics dict — ProprioDirect** *(filed 2026-06-22)*
  Extended PD's regex-based label/value extraction to capture flexible characteristics (Équipement, Sous-sol, Toiture, Zonage, Garage, Revêtements, etc.). 236/238 coverage. Symmetric with DuProprio + Centris.

- **DuProprio characteristics — selector bug fix** *(filed 2026-06-22)*
  selectolax's `row.css("div")` returns the outer container plus the inner label/separator/value divs (4 total, not 3). Switched to `divs[1]` for label / `divs[-1]` for value, which makes the characteristics dict actually usable instead of garbled "Prix demandé534 900 $" composite keys.

- **Kijiji extras (parking, date dispo, amenities)** *(filed 2026-06-22)*
  Added `RentComp.characteristics: dict[str, str]` and populated from each ad's `attributes.all` Apollo entries (`numberparkingspots`, `dateavailable`, `petsallowed`, `yard`, `hydro`, `visualaids`, etc.). Improves rent-comp matching quality once we wire features-based filtering.

- **Ventes par plage de prix (Registre foncier)** *(filed 2026-06-21)*
  Found the band labels in the Données Québec XLSX summary workbook (only 3 codes: 1=<250K, 2=250K-500K, 3=>500K) and hardcoded them as `registre_foncier.PRICE_BANDS`. `region_stats()` now returns `share_band1/2/3` (price-band share of recent sales) + `share_band1_yoy_pp`. CLI `macro regions` and the Streamlit Signal régional tab both surface these new columns. **Concrete Lépine insight**: regions where >40% of recent sales are under $250K (Gaspésie 75%, Bas-Saint-Laurent 59%, Saguenay-LSJ 49%, Chaudière-Appalaches 48%, Abitibi 47%, Mauricie 43%) are where his entry-price range matches market reality — natural hunting grounds for first multilog.

- **Capture taxes municipales + scolaires** *(filed 2026-06-21)*
  Added `Listing.municipal_tax` + `Listing.school_tax` and wired extraction across all three buying sources. Centris pulls from `.financial-details-table-yearly`; ProprioDirect from labelled rows; DuProprio from the Desjardins mortgage calc's "Sommaire des dépenses". Coverage: PD 237/238, Centris 294/300, DuProprio 152/159. `analyzer.DealInputs.known_taxes` now feeds the expense model — when present, base expenses = `taxes + 25% of revenue` (rather than the flat 40% guess). Saint-Hilaire 22564119 shifted NOI $19K → $20.5K, TGA 4.95% → 5.34%, cashflow –$86 → –$44/porte. Streamlit Annonces table + analyzer caption surface the values.

- **Évaluation Terrain vs Bâtiment** *(filed 2026-06-21)*
  Added `Listing.eval_land` + `Listing.eval_building`. PD + Centris expose both (PD: 229/238, Centris 288/300, with the `Bâtiment` HTML-entity bug `&#xE2;` discovered and fixed via `html.unescape`); DuProprio shows only the aggregate so it stays None for that source. Streamlit Annonces table shows `land_share = eval_land / municipal_evaluation`, useful for spotting densification candidates (high land share).

- **Date posted** *(filed 2026-06-21)*
  Added `Listing.date_posted`. ProprioDirect has it in the search API (`inscriptionDate`) and we now parse it: 238/238 covered. DuProprio + Centris don't expose listing date in the public detail HTML; left at None.

- **Characteristics dict (flexible)** *(filed 2026-06-21)*
  Added `Listing.characteristics: dict[str, str]` to capture all the side fields we don't want as first-class columns (heating type, parking count, certificat de localisation, lot area, etc.). DuProprio + Centris populate it from their characteristic-row sections (159 + 300 listings respectively). ProprioDirect wiring deferred.

### 2026-06-21

- **Weight macro signal into the `value` ranking** *(filed 2026-06-21)*
  `qc_screener/regions.py:normalize_region()` maps slug/free-text region labels (DuProprio slugs like `monteregie-rive-sud-montreal`, ProprioDirect names, Centris title segments) to the 17 canonical admin regions of QC used by the Registre foncier. `value` CLI now defaults to a macro-weighted score: `price_to_eval × (1 + α·yoy_transferts − β·ratio_distress)` with α=0.02, β=1.0 (tunable, `--no-macro` disables). Centris detail-parse also now extracts region from the page `<title>`. Result: Montréal listings dominate the new top-10 thanks to 6.31% distress + –4% YoY tail-wind.

- **Deal-analyzer polish** *(filed 2026-06-20)*
  Major upgrade in `qc_screener/analyzer.py`:
  - **Year-by-year projection** over a configurable horizon (default 10 years) instead of just Y1+Y5.
  - **True IRR 5 ans** via Newton's method, including the simulated exit (sale at year 5: value × (1−sell_costs_pct) − loan_balance − VTB).
  - **Quebec welcome tax** (taxe de bienvenue / droits de mutation) computed per-listing via the standard 0.5/1.0/1.5% provincial brackets — replaces the old flat 2.5% closing cost.
  - **CMHC premium** auto-added to the mortgage principal when MdF < 20% (4 logements et moins): 5%→4.0%, 10%→3.1%, 15%→2.8%. Skipped for 5+ units (commercial CMHC out of scope).
  - **Sensitivity matrix** (price × stabilized revenue grid) exposed in the Streamlit Analyseur tab with a 7×7 heatmap colorable by IRR / cashflow / TGA.
  Streamlit Analyseur tab now shows year-by-year table, cashflow line chart, capital breakdown with welcome tax + SCHL, and the sensitivity heatmap.

- **Streamlit map view** *(filed 2026-06-19)*
  Added `lat`/`lon` fields to the `Listing` model and wired extraction across all three sources: DuProprio (regex on embedded `"latitude":X` JSON), Centris (regex on JS vars `latitude = X; longitude = Y;`), ProprioDirect (`geoLocation.lat/lon` from the API entry). New "🗺️ Carte" tab in Streamlit uses `plotly.express.scatter_mapbox` with OpenStreetMap tiles (no token required). Colorings: Prix/éval, MRB, Cashflow/porte, Source, Passe Lépine; min-units filter; marker size scaled to asking price; hover shows title + URL. Geo coverage: 100% across the existing 517 stored listings.

- **Centris scraper** *(filed 2026-06-18)*
  Akamai turned out to be a paper tiger for read-only multilogement scraping. `qc_screener/centris.py` primes session cookies via `GET /fr/plex~a-vendre`, then paginates via `POST /Property/GetInscriptions` (the page's internal XHR). The response is `{d: {Result: {html, count, ...}}}`; we parse listing URLs from the HTML fragment, then fetch each detail page directly. Detail parsing pulls `meta[itemprop=price]`, `.carac-container` rows (Année / Nombre d'unités / Revenus bruts potentiels) and the "Évaluation municipale" table total via regex anchored on the section header. **Catalog: 4,401 plex** — 6× our combined DuProprio + ProprioDirect inventory. First-page smoke test shipped 20 clean Listings; immediately reshaped the `value` leaderboard with multiple sub-0.85× éval candidates.

- **Cleaner h1 title parsing** *(filed 2026-06-18)*
  Both `duproprio.parse_listing` and `proprio_direct._build_listing` now compose titles as `"<Type> — <adresse>, <ville>"` (e.g. *"Triplex — 10927 avenue de Rome, Montreal-Nord"*). DuProprio: pulls `property_type` from the h1 `<a>` text minus the " à vendre" suffix + first span of `p.listing-location__address`. ProprioDirect: combines `genreName` + `addressLine` + `cityName` from the API entry. All 397 stored listings re-parsed from cached HTML — no fresh fetches.

- **Registre foncier macro signal** *(filed 2026-06-18)*
  `qc_screener/registre_foncier.py` downloads 4 CC-BY CSVs from donneesquebec.ca (CKAN API), caches to disk, aggregates by region × month. CLI: `macro refresh` then `macro regions [--months 12]`. Streamlit "Signal régional" tab shows distress-ratio + YoY growth bars. **Headline**: Montréal ratio distress 6.31% (highest in QC) with –4% YoY transfer volume = best buyer's market in the province.

### 2026-06-20

- **Deal analyzer — the second tool** *(filed 2026-06-18)*
  `qc_screener/analyzer.py` + `qc-screener analyze-deal` CLI + Streamlit "Analyseur" tab. Inputs: prix d'offre, unit mix, financement (MdF/taux/am./balance de vente), capex. Auto-fills stabilized rents from rent-comp cohort medians via `market.estimate_market_revenue`. Outputs: Hypothèses, ventilation par logt (marché), capital requis, projection Année 1 / Année 5 (TGA, MRB, NOI, cashflow/porte, valeur, solde hypo, avoir net), retours 5 ans.

### 2026-06-19

- **Kijiji + LogisQuébec as rent-comps sources** *(filed 2026-06-18)*
  - *Kijiji* (`kijiji.py`): listings extracted from `__NEXT_DATA__.props.pageProps.__APOLLO_STATE__` Apollo cache (~46/page, 11,425 in QC).
  - *LogisQuébec* (`logisquebec.py`): search page is JS-hydrated, but the XML sitemap exposes 8,213 apartment URLs. Crawl walks the sitemap then fetches each detail page for Twitter card meta tags + characteristic blocks (chambres / pieces / pi²). Sampling is evenly-spaced for broad geographic coverage.

- **Rent-comp city normalization** *(filed 2026-06-19)*
  `qc_screener/cities.py:normalize_city()` does accent-strip + alias map + paren extraction + " / suffix" split + substring fallback. Wired into `storage.upsert_rent_comp` (canonical → indexed column, raw → JSON payload). Backfill via `qc-screener rents renormalize`. **Impact**: Montréal 2ch went from 3 noisy cohorts ($1,588 / $1,749 / $1,850) → 1 clean cohort n=125, median $1,794.

- **Wire rent comps into the deal analyzer** *(filed 2026-06-19)*
  `market.estimate_market_revenue()` queries (canonical city, bedrooms) cohort and returns per-logement breakdown + total stabilized annual revenue. `analyze-deal` auto-fills `stabilized_revenue` when not user-supplied, with `--unit-mix '2,2,1,2'` and `--no-market`. PAT 1128857 surfaced a **+140% rent gap** ($26,880 → $64,584) — confirms rent-reset thesis quantitatively but shows it's not enough alone to clear Lépine's bar.

- **ProprioDirect scraper** *(filed 2026-06-18)*
  Public JSON API (`POST /fr/api/searchListings` with `filter.genre=multiplex`) + HTML scrape of detail pages for eval/revenue/year. ~10× faster than HTML-only scraping. Catalog: 238 multiplexes across 8 pages.

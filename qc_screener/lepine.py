from . import schl
from .analyzer import cmhc_premium_rate, estimate_expense_ratio
from .config import LepineCriteria
from .models import Listing, Metrics, ScreenVerdict
from .valuation import estimate_noi


def _monthly_mortgage_payment(principal: float, annual_rate: float, years: int) -> float:
    r = annual_rate / 12
    n = years * 12
    if r == 0:
        return principal / n
    return principal * (r * (1 + r) ** n) / ((1 + r) ** n - 1)


def _vacancy_for(city: str | None, c: LepineCriteria) -> float:
    """Vacance SCHL par ville (fallback `vacancy_rate_default`). Cache via
    `schl.load_rates` (lru), donc appelable par annonce sans cout repete."""
    try:
        est = schl.vacancy_rate_estimate(city)
        return est[0] if est else c.vacancy_rate_default
    except Exception:
        return c.vacancy_rate_default


def compute_metrics(listing: Listing, c: LepineCriteria) -> Metrics:
    m = Metrics()
    price = listing.asking_price
    units = listing.units
    revenue = listing.annual_gross_revenue

    if price and revenue:
        m.mrb = round(price / revenue, 2)
    if price and units:
        m.price_per_door = round(price / units, 0)
    if price and listing.municipal_evaluation:
        m.price_to_eval = round(price / listing.municipal_evaluation, 3)

    if price and revenue:
        # NOI via hypotheses dynamiques par annonce (coherent avec l'Analyseur
        # et la Valorisation): ratio depenses par nb logts + age, vacance SCHL
        # par ville, plancher taxes si connues. `estimate_noi` est la source
        # unique du NOI (annee de reference) — ne pas reimplementer ici.
        exp_ratio, _ = estimate_expense_ratio(units, listing.year_built)
        vac = _vacancy_for(listing.city, c)
        known_taxes = (listing.municipal_tax or 0) + (listing.school_tax or 0) or None
        noi = estimate_noi(revenue, vac, exp_ratio, known_taxes, listing.annual_expenses)
        m.estimated_noi = round(noi, 0)
        m.cap_rate = round(noi / price, 4)

        # Meme pret que l'Analyseur: prime SCHL ajoutee au pret sous 20% MdF.
        loan = price * (1 - c.down_payment_ratio)
        loan *= 1 + cmhc_premium_rate(c.down_payment_ratio, units or 0)
        annual_debt = _monthly_mortgage_payment(loan, c.mortgage_rate, c.amortization_years) * 12
        annual_cashflow = noi - annual_debt
        if units:
            m.estimated_cashflow_per_door_month = round(annual_cashflow / units / 12, 0)

    return m


# Drapeaux (LLM) qui rendent le "revenu" fictif → cap/MRB non fiables. Une
# annonce ainsi marquee est EXCLUE des passers (mais reste visible + flaggee).
_INCOME_DISQUALIFYING_FLAGS = frozenset({
    "fire_damage", "teardown", "land_value_only", "project_to_complete",
    "under_construction", "not_habitable",
})


def _income_is_real(listing: Listing) -> bool | None:
    """None si non evaluable (pas d'extraction LLM). False si l'annonce est un
    terrain/projet/sinistre (revenu fictif). True sinon."""
    if listing.revenue_basis is None and not listing.deal_flags:
        return None  # pas encore extrait — ne pas disqualifier sur l'absence de donnee
    if listing.revenue_basis in ("none", "potential"):
        return False
    if any(f in _INCOME_DISQUALIFYING_FLAGS for f in listing.deal_flags):
        return False
    return True


def screen(listing: Listing, c: LepineCriteria) -> ScreenVerdict:
    m = compute_metrics(listing, c)
    checks: dict[str, bool | None] = {}
    reasons: list[str] = []

    # Gate: exclure les annonces sans revenu reel (terrain/projet/sinistre).
    # Un check False ici force le statut "fail" via all_decided_pass.
    income_real = _income_is_real(listing)
    checks["income_real"] = income_real
    if income_real is False:
        flags = ", ".join(listing.deal_flags) or listing.revenue_basis or "revenu non reel"
        reasons.append(f"Revenu non reel — exclu ({flags})")

    if listing.units is None:
        checks["min_units"] = None
    else:
        ok = listing.units >= c.min_units
        checks["min_units"] = ok
        if not ok:
            reasons.append(f"{listing.units} logements < min {c.min_units}")

    if m.mrb is None:
        checks["mrb"] = None
    else:
        ok = m.mrb <= c.max_mrb
        checks["mrb"] = ok
        if not ok:
            reasons.append(f"MRB {m.mrb} > plafond {c.max_mrb}")

    if m.price_to_eval is None:
        checks["price_to_eval"] = None
    else:
        ok = m.price_to_eval <= c.max_price_to_municipal_eval
        checks["price_to_eval"] = ok
        if not ok:
            reasons.append(f"Prix/eval {m.price_to_eval} > {c.max_price_to_municipal_eval}")

    if m.cap_rate is None:
        checks["cap_rate"] = None
    else:
        ok = m.cap_rate >= c.min_cap_rate
        checks["cap_rate"] = ok
        if not ok:
            reasons.append(
                f"TGA {m.cap_rate:.1%} < plancher {c.min_cap_rate:.1%}"
            )

    if m.estimated_cashflow_per_door_month is None:
        checks["cashflow_per_door"] = None
    else:
        ok = m.estimated_cashflow_per_door_month >= c.min_cashflow_per_door
        checks["cashflow_per_door"] = ok
        if not ok:
            reasons.append(
                f"Cashflow {m.estimated_cashflow_per_door_month}$/porte/mois "
                f"< min {c.min_cashflow_per_door}$"
            )

    decided = [v for v in checks.values() if v is not None]
    score = (sum(1 for v in decided if v) / len(decided)) if decided else 0.0
    # Statut a trois niveaux:
    #   - "fail"         : aucun check decide, ou un check decide echoue, ou
    #                      aucun check financier ne passe.
    #   - "pass_partial" : prix/eval ou cashflow passe MAIS MRB non evaluable
    #                      (revenu non divulgue) — drapeau "potentiel,
    #                      mais on n'a pas pu calculer le metric coeur de Lepine".
    #   - "pass"         : MRB evaluable et passe (avec les autres checks decides).
    financial_keys = {"mrb", "price_to_eval", "cashflow_per_door", "cap_rate"}
    financial_decided = [k for k in financial_keys if checks.get(k) is not None]
    any_financial_passes = any(checks[k] for k in financial_decided)
    all_decided_pass = bool(decided) and all(decided)

    if not all_decided_pass or not any_financial_passes:
        status = "fail"
    elif checks.get("mrb") is True:
        status = "pass"
    else:
        # Au moins prix/eval ou cashflow passe, mais MRB n'est pas evaluable.
        status = "pass_partial"
        reasons.append("MRB non calculable — revenu non divulgue par le vendeur")

    return ScreenVerdict(
        listing_source_id=listing.source_id,
        status=status,
        score=round(score, 2),
        checks=checks,
        reasons=reasons,
        metrics=m,
    )

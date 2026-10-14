"""Analyseur de deal — methode Lepine.

Inputs: prix d'offre, mix de chambres, revenus stabilises, financement
(MdF, hypotheque, balance de vente), capex. Outputs: projection annuelle
sur N annees (TGA, MRB, NOI, cashflow/porte, valeur, dette, equite), IRR
5 ans, mise de fonds totale (incl. taxe de bienvenue + CMHC si applicable),
table de sensibilite prix x revenus stabilises.
"""
from dataclasses import dataclass, field, replace

from . import valuation
from .config import LepineCriteria

_FIN = LepineCriteria()  # financement de reference (source unique)

# Taux de base TAL 2026 (moyenne IPC 3 ans, nouvelle methode en vigueur le
# 2026-01-01). Hausse annuelle des baux en place si le locataire refuse et que
# le TAL fixe le loyer; les ajustements taxes/assurances/travaux s'y ajoutent
# seulement quand ces charges montent plus vite que ce taux — ignores ici
# (la projection fait croitre les depenses a ~2 %). A mettre a jour chaque annee.
TAL_BASE_RATE = 0.031
# Part du parc relouee chaque annee (roulement), repli quand la ville n'a pas
# de taux propre (`schl.turnover_rate_estimate`) : SCHL oct. 2025, Québec
# 10 000+ = 10.4 % (Montréal 9.4, Québec 13.0, Sherbrooke 12.0).
DEFAULT_TURNOVER_RATE = 0.104
# Immeubles de 5 ans ou moins : pas de fixation TAL (si mentionne au bail).
TAL_EXEMPT_MAX_AGE = 5


def is_tal_exempt(year_built: int | None, current_year: int) -> bool:
    return year_built is not None and current_year - year_built <= TAL_EXEMPT_MAX_AGE


@dataclass(frozen=True)
class DealInputs:
    purchase_price: float
    units: int
    gross_annual_revenue: float          # revenus stabilises projetes
    annual_expenses: float | None = None  # si None: revenue * expense_ratio
    known_taxes: float | None = None      # taxes municipales + scolaires connues; sert de plancher aux depenses
    expense_ratio: float = 0.40
    vacancy_rate: float = 0.05

    # Loyers en place vs marche (TAL) : un locataire en place ne voit son loyer
    # monter qu'au taux TAL (`in_place_rent_growth`); un logement ne rejoint le
    # loyer du marche qu'au roulement (`turnover_rate` du parc par an), puis
    # redevient un bail en place. Voir `_revenue`.
    in_place_revenue: float | None = None  # revenus actuels (annonce); ignore si >= stabilises
    turnover_rate: float = DEFAULT_TURNOVER_RATE
    in_place_rent_growth: float = TAL_BASE_RATE
    tal_exempt: bool = False   # immeuble de 5 ans ou moins : pas de fixation TAL

    # Financement
    down_payment_pct: float = _FIN.down_payment_ratio
    mortgage_rate: float = _FIN.mortgage_rate
    amortization_years: int = _FIN.amortization_years

    # Balance de vente — interets seulement
    vtb_pct: float = 0.0
    vtb_rate: float = 0.07

    # Capital initial
    initial_capex: float = 0.0
    other_closing_pct: float = 0.012     # notaire, inspection, etc. (taxe de bienvenue calculee a part)

    # Croissance
    annual_rent_growth: float = 0.025    # loyers du MARCHE (logements reloues)
    annual_expense_growth: float = 0.02
    annual_appreciation: float = 0.025

    # Sortie
    sell_costs_pct: float = 0.05         # courtage + frais a la sortie (annee N)


@dataclass
class DealSnapshot:
    year: int
    effective_revenue: float
    expenses: float
    noi: float
    cap_rate: float      # NOI / prix d'achat (rendement sur cout) — comme le catalogue
    mrb: float           # prix d'achat / revenus bruts de l'annee
    annual_cashflow: float
    cashflow_per_door_month: float
    property_value: float
    loan_balance: float
    equity: float


@dataclass
class DealAnalysis:
    inputs: DealInputs
    yearly: list[DealSnapshot]
    cash_invested: float
    welcome_tax: float
    cmhc_premium: float
    mortgage_principal: float            # incl. CMHC roll-in
    annual_mortgage_payment: float
    annual_vtb_payment: float
    cash_on_cash_year_1: float
    five_year_cf_cumulative: float
    five_year_total_return: float
    irr_5_year: float | None

    @property
    def year_1(self) -> DealSnapshot:
        return self.yearly[0]

    @property
    def year_5(self) -> DealSnapshot:
        return self.yearly[min(4, len(self.yearly) - 1)]


# ─────────────────────────  Helpers financiers  ─────────────────────────


def _monthly_payment(principal: float, annual_rate: float, years: int) -> float:
    r = annual_rate / 12
    n = years * 12
    if r == 0:
        return principal / n if n else 0.0
    return principal * (r * (1 + r) ** n) / ((1 + r) ** n - 1)


def _loan_balance_after(principal: float, annual_rate: float, years: int, months_elapsed: int) -> float:
    r = annual_rate / 12
    n = years * 12
    if r == 0:
        return max(0.0, principal * (1 - months_elapsed / n))
    pmt = _monthly_payment(principal, annual_rate, years)
    bal = principal
    for _ in range(min(months_elapsed, n)):
        interest = bal * r
        bal = bal - (pmt - interest)
    return max(0.0, bal)


def quebec_welcome_tax(price: float) -> float:
    """Taxe de bienvenue (droits de mutation) — bareme provincial QC standard.

    Brackets 2025-2026:
      0  - 61 500 $:    0.5%
      61 500 - 307 800: 1.0%
      au-dessus:        1.5%
    Note: Montreal et certaines villes ajoutent des paliers superieurs.
    Pour un calcul exact, faut le bareme municipal — c'est une approximation.
    """
    if price <= 0:
        return 0.0
    b1, b2 = 61_500, 307_800
    if price <= b1:
        return price * 0.005
    if price <= b2:
        return b1 * 0.005 + (price - b1) * 0.010
    return b1 * 0.005 + (b2 - b1) * 0.010 + (price - b2) * 0.015


def cmhc_premium_rate(down_pct: float, units: int) -> float:
    """Prime SCHL si applicable. 5+ logements = commercial CMHC (different), retourne 0."""
    if units > 4:
        return 0.0
    if down_pct >= 0.20:
        return 0.0
    if down_pct >= 0.15:
        return 0.028
    if down_pct >= 0.10:
        return 0.031
    if down_pct >= 0.05:
        return 0.040
    return 0.0


def estimate_expense_ratio(units: int | None, year_built: int | None) -> tuple[float, str]:
    """Retourne (ratio, label_source) — un ratio depenses/revenus par defaut
    base sur la methode Lepine (progression par nb de logts) + un ajustement
    modeste pour l'age du batiment.

    Progressions (Lepine, L'independance financiere grace a l'immobilier):
        <=6 logts   40%
        7-12        35%
        13-24       30%
        25+         27%

    Ajustements:
        bati < 1980  +3pp  (entretien plus lourd, plomberie/electrique vieux)
        bati > 2010  -2pp  (equipements neufs, faible capex court terme)

    Cap: [0.25, 0.50]. Ces chiffres restent des heuristiques — le pipeline
    empirique (depuis nos donnees) est bloque tant que les scrapers ne
    capturent pas `annual_expenses` (0/861 aujourd'hui).
    """
    if not units or units <= 6:
        base, tier = 0.40, "<=6u"
    elif units <= 12:
        base, tier = 0.35, "7-12u"
    elif units <= 24:
        base, tier = 0.30, "13-24u"
    else:
        base, tier = 0.27, "25+u"

    adj_notes: list[str] = []
    if year_built and year_built < 1980:
        base += 0.03
        adj_notes.append(f"bati {year_built} <1980 +3pp")
    elif year_built and year_built > 2010:
        base -= 0.02
        adj_notes.append(f"bati {year_built} >2010 -2pp")

    base = max(0.25, min(0.50, base))
    label = f"Lepine {tier}"
    if adj_notes:
        label += f" ({', '.join(adj_notes)})"
    return base, label


def irr(cashflows: list[float], guess: float = 0.10) -> float | None:
    """Taux de rendement interne via Newton (iteration sur NPV)."""
    if not cashflows or all(cf == 0 for cf in cashflows):
        return None
    rate = guess
    for _ in range(200):
        npv = sum(cf / (1 + rate) ** t for t, cf in enumerate(cashflows))
        d_npv = sum(-t * cf / (1 + rate) ** (t + 1) for t, cf in enumerate(cashflows))
        if abs(d_npv) < 1e-12:
            return None
        rate_new = rate - npv / d_npv
        if rate_new <= -0.99:
            rate_new = -0.5
        if abs(rate_new - rate) < 1e-6:
            return rate_new
        rate = rate_new
    return None


# ─────────────────────────  Analyse  ─────────────────────────


def _revenue(d: DealInputs, year: int) -> float:
    """Revenus bruts de l'annee `year` (1 = premiere annee).

    Modele de roulement : chaque annee une part `turnover_rate` du parc est
    relouee au loyer du marche; le reste garde son bail et monte au taux TAL.

        M_y = stabilises × (1 + croissance marche)^(y−1)     loyer du marche
        R_1 = en_place + t × (M_1 − en_place)
        R_y = (1 − t) × R_{y−1} × (1 + croissance TAL) + t × M_y

    Sans revenus en place distincts, tout le parc part au loyer stabilise mais
    ses baux en place restent bornes par le TAL. t = 1 → tout au marche chaque
    annee (ancien comportement). Immeuble exempte (≤ 5 ans) → les baux en place
    suivent le marche."""
    t = min(1.0, max(0.0, d.turnover_rate))
    g_mkt = d.annual_rent_growth
    g_in = g_mkt if d.tal_exempt else d.in_place_rent_growth
    start = d.gross_annual_revenue
    # Hausse seulement : des revenus stabilises *sous* l'annonce ne sont pas
    # un rattrapage (ce sont des donnees en desaccord) — pas d'ecart a combler.
    if d.in_place_revenue is not None and d.gross_annual_revenue > d.in_place_revenue:
        start = d.in_place_revenue
    rev = start + t * (d.gross_annual_revenue - start)
    for y in range(2, year + 1):
        market = d.gross_annual_revenue * (1 + g_mkt) ** (y - 1)
        rev = (1 - t) * rev * (1 + g_in) + t * market
    return rev


def stabilized_noi(d: DealInputs) -> float:
    """NOI stabilise (annee de reference, sans croissance ni roulement) — celui
    de la Valorisation. == NOI annee 1 quand turnover_rate == 1."""
    return valuation.estimate_noi(
        d.gross_annual_revenue, d.vacancy_rate, d.expense_ratio,
        d.known_taxes, d.annual_expenses,
    )


def _snapshot(d: DealInputs, year: int, mortgage_principal: float,
              mortgage_payment: float, vtb_payment: float) -> DealSnapshot:
    revenue = _revenue(d, year)
    effective = revenue * (1 - d.vacancy_rate)
    # Depenses de base (annee de reference) via la source unique dans
    # valuation.py — garantit que le NOI annee 1 de la projection == le NOI
    # utilise par la section Valorisation. Ne PAS reimplementer ici.
    base_expenses = valuation.estimate_base_expenses(
        d.gross_annual_revenue, d.expense_ratio, d.known_taxes, d.annual_expenses
    )
    expenses = base_expenses * (1 + d.annual_expense_growth) ** (year - 1)
    noi = effective - expenses
    annual_cf = noi - mortgage_payment - vtb_payment
    value = d.purchase_price * (1 + d.annual_appreciation) ** year
    bal = _loan_balance_after(mortgage_principal, d.mortgage_rate, d.amortization_years, year * 12)
    equity = value - bal - (d.purchase_price * d.vtb_pct)
    return DealSnapshot(
        year=year,
        effective_revenue=effective,
        expenses=expenses,
        noi=noi,
        # Sur le PRIX D'ACHAT, pas la valeur appreciee : sinon le TGA an 1
        # (NOI / prix × (1 + appreciation)) ne concorde pas avec le catalogue.
        cap_rate=noi / d.purchase_price if d.purchase_price else 0.0,
        mrb=d.purchase_price / revenue if revenue else 0.0,
        annual_cashflow=annual_cf,
        cashflow_per_door_month=annual_cf / d.units / 12 if d.units else 0.0,
        property_value=value,
        loan_balance=bal,
        equity=equity,
    )


def analyze(d: DealInputs, horizon: int = 10) -> DealAnalysis:
    welcome_tax = quebec_welcome_tax(d.purchase_price)
    other_closing = d.purchase_price * d.other_closing_pct

    vtb = d.purchase_price * d.vtb_pct
    down = d.purchase_price * d.down_payment_pct
    mortgage_before_cmhc = d.purchase_price - down - vtb
    cmhc_rate = cmhc_premium_rate(d.down_payment_pct, d.units)
    cmhc_premium = mortgage_before_cmhc * cmhc_rate
    mortgage = mortgage_before_cmhc + cmhc_premium

    mortgage_payment = _monthly_payment(mortgage, d.mortgage_rate, d.amortization_years) * 12
    vtb_payment = vtb * d.vtb_rate

    cash_invested = down + welcome_tax + other_closing + d.initial_capex

    yearly = [
        _snapshot(d, y, mortgage, mortgage_payment, vtb_payment)
        for y in range(1, horizon + 1)
    ]

    cf_5 = sum(s.annual_cashflow for s in yearly[:5])
    coc_y1 = yearly[0].annual_cashflow / cash_invested if cash_invested else 0.0

    # IRR 5 ans: cash_invested negatif en t=0, cashflow t=1..4, t=5 inclus exit value
    if len(yearly) >= 5:
        exit_snap = yearly[4]
        exit_proceeds = (
            exit_snap.property_value * (1 - d.sell_costs_pct)
            - exit_snap.loan_balance - vtb
        )
        flows = [-cash_invested]
        for i in range(4):
            flows.append(yearly[i].annual_cashflow)
        flows.append(yearly[4].annual_cashflow + exit_proceeds)
        irr5 = irr(flows)
    else:
        irr5 = None

    # Rendement total 5 ans (vue simplifiee)
    equity_gain_5 = yearly[4].equity - (down + d.initial_capex) if len(yearly) >= 5 else 0
    total_return = (cf_5 + equity_gain_5) / cash_invested if cash_invested else 0

    return DealAnalysis(
        inputs=d,
        yearly=yearly,
        cash_invested=cash_invested,
        welcome_tax=welcome_tax,
        cmhc_premium=cmhc_premium,
        mortgage_principal=mortgage,
        annual_mortgage_payment=mortgage_payment,
        annual_vtb_payment=vtb_payment,
        cash_on_cash_year_1=coc_y1,
        five_year_cf_cumulative=cf_5,
        five_year_total_return=total_return,
        irr_5_year=irr5,
    )


def sensitivity(d: DealInputs, prices: list[float], revenues: list[float]) -> list[list[dict]]:
    """Matrice price × revenue, chaque cellule contenant les metriques cles.

    Retourne une liste 2D de dicts {price, revenue, irr, cf_door_mo, tga, mrb}.
    """
    out = []
    for p in prices:
        row = []
        for r in revenues:
            # replace() garde TOUS les autres champs (taxes connues, roulement…) :
            # la cellule centrale == la projection principale.
            d2 = replace(d, purchase_price=p, gross_annual_revenue=r)
            a = analyze(d2, horizon=5)
            row.append({
                "price": p,
                "revenue": r,
                "irr": a.irr_5_year,
                "cf_door_mo": a.year_1.cashflow_per_door_month,
                "tga": a.year_1.cap_rate,
                "mrb": a.year_1.mrb,
            })
        out.append(row)
    return out

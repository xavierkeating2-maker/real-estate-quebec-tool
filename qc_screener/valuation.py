"""Valorisation d'immeubles — méthodes Lépine.

Deux approches classiques (Lépine, *L'indépendance financière grâce à
l'immobilier*) :

  1. **Valeur fondamentale (revenu)** — capitalisation directe : V = NOI / TGA.
     La valeur est extrêmement sensible au taux (TGA) : ±1 pt de cap ≈ ±15-20 %
     de valeur. On la présente donc en *fourchette* (p25/médiane/p75 de la
     cohorte), jamais en point unique. On ajoute deux variantes utiles :
       - **Valeur bancable (DSCR)** : le prix maximum qu'un prêteur finance,
         borné par le test de couverture du service de dette sur le NOI. C'est
         souvent la contrainte qui *lie* en pratique.
       - **Cap implicite au prix demandé** : NOI / prix — où se situe l'annonce
         dans sa cohorte.

  2. **Comparables** — multiplicateurs médians de la cohorte (MRB, prix/porte,
     prix/éval) appliqués au sujet.

CONTRAINTE CLÉ : le NOI est calculé *ici* (`estimate_noi` /
`estimate_base_expenses`) et nulle part ailleurs. `analyzer._snapshot` appelle
les mêmes fonctions. Le bug de cashflow Aubaines-vs-Analyseur venait d'avoir
deux formules pour un même nombre — on ne le refait pas.

Réalité des données : `annual_expenses` n'est jamais capté (0/6171), donc le
NOI est toujours dérivé des revenus × un ratio de dépenses standardisé
(`estimate_expense_ratio`, par nb de logts + âge) avec plancher taxes quand
elles sont connues (~1150 annonces). Le « cap implicite » est donc un cap sous
hypothèses standardisées : un outil de prix *relatif* (où se situe cette
annonce vs sa cohorte), pas un vrai cap de marché transactionnel.
"""
from __future__ import annotations

from dataclasses import dataclass

# Bornes de plausibilité pour un TGA multilogement au Québec. Sert à écarter
# les valeurs aberrantes AVANT de calculer médianes/percentiles de cohorte —
# seul point de clipping (cf. `implied_cap_rate` qui renvoie le cap brut).
# Plancher à 1 % : un cap < 1 % implique MRB > ~55, presque toujours une saisie
# de revenus erronée. On garde la vraie queue 1-2 % (marché QC très cher :
# MRB médian ~19 à Montréal ⇒ caps demandés de 2-3 %, ce n'est pas une erreur).
CAP_MIN, CAP_MAX = 0.01, 0.15

UNIT_BUCKETS: list[tuple[int, int, str]] = [
    (2, 4, "2-4"),
    (5, 6, "5-6"),
    (7, 12, "7-12"),
    (13, 10_000, "13+"),
]


def unit_bucket(units: int | None) -> str | None:
    """Tranche de logements pour définir une cohorte. None si inconnu."""
    if not units or units < 2:
        return None
    for lo, hi, label in UNIT_BUCKETS:
        if lo <= units <= hi:
            return label
    return None


def cohort_key(region: str | None, units: int | None) -> tuple[str, str] | None:
    """Clé de cohorte (région, tranche de logts). None si l'un manque."""
    bucket = unit_bucket(units)
    if not region or not bucket:
        return None
    return (region, bucket)


def estimate_base_expenses(
    gross_revenue: float,
    expense_ratio: float,
    known_taxes: float | None = None,
    annual_expenses: float | None = None,
) -> float:
    """Dépenses d'exploitation annuelles (année de référence, sans croissance).

    Source unique — appelée par la valorisation ET `analyzer._snapshot`.

      - `annual_expenses` fourni       → on l'utilise tel quel.
      - taxes connues (`known_taxes`)  → taxes + (ratio − ~15 %) × revenus pour
        le reste (entretien, assurance, services…), avec plancher à 70 % du
        pur ratio pour éviter de sous-estimer.
      - sinon                          → ratio × revenus.
    """
    if annual_expenses is not None:
        return annual_expenses
    ratio_based = gross_revenue * expense_ratio
    if known_taxes is not None:
        non_tax_ratio = max(0.10, expense_ratio - 0.15)
        base = known_taxes + gross_revenue * non_tax_ratio
        return max(base, ratio_based * 0.7)
    return ratio_based


def estimate_noi(
    gross_revenue: float,
    vacancy_rate: float,
    expense_ratio: float,
    known_taxes: float | None = None,
    annual_expenses: float | None = None,
) -> float:
    """NOI stabilisé (année de référence) = revenus effectifs − dépenses.

    Identique au NOI année 1 de `analyzer._snapshot` par construction.
    """
    effective = gross_revenue * (1 - vacancy_rate)
    expenses = estimate_base_expenses(
        gross_revenue, expense_ratio, known_taxes, annual_expenses
    )
    return effective - expenses


def implied_cap_rate(
    price: float,
    gross_revenue: float,
    vacancy_rate: float,
    expense_ratio: float,
    known_taxes: float | None = None,
) -> float | None:
    """Cap implicite = NOI / prix (brut, non borné). None si non calculable.

    On ne clippe PAS ici : le clipping aux bornes de plausibilité se fait à un
    seul endroit (`cap_stats` / filtre de cohorte), pour que la troncature
    soit comptable et ne masque pas la vraie queue gauche du marché.
    """
    if not price or price <= 0 or not gross_revenue or gross_revenue <= 0:
        return None
    noi = estimate_noi(gross_revenue, vacancy_rate, expense_ratio, known_taxes)
    if noi <= 0:
        return None
    return noi / price


def direct_cap_value(noi: float, cap_rate: float) -> float | None:
    """Valeur par capitalisation directe : NOI / TGA."""
    if not cap_rate or cap_rate <= 0 or noi is None or noi <= 0:
        return None
    return noi / cap_rate


def _annual_debt_constant(rate: float, amort_years: int) -> float:
    """Service de dette annuel par 1 $ de prêt (constante hypothécaire)."""
    r = rate / 12
    n = amort_years * 12
    if n <= 0:
        return 0.0
    if r == 0:
        monthly = 1 / n
    else:
        monthly = (r * (1 + r) ** n) / ((1 + r) ** n - 1)
    return monthly * 12


def dscr_supported_value(
    noi: float,
    dscr: float,
    rate: float,
    amort_years: int,
    down_payment_pct: float,
) -> float | None:
    """Valeur bancable — prix max qu'un prêteur finance sur ce NOI.

    Le prêteur borne le prêt pour que NOI / service_dette ≥ DSCR :
        service_max = NOI / DSCR
        prêt_max    = service_max / constante_hypothécaire
    et le prêt ne peut excéder (1 − mise de fonds) × prix. La valeur bancable
    est le prix où ces deux bornes coïncident :
        valeur = prêt_max / (1 − mise de fonds)
    Au-dessus, il faut soit dépasser le LTV, soit échouer le test DSCR.
    """
    if noi is None or noi <= 0 or dscr <= 0:
        return None
    ltv = 1 - down_payment_pct
    if ltv <= 0:
        return None
    k = _annual_debt_constant(rate, amort_years)
    if k <= 0:
        return None
    max_debt_service = noi / dscr
    max_loan = max_debt_service / k
    return max_loan / ltv


@dataclass(frozen=True)
class CapStats:
    p25: float
    median: float
    p75: float
    n: int


def cap_stats(caps: list[float]) -> CapStats | None:
    """Percentiles (25/50/75) d'une liste de caps implicites déjà filtrés."""
    vals = sorted(c for c in caps if c is not None and CAP_MIN <= c <= CAP_MAX)
    if not vals:
        return None

    def pct(p: float) -> float:
        if len(vals) == 1:
            return vals[0]
        idx = p * (len(vals) - 1)
        lo = int(idx)
        hi = min(lo + 1, len(vals) - 1)
        frac = idx - lo
        return vals[lo] * (1 - frac) + vals[hi] * frac

    return CapStats(p25=pct(0.25), median=pct(0.50), p75=pct(0.75), n=len(vals))


def percentile_rank(value: float, population: list[float]) -> float | None:
    """Rang percentile (0-100) de `value` dans `population`."""
    vals = [v for v in population if v is not None]
    if not vals or value is None:
        return None
    below = sum(1 for v in vals if v < value)
    return 100.0 * below / len(vals)


# ─────────────────────  Cap « fondé » (dépenses déclarées)  ─────────────────────
#
# Repère *absolu* côté dépenses, distinct du cap implicite standardisé ci-dessus
# (qui n'est qu'une transformée monotone du MRB → signal relatif). Calculé
# UNIQUEMENT pour les annonces qui déclarent des dépenses ventilées (Centris)
# ET des taxes réelles. Opex souscripteur =
#     taxes réelles
#   + lignes déclarées par le vendeur (assurances, énergie, déneigement…)
#   + assurance imputée si aucune ligne d'assurance n'est déclarée
#   + gestion modélisée (% des revenus effectifs)  — sauf si déclarée
#   + entretien modélisé ($/porte)                 — sauf si déclaré
#   + réserve de remplacement ($/porte)            — jamais déclarée
#
# NE remplace PAS `estimate_noi` : le screen, les notifications et l'Analyseur
# gardent le NOI standardisé. Ce cap sert de benchmark de cohorte, toujours sur
# prix *demandés* (pas un cap transactionnel).
GROUNDED_VACANCY = 0.05             # repli; les appelants passent la vacance SCHL de la ville
GROUNDED_MGMT_PCT = 0.05            # gestion, % des revenus effectifs
GROUNDED_MAINT_PER_DOOR = 600.0     # entretien/réparations courants, $/porte/an
GROUNDED_RESERVE_PER_DOOR = 300.0   # réserve de remplacement (capex), $/porte/an
# Médiane des lignes « Assurances » déclarées / porte (619 annonces actives,
# p25 615 $ / p75 1 190 $, mesuré 2026-10-12).
GROUNDED_INSURANCE_PER_DOOR = 850.0

_MGMT_KEYS = ("gestion", "administration")
_MAINT_KEYS = ("entretien", "reparation", "réparation")
_INSURANCE_KEYS = ("assurance",)


def _has_line(declared: dict[str, float], keys: tuple[str, ...]) -> bool:
    return any(any(k in label.lower() for k in keys) for label in declared)


def grounded_expenses(
    gross_revenue: float,
    units: int,
    known_taxes: float,
    declared: dict[str, float],
    vacancy: float = GROUNDED_VACANCY,
) -> tuple[float, dict[str, float]]:
    """Opex souscripteur annuel + ventilation {poste: montant}.

    Les lignes déclarées « Gestion/Administration » ou « Entretien » remplacent
    l'allocation modélisée correspondante (pas de double comptage).
    """
    effective = gross_revenue * (1 - vacancy)
    parts: dict[str, float] = {
        "Taxes": known_taxes,
        "Déclarées (vendeur)": sum(v for v in declared.values() if v and v > 0),
    }
    if not _has_line(declared, _INSURANCE_KEYS):
        parts["Assurance (imputée)"] = GROUNDED_INSURANCE_PER_DOOR * units
    if not _has_line(declared, _MGMT_KEYS):
        parts["Gestion (modélisée)"] = GROUNDED_MGMT_PCT * effective
    if not _has_line(declared, _MAINT_KEYS):
        parts["Entretien (modélisé)"] = GROUNDED_MAINT_PER_DOOR * units
    parts["Réserve (modélisée)"] = GROUNDED_RESERVE_PER_DOOR * units
    return sum(parts.values()), parts


def grounded_noi(
    gross_revenue: float | None,
    units: int | None,
    known_taxes: float | None,
    declared: dict[str, float] | None,
    vacancy: float = GROUNDED_VACANCY,
) -> float | None:
    """NOI souscripteur fondé sur les dépenses déclarées. None si l'annonce ne
    déclare pas à la fois des dépenses ventilées et des taxes réelles."""
    if not (gross_revenue and gross_revenue > 0 and units and units >= 2
            and known_taxes and known_taxes > 0 and declared):
        return None
    opex, _ = grounded_expenses(gross_revenue, units, known_taxes, declared, vacancy)
    return gross_revenue * (1 - vacancy) - opex


def grounded_cap_rate(
    price: float | None,
    gross_revenue: float | None,
    units: int | None,
    known_taxes: float | None,
    declared: dict[str, float] | None,
    vacancy: float = GROUNDED_VACANCY,
) -> float | None:
    """Cap fondé = NOI souscripteur / prix demandé (brut, non borné)."""
    if not price or price <= 0:
        return None
    noi = grounded_noi(gross_revenue, units, known_taxes, declared, vacancy)
    if noi is None or noi <= 0:
        return None
    return noi / price


# ── NOI vendeur vs NOI souscripteur ────────────────────────────────────────
# Le NOI que le vendeur « présente » = revenus bruts − taxes − ses dépenses
# déclarées : pas de vacance, pas de gestion, pas de réserve. Lépine souscrit
# *avec* ces postes. L'écart entre les deux est le coussin à négocier : au cap
# que le vendeur s'attribue lui-même, le NOI réel ne justifie que
# prix × (NOI souscripteur / NOI vendeur).
#
# Identité : NOI souscripteur = NOI vendeur − vacance − postes modélisés
# (assurance imputée, gestion, entretien, réserve). `noi_bridge` expose ce pont.
_SELLER_PARTS = ("Taxes", "Déclarées (vendeur)")


def broker_noi(
    gross_revenue: float | None,
    units: int | None,
    known_taxes: float | None,
    declared: dict[str, float] | None,
    vacancy: float = GROUNDED_VACANCY,
) -> float | None:
    """NOI tel que présenté par le vendeur. Mêmes conditions que `grounded_noi`
    (sinon les deux ne sont pas comparables)."""
    if grounded_noi(gross_revenue, units, known_taxes, declared, vacancy) is None:
        return None
    declared_total = sum(v for v in declared.values() if v and v > 0)
    return gross_revenue - known_taxes - declared_total


@dataclass
class NoiBridge:
    broker_noi: float
    underwriter_noi: float
    steps: list[tuple[str, float]]  # postes retranchés du NOI vendeur (montants > 0)

    @property
    def haircut(self) -> float:
        """Part du NOI vendeur qui disparaît à la souscription (0.22 = −22 %)."""
        return 1 - self.underwriter_noi / self.broker_noi

    def price_at_broker_cap(self, price: float) -> float:
        """Prix que le NOI souscripteur justifie au cap que s'attribue le vendeur."""
        return price * self.underwriter_noi / self.broker_noi


def noi_bridge(
    gross_revenue: float | None,
    units: int | None,
    known_taxes: float | None,
    declared: dict[str, float] | None,
    vacancy: float = GROUNDED_VACANCY,
) -> NoiBridge | None:
    """Pont NOI vendeur → NOI souscripteur. None si non calculable ou si le NOI
    vendeur n'est pas positif."""
    b = broker_noi(gross_revenue, units, known_taxes, declared, vacancy)
    if b is None or b <= 0:
        return None
    _, parts = grounded_expenses(gross_revenue, units, known_taxes, declared, vacancy)
    steps = [(f"Vacance ({vacancy:.1%})", gross_revenue * vacancy)]
    steps += [(k, v) for k, v in parts.items() if k not in _SELLER_PARTS]
    return NoiBridge(
        broker_noi=b,
        underwriter_noi=b - sum(v for _, v in steps),
        steps=steps,
    )

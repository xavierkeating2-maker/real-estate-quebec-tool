"""Seuils de la methode Lepine pour le screener.

Defauts de depart — a ajuster au fur et a mesure de la lecture du livre et
selon le marche cible (Montreal vs region).
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class LepineCriteria:
    # MRB (Multiplicateur de Revenu Brut) = prix demande / revenus bruts annuels.
    # Lepine strict <= 7-8; relache a 12 pour voir les "presque" sur le marche QC actuel.
    max_mrb: float = 12.0
    target_mrb: float = 7.0

    # Prix demande / evaluation municipale.
    # Lepine strict <= 0.90-1.05; relache a 1.20 (eval souvent 3 ans en retard).
    max_price_to_municipal_eval: float = 1.20
    target_price_to_municipal_eval: float = 0.95

    # Cashflow estime par porte par mois ($CAD). Plancher relache: non-negatif.
    min_cashflow_per_door: float = 0.0
    target_cashflow_per_door: float = 75.0

    # TGA plancher (taux global d'actualisation = NOI / prix). Filtre de qualite
    # d'actif INDEPENDANT du levier — contrairement au cashflow, on ne peut pas
    # le "truquer" en mettant plus de mise de fonds. C'est le filtre primaire
    # quand le capital n'est pas la contrainte. 5.5% ≈ ~70 candidats dans 100km
    # (marche 2026-09; median demande ~3.2%). Lepine vise >= 7%.
    min_cap_rate: float = 0.055
    target_cap_rate: float = 0.07

    # Nombre de logements. Relache a 2 pour inclure duplex/triplex.
    min_units: int = 2
    target_units: int = 6

    # Hypotheses FALLBACK — utilisees seulement quand la donnee par-annonce
    # manque. `compute_metrics` prefere: ratio depenses dynamique
    # (`estimate_expense_ratio`, par nb logts + age), vacance SCHL par ville,
    # et le plancher taxes quand connues. Ces defauts ne servent qu'en repli.
    expense_ratio_default: float = 0.40    # 40% des revenus bruts pour <= 6 logements
    vacancy_rate_default: float = 0.05     # 5% inoccupation (repli si ville hors SCHL)
    # Financement de reference — SOURCE UNIQUE: cashflow du screen/catalogue,
    # notifications, defauts des curseurs de l'Analyseur et du CLI analyze-deal.
    # Profil personnel (2026-10): 20% MdF, 5.5%, amortissement 25 ans. Dans
    # Streamlit, bouger les curseurs de l'Analyseur recalcule aussi le catalogue
    # pour la session; changer ici pour rendre le changement permanent.
    down_payment_ratio: float = 0.20
    mortgage_rate: float = 0.055
    amortization_years: int = 25


@dataclass(frozen=True)
class LocationFilter:
    """Filtre geographique — n'affiche que les annonces dans un rayon de la maison.

    Distance calculee a vol d'oiseau (haversine). Pour ~2h de route au QC,
    150 km est un bon depart, mais varie beaucoup: 150 km au sud-ouest sur
    le 20 (route droite) vs. 100 km au nord dans les Laurentides (sinueux).
    Ajuster a la main ou via le slider Streamlit / l'option --max-km du CLI.
    """
    # Centroide Grand Montreal — remplacer par votre adresse precise si voulu.
    home_lat: float = 45.5019
    home_lon: float = -73.5674
    # Rayon a vol d'oiseau (km). 100 km ≈ 1.5 h de route; au-dela les annonces
    # sont trop loin pour gerer en personne (175 incluait Gatineau/Sherbrooke a
    # 2 h+). Ajuster via --max-km ou le slider Streamlit au besoin.
    max_km: float = 100.0


@dataclass(frozen=True)
class NotifyConfig:
    """Config pour les notifications ntfy.sh.

    Le topic doit rester prive (les topics ntfy.sh publics sont indexes).
    Definir dans l'env: `export NTFY_TOPIC=qc-screener-xxx-random-slug`.
    S'abonner via l'app ntfy sur mobile ou https://ntfy.sh/<topic>.
    """
    base_url: str = "https://ntfy.sh"
    # Seuil de baisse (%) pour declencher une notif de drop.
    drop_threshold_pct: float = 1.0
    # Fenetre (jours) pour considerer un drop comme "recent".
    drop_window_days: int = 30
    # Tier "watchlist" (👀): annonces qui passent tous les criteres SAUF le
    # plancher TGA, et de peu — cap dans [min_cap_rate - band, min_cap_rate).
    # Ce sont de bons actifs dont le rendement est juste sous ta cible: a
    # surveiller pour une baisse de prix. `band` en points de cap (0.005 = 0.5pt
    # → ~29 candidats dans 100 km, marche 2026-09). Remplace l'ancien plancher
    # cashflow, rendu inerte par le plancher TGA (le cap subsume le cashflow).
    watchlist_cap_band: float = 0.005

    @staticmethod
    def topic_from_env() -> str | None:
        import os
        return os.environ.get("NTFY_TOPIC") or None

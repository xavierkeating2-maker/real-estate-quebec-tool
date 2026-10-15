"""Normalisation des noms de ville pour fusionner les cohortes de loyer.

Les sources epellent la meme ville differemment:
- Kijiji  : "Montréal", "Montreal", "City of Montréal", "Longueuil / South Shore"
- LogisQc : extrait souvent "(Ville)" de "Quartier (Ville)"; parfois le tout
            sans parentheses ("Centre-Ville, Vieux-Montréal").

`normalize_city` retourne une forme canonique commune.
"""
import re
import unicodedata


# Cle accent-strip + lowercase → forme canonique a afficher.
_CANONICAL: dict[str, str] = {
    "montreal": "Montréal",
    "quebec": "Québec",
    "longueuil": "Longueuil",
    "laval": "Laval",
    "gatineau": "Gatineau",
    "sherbrooke": "Sherbrooke",
    "trois-rivieres": "Trois-Rivières",
    "saguenay": "Saguenay",
    "levis": "Lévis",
    "drummondville": "Drummondville",
    "saint-jerome": "Saint-Jérôme",
    "saint-hyacinthe": "Saint-Hyacinthe",
    "repentigny": "Repentigny",
    "terrebonne": "Terrebonne",
    "brossard": "Brossard",
    # Slug Centris avec suffixe de région (≠ Saint-Lambert-de-Lauzon) : clé
    # exacte seulement, une clé « saint-lambert » capterait l'autre par sous-mot.
    "saint-lambert-monteregie": "Saint-Lambert",
    "boucherville": "Boucherville",
    "blainville": "Blainville",
    "granby": "Granby",
    "salaberry-de-valleyfield": "Salaberry-de-Valleyfield",
    "rouyn-noranda": "Rouyn-Noranda",
    "shawinigan": "Shawinigan",
    "rimouski": "Rimouski",
    "saint-jean-sur-richelieu": "Saint-Jean-sur-Richelieu",
    "victoriaville": "Victoriaville",
    "thetford mines": "Thetford Mines",
    "mascouche": "Mascouche",
    "mirabel": "Mirabel",
    "chateauguay": "Châteauguay",
    "vaudreuil-dorion": "Vaudreuil-Dorion",
    "joliette": "Joliette",
    "saint-eustache": "Saint-Eustache",
    "amos": "Amos",
    "bromont": "Bromont",
    "saint-jacques": "Saint-Jacques",
    "saint-jacques-de-leeds": "Saint-Jacques-de-Leeds",
    "ste-agathe-des-monts": "Sainte-Agathe-des-Monts",
    "sainte-agathe-des-monts": "Sainte-Agathe-des-Monts",
    "saint-hubert": "Saint-Hubert",
    "saint-bruno-de-montarville": "Saint-Bruno-de-Montarville",
    "mont-tremblant": "Mont-Tremblant",
    "magog": "Magog",
    "alma": "Alma",
    "val-d-or": "Val-d'Or",
    # ── Arrondissements de Montréal → Montréal (meme cohorte de loyer; les
    #    comps Kijiji sont de toute facon etiquetes "Montréal" au niveau ville).
    #    Cle en forme accent-strip + minuscule + St→Saint (comme la normalisation).
    "ahuntsic-cartierville": "Montréal",
    "anjou": "Montréal",
    "cote-des-neiges-notre-dame-de-grace": "Montréal",
    "lachine": "Montréal",
    "lasalle": "Montréal",
    "le-plateau-mont-royal": "Montréal",
    "plateau-mont-royal": "Montréal",
    "le-sud-ouest": "Montréal",
    "mercier-hochelaga-maisonneuve": "Montréal",
    "montreal-nord": "Montréal",
    "outremont": "Montréal",
    "pierrefonds-roxboro": "Montréal",
    "riviere-des-prairies-pointe-aux-trembles": "Montréal",
    "riviere-des-prairies": "Montréal",
    "pointe-aux-trembles": "Montréal",
    "rosemont-la-petite-patrie": "Montréal",
    "saint-laurent": "Montréal",
    "saint-leonard": "Montréal",
    "verdun": "Montréal",
    "ville-marie": "Montréal",
    "villeray-saint-michel-parc-extension": "Montréal",
    "l-ile-bizard-sainte-genevieve": "Montréal",
    # ── Secteurs de Laval → Laval
    "chomedey": "Laval",
    "laval-des-rapides": "Laval",
    "duvernay": "Laval",
    "vimont": "Laval",
    "auteuil": "Laval",
    "fabreville": "Laval",
    "sainte-dorothee": "Laval",
    "pont-viau": "Laval",
    "laval-ouest": "Laval",
    "sainte-rose": "Laval",
    "saint-vincent-de-paul": "Laval",
    # ── Secteurs de Longueuil → Longueuil
    "le-vieux-longueuil": "Longueuil",
    "greenfield-park": "Longueuil",
}


def _strip_accents(s: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", s)
        if unicodedata.category(c) != "Mn"
    )


# Connecteurs mis en minuscule a l'affichage (convention toponymique QC).
_CONNECTORS = {
    "de", "des", "du", "la", "le", "les", "aux", "au", "et", "sur", "sous",
    "d", "l",
}


def _expand_saint(s: str) -> str:
    """St-/St./St  → Saint- ; Ste-/Ste./Ste → Sainte-. Ste AVANT St (prefixe).
    Convertit toujours le separateur en tiret pour converger "St " et "St-"."""
    s = re.sub(r"\bSte\.?[\s-]+", "Sainte-", s, flags=re.I)
    # St NON suivi de 'e' (deja traite), puis separateur -> Saint-
    s = re.sub(r"\bSt(?!e)\.?[\s-]+", "Saint-", s, flags=re.I)
    return s


def _deterministic_canonical(cand: str) -> str:
    """Forme canonique stable pour les villes hors `_CANONICAL`: accent-strip +
    title-case + connecteurs en minuscule. Converge les variantes casse/accent
    d'une meme ville (ex "sorel-tracy" et "Sorel-Tracy" → "Sorel-Tracy";
    "sainte-adele" et "Sainte-Adèle" → "Sainte-Adele")."""
    c = _strip_accents(cand).strip()
    c = re.sub(r"\s+", " ", c).title()
    # Reabaisse les connecteurs (title() les a capitalises: "De" → "de").
    return re.sub(
        r"[A-Za-z']+",
        lambda m: m.group(0).lower() if m.group(0).lower() in _CONNECTORS else m.group(0),
        c,
    )


def normalize_city(raw: str | None) -> str | None:
    """Fusionne les variantes d'une meme ville vers UN nom canonique commun —
    pour que les cohortes de loyer matchent les annonces, peu importe la source.

    Strategie:
    1. Parentheses en fin (ex "X (Montréal)") → candidat #1 = contenu des parens.
    2. " / " present (ex "Longueuil / South Shore") → candidat = partie avant.
    3. Candidat fallback = chaine telle quelle.
    Pour chaque candidat: expand St-/Ste-, enleve "City of ", strip accents +
    lowercase → cherche dans `_CANONICAL` (match exact, puis sous-mot >=5 chars).
    SANS match: on retombe sur `_deterministic_canonical` (accent-strip +
    title-case) — AU LIEU de renvoyer la chaine brute, sinon un slug Centris
    ("sorel-tracy") et un titre LogisQc ("Sorel-Tracy") ne convergent jamais.
    """
    if not raw:
        return None
    s = raw.strip()
    candidates: list[str] = []
    paren = re.search(r"\(([^)]+)\)\s*$", s)
    if paren:
        candidates.append(paren.group(1).strip())
    if " / " in s:
        candidates.append(s.split(" / ", 1)[0].strip())
    candidates.append(s)

    for cand in candidates:
        c = _expand_saint(re.sub(r"^City of\s+", "", cand, flags=re.I).strip())
        key = _strip_accents(c).lower()
        if key in _CANONICAL:
            return _CANONICAL[key]
        for canon_key, canon in _CANONICAL.items():
            if len(canon_key) >= 5 and canon_key in key:
                return canon
    # Fallback deterministe (converge casse/accent/St) au lieu du brut.
    first = _expand_saint(candidates[0]) if candidates else None
    return _deterministic_canonical(first) if first else None

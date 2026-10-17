"""Extraction LLM des champs structures depuis le texte libre de l'annonce.

Cible: Claude Haiku 4.5 — rapide et bon marche pour un batch ~700 annonces.
Cache disque par hash de description: re-runs gratuits si rien change.
Prompt caching active sur le system prompt + few-shots (le user message
varie a chaque appel).

Cles ANTHROPIC_API_KEY doit etre dans l'environnement.
"""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import anthropic

CACHE_DIR = Path("data/cache/llm_extract")
MODEL = "claude-haiku-4-5-20251001"
SYSTEM_PROMPT_VERSION = "v2"   # bumper a chaque changement de prompt → invalide cache

SYSTEM_PROMPT = """Tu extrais des faits structures depuis des descriptions d'annonces multilogement au Quebec.

Tu reponds UNIQUEMENT avec un objet JSON valide (pas de markdown, pas d'explications) avec ces champs:
- per_unit_rents: tableau de loyers mensuels par logement (nombres CAD)
- per_unit_sizes: tableau de tailles ("3 1/2", "4 1/2", "5 1/2", "studio", etc.)
- total_annual_revenue: revenu brut annuel total si mentionne explicitement, sinon null
- renovations_done: liste des renovations recentes mentionnees (courtes, ex: "toiture 2022", "fenetres", "plomberie")
- renovations_needed: liste des travaux signales comme necessaires
- units_occupied: nombre de logements actuellement loues, sinon null
- vacant_unit_notes: liste des logements signales vacants ou bientot vacants (ex: "RDC dispo juillet 2026")
- seller_motivation: phrase courte si motivation mentionnee (succession, demenagement, retraite, etc.), sinon null
- rent_reset_potential: "low" / "medium" / "high" / "unknown" - haut si loyers explicitement sous le marche ou locataires longue-duree
- revenue_basis: "actual" / "potential" / "none" / "unknown" - la base des revenus indiques:
    "actual" = loyers en place, logements loues (revenus reels).
    "potential" = revenus projetes/pro-forma, ou logements a completer/non loues/non termines.
    "none" = aucun revenu locatif reel (terrain seul, batiment a demolir, sinistre total, vacant complet).
    "unknown" = impossible a determiner depuis la description.
- deal_flags: liste de drapeaux depuis cette liste FERMEE (n'invente AUCUNE autre valeur), [] si annonce normale:
    "fire_damage" (sinistre/incendie), "teardown" (a demolir), "land_value_only" (vendu pour le terrain),
    "project_to_complete" (projet a finaliser / logements non completes), "under_construction",
    "new_construction" (neuf/construction recente), "major_renovation_required", "not_habitable",
    "commercial_mixed_use" (usage mixte commercial + residentiel).
- confidence: 0..1 - ta confiance globale dans l'extraction

Regles:
- N'invente RIEN. Si ce n'est pas dans la description, retourne [] ou null.
- Convertis "1 200$" ou "1,200 $/mois" en 1200 (entier).
- Normalise les tailles: "3½", "3 et demi", "3 1/2" → "3 1/2".
- rent_reset_potential = "high" si la description dit explicitement "loyers sous le marche" / "potentiel d'augmentation" / "locataires longue duree depuis X ans".
- rent_reset_potential = "medium" si les revenus sont mentionnes mais sans comparaison.
- rent_reset_potential = "low" si la description suggere des loyers au marche.
- revenue_basis = "none" (+ flags teardown/land_value_only/fire_damage selon le cas) quand le batiment n'a pas de valeur / est a demolir / sinistre / la vente concerne le terrain.
- revenue_basis = "potential" quand les revenus sont "potentiels"/"projetes", ou pour un projet a completer / logements non termines / non loues.
- revenue_basis = "actual" quand des loyers en place sont decrits.

Exemples:

INPUT: 4 logements: 3 1/2 loue 950$, 4 1/2 loue 1100$/mois, 5 1/2 loue 1200$, RDC propriete du vendeur (libre des juillet 2026). Revenus actuels 37 800$/an.
OUTPUT: {"per_unit_rents":[950,1100,1200],"per_unit_sizes":["3 1/2","4 1/2","5 1/2"],"total_annual_revenue":37800,"renovations_done":[],"renovations_needed":[],"units_occupied":3,"vacant_unit_notes":["RDC libre des juillet 2026"],"seller_motivation":null,"rent_reset_potential":"unknown","revenue_basis":"actual","deal_flags":[],"confidence":0.92}

INPUT: Triplex renove en 2019 (toiture, plomberie, electricite). Revenus actuels: 19 320$/annee. Locataires stables depuis plus de 10 ans. Loyers nettement sous le marche, fort potentiel d'optimisation.
OUTPUT: {"per_unit_rents":[],"per_unit_sizes":[],"total_annual_revenue":19320,"renovations_done":["toiture 2019","plomberie 2019","electricite 2019"],"renovations_needed":[],"units_occupied":null,"vacant_unit_notes":[],"seller_motivation":null,"rent_reset_potential":"high","revenue_basis":"actual","deal_flags":[],"confidence":0.85}

INPUT: Le batiment ayant subi des dommages majeurs par le feu, la vente concerne principalement le terrain. Le batiment existant, destine a etre demoli aux frais de l'acheteur, est repute sans valeur residuelle et vendu tel quel, sans garantie legale.
OUTPUT: {"per_unit_rents":[],"per_unit_sizes":[],"total_annual_revenue":null,"renovations_done":[],"renovations_needed":[],"units_occupied":null,"vacant_unit_notes":[],"seller_motivation":null,"rent_reset_potential":"unknown","revenue_basis":"none","deal_flags":["fire_damage","teardown","land_value_only"],"confidence":0.9}

INPUT: OPPORTUNITE D'INVESTISSEMENT -- PROJET A COMPLETER. Le batiment principal est un quadruplex comportant 3 logements non completes et un logement au sous-sol. Les travaux de renovation sont deja amorces, base solide pour un entrepreneur souhaitant finaliser le projet.
OUTPUT: {"per_unit_rents":[],"per_unit_sizes":[],"total_annual_revenue":null,"renovations_done":["travaux amorces"],"renovations_needed":["logements a completer"],"units_occupied":null,"vacant_unit_notes":[],"seller_motivation":null,"rent_reset_potential":"unknown","revenue_basis":"potential","deal_flags":["project_to_complete"],"confidence":0.8}

INPUT: Belle propriete bien entretenue dans secteur paisible. Pres des ecoles. Visite sur rendez-vous.
OUTPUT: {"per_unit_rents":[],"per_unit_sizes":[],"total_annual_revenue":null,"renovations_done":[],"renovations_needed":[],"units_occupied":null,"vacant_unit_notes":[],"seller_motivation":null,"rent_reset_potential":"unknown","revenue_basis":"unknown","deal_flags":[],"confidence":0.3}
"""


def _client() -> anthropic.Anthropic:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError(
            "ANTHROPIC_API_KEY manquant dans l'environnement. "
            "Set it: export ANTHROPIC_API_KEY=sk-ant-..."
        )
    return anthropic.Anthropic()


def _cache_key(description: str) -> str:
    return hashlib.sha256(
        (SYSTEM_PROMPT_VERSION + description).encode()
    ).hexdigest()[:16]


def _cache_path(key: str) -> Path:
    return CACHE_DIR / f"{key}.json"


def cached_extraction(description: str | None) -> dict | None:
    """Extraction deja payee pour cette description exacte (cache disque), sans
    appel API. None si absente."""
    if not description or len(description) < 50:
        return None
    cached = _cache_path(_cache_key(description))
    if not cached.exists():
        return None
    try:
        return json.loads(cached.read_text())
    except (json.JSONDecodeError, OSError):
        return None  # fichier corrompu → traité comme absent, re-extrait


def with_cached_extraction(listing: "Listing") -> "Listing":
    """Reapplique l'extraction en cache a une annonce fraichement parsee.

    Le crawl reconstruit le payload depuis le HTML et ecraserait sinon les
    champs LLM a chaque passage. Description inchangee → meme cle de cache →
    champs restaures gratuitement; description modifiee → cache manquant →
    l'etape `extract` la retraitera.
    """
    extracted = cached_extraction(listing.description)
    if not extracted:
        return listing
    merged = apply_to_listing(listing.model_dump(mode="json"), extracted)
    try:
        return type(listing).model_validate(merged)
    except ValueError as e:
        # Extraction malformee : on garde l'annonce telle que parsee plutot que
        # de perdre l'annonce (et, au crawl, le reste de la source).
        print(f"[llm_extract] extraction en cache ignoree pour "
              f"{listing.source}/{listing.source_id}: {e.__class__.__name__}")
        return listing


def extract(description: str, units_hint: int | None = None,
            client: anthropic.Anthropic | None = None,
            use_cache: bool = True) -> dict | None:
    """Extrait les champs structures depuis la description. None si trop courte ou parsing echoue."""
    if not description or len(description) < 50:
        return None
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    key = _cache_key(description)
    cached = _cache_path(key)
    if use_cache:
        hit = cached_extraction(description)
        if hit is not None:
            return hit

    if client is None:
        client = _client()
    user_msg = (
        f"L'annonce a {units_hint or 'inconnu'} logement(s). Extrais les faits de cette description:\n\n"
        f"{description}"
    )
    resp = client.messages.create(
        model=MODEL,
        max_tokens=1024,
        system=[{
            "type": "text",
            "text": SYSTEM_PROMPT,
            "cache_control": {"type": "ephemeral"},
        }],
        messages=[{"role": "user", "content": user_msg}],
    )
    text = resp.content[0].text.strip()
    # Defensive: trouver le JSON meme s'il y a du texte autour
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < 0:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    # Écriture atomique : deux processus (nightly + extract manuel) écrivant la
    # même clé laissaient des fichiers avec du JSON en trop (38 trouvés).
    tmp = cached.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    os.replace(tmp, cached)
    return data


def apply_to_listing(listing_payload: dict, extracted: dict) -> dict:
    """Fusionne les champs extraits dans le payload Listing JSON."""
    # Le LLM peut renvoyer None pour un loyer inconnu (ex: [1200, None, 1400]).
    # On les ecarte: un loyer manquant sous-estime le brut, donc l'annonce ne
    # peut que moins bien passer Lepine — jamais mieux (echec conservateur).
    listing_payload["per_unit_rents"] = [
        float(r) for r in (extracted.get("per_unit_rents") or []) if r is not None
    ]
    # Idem pour les tailles : un null (taille illisible) faisait echouer la
    # validation du Listing et, au crawl, interrompait toute la source.
    listing_payload["per_unit_sizes"] = [
        str(x) for x in (extracted.get("per_unit_sizes") or []) if x is not None
    ]
    listing_payload["renovations_done"] = [
        str(x) for x in (extracted.get("renovations_done") or []) if x is not None
    ]
    listing_payload["renovations_needed"] = [
        str(x) for x in (extracted.get("renovations_needed") or []) if x is not None
    ]
    listing_payload["units_occupied"] = extracted.get("units_occupied")
    listing_payload["vacant_unit_notes"] = [
        str(x) for x in (extracted.get("vacant_unit_notes") or []) if x is not None
    ]
    listing_payload["seller_motivation"] = extracted.get("seller_motivation")
    listing_payload["rent_reset_potential"] = extracted.get("rent_reset_potential")
    listing_payload["revenue_basis"] = extracted.get("revenue_basis")
    listing_payload["deal_flags"] = [
        str(x) for x in (extracted.get("deal_flags") or []) if x is not None
    ]
    listing_payload["extraction_confidence"] = extracted.get("confidence")
    listing_payload["extracted_at"] = datetime.now(timezone.utc).isoformat()
    # Si l'annonce ne disait pas de revenue, prend l'extraction — MAIS jamais
    # des revenus pro-forma / inexistants (projet, sinistre): on ne promeut pas
    # un revenu potentiel en revenu reel, sinon le cap/MRB devient fictif.
    if (
        not listing_payload.get("annual_gross_revenue")
        and extracted.get("total_annual_revenue")
        and extracted.get("revenue_basis") not in ("none", "potential")
    ):
        listing_payload["annual_gross_revenue"] = float(extracted["total_annual_revenue"])
    return listing_payload

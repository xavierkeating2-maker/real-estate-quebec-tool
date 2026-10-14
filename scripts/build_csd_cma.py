"""Construit qc_screener/csd_cma_2021.json : municipalité (CSD) du Québec →
RMR/AR (CMA/CA) de Statistique Canada.

Source : Classification des secteurs statistiques (CSS / SAC), variante de la
CGT 2021 (IMDB TVD=1348193). Niveau A = RMR, niveau B = AR; chaque RMR/AR
liste ses subdivisions de recensement. Classification fixe jusqu'au
recensement 2026 — relancer seulement à la sortie de la CGT 2026 :

    .venv/bin/python scripts/build_csd_cma.py
"""
import html
import json
import re
import time
from pathlib import Path

import httpx

BASE = "https://www23.statcan.gc.ca/imdb/p3VD.pl"
VARIANT = {"Function": "getVD", "TVD": "1348193", "CST": "01012021", "MLV": "3"}
OUT = Path(__file__).resolve().parent.parent / "qc_screener" / "csd_cma_2021.json"
UA = "Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def _get(client: httpx.Client, **params) -> str:
    r = client.get(BASE, params={**VARIANT, **params})
    r.raise_for_status()
    time.sleep(1.0)
    return r.text


def _rows(page: str) -> list[list[str]]:
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = [
            html.unescape(re.sub(r"<[^>]+>", " ", c)).strip()
            for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)
        ]
        cells = [re.sub(r"\s+", " ", c) for c in cells]
        # 1re cellule = « 462 Montréal » (code + nom caché pour lecteurs d'écran)
        m = re.match(r"(\d{3,7})\b", cells[0]) if cells else None
        if m:
            out.append([m.group(1), *cells[1:]])
    return out


def main() -> None:
    mapping: dict[str, dict] = {}
    with httpx.Client(headers={"User-Agent": UA}, timeout=120) as c:
        for level, kind in (("A", "RMR"), ("B", "AR")):
            groups = _rows(_get(c, CVD="1348194", CPV=level, CLV="1"))
            # Codes RMR/AR du Québec : 4xx, plus 505 Ottawa - Gatineau (partie QC).
            # Le serveur IMDB répond en ~30 s par page : on saute le reste du pays.
            for code, name, *_ in groups:
                if not (code.startswith("4") or code == "505"):
                    continue
                members = _rows(_get(c, CVD="1348199", CPV=code, CLV="2"))
                qc = [m for m in members if m[0].startswith("24")]
                for csd_code, csd_name, *_ in qc:
                    mapping[csd_code] = {
                        "csd": csd_name, "cma_code": code, "cma": name, "kind": kind,
                    }
                if qc:
                    print(f"{kind} {code} {name}: {len(qc)} municipalités QC", flush=True)
    OUT.write_text(json.dumps(
        {"source": "StatCan SAC, variante CGT 2021 (IMDB TVD=1348193)",
         "csd": dict(sorted(mapping.items()))},
        ensure_ascii=False, indent=1,
    ))
    print(f"{len(mapping)} municipalités → {OUT}")


if __name__ == "__main__":
    main()

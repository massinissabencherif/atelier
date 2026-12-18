"""Mesures d'utilité par commande et agrégation médiane / p90 / taux d'échec (section 6)."""

from __future__ import annotations

import json
import math
import platform
from datetime import datetime
from pathlib import Path
from typing import Any

from atelier.config import DepotDeclare
from atelier.stockage import horodatage_iso, lire_journal

SCHEMA_MESURES_VERSION = 1
VERSION_ATELIER = "0.1.0"


def _parse_ts(valeur: Any) -> datetime | None:
    if not isinstance(valeur, str) or not valeur.strip():
        return None
    try:
        return datetime.fromisoformat(valeur)
    except ValueError:
        return None


def _jetons_cumules_passes(dossier_commande: Path) -> dict[str, int]:
    totaux: dict[str, int] = {"antigravity": 0, "codex": 0}
    dossier_passes = Path(dossier_commande) / "passes"
    if not dossier_passes.is_dir():
        return totaux
    for sous in sorted(dossier_passes.iterdir()):
        if not sous.is_dir():
            continue
        source = sous / "livraison.json"
        if not source.is_file():
            source = sous / "etat_passe.json"
        if not source.is_file():
            continue
        try:
            donnees = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        par_agent = donnees.get("jetons_par_agent", {})
        if isinstance(par_agent, dict):
            for agent, val in par_agent.items():
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    totaux[str(agent)] = totaux.get(str(agent), 0) + val
    return totaux


def _raisons_echec_journal(dossier_commande: Path) -> list[dict[str, Any]]:
    raisons: list[dict[str, Any]] = []
    for evt in lire_journal(dossier_commande):
        if evt.get("etat_nouveau") == "echec":
            details = evt.get("details") if isinstance(evt.get("details"), dict) else {}
            raisons.append(
                {
                    "ts": evt.get("ts"),
                    "etape": details.get("etape"),
                    "code": details.get("code"),
                    "motif": details.get("motif"),
                }
            )
    return raisons


def calculer_mesures_commande(
    commande: dict[str, Any],
    dossier_commande: Path,
    *,
    depot: DepotDeclare | None = None,
    etat_passe_courant: dict[str, Any] | None = None,
    horodatage_courant: str | None = None,
    etat_cible_imminent: str | None = None,
) -> dict[str, Any]:
    """Calcule l'ensemble des mesures d'utilité de la section 6 pour une commande."""
    historique = list(commande.get("historique_etats", []))
    if etat_cible_imminent is not None:
        historique.append(
            {
                "etat": etat_cible_imminent,
                "ts": horodatage_courant or horodatage_iso(),
            }
        )

    duree_par_etat_s: dict[str, float] = {}
    attente_spec_s: float = 0.0
    a_eu_decision_spec = False
    attente_livree_s: float = 0.0
    a_eu_decision_livree = False

    for i in range(len(historique) - 1):
        entree_cur = historique[i]
        entree_suiv = historique[i + 1]
        etat_nom = str(entree_cur.get("etat", ""))
        t0 = _parse_ts(entree_cur.get("ts"))
        t1 = _parse_ts(entree_suiv.get("ts"))
        if not etat_nom or t0 is None or t1 is None:
            continue
        delta = max(0.0, (t1 - t0).total_seconds())
        duree_par_etat_s[etat_nom] = round(duree_par_etat_s.get(etat_nom, 0.0) + delta, 3)
        if etat_nom == "spec_proposee":
            attente_spec_s += delta
            a_eu_decision_spec = True
        elif etat_nom == "livree":
            attente_livree_s += delta
            a_eu_decision_livree = True

    jetons = _jetons_cumules_passes(dossier_commande)
    # Si la passe courante n'est pas encore écrite en livraison.json / etat_passe.json, l'inclure sans doublon
    if etat_passe_courant is not None:
        num = etat_passe_courant.get("passe")
        deja_disque = (
            isinstance(num, int)
            and (
                (Path(dossier_commande) / "passes" / str(num) / "livraison.json").is_file()
                or (Path(dossier_commande) / "passes" / str(num) / "etat_passe.json").is_file()
            )
        )
        if not deja_disque:
            par_agent = etat_passe_courant.get("jetons_par_agent", {})
            if isinstance(par_agent, dict):
                for agent, val in par_agent.items():
                    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                        jetons[str(agent)] = jetons.get(str(agent), 0) + val

    etat_final = etat_cible_imminent or str(commande.get("etat", ""))
    nombre_passes = int(commande.get("passes_count", 0))
    if etat_passe_courant is not None and isinstance(etat_passe_courant.get("passe"), int):
        nombre_passes = max(nombre_passes, int(etat_passe_courant["passe"]))

    accepte_premier_passage: bool | None
    if etat_final == "acceptee":
        accepte_premier_passage = nombre_passes == 1
    else:
        accepte_premier_passage = None

    raisons_renvoi = list(commande.get("remarques_renvoi", []))
    raisons_echec = _raisons_echec_journal(dossier_commande)

    duree_totale_s = round(sum(duree_par_etat_s.values()), 3)

    return {
        "schema_version": SCHEMA_MESURES_VERSION,
        "commande_id": str(commande["id"]),
        "depot": str(commande["depot"]),
        "voie": str(commande.get("voie", "")),
        "etat": etat_final,
        "duree_par_etat_s": duree_par_etat_s,
        "duree_totale_s": duree_totale_s,
        "temps_attente_massi_s": {
            "spec_proposee": round(attente_spec_s, 3) if a_eu_decision_spec else None,
            "livree": round(attente_livree_s, 3) if a_eu_decision_livree else None,
        },
        "nombre_passes": nombre_passes,
        "accepte_premier_passage": accepte_premier_passage,
        "raisons_echec": raisons_echec,
        "raisons_renvoi": raisons_renvoi,
        "jetons_par_agent": jetons,
        "regressions_apres_acceptation": list(commande.get("regressions_apres_acceptation", [])),
        "versions": {
            "atelier": VERSION_ATELIER,
            "python": platform.python_version(),
            "image": depot.image if depot is not None else None,
        },
        "sha": {
            "base_sha": commande.get("base_sha"),
            "head_sha": commande.get("head_sha"),
            "merge_sha": commande.get("merge_sha"),
        },
        "calcule_le": horodatage_courant or horodatage_iso(),
    }


def centile(valeurs: list[float], p: float) -> float | None:
    """Calcule le centile `p` (0..100) par interpolation linéaire (50 = médiane, 90 = p90)."""
    if not valeurs:
        return None
    triees = sorted(float(v) for v in valeurs)
    if len(triees) == 1:
        return round(triees[0], 3)
    rang = (p / 100.0) * (len(triees) - 1)
    bas = math.floor(rang)
    haut = math.ceil(rang)
    if bas == haut:
        return round(triees[bas], 3)
    frac = rang - bas
    return round(triees[bas] + frac * (triees[haut] - triees[bas]), 3)


def aggreger_mesures(liste_mesures: list[dict[str, Any]]) -> dict[str, Any]:
    """Agrège les mesures d'un ensemble de commandes (médiane, 90e centile, taux d'échec)."""
    total = len(liste_mesures)
    if total == 0:
        return {
            "total": 0,
            "taux_echec": 0.0,
            "taux_accepte_premier_passage": None,
            "duree_totale_mediane_s": None,
            "duree_totale_p90_s": None,
            "duree_par_etat_mediane_s": {},
            "duree_par_etat_p90_s": {},
            "jetons_par_agent_total": {},
        }

    avec_echec = sum(
        1
        for m in liste_mesures
        if m.get("etat") == "echec" or bool(m.get("raisons_echec"))
    )
    acceptees = [m for m in liste_mesures if m.get("accepte_premier_passage") is not None]
    taux_premier = (
        round(
            sum(1 for m in acceptees if m["accepte_premier_passage"] is True) / len(acceptees),
            4,
        )
        if acceptees
        else None
    )

    durees_totales = [float(m.get("duree_totale_s", 0.0)) for m in liste_mesures]
    par_etat: dict[str, list[float]] = {}
    jetons_totaux: dict[str, int] = {}

    for m in liste_mesures:
        for nom_etat, d in (m.get("duree_par_etat_s") or {}).items():
            par_etat.setdefault(str(nom_etat), []).append(float(d))
        for agent, j in (m.get("jetons_par_agent") or {}).items():
            jetons_totaux[str(agent)] = jetons_totaux.get(str(agent), 0) + int(j)

    return {
        "total": total,
        "taux_echec": round(avec_echec / total, 4),
        "taux_accepte_premier_passage": taux_premier,
        "duree_totale_mediane_s": centile(durees_totales, 50.0),
        "duree_totale_p90_s": centile(durees_totales, 90.0),
        "duree_par_etat_mediane_s": {
            e: centile(vals, 50.0) for e, vals in sorted(par_etat.items())
        },
        "duree_par_etat_p90_s": {
            e: centile(vals, 90.0) for e, vals in sorted(par_etat.items())
        },
        "jetons_par_agent_total": jetons_totaux,
    }

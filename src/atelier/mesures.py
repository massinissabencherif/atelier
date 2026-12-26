"""Mesures d'utilité par commande et agrégation médiane / p90 / taux d'échec (section 6)."""

from __future__ import annotations

import json
import math
import platform
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from atelier.config import DepotDeclare
from atelier.etats import ETATS_ATTENTE_MASSI, ETATS_TRAVAIL_FORGE, NATURE_DEFAUT, Etat, Nature
from atelier.stockage import horodatage_iso, lire_journal

SCHEMA_MESURES_VERSION = 1
VERSION_ATELIER = "0.1.0"
_PARIS = ZoneInfo("Europe/Paris")


def _parse_ts(valeur: Any) -> datetime | None:
    """Horodatage ISO, ou None. Sans fuseau, il est lu à l'heure de Paris."""
    if not isinstance(valeur, str) or not valeur.strip():
        return None
    try:
        instant = datetime.fromisoformat(valeur)
    except ValueError:
        return None
    return instant if instant.tzinfo is not None else instant.replace(tzinfo=_PARIS)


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


# --- Utilité (contrat affiché par le Trône) ---

SCHEMA_UTILITE_VERSION = 2
NB_SEMAINES = 8
NB_RECENTES = 20
_ETATS_REUSSIS = frozenset({Etat.ACCEPTEE.value, Etat.RAPPORT_PRET.value})
_VALEURS_MASSI = frozenset(e.value for e in ETATS_ATTENTE_MASSI)
_VALEURS_FORGE = frozenset(e.value for e in ETATS_TRAVAIL_FORGE)


def _entier_positif(valeur: Any) -> bool:
    return isinstance(valeur, int) and not isinstance(valeur, bool) and valeur >= 0


def _jetons_par_agent(dossier: Path, nature: str) -> dict[str, int]:
    """Jetons connus de la commande ; dictionnaire vide si rien n'a été relevé."""
    if nature == Nature.MODIFICATION.value:
        return {a: n for a, n in _jetons_cumules_passes(dossier).items() if n > 0}
    source = "analyse/collecte.json" if nature == Nature.ANALYSE.value else "etude/fabrication.json"
    try:
        releves = json.loads((dossier / source).read_text(encoding="utf-8")).get("jetons_par_agent")
    except (OSError, json.JSONDecodeError, AttributeError):
        return {}
    if not isinstance(releves, dict):
        return {}
    return {str(a): n for a, n in releves.items() if _entier_positif(n) and n > 0}


def calculer_utilite_commande(
    commande: dict[str, Any], dossier: Path, *, maintenant: datetime
) -> dict[str, Any]:
    """Temps de Massi et de la Forge pour une commande.

    L'état courant court jusqu'à `maintenant`, sauf s'il est final ou en échec : un échec laissé de côté n'est pas
    une attente. Un échec suivi d'un nouvel essai, lui, a bien attendu Massi. Un intervalle dont une borne n'a pas
    d'horodatage n'est attribué à personne.
    """
    historique = [
        (str(e.get("etat", "")), _parse_ts(e.get("ts"))) for e in commande.get("historique_etats") or []
    ]
    etat = str(commande.get("etat", ""))
    nature = str(commande.get("nature") or NATURE_DEFAUT.value)
    massi_s = forge_s = None
    if any(ts is not None for _, ts in historique):
        fin_courante = None if historique[-1][0] == Etat.ECHEC.value else maintenant
        fins = [ts for _, ts in historique[1:]] + [fin_courante]
        durees = [
            (nom, max(0.0, (fin - debut).total_seconds()))
            for (nom, debut), fin in zip(historique, fins)
            if debut is not None and fin is not None
        ]
        massi_s = round(sum(d for nom, d in durees if nom in _VALEURS_MASSI), 3)
        forge_s = round(sum(d for nom, d in durees if nom in _VALEURS_FORGE), 3)
    jetons = _jetons_par_agent(dossier, nature)
    return {
        "id": str(commande["id"]),
        "titre": str(commande.get("titre") or ""),
        "depot": str(commande.get("depot") or ""),
        "nature": nature,
        "voie": str(commande.get("voie") or ""),
        "etat": etat,
        "cree_le": commande.get("cree_le"),
        "duree_totale_s": None if massi_s is None else round(massi_s + forge_s, 3),
        "massi_s": massi_s,
        "forge_s": forge_s,
        "passes": int(commande.get("passes_count") or 0),
        "renvois": len(commande.get("remarques_renvoi") or []),
        "jetons": sum(jetons.values()) if jetons else None,
        "jetons_par_agent": jetons,
        "dernier_changement": historique[-1][1] if historique else None,
    }


def _taux(partie: int, total: int) -> float | None:
    return round(partie / total, 4) if total else None


def _bloc_nature(lot: list[dict[str, Any]]) -> dict[str, Any]:
    """Une commande en cours ne compte ni dans les taux ni dans les médianes ; une abandonnée non plus."""
    terminees = [u for u in lot if u["etat"] in _ETATS_REUSSIS]
    echecs = [u for u in lot if u["etat"] == Etat.ECHEC.value]
    abandonnees = [u for u in lot if u["etat"] == Etat.ABANDONNEE.value]
    acceptees = [u for u in lot if u["etat"] == Etat.ACCEPTEE.value]
    jetons: dict[str, int] = {}
    for u in lot:
        for agent, n in u["jetons_par_agent"].items():
            jetons[agent] = jetons.get(agent, 0) + n

    def _centile(cle: str, p: float) -> float | None:
        return centile([u[cle] for u in terminees if u[cle] is not None], p)

    return {
        "total": len(lot),
        "terminees": len(terminees),
        "en_cours": len(lot) - len(terminees) - len(echecs) - len(abandonnees),
        "echecs": len(echecs),
        "abandonnees": len(abandonnees),
        "taux_echec": _taux(len(echecs), len(terminees) + len(echecs)),
        "taux_premier_passage": _taux(sum(u["passes"] == 1 for u in acceptees), len(acceptees)),
        "duree_mediane_s": _centile("duree_totale_s", 50.0),
        "duree_p90_s": _centile("duree_totale_s", 90.0),
        "massi_mediane_s": _centile("massi_s", 50.0),
        "forge_mediane_s": _centile("forge_s", 50.0),
        "renvois": sum(u["renvois"] for u in lot),
        "jetons_par_agent": jetons,
    }


def _cle_semaine(instant: datetime) -> str:
    annee, semaine, _ = instant.astimezone(_PARIS).isocalendar()
    return f"{annee}-W{semaine:02d}"


def _semaines(utilites: list[dict[str, Any]], maintenant: datetime) -> list[dict[str, Any]]:
    jour = maintenant.astimezone(_PARIS)
    par_semaine = {
        cle: {"semaine": cle, "terminees": 0, "echecs": 0, "massi_s": 0.0}
        for cle in (_cle_semaine(jour - timedelta(weeks=i)) for i in reversed(range(NB_SEMAINES)))
    }
    for u in utilites:
        reussie = u["etat"] in _ETATS_REUSSIS
        if not (reussie or u["etat"] == Etat.ECHEC.value) or u["dernier_changement"] is None:
            continue
        ligne = par_semaine.get(_cle_semaine(u["dernier_changement"]))
        if ligne is not None:
            ligne["terminees" if reussie else "echecs"] += 1
            if reussie:
                ligne["massi_s"] = round(ligne["massi_s"] + (u["massi_s"] or 0.0), 3)
    return list(par_semaine.values())


def agreger_utilite(
    utilites: list[dict[str, Any]], *, maintenant: datetime, illisibles: int = 0
) -> dict[str, Any]:
    """Agrégat affiché par le Trône : par nature, par semaine, et les commandes récentes."""
    internes = ("jetons_par_agent", "dernier_changement")
    ancien = datetime.min.replace(tzinfo=UTC)
    recentes = sorted(utilites, key=lambda u: (_parse_ts(u["cree_le"]) or ancien, u["id"]), reverse=True)
    return {
        "schema_version": SCHEMA_UTILITE_VERSION,
        "illisibles": illisibles,
        "par_nature": {
            n.value: _bloc_nature([u for u in utilites if u["nature"] == n.value]) for n in Nature
        },
        "semaines": _semaines(utilites, maintenant),
        "recentes": [
            {c: v for c, v in u.items() if c not in internes} for u in recentes[:NB_RECENTES]
        ],
    }

"""Interface JSON pure pour le Trône (version_api = 1, sans dépendance au Trône)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atelier import noyau
from atelier.config import Config, charger_config
from atelier.erreurs import ConfigurationInvalide, ErreurAtelier
from atelier.etats import NATURE_DEFAUT, Etat
from atelier.mesures import (
    aggreger_mesures,
    agreger_utilite,
    calculer_mesures_commande,
    calculer_utilite_commande,
)
from atelier.stockage import dossier_de_commande, lire_commande_sans_attendre, lire_journal

VERSION_API = 1

_PROCHAINE_ACTION_MASSI: dict[str, str | None] = {
    Etat.SPEC_EN_COURS.value: None,
    Etat.PLAN_EN_COURS.value: None,
    Etat.SPEC_PROPOSEE.value: "valider_spec",
    Etat.EN_ATTENTE.value: "lancer_fabrication",
    Etat.EN_FABRICATION.value: None,
    Etat.ANNULATION_DEMANDEE.value: None,
    Etat.VERIFICATION.value: None,
    Etat.LIVREE.value: "accepter",
    Etat.INTEGRATION.value: None,
    Etat.PUSH_EN_ATTENTE.value: "reessayer",
    Etat.CONFLIT.value: "reessayer",
    Etat.ANALYSE_EN_COURS.value: None,
    Etat.ETUDE_PLAN_EN_COURS.value: None,
    Etat.ETUDE_PLAN_PROPOSE.value: "valider_plan_etude",
    Etat.ETUDE_FABRICATION.value: None,
    Etat.ETUDE_EXECUTION.value: None,
    Etat.RAPPORT_EN_COURS.value: None,
    Etat.RAPPORT_PRET.value: "lire_rapport",
    Etat.INTERROMPUE.value: "reprendre",
    Etat.ECHEC.value: "reessayer",
    Etat.ACCEPTEE.value: None,
    Etat.ABANDONNEE.value: None,
}

_ACTIONS_POSSIBLES: dict[str, tuple[str, ...]] = {
    Etat.SPEC_EN_COURS.value: ("abandonner",),
    Etat.PLAN_EN_COURS.value: ("abandonner",),
    Etat.SPEC_PROPOSEE.value: ("valider_spec", "corriger_spec", "abandonner"),
    Etat.EN_ATTENTE.value: ("lancer_fabrication", "abandonner"),
    Etat.EN_FABRICATION.value: ("abandonner",),
    Etat.ANNULATION_DEMANDEE.value: (),
    Etat.VERIFICATION.value: ("abandonner",),
    Etat.LIVREE.value: ("accepter", "renvoyer", "abandonner"),
    Etat.INTEGRATION.value: (),
    Etat.PUSH_EN_ATTENTE.value: ("reessayer", "abandonner"),
    Etat.CONFLIT.value: ("reessayer", "abandonner"),
    Etat.ANALYSE_EN_COURS.value: ("abandonner",),
    Etat.ETUDE_PLAN_EN_COURS.value: ("abandonner",),
    Etat.ETUDE_PLAN_PROPOSE.value: ("valider_plan_etude", "corriger_plan_etude", "abandonner"),
    Etat.ETUDE_FABRICATION.value: ("abandonner",),
    Etat.ETUDE_EXECUTION.value: ("abandonner",),
    Etat.RAPPORT_EN_COURS.value: (),
    Etat.RAPPORT_PRET.value: ("lire_rapport", "classer"),
    Etat.INTERROMPUE.value: ("reprendre", "abandonner"),
    Etat.ECHEC.value: ("reessayer", "abandonner"),
    Etat.ACCEPTEE.value: (),
    Etat.ABANDONNEE.value: (),
}


def _reussite(donnees: Any) -> dict[str, Any]:
    return {
        "version_api": VERSION_API,
        "ok": True,
        "donnees": donnees,
    }


def _echec(exc: ErreurAtelier) -> dict[str, Any]:
    return {
        "version_api": VERSION_API,
        "ok": False,
        "erreur": exc.en_dict(),
    }


def _resoudre_config(cfg: Config | Path | str | None) -> Config:
    if isinstance(cfg, Config):
        return cfg
    if isinstance(cfg, (Path, str)):
        return charger_config(Path(cfg))
    if cfg is None:
        return charger_config()
    raise ConfigurationInvalide(
        f"Configuration invalide : type inattendu {type(cfg).__name__}",
        details={"type": type(cfg).__name__},
    )


def prochaine_action_massi(etat: str, *, classee: bool = False) -> str | None:
    """Renvoie la prochaine action attendue de Massi pour l'état donné, ou `None`."""
    etat_val = str(etat)
    if etat_val == Etat.RAPPORT_PRET.value and classee:
        return None
    return _PROCHAINE_ACTION_MASSI.get(etat_val)


def actions_possibles(etat: str, *, classee: bool = False) -> list[str]:
    """Renvoie la liste ordonnée des actions disponibles pour Massi dans l'état donné."""
    etat_val = str(etat)
    if etat_val == Etat.RAPPORT_PRET.value and classee:
        return ["lire_rapport"]
    return list(_ACTIONS_POSSIBLES.get(etat_val, ()))


def depuis_quand(cmd: dict[str, Any]) -> str | None:
    """Horodatage ISO d'entrée dans l'état courant."""
    historique = cmd.get("historique_etats")
    if isinstance(historique, list) and historique:
        dernier = historique[-1]
        if isinstance(dernier, dict) and isinstance(dernier.get("ts"), str):
            return dernier["ts"]
    mod = cmd.get("modifie_le")
    if isinstance(mod, str):
        return mod
    cree = cmd.get("cree_le")
    return cree if isinstance(cree, str) else None


def resumer_commande(cmd: dict[str, Any]) -> dict[str, Any]:
    """Construit l'entrée résumée JSON d'une commande pour `commandes(cfg)`."""
    etat_val = str(cmd["etat"])
    est_classee = bool(cmd.get("classee", False))
    return {
        "id": str(cmd["id"]),
        "titre": str(cmd["titre"]),
        "depot": str(cmd["depot"]),
        "nature": str(cmd.get("nature") or NATURE_DEFAUT.value),
        "conversation_id": cmd.get("conversation_id"),
        "classee": est_classee,
        "voie": str(cmd["voie"]),
        "etat": etat_val,
        "revision": int(cmd["revision"]),
        "depuis": depuis_quand(cmd),
        "cree_le": cmd.get("cree_le"),
        "modifie_le": cmd.get("modifie_le"),
        "prochaine_action_massi": prochaine_action_massi(etat_val, classee=est_classee),
        "actions_possibles": actions_possibles(etat_val, classee=est_classee),
        "passes_count": int(cmd.get("passes_count", 0)),
        "branche": cmd.get("branche"),
        "head_sha": cmd.get("head_sha"),
        "merge_sha": cmd.get("merge_sha"),
        "merge_sha_en_attente": cmd.get("merge_sha_en_attente"),
        "motif_attente": cmd.get("motif_attente"),
        "motif_echec": cmd.get("motif_echec"),
        "etape_interrompue": cmd.get("etape_interrompue"),
    }


def _lire_texte_si_present(chemin: Path) -> str | None:
    if not chemin.is_file():
        return None
    try:
        return chemin.read_text(encoding="utf-8")
    except OSError:
        return None


def _lire_json_si_present(chemin: Path) -> dict[str, Any] | None:
    if not chemin.is_file():
        return None
    try:
        donnees = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return donnees if isinstance(donnees, dict) else None


def _charger_passes(dossier_commande: Path) -> list[dict[str, Any]]:
    dossier_passes = dossier_commande / "passes"
    if not dossier_passes.is_dir():
        return []

    sous_dossiers: list[tuple[int, Path]] = []
    for entree in dossier_passes.iterdir():
        if entree.is_dir() and entree.name.isdigit():
            sous_dossiers.append((int(entree.name), entree))
    sous_dossiers.sort(key=lambda pair: pair[0])

    passes: list[dict[str, Any]] = []
    for num, chemin_passe in sous_dossiers:
        passes.append(
            {
                "numero": num,
                "plan": _lire_json_si_present(chemin_passe / "plan.json"),
                "etat_passe": _lire_json_si_present(chemin_passe / "etat_passe.json"),
                "verification": _lire_json_si_present(chemin_passe / "verification.json"),
                "livraison": _lire_json_si_present(chemin_passe / "livraison.json"),
                "livraison_markdown": _lire_texte_si_present(chemin_passe / "livraison.md"),
                "signature": _lire_json_si_present(chemin_passe / "signature_acceptation.json"),
                "intention_integration": _lire_json_si_present(
                    chemin_passe / "intention_integration.json"
                ),
            }
        )
    return passes


def _construire_detail_commande(config: Config, cmd: dict[str, Any]) -> dict[str, Any]:
    cid = str(cmd["id"])
    dossier = dossier_de_commande(config.dossier_commandes, cid)
    passes = _charger_passes(dossier)

    demande = _lire_texte_si_present(dossier / "demande.md")
    spec = _lire_texte_si_present(dossier / "spec.md")
    plan = _lire_json_si_present(dossier / "plan.json")
    if plan is None and passes:
        for p in reversed(passes):
            if p["plan"] is not None:
                plan = p["plan"]
                break

    livraison: dict[str, Any] | None = None
    for p in reversed(passes):
        if p["livraison"] is not None:
            livraison = p["livraison"]
            break

    mesures = _lire_json_si_present(dossier / "mesures.json")
    if mesures is None:
        depot = config.depots.get(str(cmd["depot"]))
        mesures = calculer_mesures_commande(cmd, dossier, depot=depot)

    rapport_json = _lire_json_si_present(dossier / "rapport.json")
    rapport_md = _lire_texte_si_present(dossier / "rapport.md")
    plan_etude = _lire_json_si_present(dossier / "plan_etude.json")
    plan_etude_md = _lire_texte_si_present(dossier / "plan_etude.md")

    journal = lire_journal(dossier)
    resume = resumer_commande(cmd)
    return {
        **resume,
        "commande": dict(cmd),
        "demande": demande,
        "spec": spec,
        "plan": plan,
        "plan_etude": plan_etude,
        "plan_etude_markdown": plan_etude_md,
        "passes": passes,
        "livraison": livraison,
        "rapport_json": rapport_json,
        "rapport_markdown": rapport_md,
        "mesures": mesures,
        "journal": journal,
    }


def _executer_api(fn: Callable[[], Any]) -> dict[str, Any]:
    try:
        return _reussite(fn())
    except ErreurAtelier as exc:
        return _echec(exc)


# --- Lecture ---


def commandes(cfg: Config | Path | str | None = None) -> dict[str, Any]:
    """Renvoie la liste résumée de toutes les commandes (`version_api: 1`)."""

    def _run() -> list[dict[str, Any]]:
        config = _resoudre_config(cfg)
        liste = noyau.etat(None, config=config)
        assert isinstance(liste, list)
        return [resumer_commande(c) for c in liste]

    return _executer_api(_run)


def commande(cfg: Config | Path | str | None, commande_id: str) -> dict[str, Any]:
    """Renvoie le détail complet d'une commande (demande, spec, plan, passes, livraison, mesures)."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        cmd = noyau.etat(commande_id, config=config)
        assert isinstance(cmd, dict)
        return _construire_detail_commande(config, cmd)

    return _executer_api(_run)


def rapport(cfg: Config | Path | str | None, commande_id: str) -> dict[str, Any]:
    """Renvoie le rapport d'une commande (`donnees`: `{"markdown": str, "json": dict}`)."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        cmd = noyau.etat(commande_id, config=config)
        assert isinstance(cmd, dict)
        dossier = dossier_de_commande(config.dossier_commandes, str(cmd["id"]))
        md = _lire_texte_si_present(dossier / "rapport.md")
        donnees_json = _lire_json_si_present(dossier / "rapport.json")
        if md is None or donnees_json is None:
            raise ErreurAtelier(
                f"Rapport indisponible pour la commande {commande_id}",
                code="RAPPORT_INDISPONIBLE",
                details={"commande_id": commande_id, "etat": cmd["etat"]},
            )
        return {"markdown": md, "json": donnees_json}

    return _executer_api(_run)


def _mesures_enregistrees(dossier: Path) -> dict[str, Any] | None:
    """`mesures.json` s'il est exploitable ; None sinon, et les mesures sont recalculées."""
    enregistrees = _lire_json_si_present(dossier / "mesures.json")
    if enregistrees is None:
        return None
    try:
        aggreger_mesures([enregistrees])
    except (ValueError, TypeError, AttributeError):
        return None
    return enregistrees


def mesures_globales(cfg: Config | Path | str | None = None) -> dict[str, Any]:
    """Mesures d'utilité : agrégat historique, puis par nature, par semaine et commandes récentes.

    Lecture seule. Une commande illisible est comptée dans `illisibles` et n'empêche pas de voir les autres.
    """

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        maintenant = datetime.now(UTC)
        racine = Path(config.dossier_commandes)
        dossiers = sorted(racine.iterdir()) if racine.is_dir() else []
        anciennes: list[dict[str, Any]] = []
        utilites: list[dict[str, Any]] = []
        illisibles = 0
        for dossier in dossiers:
            if dossier.name.startswith(".") or not dossier.is_dir():
                continue
            try:
                cmd = lire_commande_sans_attendre(config.dossier_commandes, dossier.name)
                ancienne = _mesures_enregistrees(dossier) or calculer_mesures_commande(
                    cmd, dossier, depot=config.depots.get(str(cmd["depot"]))
                )
                utilite = calculer_utilite_commande(cmd, dossier, maintenant=maintenant)
            except (ErreurAtelier, OSError, ValueError, KeyError, TypeError, AttributeError):
                illisibles += 1
                continue
            anciennes.append(ancienne)
            utilites.append(utilite)
        return {
            **aggreger_mesures(anciennes),
            **agreger_utilite(utilites, maintenant=maintenant, illisibles=illisibles),
        }

    return _executer_api(_run)


# --- Actions ---


def commander(
    cfg: Config | Path | str | None,
    depot: str,
    titre: str,
    *,
    texte: str | None = None,
    idee: str | None = None,
    rapide: bool = False,
    conversation_id: str | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Crée une nouvelle commande."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.commander(
            depot,
            titre,
            texte=texte,
            idee=idee,
            rapide=rapide,
            conversation_id=conversation_id,
            config=config,
            cle_idempotence=cle_idempotence,
            lancer_travailleur=lancer_travailleur,
        )

    return _executer_api(_run)


def commander_analyse(
    cfg: Config | Path | str | None,
    question: str,
    cible: dict[str, Any],
    *,
    agents: list[str] | None = None,
    conversation_id: str | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Crée une commande d'analyse croisée."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.commander_analyse(
            question,
            cible,
            agents=agents,
            conversation_id=conversation_id,
            config=config,
            cle_idempotence=cle_idempotence,
            lancer_travailleur=lancer_travailleur,
        )

    return _executer_api(_run)


def commander_etude(
    cfg: Config | Path | str | None,
    question: str,
    depot: str,
    *,
    conversation_id: str | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Crée une commande d'étude et lance la rédaction du plan d'étude."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.commander_etude(
            question,
            depot,
            conversation_id=conversation_id,
            config=config,
            cle_idempotence=cle_idempotence,
            lancer_travailleur=lancer_travailleur,
        )

    return _executer_api(_run)


def valider_plan_etude(
    cfg: Config | Path | str | None,
    commande_id: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Valide le plan d'étude proposé et lance fabrication ou exécution."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.valider_plan_etude(
            commande_id,
            revision=revision,
            cle_idempotence=cle_idempotence,
            config=config,
            lancer_travailleur=lancer_travailleur,
        )

    return _executer_api(_run)


def corriger_plan_etude(
    cfg: Config | Path | str | None,
    commande_id: str,
    remarque: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Demande une correction du plan d'étude (`etude_plan_propose -> etude_plan_en_cours`)."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.corriger_plan_etude(
            commande_id,
            remarque,
            revision=revision,
            cle_idempotence=cle_idempotence,
            config=config,
            lancer_travailleur=lancer_travailleur,
        )

    return _executer_api(_run)


def valider_spec(
    cfg: Config | Path | str | None,
    commande_id: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
) -> dict[str, Any]:
    """Valide la spécification proposée (`spec_proposee -> en_attente`)."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.valider_spec(
            commande_id,
            config=config,
            revision=revision,
            cle_idempotence=cle_idempotence,
        )

    return _executer_api(_run)


def corriger_spec(
    cfg: Config | Path | str | None,
    commande_id: str,
    remarque: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Demande une correction de spécification (`spec_proposee -> spec_en_cours`)."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.corriger_spec(
            commande_id,
            remarque,
            config=config,
            revision=revision,
            cle_idempotence=cle_idempotence,
            lancer_travailleur=lancer_travailleur,
        )

    return _executer_api(_run)


def lancer_fabrication(
    cfg: Config | Path | str | None,
    commande_id: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Lance la fabrication d'une commande en attente (`en_attente -> en_fabrication`)."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.lancer_fabrication(
            commande_id,
            config=config,
            revision=revision,
            cle_idempotence=cle_idempotence,
            lancer_travailleur=lancer_travailleur,
        )

    return _executer_api(_run)


def accepter(
    cfg: Config | Path | str | None,
    commande_id: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lanceur_enclume: Callable[..., Any] | None = None,
    lancer_travailleur: bool = False,
) -> dict[str, Any]:
    """Accepte une commande livrée (Touch ID, fusion, retest Enclume, push)."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.accepter(
            commande_id,
            config=config,
            revision=revision,
            cle_idempotence=cle_idempotence,
            lanceur_enclume=lanceur_enclume,
            lancer_travailleur=lancer_travailleur,
        )

    return _executer_api(_run)


def renvoyer(
    cfg: Config | Path | str | None,
    commande_id: str,
    remarque: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
) -> dict[str, Any]:
    """Renvoie une commande livrée (`livree -> en_attente`, passe N+1)."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.renvoyer(
            commande_id,
            remarque,
            config=config,
            revision=revision,
            cle_idempotence=cle_idempotence,
        )

    return _executer_api(_run)


def abandonner(
    cfg: Config | Path | str | None,
    commande_id: str,
    *,
    motif: str | None = None,
    revision: int | None = None,
    cle_idempotence: str | None = None,
) -> dict[str, Any]:
    """Abandonne une commande."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.abandonner(
            commande_id,
            motif=motif,
            config=config,
            revision=revision,
            cle_idempotence=cle_idempotence,
        )

    return _executer_api(_run)


def reessayer(
    cfg: Config | Path | str | None,
    commande_id: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
) -> dict[str, Any]:
    """Réessaie une commande en `echec`, `conflit` ou `push_en_attente`."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.reessayer(
            commande_id,
            config=config,
            revision=revision,
            cle_idempotence=cle_idempotence,
            lancer_travailleur=lancer_travailleur,
        )

    return _executer_api(_run)


def reprendre(
    cfg: Config | Path | str | None,
    commande_id: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
    lancer_travailleur: bool = True,
    lanceur_enclume: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Reprend une commande `interrompue`."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.reprendre(
            commande_id,
            config=config,
            revision=revision,
            cle_idempotence=cle_idempotence,
            lancer_travailleur=lancer_travailleur,
            lanceur_enclume=lanceur_enclume,
        )

    return _executer_api(_run)


def classer(
    cfg: Config | Path | str | None,
    commande_id: str,
    *,
    revision: int | None = None,
    cle_idempotence: str | None = None,
) -> dict[str, Any]:
    """Classe une commande dont le rapport est prêt (`rapport_pret`, idempotent)."""

    def _run() -> dict[str, Any]:
        config = _resoudre_config(cfg)
        return noyau.classer(
            commande_id,
            config=config,
            revision=revision,
            cle_idempotence=cle_idempotence,
        )

    return _executer_api(_run)

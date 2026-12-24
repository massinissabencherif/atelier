"""Journalisation de chaque transition au registre des Archives."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from archives.registre import TYPES_ENTREE, Registre

from atelier.stockage import empreinte_fichier

TYPE_COMMANDE_SUPPORTE: bool = "commande" in TYPES_ENTREE

_DOCUMENTS_RACINE: tuple[str, ...] = (
    "identite.json",
    "commande.json",
    "demande.md",
    "spec.md",
    "plan.json",
    "plan_etude.json",
    "plan_etude.md",
    "rapport.json",
    "rapport.md",
    "mesures.json",
)


def calculer_empreintes_documents(dossier_commande: Path) -> dict[str, str]:
    """Calcule les empreintes SHA-256 de tous les documents présents de la commande."""
    dossier = Path(dossier_commande)
    empreintes: dict[str, str] = {}
    for nom in _DOCUMENTS_RACINE:
        chemin = dossier / nom
        if chemin.is_file():
            empreintes[nom] = empreinte_fichier(chemin)

    dossier_passes = dossier / "passes"
    if dossier_passes.is_dir():
        for fichier in sorted(dossier_passes.rglob("*")):
            if fichier.is_file() and not fichier.name.startswith("."):
                rel = fichier.relative_to(dossier).as_posix()
                empreintes[rel] = empreinte_fichier(fichier)

    return empreintes


def inscrire_transition(
    chemin_registre: Path,
    dossier_commande: Path,
    commande: dict[str, Any],
    *,
    etat_precedent: str | None,
    etat_nouveau: str,
    action: str,
    cle_idempotence: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Inscrit une transition dans le registre chaîné des Archives (idempotent par révision).

    Utilise le type `commande` si `archives.registre.TYPES_ENTREE` le supporte ;
    sinon bascule temporairement sur `decision` avec `donnees["type_reel"] = "commande"`.
    """
    commande_id = str(commande["id"])
    revision = int(commande["revision"])
    depot = str(commande["depot"])

    identifiant = f"forge:atelier:{commande_id}:r{revision}:{etat_nouveau}"
    depart = etat_precedent if etat_precedent is not None else "creation"
    objet = f"Commande {commande_id} ({depot}) : {depart} -> {etat_nouveau}"

    donnees: dict[str, Any] = {
        "commande_id": commande_id,
        "depot": depot,
        "titre": commande.get("titre"),
        "nature": commande.get("nature", "modification"),
        "voie": commande.get("voie"),
        "action": action,
        "etat_precedent": etat_precedent,
        "etat_nouveau": etat_nouveau,
        "revision": revision,
        "base_sha": commande.get("base_sha"),
        "head_sha": commande.get("head_sha"),
        "merge_sha": commande.get("merge_sha"),
    }
    if commande.get("conversation_id") is not None:
        donnees["conversation_id"] = commande.get("conversation_id")
    if cle_idempotence is not None:
        donnees["cle_idempotence"] = cle_idempotence
    if details:
        donnees["details"] = dict(details)
        if "signature" in details:
            donnees["signature"] = details["signature"]

    if "commande" in TYPES_ENTREE:
        type_entree = "commande"
    else:
        type_entree = "decision"
        donnees["type_reel"] = "commande"

    empreintes = calculer_empreintes_documents(dossier_commande)
    registre = Registre(Path(chemin_registre))
    return registre.ajouter_si_absent(
        type=type_entree,
        id=identifiant,
        objet=objet,
        empreintes=empreintes,
        origine="atelier",
        donnees=donnees,
    )

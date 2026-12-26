"""Stockage atomique, verrous, révisions/CAS, outbox, journal append-only, baux et idempotence."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from atelier.erreurs import (
    BailPerdu,
    CommandeCorrompue,
    CommandeIntrouvable,
    DemandeInvalide,
    ErreurStockage,
    RevisionPerimee,
    TransitionInterdite,
)
from atelier.etats import (
    ETATS_ACTIFS,
    ETATS_INITIAUX,
    ETATS_INITIAUX_PAR_NATURE,
    NATURE_DEFAUT,
    Etat,
    Nature,
    valider_transition,
)

_CONVERSATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")

SCHEMA_COMMANDE_VERSION = 1
SCHEMA_IDENTITE_VERSION = 1
SCHEMA_BAIL_VERSION = 1
SCHEMA_OUTBOX_VERSION = 1
FICHIER_IDENTITE = "identite.json"
DELAI_GRACE_DEMARRAGE_S = 30
BAIL_STATUT_DEMARRAGE = "demarrage"
BAIL_STATUT_ACTIF = "actif"
FUSEAU_PARIS = ZoneInfo("Europe/Paris")


def maintenant_paris() -> datetime:
    return datetime.now(FUSEAU_PARIS)


def horodatage_iso(moment: datetime | None = None) -> str:
    dt = moment if moment is not None else maintenant_paris()
    return dt.isoformat(timespec="seconds")


def horodatage_precise_iso(moment: datetime | None = None) -> str:
    """Horodatage ISO à la milliseconde (évite la troncature d'une seconde sur les TTL courts)."""
    dt = moment if moment is not None else maintenant_paris()
    return dt.isoformat(timespec="milliseconds")


def cle_idempotence_action(commande_id: str, revision: int, action: str) -> str:
    """Construit la clé d'idempotence canonique <id>:<révision>:<action>."""
    return f"{commande_id}:{revision}:{action}"


def empreinte_fichier(chemin: Path) -> str:
    """Calcule l'empreinte SHA-256 d'un fichier au format sha256:<hex>."""
    h = hashlib.sha256()
    with chemin.open("rb") as f:
        for bloc in iter(lambda: f.read(65536), b""):
            h.update(bloc)
    return f"sha256:{h.hexdigest()}"


def _fsync_dossier(dossier: Path) -> None:
    try:
        fd = os.open(str(dossier), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def ecrire_atomique(chemin: Path, contenu: str | bytes) -> None:
    """Écriture atomique : fichier temporaire dans le même dossier + fsync + os.replace."""
    cible = Path(chemin)
    cible.parent.mkdir(parents=True, exist_ok=True)
    donnees = contenu.encode("utf-8") if isinstance(contenu, str) else contenu

    tmp_chemin: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=cible.parent,
            prefix=f".{cible.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_chemin = Path(tmp.name)
            tmp.write(donnees)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_chemin, cible)
        tmp_chemin = None
        _fsync_dossier(cible.parent)
    finally:
        if tmp_chemin is not None:
            try:
                tmp_chemin.unlink(missing_ok=True)
            except OSError:
                pass


def ecrire_json_atomique(chemin: Path, donnees: dict[str, Any]) -> None:
    texte = json.dumps(donnees, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    ecrire_atomique(chemin, texte)


@contextmanager
def verrou_commande(dossier_commande: Path) -> Iterator[None]:
    """Verrou exclusif (fcntl.flock) par commande."""
    dossier = Path(dossier_commande)
    dossier.mkdir(parents=True, exist_ok=True)
    chemin_verrou = dossier / ".verrou"
    with chemin_verrou.open("a+", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextmanager
def verrou_creation(dossier_commandes: Path) -> Iterator[None]:
    """Verrou global exclusif pour la réservation atomique des clés de création."""
    racine = Path(dossier_commandes)
    racine.mkdir(parents=True, exist_ok=True)
    chemin_verrou = racine / ".creation.verrou"
    with chemin_verrou.open("a+", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextmanager
def verrou_depot(dossier_commandes: Path, nom_depot: str) -> Iterator[None]:
    """Verrou exclusif par dépôt (utilisé pour intégration et acceptation)."""
    dossier_verrous = Path(dossier_commandes) / ".verrous-depots"
    dossier_verrous.mkdir(parents=True, exist_ok=True)
    chemin_verrou = dossier_verrous / f"{nom_depot}.verrou"
    with chemin_verrou.open("a+", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _chemin_index_cles_creation(dossier_commandes: Path) -> Path:
    return Path(dossier_commandes) / ".cles-creation.json"


def _lire_index_cles_creation(dossier_commandes: Path) -> dict[str, str]:
    chemin = _chemin_index_cles_creation(dossier_commandes)
    if not chemin.is_file():
        return {}
    try:
        donnees = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(donnees, dict):
        return {}
    return {str(k): str(v) for k, v in donnees.items() if isinstance(k, str) and isinstance(v, str)}


def _ecrire_index_cles_creation(dossier_commandes: Path, index: dict[str, str]) -> None:
    ecrire_json_atomique(_chemin_index_cles_creation(dossier_commandes), index)


def ajouter_journal(dossier_commande: Path, evenement: dict[str, Any]) -> dict[str, Any]:
    """Ajoute une entrée en fin de journal.jsonl (ajout seul + fsync)."""
    dossier = Path(dossier_commande)
    dossier.mkdir(parents=True, exist_ok=True)
    entree = dict(evenement)
    entree.setdefault("ts", horodatage_iso())
    ligne = json.dumps(entree, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    chemin = dossier / "journal.jsonl"
    with chemin.open("a", encoding="utf-8") as f:
        f.write(ligne)
        f.flush()
        os.fsync(f.fileno())
    return entree


def lire_journal(dossier_commande: Path) -> list[dict[str, Any]]:
    chemin = Path(dossier_commande) / "journal.jsonl"
    if not chemin.exists():
        return []
    entrees: list[dict[str, Any]] = []
    with chemin.open("r", encoding="utf-8") as f:
        for ligne in f:
            texte = ligne.strip()
            if texte:
                entrees.append(json.loads(texte))
    return entrees


# --- Outbox durable (écrit AVANT commande.json, réconcilié au démarrage) ---


def _dossier_outbox(dossier_commande: Path) -> Path:
    return Path(dossier_commande) / ".outbox"


def _chemin_outbox(dossier_commande: Path, revision: int) -> Path:
    return _dossier_outbox(dossier_commande) / f"{revision:06d}.json"


def _construire_entree_outbox(
    commande: dict[str, Any],
    *,
    evenement_journal: dict[str, Any],
    etat_precedent: str | None,
    etat_nouveau: str,
    action: str,
    cle_idempotence: str | None,
    details_archives: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_OUTBOX_VERSION,
        "commande_id": str(commande["id"]),
        "revision": int(commande["revision"]),
        "evenement_journal": dict(evenement_journal),
        "archives": {
            "commande": {
                "id": str(commande["id"]),
                "depot": str(commande["depot"]),
                "titre": commande.get("titre"),
                "nature": commande.get("nature", NATURE_DEFAUT.value),
                "conversation_id": commande.get("conversation_id"),
                "voie": commande.get("voie"),
                "revision": int(commande["revision"]),
                "base_sha": commande.get("base_sha"),
                "head_sha": commande.get("head_sha"),
                "merge_sha": commande.get("merge_sha"),
            },
            "etat_precedent": etat_precedent,
            "etat_nouveau": etat_nouveau,
            "action": action,
            "cle_idempotence": cle_idempotence,
            "details": dict(details_archives) if details_archives else None,
        },
    }


def _ecrire_outbox_verrouille(dossier: Path, entree_outbox: dict[str, Any]) -> Path:
    chemin = _chemin_outbox(dossier, int(entree_outbox["revision"]))
    ecrire_json_atomique(chemin, entree_outbox)
    return chemin


def lister_outbox(dossier_commande: Path) -> list[dict[str, Any]]:
    """Lit les entrées en attente dans .outbox/ (triées par révision)."""
    outbox_dir = _dossier_outbox(dossier_commande)
    if not outbox_dir.is_dir():
        return []
    entrees: list[dict[str, Any]] = []
    for chemin in sorted(outbox_dir.glob("*.json")):
        try:
            donnees = json.loads(chemin.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(donnees, dict):
            entrees.append(donnees)
    entrees.sort(key=lambda e: int(e.get("revision", 0)))
    return entrees


def reconcilier_outbox_commande(
    dossier_commande: Path,
    *,
    publier_archives: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """Réconcilie de manière idempotente .outbox/ vers journal.jsonl et Archives.

    - Les entrées d'outbox dont la révision dépasse celle publiée dans commande.json
      (ou si commande.json n'existe pas) correspondent à un plantage avant publication
      de l'état et sont purgées sans rien publier.
    - Les entrées d'outbox commitées (revision <= commande["revision"]) sont rejouées
      dans journal.jsonl (si absentes) puis aux Archives (si publier_archives fourni),
      et ne sont supprimées qu'après confirmation complète.
    """
    dossier = Path(dossier_commande)
    outbox_dir = _dossier_outbox(dossier)
    if not outbox_dir.is_dir():
        return 0
    fichiers = sorted(outbox_dir.glob("*.json"))
    if not fichiers:
        return 0

    reconcilies = 0
    with verrou_commande(dossier):
        fichiers = sorted(outbox_dir.glob("*.json"))
        if not fichiers:
            return 0

        chemin_cmd = dossier / "commande.json"
        if not chemin_cmd.is_file():
            for chemin in fichiers:
                chemin.unlink(missing_ok=True)
            (dossier / FICHIER_IDENTITE).unlink(missing_ok=True)
            return 0

        cmd = _lire_commande_sans_verrou(dossier, dossier.name)
        rev_actuelle = int(cmd["revision"])

        revisions_journal: set[int] = set()
        for ligne in lire_journal(dossier):
            rev_l = ligne.get("revision")
            if isinstance(rev_l, int) and not isinstance(rev_l, bool):
                revisions_journal.add(rev_l)

        for chemin in fichiers:
            try:
                entree = json.loads(chemin.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(entree, dict) or "revision" not in entree:
                continue

            rev = int(entree["revision"])
            if rev > rev_actuelle:
                # Plantage avant publication de commande.json : abandonner l'entrée non commitée
                chemin.unlink(missing_ok=True)
                continue

            if rev not in revisions_journal:
                ajouter_journal(dossier, entree["evenement_journal"])
                revisions_journal.add(rev)

            if publier_archives is not None:
                publier_archives(entree)
                chemin.unlink(missing_ok=True)
                reconcilies += 1

    return reconcilies


def valider_conversation_id(conversation_id: str | None) -> str | None:
    """Valide un identifiant de conversation de l'assistant (ou None si absent)."""
    if conversation_id is None:
        return None
    if not isinstance(conversation_id, str) or not _CONVERSATION_ID_RE.fullmatch(conversation_id):
        raise DemandeInvalide(
            f"Identifiant de conversation invalide : {conversation_id!r}",
            details={"conversation_id": conversation_id},
        )
    return conversation_id


def dossier_de_commande(dossier_commandes: Path, commande_id: str) -> Path:
    if (
        not commande_id
        or "/" in commande_id
        or "\\" in commande_id
        or commande_id in (".", "..")
        or commande_id.startswith(".")
    ):
        raise CommandeIntrouvable(
            f"Identifiant de commande invalide : {commande_id!r}",
            details={"commande_id": commande_id},
        )
    return Path(dossier_commandes) / commande_id


def _valider_nature_stockee(valeur: Any, *, commande_id: str, source: str) -> str:
    if not isinstance(valeur, str):
        raise CommandeCorrompue(
            f"Nature invalide dans {source} pour {commande_id} : {valeur!r}",
            details={"commande_id": commande_id, "source": source, "nature": valeur},
        )
    try:
        return Nature(valeur).value
    except ValueError as exc:
        raise CommandeCorrompue(
            f"Nature inconnue dans {source} pour {commande_id} : {valeur!r}",
            details={"commande_id": commande_id, "source": source, "nature": valeur},
        ) from exc


def _valider_conversation_id_stocke(valeur: Any, *, commande_id: str, source: str) -> str | None:
    if valeur is None:
        return None
    if not isinstance(valeur, str) or not _CONVERSATION_ID_RE.fullmatch(valeur):
        raise CommandeCorrompue(
            f"Identifiant de conversation invalide dans {source} pour {commande_id} : {valeur!r}",
            details={"commande_id": commande_id, "source": source, "conversation_id": valeur},
        )
    return valeur


def _lire_identite_immuable(dossier: Path, commande_id: str) -> tuple[str, str | None] | None:
    chemin = dossier / FICHIER_IDENTITE
    if not chemin.is_file():
        return None
    try:
        donnees = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CommandeCorrompue(
            f"Impossible de lire {FICHIER_IDENTITE} pour {commande_id} : {exc}",
            details={"commande_id": commande_id, "source": FICHIER_IDENTITE},
        ) from exc
    if not isinstance(donnees, dict):
        raise CommandeCorrompue(
            f"{FICHIER_IDENTITE} corrompu pour {commande_id}",
            details={"commande_id": commande_id, "source": FICHIER_IDENTITE},
        )
    if donnees.get("commande_id") != commande_id:
        raise CommandeCorrompue(
            f"Identifiant incohérent dans {FICHIER_IDENTITE} pour {commande_id} : {donnees.get('commande_id')!r}",
            details={
                "commande_id": commande_id,
                "source": FICHIER_IDENTITE,
                "commande_id_identite": donnees.get("commande_id"),
            },
        )
    if "nature" not in donnees:
        raise CommandeCorrompue(
            f"Champ 'nature' absent dans {FICHIER_IDENTITE} pour {commande_id}",
            details={"commande_id": commande_id, "source": FICHIER_IDENTITE},
        )
    if "conversation_id" not in donnees:
        raise CommandeCorrompue(
            f"Champ 'conversation_id' absent dans {FICHIER_IDENTITE} pour {commande_id}",
            details={"commande_id": commande_id, "source": FICHIER_IDENTITE},
        )
    nature_val = _valider_nature_stockee(
        donnees["nature"], commande_id=commande_id, source=FICHIER_IDENTITE
    )
    conv_val = _valider_conversation_id_stocke(
        donnees["conversation_id"], commande_id=commande_id, source=FICHIER_IDENTITE
    )
    return nature_val, conv_val


def _lire_identite_journal_creation(
    dossier: Path, commande_id: str
) -> tuple[str, str | None] | None:
    chemin = dossier / "journal.jsonl"
    if not chemin.is_file():
        return None
    creations: list[dict[str, Any]] = []
    try:
        with chemin.open("r", encoding="utf-8") as f:
            for ligne in f:
                texte = ligne.strip()
                if not texte:
                    continue
                obj = json.loads(texte)
                if not isinstance(obj, dict):
                    raise CommandeCorrompue(
                        f"Entrée de journal corrompue pour {commande_id}",
                        details={"commande_id": commande_id, "source": "journal.jsonl"},
                    )
                if obj.get("type") == "creation":
                    creations.append(obj)
    except CommandeCorrompue:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise CommandeCorrompue(
            f"Impossible de lire journal.jsonl pour {commande_id} : {exc}",
            details={"commande_id": commande_id, "source": "journal.jsonl"},
        ) from exc

    if not creations:
        return None
    if len(creations) > 1:
        raise CommandeCorrompue(
            f"Plusieurs événements 'creation' détectés dans journal.jsonl pour {commande_id}",
            details={"commande_id": commande_id, "source": "journal.jsonl"},
        )
    evt = creations[0]
    if "commande_id" in evt and evt["commande_id"] != commande_id:
        raise CommandeCorrompue(
            f"Identifiant incohérent dans l'événement creation pour {commande_id} : {evt['commande_id']!r}",
            details={
                "commande_id": commande_id,
                "source": "journal.jsonl",
                "commande_id_journal": evt["commande_id"],
            },
        )
    if "nature" in evt and evt["nature"] is not None:
        nature_j = _valider_nature_stockee(
            evt["nature"], commande_id=commande_id, source="journal.jsonl"
        )
    else:
        nature_j = NATURE_DEFAUT.value
    conv_j = _valider_conversation_id_stocke(
        evt.get("conversation_id"), commande_id=commande_id, source="journal.jsonl"
    )
    return nature_j, conv_j


def _verifier_identite_commande(dossier: Path, commande_id: str, donnees: dict[str, Any]) -> None:
    """Vérifie l'immuabilité de `nature` et `conversation_id` contre l'identité de création."""
    if "id" in donnees and donnees["id"] != commande_id:
        raise CommandeCorrompue(
            f"Identifiant incohérent dans commande.json pour {commande_id} : {donnees['id']!r}",
            details={"commande_id": commande_id, "id_commande": donnees["id"]},
        )

    id_fichier = _lire_identite_immuable(dossier, commande_id)
    id_journal = _lire_identite_journal_creation(dossier, commande_id)

    if id_fichier is not None and id_journal is not None:
        if id_fichier != id_journal:
            raise CommandeCorrompue(
                f"Incohérence d'identité entre {FICHIER_IDENTITE} et journal.jsonl pour {commande_id}",
                details={
                    "commande_id": commande_id,
                    "identite": {"nature": id_fichier[0], "conversation_id": id_fichier[1]},
                    "journal": {"nature": id_journal[0], "conversation_id": id_journal[1]},
                },
            )
        nature_ref, conv_ref = id_fichier
        strict_presence = True
    elif id_fichier is not None:
        nature_ref, conv_ref = id_fichier
        strict_presence = True
    elif id_journal is not None:
        nature_ref, conv_ref = id_journal
        strict_presence = False
    else:
        # Commande historique sans enregistrement d'identité : `modification` imposée, sans conversation_id
        nature_ref = NATURE_DEFAUT.value
        conv_ref = None
        strict_presence = False

    if "nature" not in donnees or donnees["nature"] is None:
        if strict_presence:
            raise CommandeCorrompue(
                f"Champ 'nature' absent ou nul dans commande.json pour {commande_id}",
                details={"commande_id": commande_id, "nature_attendue": nature_ref},
            )
        nature_cmd = NATURE_DEFAUT.value
    else:
        nature_cmd = _valider_nature_stockee(
            donnees["nature"], commande_id=commande_id, source="commande.json"
        )

    if nature_cmd != nature_ref:
        raise CommandeCorrompue(
            f"Nature incohérente pour {commande_id} : commande.json={nature_cmd!r}, "
            f"identité de création={nature_ref!r}",
            details={
                "commande_id": commande_id,
                "nature_commande": nature_cmd,
                "nature_attendue": nature_ref,
            },
        )

    if strict_presence and "conversation_id" not in donnees:
        raise CommandeCorrompue(
            f"Champ 'conversation_id' absent dans commande.json pour {commande_id}",
            details={"commande_id": commande_id, "conversation_id_attendu": conv_ref},
        )

    conv_cmd = _valider_conversation_id_stocke(
        donnees.get("conversation_id"), commande_id=commande_id, source="commande.json"
    )
    if conv_cmd != conv_ref:
        raise CommandeCorrompue(
            f"Identifiant de conversation incohérent pour {commande_id} : "
            f"commande.json={conv_cmd!r}, identité de création={conv_ref!r}",
            details={
                "commande_id": commande_id,
                "conversation_id_commande": conv_cmd,
                "conversation_id_attendu": conv_ref,
            },
        )

    donnees["nature"] = nature_ref


def _lire_commande_sans_verrou(dossier: Path, commande_id: str) -> dict[str, Any]:
    chemin = dossier / "commande.json"
    if not chemin.is_file():
        raise CommandeIntrouvable(
            f"Commande introuvable : {commande_id}",
            details={"commande_id": commande_id},
        )
    try:
        donnees = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ErreurStockage(
            f"Impossible de lire commande.json pour {commande_id} : {exc}",
            details={"commande_id": commande_id},
        ) from exc
    if not isinstance(donnees, dict):
        raise ErreurStockage(
            f"commande.json corrompu pour {commande_id}",
            details={"commande_id": commande_id},
        )
    _verifier_identite_commande(dossier, commande_id, donnees)
    return donnees


def lire_commande(dossier_commandes: Path, commande_id: str) -> dict[str, Any]:
    dossier = dossier_de_commande(dossier_commandes, commande_id)
    if not dossier.is_dir():
        raise CommandeIntrouvable(
            f"Commande introuvable : {commande_id}",
            details={"commande_id": commande_id},
        )
    with verrou_commande(dossier):
        return _lire_commande_sans_verrou(dossier, commande_id)


def lire_commande_sans_attendre(dossier_commandes: Path, commande_id: str) -> dict[str, Any]:
    """Lecture seule : ni verrou ni fichier créé. `commande.json` est toujours remplacé d'un bloc, donc lu entier."""
    return _lire_commande_sans_verrou(dossier_de_commande(dossier_commandes, commande_id), commande_id)


def lister_commandes(dossier_commandes: Path) -> list[dict[str, Any]]:
    racine = Path(dossier_commandes)
    if not racine.is_dir():
        return []
    resultats: list[dict[str, Any]] = []
    for entree in sorted(racine.iterdir()):
        if not entree.is_dir() or entree.name.startswith("."):
            continue
        if not (entree / "commande.json").is_file():
            continue
        with verrou_commande(entree):
            resultats.append(_lire_commande_sans_verrou(entree, entree.name))
    resultats.sort(key=lambda c: (c.get("cree_le", ""), c.get("id", "")))
    return resultats


def _ecrire_bail_demarrage_verrouille(
    dossier: Path,
    commande_id: str,
    etape: Etat | str,
    *,
    jeton: str,
    delai_grace_s: int = DELAI_GRACE_DEMARRAGE_S,
    maintenant: datetime | None = None,
) -> dict[str, Any]:
    etape_val = etape.value if isinstance(etape, Etat) else str(etape)
    moment = maintenant if maintenant is not None else maintenant_paris()
    bail: dict[str, Any] = {
        "schema_version": SCHEMA_BAIL_VERSION,
        "commande_id": commande_id,
        "etape": etape_val,
        "statut": BAIL_STATUT_DEMARRAGE,
        "pid": None,
        "heure_depart_processus": None,
        "jeton": jeton,
        "acquis_le": horodatage_iso(moment),
        "renouvele_le": horodatage_iso(moment),
        "expire_le": horodatage_precise_iso(moment + timedelta(seconds=delai_grace_s)),
    }
    ecrire_json_atomique(dossier / "bail.json", bail)
    return bail


def creer_commande(
    dossier_commandes: Path,
    *,
    commande_id: str,
    depot: str,
    titre: str,
    demande_markdown: str,
    voie: str,
    etat_initial: Etat,
    nature: Nature | str = NATURE_DEFAUT,
    conversation_id: str | None = None,
    base_sha: str | None = None,
    idee_id: str | None = None,
    cle_idempotence: str | None = None,
    champs_extra: dict[str, Any] | None = None,
    bail_demarrage_jeton: str | None = None,
    delai_grace_s: int = DELAI_GRACE_DEMARRAGE_S,
) -> dict[str, Any]:
    """Crée une nouvelle commande de manière atomique (outbox -> bail démarrage -> état -> journal)."""
    try:
        nature_norm = nature if isinstance(nature, Nature) else Nature(str(nature))
    except ValueError as exc:
        raise DemandeInvalide(
            f"Nature de commande invalide : {nature!r}",
            details={"nature": nature},
        ) from exc
    conv_id = valider_conversation_id(conversation_id)
    if etat_initial not in ETATS_INITIAUX:
        raise ErreurStockage(
            f"État initial invalide : {etat_initial!r}",
            details={"etat_initial": str(etat_initial)},
        )
    if etat_initial not in ETATS_INITIAUX_PAR_NATURE[nature_norm]:
        raise TransitionInterdite(
            f"État initial {etat_initial.value!r} incompatible avec la nature {nature_norm.value!r}",
            details={
                "etat_initial": etat_initial.value,
                "nature": nature_norm.value,
                "autorises": sorted(e.value for e in ETATS_INITIAUX_PAR_NATURE[nature_norm]),
            },
        )
    dossier = dossier_de_commande(dossier_commandes, commande_id)
    dossier.mkdir(parents=True, exist_ok=True)
    with verrou_commande(dossier):
        if (dossier / "commande.json").exists():
            raise ErreurStockage(
                f"La commande {commande_id} existe déjà",
                details={"commande_id": commande_id},
            )
        ecrire_atomique(dossier / "demande.md", demande_markdown)
        moment = maintenant_paris()
        maintenant = horodatage_iso(moment)
        cle = cle_idempotence or cle_idempotence_action(commande_id, 0, "commander")
        commande: dict[str, Any] = {
            "schema_version": SCHEMA_COMMANDE_VERSION,
            "id": commande_id,
            "depot": depot,
            "titre": titre,
            "nature": nature_norm.value,
            "conversation_id": conv_id,
            "classee": False,
            "voie": voie,
            "etat": etat_initial.value,
            "revision": 1,
            "cree_le": maintenant,
            "modifie_le": maintenant,
            "base_sha": base_sha,
            "head_sha": None,
            "merge_sha": None,
            "branche": None,
            "passes_count": 0,
            "idee_id": idee_id,
            "remarques": [],
            "remarques_renvoi": [],
            "renvoi_en_attente": None,
            "regressions_apres_acceptation": [],
            "etape_interrompue": None,
            "etape_echec": None,
            "motif_echec": None,
            "motif_attente": None,
            "motif_abandon": None,
            "bascule_voie_normale": False,
            "motif_bascule": None,
            "spec_resume": None,
            "taille_estimee": None,
            "criteres_acceptation": [],
            "cles_idempotence": {
                cle: {
                    "action": "commander",
                    "etat_cible": etat_initial.value,
                    "revision": 1,
                    "ts": maintenant,
                }
            },
            "historique_etats": [
                {
                    "etat": etat_initial.value,
                    "revision": 1,
                    "action": "commander",
                    "ts": maintenant,
                }
            ],
        }
        if champs_extra:
            for k, v in champs_extra.items():
                if k not in commande:
                    commande[k] = v
        evenement: dict[str, Any] = {
            "type": "creation",
            "commande_id": commande_id,
            "nature": nature_norm.value,
            "action": "commander",
            "etat_precedent": None,
            "etat_nouveau": etat_initial.value,
            "revision": 1,
            "voie": voie,
            "cle_idempotence": cle,
            "ts": maintenant,
        }
        if conv_id is not None:
            evenement["conversation_id"] = conv_id
        identite: dict[str, Any] = {
            "schema_version": SCHEMA_IDENTITE_VERSION,
            "commande_id": commande_id,
            "nature": nature_norm.value,
            "conversation_id": conv_id,
            "cree_le": maintenant,
        }
        entree_outbox = _construire_entree_outbox(
            commande,
            evenement_journal=evenement,
            etat_precedent=None,
            etat_nouveau=etat_initial.value,
            action="commander",
            cle_idempotence=cle_idempotence,
        )
        # 1. Outbox durable AVANT la publication de l'état
        _ecrire_outbox_verrouille(dossier, entree_outbox)
        # 2. Enregistrement d'identité immuable (écrit une seule fois à la création)
        ecrire_json_atomique(dossier / FICHIER_IDENTITE, identite)
        # 3. Bail de démarrage dans la même section critique que l'état actif
        if bail_demarrage_jeton is not None:
            _ecrire_bail_demarrage_verrouille(
                dossier,
                commande_id,
                etat_initial,
                jeton=bail_demarrage_jeton,
                delai_grace_s=delai_grace_s,
                maintenant=moment,
            )
        # 4. Publication atomique de l'état (point de commit)
        ecrire_json_atomique(dossier / "commande.json", commande)
        # 5. Journal append-only (réconcilié depuis l'outbox en cas de plantage ici)
        ajouter_journal(dossier, evenement)
        return commande


def creer_commande_idempotente(
    dossier_commandes: Path,
    *,
    generer_id: Callable[[], str],
    depot: str,
    titre: str,
    demande_markdown: str,
    voie: str,
    etat_initial: Etat,
    nature: Nature | str = NATURE_DEFAUT,
    conversation_id: str | None = None,
    base_sha: str | None = None,
    idee_id: str | None = None,
    cle_idempotence: str | None = None,
    champs_extra: dict[str, Any] | None = None,
    creer_bail_demarrage: bool = False,
    delai_grace_s: int = DELAI_GRACE_DEMARRAGE_S,
) -> tuple[dict[str, Any], bool, str | None]:
    """Crée une commande avec réservation atomique interprocessus de la clé de création.

    Renvoie `(commande, deja_existante, jeton_bail)`.
    """
    racine = Path(dossier_commandes)
    racine.mkdir(parents=True, exist_ok=True)

    def _creer_nouvelle() -> tuple[dict[str, Any], str | None]:
        jeton = secrets.token_hex(16) if creer_bail_demarrage else None
        for _ in range(16):
            candidat = generer_id()
            if not (racine / candidat).exists():
                cmd_cree = creer_commande(
                    racine,
                    commande_id=candidat,
                    depot=depot,
                    titre=titre,
                    demande_markdown=demande_markdown,
                    voie=voie,
                    etat_initial=etat_initial,
                    nature=nature,
                    conversation_id=conversation_id,
                    base_sha=base_sha,
                    idee_id=idee_id,
                    cle_idempotence=cle_idempotence,
                    champs_extra=champs_extra,
                    bail_demarrage_jeton=jeton,
                    delai_grace_s=delai_grace_s,
                )
                return cmd_cree, jeton
        raise ErreurStockage("Impossible de générer un identifiant de commande unique")

    if cle_idempotence is None:
        cmd_nouvelle, jeton = _creer_nouvelle()
        return cmd_nouvelle, False, jeton

    with verrou_creation(racine):
        index = _lire_index_cles_creation(racine)
        existant_id = index.get(cle_idempotence)
        if existant_id is not None:
            try:
                cmd_existante = lire_commande(racine, existant_id)
                return cmd_existante, True, None
            except CommandeIntrouvable:
                index.pop(cle_idempotence, None)

        # Repli de sécurité si une commande antérieure n'était pas dans l'index
        for existante in lister_commandes(racine):
            if cle_idempotence in existante.get("cles_idempotence", {}):
                index[cle_idempotence] = str(existante["id"])
                _ecrire_index_cles_creation(racine, index)
                return existante, True, None

        cmd_nouvelle, jeton = _creer_nouvelle()
        index[cle_idempotence] = str(cmd_nouvelle["id"])
        _ecrire_index_cles_creation(racine, index)
        return cmd_nouvelle, False, jeton


def _verifier_bail_verrouille(
    dossier: Path,
    commande_id: str,
    jeton: str,
    *,
    maintenant: datetime | None = None,
) -> dict[str, Any]:
    bail = lire_bail(dossier)
    if bail is None or bail.get("jeton") != jeton:
        raise BailPerdu(
            f"Bail perdu ou remplacé pour la commande {commande_id}",
            details={"commande_id": commande_id},
        )
    if bail_est_expire(bail, maintenant=maintenant):
        raise BailPerdu(
            f"Bail expiré pour la commande {commande_id}",
            details={"commande_id": commande_id},
        )
    return bail


def _transitionner_verrouille(
    dossier: Path,
    commande_id: str,
    nouvel_etat: Etat | str,
    *,
    revision_attendue: int,
    action: str,
    cle_idempotence: str | None = None,
    mises_a_jour: dict[str, Any] | None = None,
    details_journal: dict[str, Any] | None = None,
    details_archives: dict[str, Any] | None = None,
    jeton_bail: str | None = None,
    etat_attendu: Etat | str | None = None,
    fichiers_resultat: dict[Path, str | bytes | dict[str, Any]] | None = None,
    bail_demarrage_jeton: str | None = None,
    delai_grace_s: int = DELAI_GRACE_DEMARRAGE_S,
    renouveler_bail_duree_s: int | None = None,
    avant_transition: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> tuple[dict[str, Any], bool]:
    moment = maintenant_paris()
    bail_courant: dict[str, Any] | None = None
    if jeton_bail is not None:
        bail_courant = _verifier_bail_verrouille(dossier, commande_id, jeton_bail, maintenant=moment)

    cle = cle_idempotence or cle_idempotence_action(commande_id, revision_attendue, action)
    commande = _lire_commande_sans_verrou(dossier, commande_id)
    cles = commande.get("cles_idempotence", {})
    if cle in cles:
        return commande, True

    revision_actuelle = int(commande["revision"])
    if revision_actuelle != revision_attendue:
        raise RevisionPerimee(
            f"Révision périmée pour {commande_id} : attendue {revision_attendue}, actuelle {revision_actuelle}",
            details={
                "commande_id": commande_id,
                "revision_attendue": revision_attendue,
                "revision_actuelle": revision_actuelle,
                "etat_actuel": commande["etat"],
            },
        )

    if etat_attendu is not None:
        attendu_val = etat_attendu.value if isinstance(etat_attendu, Etat) else str(etat_attendu)
        if commande["etat"] != attendu_val:
            raise BailPerdu(
                f"État inattendu pour {commande_id} : attendu {attendu_val!r}, actuel {commande['etat']!r}",
                details={
                    "commande_id": commande_id,
                    "etat_attendu": attendu_val,
                    "etat_actuel": commande["etat"],
                },
            )

    etat_source, etat_cible = valider_transition(
        commande["etat"],
        nouvel_etat,
        nature=commande.get("nature", NATURE_DEFAUT.value),
    )

    details_hook: dict[str, Any] | None = None
    if avant_transition is not None:
        details_hook = avant_transition(dict(commande))

    maintenant = horodatage_iso(moment)
    nouvelle_revision = revision_actuelle + 1
    commande["etat"] = etat_cible.value
    commande["revision"] = nouvelle_revision
    commande["modifie_le"] = maintenant

    if mises_a_jour:
        for k, v in mises_a_jour.items():
            if k in (
                "id",
                "schema_version",
                "revision",
                "etat",
                "nature",
                "conversation_id",
                "cles_idempotence",
                "historique_etats",
            ):
                continue
            commande[k] = v

    cles[cle] = {
        "action": action,
        "etat_precedent": etat_source.value,
        "etat_cible": etat_cible.value,
        "revision": nouvelle_revision,
        "ts": maintenant,
    }
    commande["cles_idempotence"] = cles

    historique = list(commande.get("historique_etats", []))
    historique.append(
        {
            "etat": etat_cible.value,
            "etat_precedent": etat_source.value,
            "revision": nouvelle_revision,
            "action": action,
            "ts": maintenant,
        }
    )
    commande["historique_etats"] = historique

    details_j: dict[str, Any] = {}
    if details_hook:
        details_j.update(details_hook)
    if details_journal:
        details_j.update(details_journal)

    evenement: dict[str, Any] = {
        "type": "transition",
        "commande_id": commande_id,
        "action": action,
        "etat_precedent": etat_source.value,
        "etat_nouveau": etat_cible.value,
        "revision": nouvelle_revision,
        "cle_idempotence": cle,
        "ts": maintenant,
    }
    if details_j:
        evenement["details"] = details_j

    details_a: dict[str, Any] = {}
    if details_hook:
        details_a.update(details_hook)
    if details_archives is not None:
        details_a.update(details_archives)
    elif details_journal:
        details_a.update(details_journal)
    entree_outbox = _construire_entree_outbox(
        commande,
        evenement_journal=evenement,
        etat_precedent=etat_source.value,
        etat_nouveau=etat_cible.value,
        action=action,
        cle_idempotence=cle_idempotence,
        details_archives=details_a or None,
    )

    # 1. Écriture des éventuels fichiers résultats (spec.md, plan.json, ...) sous verrou vérifié
    if fichiers_resultat:
        for chemin_res, contenu_res in fichiers_resultat.items():
            if isinstance(contenu_res, dict):
                ecrire_json_atomique(chemin_res, contenu_res)
            else:
                ecrire_atomique(chemin_res, contenu_res)

    # 2. Outbox durable AVANT la publication de l'état
    _ecrire_outbox_verrouille(dossier, entree_outbox)

    # 3. Publication du bail de démarrage (ou mise à jour du bail actif) dans la même section critique
    if bail_demarrage_jeton is not None:
        _ecrire_bail_demarrage_verrouille(
            dossier,
            commande_id,
            etat_cible,
            jeton=bail_demarrage_jeton,
            delai_grace_s=delai_grace_s,
            maintenant=moment,
        )
    elif bail_courant is not None and renouveler_bail_duree_s is not None:
        bail_courant["etape"] = etat_cible.value
        bail_courant["renouvele_le"] = maintenant
        bail_courant["expire_le"] = horodatage_precise_iso(
            moment + timedelta(seconds=renouveler_bail_duree_s)
        )
        ecrire_json_atomique(dossier / "bail.json", bail_courant)

    # 4. Publication atomique de l'état (point de commit)
    ecrire_json_atomique(dossier / "commande.json", commande)

    # 5. Journal append-only (réconcilié depuis l'outbox en cas de plantage ici)
    ajouter_journal(dossier, evenement)
    return commande, False


def transitionner(
    dossier_commandes: Path,
    commande_id: str,
    nouvel_etat: Etat | str,
    *,
    revision_attendue: int,
    action: str,
    cle_idempotence: str | None = None,
    mises_a_jour: dict[str, Any] | None = None,
    details_journal: dict[str, Any] | None = None,
    details_archives: dict[str, Any] | None = None,
    jeton_bail: str | None = None,
    etat_attendu: Etat | str | None = None,
    fichiers_resultat: dict[Path, str | bytes | dict[str, Any]] | None = None,
    bail_demarrage_jeton: str | None = None,
    delai_grace_s: int = DELAI_GRACE_DEMARRAGE_S,
    renouveler_bail_duree_s: int | None = None,
    avant_transition: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Effectue une transition CAS sous verrou exclusif.

    Renvoie `(commande, deja_applique)` :
    - `deja_applique=True` si `cle_idempotence` avait déjà été exécutée (aucun effet de bord).
    - Lève `BailPerdu` si `jeton_bail` est invalide/expiré ou `etat_attendu` ne correspond plus.
    - Lève `RevisionPerimee` si la révision ne correspond pas (et clé non déjà exécutée).
    - Lève `TransitionInterdite` si la transition n'est pas dans la table exhaustive.
    """
    dossier = dossier_de_commande(dossier_commandes, commande_id)
    if not dossier.is_dir():
        raise CommandeIntrouvable(
            f"Commande introuvable : {commande_id}",
            details={"commande_id": commande_id},
        )
    with verrou_commande(dossier):
        return _transitionner_verrouille(
            dossier,
            commande_id,
            nouvel_etat,
            revision_attendue=revision_attendue,
            action=action,
            cle_idempotence=cle_idempotence,
            mises_a_jour=mises_a_jour,
            details_journal=details_journal,
            details_archives=details_archives,
            jeton_bail=jeton_bail,
            etat_attendu=etat_attendu,
            fichiers_resultat=fichiers_resultat,
            bail_demarrage_jeton=bail_demarrage_jeton,
            delai_grace_s=delai_grace_s,
            renouveler_bail_duree_s=renouveler_bail_duree_s,
            avant_transition=avant_transition,
        )


def classer_commande(
    dossier_commandes: Path,
    commande_id: str,
    *,
    revision_attendue: int | None = None,
    cle_idempotence: str | None = None,
    details_journal: dict[str, Any] | None = None,
    details_archives: dict[str, Any] | None = None,
    avant_classement: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Pose `classee: true` sur une commande en état `rapport_pret` (idempotent, sous verrou).

    Vérifie atomiquement l'état, la clé d'idempotence et la révision sous `verrou_commande`
    avant d'exécuter l'éventuel crochet `avant_classement` (ex. suppression locale des
    branches d'étude), puis publie l'état classé.
    """
    dossier = dossier_de_commande(dossier_commandes, commande_id)
    if not dossier.is_dir():
        raise CommandeIntrouvable(
            f"Commande introuvable : {commande_id}",
            details={"commande_id": commande_id},
        )
    with verrou_commande(dossier):
        commande = _lire_commande_sans_verrou(dossier, commande_id)
        if commande["etat"] != Etat.RAPPORT_PRET.value:
            raise TransitionInterdite(
                f"Impossible de classer une commande dans l'état {commande['etat']!r} "
                f"(attendu : {Etat.RAPPORT_PRET.value!r})",
                details={
                    "commande_id": commande_id,
                    "etat": commande["etat"],
                    "etat_attendu": Etat.RAPPORT_PRET.value,
                },
            )

        revision_actuelle = int(commande["revision"])
        cles = commande.get("cles_idempotence", {})
        cle_effective = (
            cle_idempotence
            if cle_idempotence is not None
            else (
                cle_idempotence_action(commande_id, revision_attendue, "classer")
                if revision_attendue is not None
                else cle_idempotence_action(commande_id, revision_actuelle, "classer")
            )
        )
        if cle_effective in cles:
            return commande, True
        if bool(commande.get("classee", False)):
            return commande, True

        if revision_attendue is not None and revision_actuelle != revision_attendue:
            raise RevisionPerimee(
                f"Révision périmée pour {commande_id} : attendue {revision_attendue}, actuelle {revision_actuelle}",
                details={
                    "commande_id": commande_id,
                    "revision_attendue": revision_attendue,
                    "revision_actuelle": revision_actuelle,
                    "etat_actuel": commande["etat"],
                },
            )

        details_hook: dict[str, Any] | None = None
        if avant_classement is not None:
            details_hook = avant_classement(dict(commande))

        moment = maintenant_paris()
        maintenant = horodatage_iso(moment)
        nouvelle_revision = revision_actuelle + 1
        cle = cle_effective

        commande["classee"] = True
        commande["classee_le"] = maintenant
        commande["revision"] = nouvelle_revision
        commande["modifie_le"] = maintenant
        cles[cle] = {
            "action": "classer",
            "etat_precedent": Etat.RAPPORT_PRET.value,
            "etat_cible": Etat.RAPPORT_PRET.value,
            "revision": nouvelle_revision,
            "ts": maintenant,
        }
        commande["cles_idempotence"] = cles

        details_j: dict[str, Any] = {}
        if details_hook:
            details_j.update(details_hook)
        if details_journal:
            details_j.update(details_journal)

        details_a: dict[str, Any] = {}
        if details_hook:
            details_a.update(details_hook)
        if details_archives is not None:
            details_a.update(details_archives)
        elif details_journal:
            details_a.update(details_journal)

        evenement: dict[str, Any] = {
            "type": "action",
            "commande_id": commande_id,
            "action": "classer",
            "etat_precedent": Etat.RAPPORT_PRET.value,
            "etat_nouveau": Etat.RAPPORT_PRET.value,
            "revision": nouvelle_revision,
            "cle_idempotence": cle,
            "ts": maintenant,
        }
        if details_j:
            evenement["details"] = details_j

        entree_outbox = _construire_entree_outbox(
            commande,
            evenement_journal=evenement,
            etat_precedent=Etat.RAPPORT_PRET.value,
            etat_nouveau=Etat.RAPPORT_PRET.value,
            action="classer",
            cle_idempotence=cle_idempotence,
            details_archives=details_a or None,
        )
        _ecrire_outbox_verrouille(dossier, entree_outbox)
        ecrire_json_atomique(dossier / "commande.json", commande)
        ajouter_journal(dossier, evenement)
        return commande, False


def ecrire_resultat_sous_verrou(
    dossier_commande: Path,
    chemin_cible: Path,
    contenu: str | bytes | dict[str, Any],
    *,
    commande_id: str | None = None,
    jeton_bail: str | None = None,
    etat_attendu: Etat | str | None = None,
    revision_attendue: int | None = None,
    maintenant: datetime | None = None,
) -> None:
    """Écrit un fichier résultat atomiquement sous verrou après vérification jeton/état/révision."""
    dossier = Path(dossier_commande)
    cid = commande_id or dossier.name
    moment = maintenant if maintenant is not None else maintenant_paris()
    with verrou_commande(dossier):
        if jeton_bail is not None:
            _verifier_bail_verrouille(dossier, cid, jeton_bail, maintenant=moment)
        if etat_attendu is not None or revision_attendue is not None:
            cmd = _lire_commande_sans_verrou(dossier, cid)
            if revision_attendue is not None and int(cmd["revision"]) != revision_attendue:
                raise RevisionPerimee(
                    f"Révision périmée pour {cid} : attendue {revision_attendue}, actuelle {cmd['revision']}",
                    details={
                        "commande_id": cid,
                        "revision_attendue": revision_attendue,
                        "revision_actuelle": int(cmd["revision"]),
                        "etat_actuel": cmd["etat"],
                    },
                )
            if etat_attendu is not None:
                attendu_val = (
                    etat_attendu.value if isinstance(etat_attendu, Etat) else str(etat_attendu)
                )
                if cmd["etat"] != attendu_val:
                    raise BailPerdu(
                        f"État modifié pour {cid} : attendu {attendu_val!r}, actuel {cmd['etat']!r}",
                        details={
                            "commande_id": cid,
                            "etat_attendu": attendu_val,
                            "etat_actuel": cmd["etat"],
                        },
                    )
        if isinstance(contenu, dict):
            ecrire_json_atomique(chemin_cible, contenu)
        else:
            ecrire_atomique(chemin_cible, contenu)


# --- Gestion des baux (pid + heure de départ du processus + jeton + démarrage) ---


def processus_vivant(pid: int) -> bool:
    """Vérifie si un processus POSIX est encore actif (un zombie est considéré mort)."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True

    # Détecter un processus zombie (enfant non encore récolté par un parent longue durée)
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            texte = proc_stat.read_text(encoding="utf-8")
            fin_comm = texte.rfind(")")
            if fin_comm != -1:
                champs = texte[fin_comm + 2 :].split()
                if champs and champs[0] == "Z":
                    return False
        except OSError:
            return False
        return True

    try:
        res = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if res.returncode != 0:
            return False
        etat_proc = res.stdout.strip()
        if not etat_proc or etat_proc.startswith("Z"):
            return False
    except (OSError, subprocess.SubprocessError):
        pass
    return True


def heure_depart_processus(pid: int) -> str | None:
    """Renvoie l'heure de démarrage du processus (protection contre le recyclage de PID)."""
    if not processus_vivant(pid):
        return None
    # Linux /proc/<pid>/stat (champ 22 = starttime en ticks)
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            texte = proc_stat.read_text(encoding="utf-8")
            fin_comm = texte.rfind(")")
            if fin_comm != -1:
                champs = texte[fin_comm + 2 :].split()
                if len(champs) > 19:
                    return f"proc-ticks:{champs[19]}"
        except OSError:
            return None
    # macOS / POSIX : ps -o lstart= -p <pid>
    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        res = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            return " ".join(res.stdout.strip().split())
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def lire_bail(dossier_commande: Path) -> dict[str, Any] | None:
    chemin = Path(dossier_commande) / "bail.json"
    if not chemin.is_file():
        return None
    try:
        donnees = json.loads(chemin.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return donnees if isinstance(donnees, dict) else None


def _normaliser_horodatage(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=FUSEAU_PARIS)
    return dt


def bail_est_expire(
    bail: dict[str, Any] | None,
    *,
    maintenant: datetime | None = None,
    verif_vivant: Callable[[int], bool] | None = None,
    verif_heure_depart: Callable[[int], str | None] | None = None,
) -> bool:
    """Vrai si le bail est absent, mal formé, expiré par TTL, ou si le PID est mort/recyclé.

    Un bail au statut `demarrage` est considéré valide pendant son délai de grâce
    (`maintenant < expire_le`), sans exiger de PID tant que le travailleur démarre.
    """
    if not bail or not isinstance(bail, dict):
        return True
    try:
        expire_le = _normaliser_horodatage(datetime.fromisoformat(str(bail["expire_le"])))
        jeton = str(bail["jeton"])
    except (KeyError, TypeError, ValueError):
        return True
    if not jeton:
        return True

    moment = _normaliser_horodatage(maintenant if maintenant is not None else maintenant_paris())
    if moment >= expire_le:
        return True

    statut = bail.get("statut", BAIL_STATUT_ACTIF)
    if statut == BAIL_STATUT_DEMARRAGE:
        return False
    if statut != BAIL_STATUT_ACTIF:
        return True

    pid_brut = bail.get("pid")
    if isinstance(pid_brut, bool) or not isinstance(pid_brut, int) or pid_brut <= 0:
        return True

    fn_vivant = verif_vivant or processus_vivant
    if not fn_vivant(pid_brut):
        return True

    depart_enregistre = bail.get("heure_depart_processus")
    if depart_enregistre is not None:
        fn_depart = verif_heure_depart or heure_depart_processus
        depart_actuel = fn_depart(pid_brut)
        if depart_actuel is None or depart_actuel != depart_enregistre:
            return True

    return False


def acquerir_bail(
    dossier_commande: Path,
    commande_id: str,
    etape: Etat | str,
    *,
    duree_s: int = 120,
    pid: int | None = None,
    heure_depart: str | None = None,
    jeton: str | None = None,
    maintenant: datetime | None = None,
) -> dict[str, Any]:
    """Acquiert un bail actif exclusif sur la commande (sous verrou de commande)."""
    dossier = Path(dossier_commande)
    etape_val = etape.value if isinstance(etape, Etat) else str(etape)
    pid_eff = pid if pid is not None else os.getpid()
    depart_eff = heure_depart if heure_depart is not None else heure_depart_processus(pid_eff)
    moment = maintenant if maintenant is not None else maintenant_paris()

    with verrou_commande(dossier):
        existant = lire_bail(dossier)
        if existant is not None and not bail_est_expire(existant, maintenant=moment):
            raise ErreurStockage(
                f"Un bail actif existe déjà pour la commande {commande_id}",
                details={"commande_id": commande_id, "pid": existant.get("pid")},
            )
        bail: dict[str, Any] = {
            "schema_version": SCHEMA_BAIL_VERSION,
            "commande_id": commande_id,
            "etape": etape_val,
            "statut": BAIL_STATUT_ACTIF,
            "pid": pid_eff,
            "heure_depart_processus": depart_eff,
            "jeton": jeton or secrets.token_hex(16),
            "acquis_le": horodatage_iso(moment),
            "renouvele_le": horodatage_iso(moment),
            "expire_le": horodatage_precise_iso(moment + timedelta(seconds=duree_s)),
        }
        ecrire_json_atomique(dossier / "bail.json", bail)
        return bail


def activer_bail(
    dossier_commande: Path,
    jeton: str,
    *,
    pid: int,
    heure_depart: str | None = None,
    duree_s: int = 120,
    etape: Etat | str | None = None,
    maintenant: datetime | None = None,
) -> dict[str, Any] | None:
    """Passe un bail `demarrage` à `actif` avec le PID du travailleur (uniquement si jeton valide)."""
    dossier = Path(dossier_commande)
    moment = _normaliser_horodatage(maintenant if maintenant is not None else maintenant_paris())
    with verrou_commande(dossier):
        bail = lire_bail(dossier)
        if bail is None or bail.get("jeton") != jeton:
            return None
        try:
            expire_le = _normaliser_horodatage(datetime.fromisoformat(str(bail["expire_le"])))
        except (KeyError, TypeError, ValueError):
            return None
        if moment >= expire_le:
            return None
        depart_eff = heure_depart if heure_depart is not None else heure_depart_processus(pid)
        bail["statut"] = BAIL_STATUT_ACTIF
        bail["pid"] = pid
        bail["heure_depart_processus"] = depart_eff
        bail["renouvele_le"] = horodatage_iso(moment)
        bail["expire_le"] = horodatage_precise_iso(moment + timedelta(seconds=duree_s))
        if etape is not None:
            bail["etape"] = etape.value if isinstance(etape, Etat) else str(etape)
        ecrire_json_atomique(dossier / "bail.json", bail)
        return bail


def renouveler_bail(
    dossier_commande: Path,
    jeton: str,
    *,
    duree_s: int = 120,
    etape: Etat | str | None = None,
    pid: int | None = None,
    heure_depart: str | None = None,
    maintenant: datetime | None = None,
) -> bool:
    """Renouvelle un bail existant uniquement si le jeton correspond et n'est pas expiré."""
    dossier = Path(dossier_commande)
    moment = _normaliser_horodatage(maintenant if maintenant is not None else maintenant_paris())
    with verrou_commande(dossier):
        bail = lire_bail(dossier)
        if bail is None or bail.get("jeton") != jeton:
            return False
        try:
            expire_le = _normaliser_horodatage(datetime.fromisoformat(str(bail["expire_le"])))
        except (KeyError, TypeError, ValueError):
            return False
        if moment >= expire_le:
            return False

        statut = bail.get("statut", BAIL_STATUT_ACTIF)
        if statut == BAIL_STATUT_DEMARRAGE:
            if pid is not None:
                bail["statut"] = BAIL_STATUT_ACTIF
                bail["pid"] = pid
                bail["heure_depart_processus"] = (
                    heure_depart if heure_depart is not None else heure_depart_processus(pid)
                )
        elif statut == BAIL_STATUT_ACTIF:
            if pid is not None and bail.get("pid") != pid:
                return False
        else:
            return False

        bail["renouvele_le"] = horodatage_iso(moment)
        bail["expire_le"] = horodatage_precise_iso(moment + timedelta(seconds=duree_s))
        if etape is not None:
            bail["etape"] = etape.value if isinstance(etape, Etat) else str(etape)
        ecrire_json_atomique(dossier / "bail.json", bail)
        return True


def liberer_bail(dossier_commande: Path, jeton: str) -> bool:
    """Supprime bail.json uniquement si le jeton correspond."""
    dossier = Path(dossier_commande)
    with verrou_commande(dossier):
        bail = lire_bail(dossier)
        if bail is None or bail.get("jeton") != jeton:
            return False
        (dossier / "bail.json").unlink(missing_ok=True)
        return True


def recuperer_interrompues(
    dossier_commandes: Path,
    *,
    maintenant: datetime | None = None,
    verif_vivant: Callable[[int], bool] | None = None,
    verif_heure_depart: Callable[[int], str | None] | None = None,
    sur_transition: Callable[[dict[str, Any], str, str, str], None] | None = None,
) -> list[dict[str, Any]]:
    """Détecte les commandes en état actif dont le bail est expiré et les passe à `interrompue`."""
    racine = Path(dossier_commandes)
    if not racine.is_dir():
        return []

    recuperees: list[dict[str, Any]] = []
    moment = maintenant if maintenant is not None else maintenant_paris()

    for entree in sorted(racine.iterdir()):
        if not entree.is_dir() or entree.name.startswith("."):
            continue
        if not (entree / "commande.json").is_file():
            continue

        commande_id = entree.name
        transition_appliquee: tuple[dict[str, Any], str] | None = None
        with verrou_commande(entree):
            cmd = _lire_commande_sans_verrou(entree, commande_id)
            try:
                etat_actuel = Etat(cmd["etat"])
            except ValueError:
                continue
            if etat_actuel not in ETATS_ACTIFS:
                continue
            bail = lire_bail(entree)
            if not bail_est_expire(
                bail,
                maintenant=moment,
                verif_vivant=verif_vivant,
                verif_heure_depart=verif_heure_depart,
            ):
                continue
            (entree / "bail.json").unlink(missing_ok=True)
            cmd_maj, deja = _transitionner_verrouille(
                entree,
                commande_id,
                Etat.INTERROMPUE,
                revision_attendue=int(cmd["revision"]),
                action="bail_expire",
                mises_a_jour={"etape_interrompue": etat_actuel.value},
                details_journal={"etape_interrompue": etat_actuel.value, "motif": "bail_expire"},
                details_archives={"motif": "bail_expire"},
            )
            if not deja:
                transition_appliquee = (cmd_maj, etat_actuel.value)

        if transition_appliquee is not None:
            cmd_maj, etat_avant = transition_appliquee
            if sur_transition is not None:
                sur_transition(cmd_maj, etat_avant, Etat.INTERROMPUE.value, "bail_expire")
            recuperees.append(cmd_maj)

    return recuperees

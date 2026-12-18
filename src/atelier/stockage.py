"""Stockage atomique, verrous, révisions/CAS, journal append-only, baux et idempotence."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from atelier.erreurs import CommandeIntrouvable, ErreurStockage, RevisionPerimee
from atelier.etats import ETATS_ACTIFS, ETATS_INITIAUX, Etat, valider_transition

SCHEMA_COMMANDE_VERSION = 1
SCHEMA_BAIL_VERSION = 1
FUSEAU_PARIS = ZoneInfo("Europe/Paris")


def maintenant_paris() -> datetime:
    return datetime.now(FUSEAU_PARIS)


def horodatage_iso(moment: datetime | None = None) -> str:
    dt = moment if moment is not None else maintenant_paris()
    return dt.isoformat(timespec="seconds")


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


def creer_commande(
    dossier_commandes: Path,
    *,
    commande_id: str,
    depot: str,
    titre: str,
    demande_markdown: str,
    voie: str,
    etat_initial: Etat,
    base_sha: str | None = None,
    idee_id: str | None = None,
    cle_idempotence: str | None = None,
) -> dict[str, Any]:
    """Crée une nouvelle commande de manière atomique et écrit la première ligne du journal."""
    if etat_initial not in ETATS_INITIAUX:
        raise ErreurStockage(
            f"État initial invalide : {etat_initial!r}",
            details={"etat_initial": str(etat_initial)},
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
        maintenant = horodatage_iso()
        cle = cle_idempotence or cle_idempotence_action(commande_id, 0, "commander")
        commande: dict[str, Any] = {
            "schema_version": SCHEMA_COMMANDE_VERSION,
            "id": commande_id,
            "depot": depot,
            "titre": titre,
            "voie": voie,
            "etat": etat_initial.value,
            "revision": 1,
            "cree_le": maintenant,
            "modifie_le": maintenant,
            "base_sha": base_sha,
            "head_sha": None,
            "merge_sha": None,
            "passes_count": 0,
            "idee_id": idee_id,
            "remarques": [],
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
        ecrire_json_atomique(dossier / "commande.json", commande)
        ajouter_journal(
            dossier,
            {
                "type": "creation",
                "commande_id": commande_id,
                "action": "commander",
                "etat_precedent": None,
                "etat_nouveau": etat_initial.value,
                "revision": 1,
                "voie": voie,
                "cle_idempotence": cle,
                "ts": maintenant,
            },
        )
        return commande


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
) -> tuple[dict[str, Any], bool]:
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

    etat_source, etat_cible = valider_transition(commande["etat"], nouvel_etat)

    maintenant = horodatage_iso()
    nouvelle_revision = revision_actuelle + 1
    commande["etat"] = etat_cible.value
    commande["revision"] = nouvelle_revision
    commande["modifie_le"] = maintenant

    if mises_a_jour:
        for k, v in mises_a_jour.items():
            if k in ("id", "schema_version", "revision", "etat", "cles_idempotence", "historique_etats"):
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

    ecrire_json_atomique(dossier / "commande.json", commande)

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
    if details_journal:
        evenement["details"] = dict(details_journal)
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
) -> tuple[dict[str, Any], bool]:
    """Effectue une transition CAS sous verrou exclusif.

    Renvoie `(commande, deja_applique)` :
    - `deja_applique=True` si `cle_idempotence` avait déjà été exécutée (aucun effet de bord).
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
        )


# --- Gestion des baux (pid + heure de départ du processus + jeton) ---


def processus_vivant(pid: int) -> bool:
    """Vérifie si un processus POSIX est encore présent."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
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


def bail_est_expire(
    bail: dict[str, Any] | None,
    *,
    maintenant: datetime | None = None,
    verif_vivant: Callable[[int], bool] | None = None,
    verif_heure_depart: Callable[[int], str | None] | None = None,
) -> bool:
    """Vrai si le bail est absent, mal formé, expiré par TTL, ou si le PID est mort/recyclé."""
    if not bail or not isinstance(bail, dict):
        return True
    try:
        expire_le = datetime.fromisoformat(str(bail["expire_le"]))
        pid = int(bail["pid"])
        jeton = str(bail["jeton"])
    except (KeyError, TypeError, ValueError):
        return True
    if not jeton:
        return True

    moment = maintenant if maintenant is not None else maintenant_paris()
    if expire_le.tzinfo is None:
        expire_le = expire_le.replace(tzinfo=FUSEAU_PARIS)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=FUSEAU_PARIS)
    if moment >= expire_le:
        return True

    fn_vivant = verif_vivant or processus_vivant
    if not fn_vivant(pid):
        return True

    depart_enregistre = bail.get("heure_depart_processus")
    if depart_enregistre is not None:
        fn_depart = verif_heure_depart or heure_depart_processus
        depart_actuel = fn_depart(pid)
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
    """Acquiert un bail exclusif sur la commande (sous verrou de commande)."""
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
            "pid": pid_eff,
            "heure_depart_processus": depart_eff,
            "jeton": jeton or secrets.token_hex(16),
            "acquis_le": horodatage_iso(moment),
            "renouvele_le": horodatage_iso(moment),
            "expire_le": horodatage_iso(moment + timedelta(seconds=duree_s)),
        }
        ecrire_json_atomique(dossier / "bail.json", bail)
        return bail


def renouveler_bail(
    dossier_commande: Path,
    jeton: str,
    *,
    duree_s: int = 120,
    etape: Etat | str | None = None,
    maintenant: datetime | None = None,
) -> bool:
    """Renouvelle un bail existant uniquement si le jeton correspond."""
    dossier = Path(dossier_commande)
    moment = maintenant if maintenant is not None else maintenant_paris()
    with verrou_commande(dossier):
        bail = lire_bail(dossier)
        if bail is None or bail.get("jeton") != jeton:
            return False
        bail["renouvele_le"] = horodatage_iso(moment)
        bail["expire_le"] = horodatage_iso(moment + timedelta(seconds=duree_s))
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
            )
            if not deja:
                transition_appliquee = (cmd_maj, etat_actuel.value)

        if transition_appliquee is not None:
            cmd_maj, etat_avant = transition_appliquee
            if sur_transition is not None:
                sur_transition(cmd_maj, etat_avant, Etat.INTERROMPUE.value, "bail_expire")
            recuperees.append(cmd_maj)

    return recuperees
